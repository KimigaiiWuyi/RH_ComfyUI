"""模型运行指标滑动窗口、近 3 天滚动活跃统计、拥堵评估、v4 快照与 HTTP 响应缓存测试。"""

from __future__ import annotations

import json
import struct
import asyncio
from pathlib import Path
from datetime import datetime, timezone

import pytest
from sqlmodel import SQLModel
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gsuid_core.app_life import app
from RH_ComfyUI.rh_models import webapi  # noqa: F401
from RH_ComfyUI.core.schema import PortSpec, PortType, NodeOutput, GenerationResult, ProgressCallback
from RH_ComfyUI.rh_models.api import invalidate_catalog_http_cache
from RH_ComfyUI.core.schema.card import ModelCard
from RH_ComfyUI.utils.core.request import TaskType, OutputType, GenerationRequest
from RH_ComfyUI.core.base.generation import AIGCGenerationBase
from RH_ComfyUI.core.channels.channel import LocalChannel, ChannelBinding
from RH_ComfyUI.utils.database.models import RHComfyuiTaskRecord
from RH_ComfyUI.core.telemetry.latency import (
    SNAPSHOT_SCHEMA_VERSION,
    ModelLatencyTracker,
    beijing_date_str,
    compute_median_int,
    compute_failure_rate,
    compute_median_float,
    model_latency_tracker,
    compute_trimmed_mean_ms,
    compute_congestion_level,
    compute_trimmed_mean_float,
)
from RH_ComfyUI.core.telemetry.recorder import _is_resumed_generation
from RH_ComfyUI.core.telemetry.cost_units import (
    count_output_images,
    resolve_live_unit_cost,
    count_saved_images_json,
    extract_duration_from_raw,
    extract_mp4_duration_seconds,
)


def test_trimmed_mean_resists_outliers_and_small_windows() -> None:
    assert compute_trimmed_mean_ms([]) is None
    assert compute_trimmed_mean_ms([0, -100]) is None
    assert compute_trimmed_mean_ms([1000, 2000, 3000]) == 2000
    samples = [500] + [10_000] * 8 + [1_800_000]
    assert compute_trimmed_mean_ms(samples) == 10_000
    wide = [100] * 6 + [20_000] * 48 + [900_000] * 6
    assert compute_trimmed_mean_ms(wide) == 20_000


def test_failure_rate_and_congestion_thresholds() -> None:
    assert compute_failure_rate([]) == 0.0
    assert compute_failure_rate([True, True, False, True]) == 0.25

    # 样本不足 5 次时不因单次失败误报拥堵
    assert (
        compute_congestion_level(
            active_tasks=1,
            waiting_tasks=0,
            load_ratio=0.1,
            all_circuits_open=False,
            recent_failure_rate=0.5,
            recent_terminal_count=2,
        )
        == "idle"
    )
    # 失败率 >= 10% (样本 >= 5) → busy
    assert (
        compute_congestion_level(
            active_tasks=0,
            waiting_tasks=0,
            load_ratio=0.0,
            all_circuits_open=False,
            recent_failure_rate=0.15,
            recent_terminal_count=10,
        )
        == "busy"
    )
    # 失败率 >= 25% 或排队 >= 2 或全熔断 → congested
    assert (
        compute_congestion_level(
            active_tasks=0,
            waiting_tasks=0,
            load_ratio=0.0,
            all_circuits_open=False,
            recent_failure_rate=0.30,
            recent_terminal_count=10,
        )
        == "congested"
    )
    assert (
        compute_congestion_level(
            active_tasks=0,
            waiting_tasks=2,
            load_ratio=0.5,
            all_circuits_open=False,
            recent_failure_rate=0.0,
            recent_terminal_count=0,
        )
        == "congested"
    )
    assert (
        compute_congestion_level(
            active_tasks=0,
            waiting_tasks=0,
            load_ratio=0.0,
            all_circuits_open=True,
            recent_failure_rate=0.0,
            recent_terminal_count=0,
        )
        == "congested"
    )


def test_sliding_window_today_users_failure_rate_and_midnight_rollover() -> None:
    day1_ts = int(datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc).timestamp())
    day2_ts = int(datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp())

    tracker = ModelLatencyTracker(window_size=60, flush_interval_sec=3600.0)
    tracker.reset_for_tests(today_date=beijing_date_str(day1_ts))

    # 同一用户重复调用应去重;cancelled 记入今日调用但不拉高失败率
    tracker.record_outcome("demo_model", status="ok", elapsed_ms=10_000, user_id="u_1", now_ts=day1_ts)
    tracker.record_outcome("demo_model", status="ok", elapsed_ms=20_000, user_id="u_1", now_ts=day1_ts + 5)
    tracker.record_outcome("demo_model", status="failed", elapsed_ms=500, user_id="u_2", now_ts=day1_ts + 10)
    tracker.record_outcome("demo_model", status="cancelled", elapsed_ms=300, user_id="u_3", now_ts=day1_ts + 15)

    summary = tracker.get_summary("demo_model", now_ts=day1_ts + 20)
    assert summary is not None
    assert summary["avg_elapsed_ms"] == 15_000
    assert summary["sample_count"] == 2
    assert summary["today_users"] == 3
    assert summary["today_calls"] == 4
    assert summary["recent_3d_users"] == 3
    assert summary["recent_3d_calls"] == 4
    assert summary["recent_terminal_count"] == 3
    assert summary["recent_failure_rate"] == round(1 / 3, 4)

    # 跨过北京零点：今日人数与调用归零，但近 3 天滚动热度与 60 次窗口均不受零点断崖影响
    next_day = tracker.get_summary("demo_model", now_ts=day2_ts)
    assert next_day is not None
    assert next_day["today_users"] == 0
    assert next_day["today_calls"] == 0
    assert next_day["recent_3d_users"] == 3
    assert next_day["recent_3d_calls"] == 4
    assert next_day["avg_elapsed_ms"] == 15_000
    assert next_day["recent_terminal_count"] == 3

    # 第 3 天 u_1 再次调用并新增 u_4：与第 1 天合并去重共 4 人，5 次调用
    day3_ts = day1_ts + 48 * 3600
    tracker.record_outcome("demo_model", status="ok", elapsed_ms=12_000, user_id="u_1", now_ts=day3_ts)
    tracker.record_outcome("demo_model", status="ok", elapsed_ms=12_000, user_id="u_4", now_ts=day3_ts + 30)
    mid = tracker.get_summary("demo_model", now_ts=day3_ts + 60)
    assert mid is not None
    assert mid["recent_3d_users"] == 4
    assert mid["recent_3d_calls"] == 6

    # 第 1 天 + 71 小时：第 1 天桶仍在 72 小时窗口内
    still_in = tracker.get_summary("demo_model", now_ts=day1_ts + 71 * 3600)
    assert still_in is not None
    assert still_in["recent_3d_users"] == 4
    assert still_in["recent_3d_calls"] == 6

    # 第 1 天 + 72 小时：第 1 天桶自动滚动淘汰，仅剩第 3 天的 u_1 与 u_4
    rolled = tracker.get_summary("demo_model", now_ts=day1_ts + 72 * 3600)
    assert rolled is not None
    assert rolled["recent_3d_users"] == 2
    assert rolled["recent_3d_calls"] == 2

    # 第 3 天 + 72 小时：全部过期滚出，仅保留耗时与失败率样本
    expired = tracker.get_summary("demo_model", now_ts=day3_ts + 72 * 3600)
    assert expired is not None
    assert expired["recent_3d_users"] == 0
    assert expired["recent_3d_calls"] == 0
    assert expired["sample_count"] == 4


def test_v2_snapshot_roundtrip_v1_compat_and_stale_pruning(tmp_path: Path) -> None:
    snap_path = tmp_path / "model_latency_snapshot.json"

    async def _run() -> None:
        now = int(datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        old = now - 60 * 86400
        writer = ModelLatencyTracker(window_size=60, stale_retention_days=30)
        writer.reset_for_tests(snapshot_path=snap_path, today_date=beijing_date_str(now))
        writer.record_outcome("active_model", status="ok", elapsed_ms=12_000, user_id="alice", now_ts=now)
        writer.record_outcome("active_model", status="failed", elapsed_ms=800, user_id="bob", now_ts=now)
        writer.record_outcome("retired_model", status="ok", elapsed_ms=5_000, user_id="carol", now_ts=old)
        writer.set_active_models_provider(lambda: frozenset({"active_model"}))

        assert await writer.flush(force=True, now_ts=now) is True
        assert snap_path.is_file()
        assert writer.is_dirty is False

        raw = json.loads(snap_path.read_text(encoding="utf-8"))
        assert raw["version"] == SNAPSHOT_SCHEMA_VERSION
        assert "active_model" in raw["models"]
        assert "retired_model" not in raw["models"]
        # 磁盘不落明文 user_id
        assert "alice" not in snap_path.read_text(encoding="utf-8")

        # 同日重启：v2 快照热恢复返回 True（零查库），去重集合精确保持
        reader = ModelLatencyTracker(window_size=60)
        reader.reset_for_tests(snapshot_path=snap_path, today_date=beijing_date_str(now))
        assert await reader.load_snapshot(now_ts=now) is True
        s = reader.get_summary("active_model", now_ts=now)
        assert s is not None
        assert s["avg_elapsed_ms"] == 12_000
        assert s["today_users"] == 2
        assert s["recent_3d_users"] == 2
        assert s["recent_failure_rate"] == 0.5
        # 重启后老用户再次调用不重复增加去重人数
        reader.record_outcome("active_model", status="ok", elapsed_ms=14_000, user_id="alice", now_ts=now + 10)
        s2 = reader.get_summary("active_model", now_ts=now + 10)
        assert s2 is not None
        assert s2["today_users"] == 2
        assert s2["today_calls"] == 3
        assert s2["recent_3d_users"] == 2
        assert s2["recent_3d_calls"] == 3

        # 跨日重启：v4 快照自带 72 小时分桶，仍可零查库热恢复且保留近 3 天人数
        next_day_ts = now + 24 * 3600
        next_day_reader = ModelLatencyTracker(window_size=60)
        next_day_reader.reset_for_tests(snapshot_path=snap_path, now_ts=next_day_ts)
        assert await next_day_reader.load_snapshot(now_ts=next_day_ts) is True
        s_next = next_day_reader.get_summary("active_model", now_ts=next_day_ts)
        assert s_next is not None
        assert s_next["today_users"] == 0
        assert s_next["recent_3d_users"] == 2
        assert s_next["recent_3d_calls"] == 2

        # 兼容旧版 v3 快照：先恢复历史指标，但返回 False 触发一次性补齐升级为 v4
        v3_payload = {
            "version": 3,
            "window_size": 60,
            "today_date": beijing_date_str(now),
            "updated_at": now,
            "models": {
                "legacy_v3": {
                    "samples": [9000, 11000],
                    "cost_samples": [50, 70],
                    "outcomes": [1, 1],
                    "today_calls": 2,
                    "today_user_hashes": ["aaa", "bbb"],
                    "updated_at": now,
                }
            },
        }
        snap_path.write_text(json.dumps(v3_payload), encoding="utf-8")
        v3_upgrader = ModelLatencyTracker(window_size=60)
        v3_upgrader.reset_for_tests(snapshot_path=snap_path, now_ts=now)
        assert await v3_upgrader.load_snapshot(now_ts=now) is False
        v3_s = v3_upgrader.get_summary("legacy_v3", now_ts=now)
        assert v3_s is not None
        assert v3_s["today_users"] == 2
        assert v3_s["recent_3d_users"] == 2

        # 兼容旧版 v1 快照：先恢复历史耗时，但返回 False 触发一次性补齐升级
        v1_payload = {
            "version": 1,
            "window_size": 60,
            "updated_at": now,
            "models": {"legacy_m": {"samples": [9000, 11000], "updated_at": now}},
        }
        snap_path.write_text(json.dumps(v1_payload), encoding="utf-8")
        upgrader = ModelLatencyTracker(window_size=60)
        upgrader.reset_for_tests(snapshot_path=snap_path, today_date=beijing_date_str(now))
        assert await upgrader.load_snapshot(now_ts=now) is False
        assert upgrader.get_avg_and_count("legacy_m") == (10_000, 2)

        # 损坏快照返回 False
        snap_path.write_text("{not-valid-json", encoding="utf-8")
        broken = ModelLatencyTracker(window_size=60)
        broken.reset_for_tests(snapshot_path=snap_path, today_date=beijing_date_str(now))
        assert await broken.load_snapshot(now_ts=now) is False

    asyncio.run(_run())


def test_cold_backfill_populates_latency_failure_rate_and_today_users(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "latency_test.db"
    snap_path = tmp_path / "model_latency_snapshot.json"

    async def _run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        now_dt = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        yesterday_dt = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        four_days_ago_dt = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)
        now_ts = int(now_dt.timestamp())

        async with maker() as session:
            rows = [
                # 4 天前记录：进耗时与稳定窗口，超过 72 小时不计近 3 天人数
                RHComfyuiTaskRecord(
                    user_id="ancient_u",
                    task_type="image",
                    task_name="model_a",
                    status="ok",
                    elapsed_ms=20_000,
                    created_at=four_days_ago_dt,
                ),
                # 昨日成功记录：进耗时、稳定窗口与近 3 天滚动窗口，不计今日人数
                RHComfyuiTaskRecord(
                    user_id="old_u",
                    task_type="image",
                    task_name="model_a",
                    status="ok",
                    elapsed_ms=10_000,
                    created_at=yesterday_dt,
                ),
                # 今日记录：u1 成功、u2 失败、u1 取消
                RHComfyuiTaskRecord(
                    user_id="u1",
                    task_type="image",
                    task_name="model_a",
                    status="ok",
                    elapsed_ms=20_000,
                    created_at=now_dt,
                ),
                RHComfyuiTaskRecord(
                    user_id="u2",
                    task_type="image",
                    task_name="model_a",
                    status="failed",
                    elapsed_ms=500,
                    created_at=now_dt,
                ),
                RHComfyuiTaskRecord(
                    user_id="u1",
                    task_type="image",
                    task_name="model_a",
                    status="cancelled",
                    elapsed_ms=300,
                    created_at=now_dt,
                ),
                RHComfyuiTaskRecord(
                    user_id="u3",
                    task_type="video",
                    task_name="model_b",
                    status="ok",
                    elapsed_ms=45_000,
                    created_at=now_dt,
                ),
            ]
            session.add_all(rows)
            await session.commit()

        from gsuid_core.utils.database import base_models

        monkeypatch.setattr(base_models, "async_maker", maker)
        monkeypatch.setattr(base_models, "read_async_maker", maker, raising=False)

        tracker = ModelLatencyTracker(window_size=10, flush_interval_sec=3600.0)
        tracker.reset_for_tests(snapshot_path=snap_path, today_date=beijing_date_str(now_ts))
        # 启动后回填前已产生的实时样本
        tracker.record_outcome("model_a", status="ok", elapsed_ms=30_000, user_id="u4", now_ts=now_ts + 5)

        merged = await tracker.backfill_from_database(
            target_models=frozenset({"model_a", "model_b"}),
            page_size=2,
            max_scan_rows=100,
            now_ts=now_ts + 10,
        )
        assert merged == 2
        sa = tracker.get_summary("model_a", now_ts=now_ts + 10)
        assert sa is not None
        # 耗时样本：[20_000, 10_000, 20_000, 30_000] → 均值 20_000
        assert sa["avg_elapsed_ms"] == 20_000
        assert sa["sample_count"] == 4
        # 终态 ok/failed：4 ok + 1 failed → 20%
        assert sa["recent_terminal_count"] == 5
        assert sa["recent_failure_rate"] == 0.2
        # 今日去重用户：u1, u2, u4（old_u/ancient_u 不计今日）→ 3 人，今日调用 4 次
        assert sa["today_users"] == 3
        assert sa["today_calls"] == 4
        # 近 3 天去重用户：old_u, u1, u2, u4（ancient_u 超过 72h 不计）→ 4 人，5 次调用
        assert sa["recent_3d_users"] == 4
        assert sa["recent_3d_calls"] == 5
        assert snap_path.is_file()

        await engine.dispose()

    asyncio.run(_run())


def test_v1_upgrade_backfill_replaces_provisional_without_duplication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap_path = tmp_path / "v1_upgrade.json"
    snap_path.write_text(
        json.dumps(
            {
                "version": 1,
                "window_size": 10,
                "updated_at": 1_700_000_000,
                "models": {
                    "model_a": {"samples": [10_000, 20_000], "updated_at": 1_700_000_000},
                },
            }
        ),
        encoding="utf-8",
    )

    async def _run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        now_ts = int(datetime.now(timezone.utc).timestamp())
        now_dt = datetime.fromtimestamp(now_ts)
        async with maker() as session:
            session.add_all(
                [
                    RHComfyuiTaskRecord(
                        user_id="u1",
                        task_type="image",
                        task_name="model_a",
                        status="ok",
                        elapsed_ms=10_000,
                        point_cost=80,
                        created_at=now_dt,
                    ),
                    RHComfyuiTaskRecord(
                        user_id="u2",
                        task_type="image",
                        task_name="model_a",
                        status="ok",
                        elapsed_ms=20_000,
                        point_cost=120,
                        created_at=now_dt,
                    ),
                ]
            )
            await session.commit()

        from gsuid_core.utils.database import base_models

        monkeypatch.setattr(base_models, "async_maker", maker)
        monkeypatch.setattr(base_models, "read_async_maker", maker, raising=False)

        tracker = ModelLatencyTracker(window_size=10, flush_interval_sec=3600.0)
        tracker.reset_for_tests(snapshot_path=snap_path, today_date=beijing_date_str(now_ts))
        loaded = await tracker.load_snapshot(now_ts=now_ts)
        assert loaded is False
        # 回填前临时恢复旧样本，回填后按 DB 基线替换而非翻倍成 4 条
        merged = await tracker.backfill_from_database(
            target_models=frozenset({"model_a"}),
            page_size=10,
            max_scan_rows=100,
            now_ts=now_ts + 5,
        )
        assert merged == 1
        sa = tracker.get_summary("model_a", now_ts=now_ts + 5)
        assert sa is not None
        assert sa["sample_count"] == 2
        assert sa["avg_elapsed_ms"] == 15_000
        assert sa["point_cost_sample_count"] == 2
        assert sa["avg_point_cost"] == 100
        assert sa["median_point_cost"] == 100
        assert sa["today_users"] == 2
        await engine.dispose()

    asyncio.run(_run())


def test_compute_median_int_and_point_cost_window() -> None:
    assert compute_median_int([]) is None
    assert compute_median_int([0, -5]) is None
    assert compute_median_int([100]) == 100
    assert compute_median_int([10, 50, 200]) == 50
    assert compute_median_int([10, 20, 40, 200]) == 30

    tracker = ModelLatencyTracker(window_size=5, flush_interval_sec=3600.0)
    tracker.reset_for_tests(snapshot_path=None)
    # 实耗积分样本：20, 30, 40, 100（失败单不计入实耗）
    tracker.record_outcome("m_cost", status="ok", elapsed_ms=10_000, point_cost=20, user_id="u1")
    tracker.record_outcome("m_cost", status="ok", elapsed_ms=12_000, point_cost=30, user_id="u2")
    tracker.record_outcome("m_cost", status="failed", elapsed_ms=1_000, point_cost=999, user_id="u3")
    tracker.record_outcome("m_cost", status="ok", elapsed_ms=14_000, point_cost=40, user_id="u4")
    tracker.record_outcome("m_cost", status="ok", elapsed_ms=16_000, point_cost=100, user_id="u5")

    s = tracker.get_summary("m_cost")
    assert s is not None
    assert s["point_cost_sample_count"] == 4
    assert s["avg_point_cost"] == round((20 + 30 + 40 + 100) / 4)
    assert s["median_point_cost"] == 35


def test_resumed_generation_is_excluded_from_latency() -> None:
    out_normal = NodeOutput(output_type="image", data=b"x", metadata={})
    out_resumed = NodeOutput(output_type="image", data=b"x", metadata={"resumed": True})
    res_resumed = GenerationResult(output_type=OutputType.VIDEO, data=b"x", metadata={"resumed": True})

    assert _is_resumed_generation(out_normal, None) is False
    assert _is_resumed_generation(out_resumed, None) is True
    assert _is_resumed_generation(out_normal, res_resumed) is True


def test_http_latency_and_catalog_expose_metrics_and_congestion(tmp_path: Path) -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.routing.registry import model_registry

    snap = tmp_path / "http_latency.json"
    model_latency_tracker.reset_for_tests(snapshot_path=snap)
    invalidate_catalog_http_cache()
    init_backends()
    discover_builtin_models()
    try:
        # 造出 6 次终态其中 2 次失败（33.3% 失败率 ≥ 25% → congested）
        for i, cost in enumerate((80, 100, 120, 180)):
            model_latency_tracker.record_outcome(
                "gpt-image-2",
                status="ok",
                elapsed_ms=16_000,
                point_cost=cost,
                unit_point_cost=float(cost),
                cost_unit="per_image",
                user_id=f"u{i}",
            )
        for i in range(2):
            model_latency_tracker.record_outcome("gpt-image-2", status="failed", elapsed_ms=500, user_id=f"f{i}")
        invalidate_catalog_http_cache()

        client = TestClient(app)

        r1 = client.get("/api/RH_ComfyUI/models/latency")
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["window_size"] == 60
        assert body1["activity_window_hours"] == 72
        m_lat = body1["models"]["gpt-image-2"]
        assert m_lat["avg_elapsed_ms"] == 16_000
        assert m_lat["sample_count"] == 4
        assert m_lat["avg_point_cost"] == 120
        assert m_lat["median_point_cost"] == 110
        assert m_lat["point_cost_sample_count"] == 4
        assert m_lat["avg_unit_point_cost"] == 120.0
        assert m_lat["median_unit_point_cost"] == 110.0
        assert m_lat["point_cost_unit"] == "per_image"
        assert m_lat["unit_cost_sample_count"] == 4
        assert m_lat["today_users"] == 6
        assert m_lat["today_calls"] == 6
        assert m_lat["recent_3d_users"] == 6
        assert m_lat["recent_3d_calls"] == 6
        assert m_lat["recent_terminal_count"] == 6
        assert m_lat["recent_failure_rate"] == round(2 / 6, 4)
        assert m_lat["congestion_level"] == "congested"
        etag1 = r1.headers["etag"]

        r2 = client.get("/api/RH_ComfyUI/models/latency", headers={"If-None-Match": etag1})
        assert r2.status_code == 304

        c1 = client.get("/api/RH_ComfyUI/models")
        assert c1.status_code == 200
        gpt_entries = [m for m in c1.json()["models"] if m["name"] == "gpt-image-2"]
        assert len(gpt_entries) == 1
        entry = gpt_entries[0]
        assert entry["avg_elapsed_ms"] == 16_000
        assert entry["avg_point_cost"] == 120
        assert entry["median_point_cost"] == 110
        assert entry["point_cost_sample_count"] == 4
        assert entry["avg_unit_point_cost"] == 120.0
        assert entry["median_unit_point_cost"] == 110.0
        assert entry["point_cost_unit"] == "per_image"
        assert entry["unit_cost_sample_count"] == 4
        assert entry["today_users"] == 6
        assert entry["recent_3d_users"] == 6
        assert entry["recent_3d_calls"] == 6
        assert entry["recent_failure_rate"] == round(2 / 6, 4)
        assert entry["congestion_level"] == "congested"

        c_etag = c1.headers["etag"]
        c2 = client.get("/api/RH_ComfyUI/models", headers={"If-None-Match": c_etag})
        assert c2.status_code == 304

        model_registry.unregister("gpt-image-2")
        c3 = client.get("/api/RH_ComfyUI/models", headers={"If-None-Match": c_etag})
        assert c3.status_code == 200
        assert all(m["name"] != "gpt-image-2" for m in c3.json()["models"])
    finally:
        model_registry.clear()
        model_latency_tracker.reset_for_tests(snapshot_path=None)
        invalidate_catalog_http_cache()


class _DurationMusicModel(AIGCGenerationBase):
    modality = TaskType.MUSIC
    card = ModelCard(description="duration music stub")
    name = "duration_music_stub"
    display_name = "Duration Music Stub"
    point_cost = 20

    def input_schema(self) -> dict[str, PortSpec]:
        return {
            "prompt": PortSpec(type=PortType.TEXT, required=True),
            "duration": PortSpec(type=PortType.INTEGER, default=10),
        }

    def channel_bindings(self) -> list[ChannelBinding]:
        return [ChannelBinding(channel=LocalChannel("local"))]

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> NodeOutput:
        return NodeOutput(output_type="audio", data=b"")


def _minimal_mp4_with_duration(seconds: float) -> bytes:
    duration_units = int(seconds * 1000)
    mvhd_payload = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", 0, 0, 1000, duration_units)
    mvhd_box = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload
    return struct.pack(">I4s", 8 + len(mvhd_box), b"moov") + mvhd_box


def _run_unit_cost_backfill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[RHComfyuiTaskRecord],
    *,
    write_v4_snapshot: bool = False,
) -> tuple[ModelLatencyTracker, bool, Path]:
    async def _run() -> tuple[ModelLatencyTracker, bool, Path]:
        db_file = tmp_path / "unit_cost_backfill.db"
        snap_path = tmp_path / "unit_cost_snap.json"
        now_ts = int(datetime.now(timezone.utc).timestamp())
        if write_v4_snapshot:
            snap_path.write_text(
                json.dumps(
                    {
                        "version": 4,
                        "window_size": 10,
                        "activity_window_hours": 72,
                        "today_date": beijing_date_str(now_ts),
                        "updated_at": now_ts,
                        "models": {
                            "vid_m": {
                                "samples": [10_000],
                                "cost_samples": [500],
                                "outcomes": [1],
                                "hourly_activity": {},
                                "updated_at": now_ts,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as session:
            session.add_all(rows)
            await session.commit()

        from gsuid_core.utils.database import base_models

        monkeypatch.setattr(base_models, "async_maker", maker)
        monkeypatch.setattr(base_models, "read_async_maker", maker, raising=False)

        tracker = ModelLatencyTracker(window_size=10, flush_interval_sec=3600.0)
        tracker.reset_for_tests(snapshot_path=snap_path, now_ts=now_ts)
        initial_load = await tracker.load_snapshot(now_ts=now_ts)
        await tracker.backfill_from_database(page_size=5, max_scan_rows=100, now_ts=now_ts + 5)
        await engine.dispose()
        return tracker, initial_load, snap_path

    return asyncio.run(_run())


def test_unit_cost_float_aggregates() -> None:
    assert compute_trimmed_mean_float([0.16, 0.18, 0.20]) == 0.18
    assert compute_median_float([100.0, 150.0, 200.0, 250.0]) == 175.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"duration": 25}, 25.0),
        ({"result": {"choices": [{"duration": 188270}]}}, 188.27),
        ({"frames": 240, "framespersecond": 24}, 10.0),
    ],
)
def test_extract_duration_from_raw_variants(raw: object, expected: float) -> None:
    assert extract_duration_from_raw(raw) == pytest.approx(expected)


def test_extract_mp4_duration_seconds_mvhd() -> None:
    assert extract_mp4_duration_seconds(_minimal_mp4_with_duration(7.5)) == 7.5


def test_output_image_counting() -> None:
    png_a = b"\x89PNG\r\n\x1a\nAAAA"
    png_b = b"\x89PNG\r\n\x1a\nBBBB"
    out_multi = NodeOutput(
        output_type="image",
        data=png_a,
        outputs={"same": png_a, "layer_1": png_b, "note": b"plain text"},
    )
    assert count_output_images(out_multi) == 2
    assert count_saved_images_json('["image/1.png", "image/1_layer-01.png", "image/1_layer-02.png"]') == 3
    assert count_saved_images_json("") == 1


def test_live_video_cost_uses_raw_duration_over_negative_request() -> None:
    from RH_ComfyUI.models.video.defs import Seedance25Def

    req = GenerationRequest(task_type=TaskType.VIDEO, prompt="test", duration=-1)
    out = NodeOutput(output_type="video", data=b"mp4", raw={"duration": 20})
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=Seedance25Def(),
        output=out,
        result=None,
        point_cost=2000,
    )
    assert unit == "per_second"
    assert unit_cost == pytest.approx(100.0)
    assert measured == 20.0


def test_live_music_cost_uses_raw_millisecond_duration() -> None:
    from RH_ComfyUI.models.music.defs import AceStep15Def

    req = GenerationRequest(task_type=TaskType.MUSIC, prompt="piano", duration=5)
    out = NodeOutput(output_type="audio", data=b"", raw={"result": {"choices": [{"duration": 160000}]}})
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=AceStep15Def(),
        output=out,
        result=None,
        point_cost=32,
    )
    assert unit == "per_second"
    assert unit_cost == pytest.approx(0.2)
    assert measured == pytest.approx(160.0)


def test_live_speech_cost_is_per_1k_chars() -> None:
    from RH_ComfyUI.models.music.defs import AceStep15Def

    req = GenerationRequest(task_type=TaskType.SPEECH, prompt="你" * 200)
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=AceStep15Def(),
        output=None,
        result=None,
        point_cost=7,
    )
    assert unit == "per_1k_chars"
    assert unit_cost == pytest.approx(35.0)
    assert measured is None


def test_live_asr_cost_uses_metadata_duration() -> None:
    from RH_ComfyUI.models.music.defs import AceStep15Def

    req = GenerationRequest(task_type=TaskType.ASR, prompt="")
    out = NodeOutput(output_type="text", data=b"hello", metadata={"duration_seconds": 30.0})
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=AceStep15Def(),
        output=out,
        result=None,
        point_cost=2,
    )
    assert unit == "per_minute"
    assert unit_cost == pytest.approx(4.0)
    assert measured == 30.0


def test_music_declared_duration_unparseable_output_is_not_measured() -> None:
    req = GenerationRequest(task_type=TaskType.MUSIC, prompt="piano", duration=10)
    out = NodeOutput(output_type="audio", data=b"\x00" * 64_000)
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=_DurationMusicModel(),
        output=out,
        result=None,
        point_cost=20,
    )
    assert unit == "per_second"
    assert unit_cost == pytest.approx(2.0)
    assert measured is None


def test_music_raw_duration_is_measured() -> None:
    req = GenerationRequest(task_type=TaskType.MUSIC, prompt="piano", duration=10)
    out = NodeOutput(output_type="audio", data=b"\x00" * 64_000, raw={"duration": 18})
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=_DurationMusicModel(),
        output=out,
        result=None,
        point_cost=20,
    )
    assert unit == "per_second"
    assert unit_cost == pytest.approx(20 / 18)
    assert measured == 18.0


def test_asr_unparseable_audio_size_guess_is_not_measured() -> None:
    req = GenerationRequest(task_type=TaskType.ASR, prompt="", audio_payload=b"\x00" * 128_000)
    unit_cost, unit, measured = resolve_live_unit_cost(
        request=req,
        model=_DurationMusicModel(),
        output=NodeOutput(output_type="text", data=b"hello"),
        result=None,
        point_cost=4,
    )
    assert unit == "per_minute"
    assert unit_cost == pytest.approx(30.0)
    assert measured is None


def test_backfill_video_unit_costs_and_snapshot_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        RHComfyuiTaskRecord(
            user_id="u1",
            task_type="video",
            task_name="vid_m",
            status="ok",
            elapsed_ms=20_000,
            point_cost=500,
            duration_seconds=5,
        ),
        RHComfyuiTaskRecord(
            user_id="u2",
            task_type="video",
            task_name="vid_m",
            status="ok",
            elapsed_ms=25_000,
            point_cost=1500,
            duration_seconds=10,
        ),
        RHComfyuiTaskRecord(
            user_id="u3",
            task_type="video",
            task_name="vid_m",
            status="ok",
            elapsed_ms=30_000,
            point_cost=2000,
            duration_seconds=-1,
        ),
    ]
    tracker, initial_load, snap_path = _run_unit_cost_backfill(
        tmp_path,
        monkeypatch,
        rows,
        write_v4_snapshot=True,
    )
    assert initial_load is False

    summary = tracker.get_summary("vid_m")
    assert summary is not None
    assert summary["point_cost_unit"] == "per_second"
    assert summary["unit_cost_sample_count"] == 2
    assert summary["avg_unit_point_cost"] == 125.0
    assert summary["median_unit_point_cost"] == 125.0

    reloaded = ModelLatencyTracker(window_size=10, flush_interval_sec=3600.0)
    reloaded.reset_for_tests(snapshot_path=snap_path)
    assert asyncio.run(reloaded.load_snapshot()) is True
    reloaded_summary = reloaded.get_summary("vid_m")
    assert reloaded_summary is not None
    assert reloaded_summary["point_cost_unit"] == "per_second"
    assert reloaded_summary["avg_unit_point_cost"] == 125.0


def test_backfill_image_unit_costs_split_layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        RHComfyuiTaskRecord(
            user_id="u1",
            task_type="image",
            task_name="img_m",
            status="ok",
            elapsed_ms=10_000,
            point_cost=40,
            saved_files_json='["image/a.png"]',
        ),
        RHComfyuiTaskRecord(
            user_id="u2",
            task_type="image",
            task_name="img_m",
            status="ok",
            elapsed_ms=12_000,
            point_cost=80,
            saved_files_json='["image/b.png","image/b_1.png","image/b_2.png","image/b_3.png"]',
        ),
    ]
    tracker, _, _ = _run_unit_cost_backfill(tmp_path, monkeypatch, rows)
    summary = tracker.get_summary("img_m")
    assert summary is not None
    assert summary["point_cost_unit"] == "per_image"
    assert summary["unit_cost_sample_count"] == 2
    assert summary["avg_unit_point_cost"] == 30.0
    assert summary["median_unit_point_cost"] == 30.0


def test_backfill_speech_unit_costs_use_prompt_chars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        RHComfyuiTaskRecord(
            user_id="u1",
            task_type="speech",
            task_name="tts_m",
            status="ok",
            elapsed_ms=2_000,
            point_cost=6,
            prompt="文" * 200,
        ),
        RHComfyuiTaskRecord(
            user_id="u2",
            task_type="speech",
            task_name="tts_m",
            status="ok",
            elapsed_ms=2_000,
            point_cost=4,
            prompt="字" * 100,
        ),
    ]
    tracker, _, _ = _run_unit_cost_backfill(tmp_path, monkeypatch, rows)
    summary = tracker.get_summary("tts_m")
    assert summary is not None
    assert summary["point_cost_unit"] == "per_1k_chars"
    assert summary["unit_cost_sample_count"] == 2
    assert summary["avg_unit_point_cost"] == 35.0
    assert summary["median_unit_point_cost"] == 35.0


def test_backfill_asr_unit_costs_use_duration_minutes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        RHComfyuiTaskRecord(
            user_id="u1",
            task_type="asr",
            task_name="asr_m",
            status="ok",
            elapsed_ms=1_500,
            point_cost=2,
            duration_seconds=30,
        ),
    ]
    tracker, _, _ = _run_unit_cost_backfill(tmp_path, monkeypatch, rows)
    summary = tracker.get_summary("asr_m")
    assert summary is not None
    assert summary["point_cost_unit"] == "per_minute"
    assert summary["unit_cost_sample_count"] == 1
    assert summary["avg_unit_point_cost"] == 4.0


def test_backfill_music_unit_costs_skip_legacy_default_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        RHComfyuiTaskRecord(
            user_id="u1",
            task_type="music",
            task_name="mus_m",
            status="ok",
            elapsed_ms=15_000,
            point_cost=20,
            duration_seconds=5,
        ),
        RHComfyuiTaskRecord(
            user_id="u2",
            task_type="music",
            task_name="mus_m",
            status="ok",
            elapsed_ms=15_000,
            point_cost=20,
            duration_seconds=100,
        ),
    ]
    tracker, _, _ = _run_unit_cost_backfill(tmp_path, monkeypatch, rows)
    summary = tracker.get_summary("mus_m")
    assert summary is not None
    assert summary["point_cost_unit"] == "per_second"
    assert summary["unit_cost_sample_count"] == 1
    assert summary["avg_unit_point_cost"] == 0.2
