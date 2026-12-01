import json
import asyncio
from types import SimpleNamespace

from RH_ComfyUI.utils.database import statistics
from RH_ComfyUI.utils.core.request import TaskType, GenerationRequest
from RH_ComfyUI.utils.database.models import RHComfyuiTaskRecord


def test_record_task_writes_complete_sanitized_request_body(monkeypatch) -> None:
    captured: dict = {}

    async def fake_insert(**kwargs):
        captured.update(kwargs)
        return 42

    monkeypatch.setattr(RHComfyuiTaskRecord, "insert_task_record", fake_insert)

    request = GenerationRequest(
        task_type=TaskType.IMAGE,
        prompt="keep this prompt",
        params={
            "image_base64": "AQID",
            "nested": {"text": "keep this value"},
        },
    )
    original_body = {
        "task_type": "image",
        "prompt": "keep this prompt",
        "params": {
            "image_base64": "AQID",
            "nested": {"text": "keep this value"},
        },
    }
    node = SimpleNamespace(
        name="image_node",
        backend="fake",
        provider="",
        backend_model="",
        backend_models={},
        point_cost=3,
    )

    record_id = asyncio.run(
        statistics.record_task(
            request=request,
            request_body=original_body,
            result=None,
            node=node,
            status="ok",
            elapsed_ms=12,
        )
    )

    assert record_id == 42
    stored = json.loads(captured["request_body_json"])
    assert stored["prompt"] == "keep this prompt"
    assert stored["params"]["image_base64"].startswith("<base64://")
    assert stored["params"]["image_base64"].endswith("#4>")
    assert stored["params"]["nested"]["text"] == "keep this value"
    assert "AQID" not in captured["request_body_json"]


def test_wire_audit_mirrors_to_active_generation() -> None:
    """set_wire 同步镜像 ActiveGeneration;clear 后两边都空。"""
    from RH_ComfyUI.core.dispatch.active_tasks import get_active_task_registry
    from RH_ComfyUI.core.telemetry.wire_capture import (
        get_wire_audit,
        set_wire_audit,
        clear_wire_audit,
    )

    async def _run() -> None:
        reg = get_active_task_registry()
        clear_wire_audit()
        ag = await reg.register(model_name="seedance2", trace_id="wire-mirror-1")
        try:
            set_wire_audit(prompt="最终提示", request={"model": "x", "prompt": "最终提示"})
            snap = get_wire_audit()
            assert snap["prompt"] == "最终提示"
            assert ag.wire_prompt == "最终提示"
            assert isinstance(ag.wire_request, dict)
            assert ag.wire_request["model"] == "x"
        finally:
            await reg.unregister(ag)
            clear_wire_audit()
        assert get_wire_audit() == {}

    asyncio.run(_run())


def test_record_task_prefers_wire_audit_prompt_and_body(monkeypatch) -> None:
    """终态落库优先使用 backend 写入的 wire(最终 prompt / HTTP body)。"""
    from RH_ComfyUI.core.telemetry.wire_capture import clear_wire_audit, set_wire_from_http_body

    captured: dict = {}

    async def fake_insert(**kwargs):
        captured.update(kwargs)
        return 99

    monkeypatch.setattr(RHComfyuiTaskRecord, "insert_task_record", fake_insert)

    request = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="看 [@参考图片1] 奔跑",  # 调用方入参
    )
    node = SimpleNamespace(
        name="seedance2",
        backend="seedance",
        provider="ark",
        backend_model="m",
        backend_models={},
        point_cost=10,
    )

    async def _run() -> None:
        clear_wire_audit()
        # 模拟 provider 发往上游前的最终 body(已改写引用)
        set_wire_from_http_body(
            {
                "model": "doubao-seedance-2-0",
                "content": [
                    {"type": "text", "text": "看 [@参考图片1] 奔跑"},
                    {"type": "image_url", "image_url": {"url": "https://cdn.example/a.png"}},
                ],
            }
        )
        await statistics.record_task(
            request=request,
            request_body={"prompt": "看 [@参考图片1] 奔跑"},  # 入参 body
            result=None,
            node=node,
            status="ok",
            elapsed_ms=50,
        )
        clear_wire_audit()

    asyncio.run(_run())
    assert captured["prompt"] == "看 [@参考图片1] 奔跑"
    stored = json.loads(captured["request_body_json"])
    assert stored["content"][0]["text"] == "看 [@参考图片1] 奔跑"
    assert stored["model"] == "doubao-seedance-2-0"
    # 不应仍是调用方原始 prompt 为主(本例 wire 与入参同形,只断言 wire 优先被采用)


def test_begin_then_record_updates_same_row(monkeypatch) -> None:
    """创建写 running,结束 UPDATE 同一 id(不二次 INSERT)。"""
    inserts: list[dict] = []
    updates: list[dict] = []

    async def fake_insert(**kwargs):
        inserts.append(kwargs)
        return 7

    async def fake_update(record_id, **kwargs):
        updates.append({"record_id": record_id, **kwargs})
        return True

    monkeypatch.setattr(RHComfyuiTaskRecord, "insert_task_record", fake_insert)
    monkeypatch.setattr(RHComfyuiTaskRecord, "update_task_record", fake_update)

    request = GenerationRequest(task_type=TaskType.IMAGE, prompt="x", user_id="u1")
    node = SimpleNamespace(
        name="n1",
        backend="fake",
        provider="",
        backend_model="",
        backend_models={},
        point_cost=5,
    )

    async def _run() -> None:
        began = await statistics.begin_task(request=request, node=node, bot_id="http", point_cost=5)
        assert began is not None
        rid = began.record_id
        assert rid == 7
        assert inserts[0]["status"] == "running"
        assert inserts[0]["point_cost"] == 5
        out = await statistics.record_task(
            request=request,
            result=None,
            node=node,
            status="ok",
            elapsed_ms=100,
            record_id=rid,
            point_cost=5,
        )
        assert out == 7

    asyncio.run(_run())
    assert len(inserts) == 1
    assert len(updates) == 1
    assert updates[0]["record_id"] == 7
    assert updates[0]["status"] == "ok"
    assert updates[0]["elapsed_ms"] == 100


def test_begin_task_does_not_insert_when_vendor_task_exists(monkeypatch) -> None:
    inserts: list[int] = []

    async def fake_find(**kwargs):
        return (5, "cgt-9", "ark")

    async def fake_insert(**kwargs):
        inserts.append(1)
        return 1

    monkeypatch.setattr(RHComfyuiTaskRecord, "find_running_match", fake_find)
    monkeypatch.setattr(RHComfyuiTaskRecord, "insert_task_record", fake_insert)
    request = GenerationRequest(task_type=TaskType.IMAGE, prompt="x", user_id="u1", trace_id="job-1")
    node = SimpleNamespace(name="n1", backend="fake", provider="", backend_model="", backend_models={}, point_cost=5)
    began = asyncio.run(statistics.begin_task(request=request, node=node, bot_id="http", trace_id="job-1"))
    assert began is not None
    assert began.record_id == 5
    assert began.vendor_task_id == "cgt-9"
    assert began.vendor_channel == "ark"
    assert inserts == []


def test_image_core_params_keep_ratio_and_image_size() -> None:
    """图片不再把 ratio/resolution 列写死成空;档位来自 params.image_size。"""
    req = GenerationRequest(
        task_type=TaskType.IMAGE,
        prompt="cat",
        ratio="16:9",
        params={"image_size": "4K", "quality": "high"},
    )
    core = statistics._extract_core_params(req)
    assert core["ratio"] == "16:9"
    assert core["resolution"] == "4K"
    camel = GenerationRequest(
        task_type=TaskType.IMAGE,
        prompt="cat",
        params={"aspectRatio": "9:16", "imageSize": "2K"},
    )
    camel_core = statistics._extract_core_params(camel)
    assert camel_core["ratio"] == "9:16"
    assert camel_core["resolution"] == "2K"


def test_record_task_stores_vendor_raw_when_result_has_none(monkeypatch) -> None:
    """同步出图没填 result.raw 时,仍把 set_vendor_raw 的回包写入统计。"""
    from RH_ComfyUI.core.telemetry.wire_capture import set_vendor_raw, clear_wire_audit

    captured: dict = {}

    async def fake_insert(**kwargs):
        captured.update(kwargs)
        return 7

    monkeypatch.setattr(RHComfyuiTaskRecord, "insert_task_record", fake_insert)
    request = GenerationRequest(task_type=TaskType.IMAGE, prompt="cat")
    node = SimpleNamespace(
        name="banana2.1",
        backend="gemini-image",
        provider="",
        backend_model="",
        backend_models={},
        point_cost=4,
    )

    async def _run() -> None:
        clear_wire_audit()
        set_vendor_raw(
            {
                "model_version": "gemini-nano-banana-2.1",
                "usage_metadata": {"total_token_count": 3},
                "candidates": [{"content": {"parts": [{"inline_data": {"data": "A" * 800}}]}}],
            }
        )
        await statistics.record_task(
            request=request,
            result=None,
            node=node,
            status="ok",
            elapsed_ms=8,
        )
        clear_wire_audit()

    asyncio.run(_run())
    stored = json.loads(captured["raw_response_json"])
    assert stored["model_version"] == "gemini-nano-banana-2.1"
    assert stored["usage_metadata"]["total_token_count"] == 3
    assert "A" * 800 not in captured["raw_response_json"]
    assert "<base64://" in captured["raw_response_json"]


def test_set_wire_audit_masks_bytes_at_the_choke_point() -> None:
    """调用方传原始 bytes,占位由 set_wire_audit 统一生成。"""
    from RH_ComfyUI.core.telemetry.wire_capture import get_wire_audit, set_wire_audit, clear_wire_audit

    clear_wire_audit()
    set_wire_audit(
        prompt="cat",
        request={
            "images": [{"mime_type": "image/png", "data": b"\x89PNG" + b"x" * 20}],
            "image": "https://cdn.example/a.png",
        },
    )
    body = get_wire_audit()["request"]
    assert isinstance(body, dict)
    assert body["images"] == [{"mime_type": "image/png", "data": "<bytes len=24>"}]
    assert body["image"] == "https://cdn.example/a.png"
    clear_wire_audit()


def test_set_vendor_raw_keeps_urls_and_drops_base64() -> None:
    """回包与请求同一套脱敏:URL 原样留下,bytes / base64 不进统计。"""
    from RH_ComfyUI.core.telemetry.wire_capture import get_vendor_raw, set_vendor_raw, attach_file_url, clear_wire_audit

    payload = "A" * 400
    long_text = "出错。" * 5000
    clear_wire_audit()
    set_vendor_raw(
        {
            "image_url": "https://cdn.example/a.png",
            "images": [payload],
            "preview": f"data:image/png;base64,{payload}",
            "b64_json": payload,
            "note": "ok",
            "trace": long_text,
            "audio": b"mp3-bytes",
        }
    )
    stored = get_vendor_raw()
    dumped = json.dumps(stored)
    assert stored["image_url"] == "https://cdn.example/a.png"
    assert stored["note"] == "ok"
    images = stored["images"]
    assert isinstance(images, list)
    assert str(images[0]).startswith("<base64://")
    preview = stored["preview"]
    assert isinstance(preview, str)
    assert preview.startswith("data:image/png;base64,<base64://")
    assert stored["b64_json"] == "<omitted>"
    assert stored["audio"] == "<bytes len=9>"
    trace = stored["trace"]
    assert isinstance(trace, str)
    assert trace.startswith("<omitted ")
    assert payload not in dumped
    assert long_text not in dumped
    merged = attach_file_url(stored, "https://cdn.example/out.png")
    assert merged["file_url"] == "https://cdn.example/out.png"
    assert merged["image_url"] == "https://cdn.example/a.png"
    assert attach_file_url({}, "https://cdn.example/out.png") == {"file_url": "https://cdn.example/out.png"}
    clear_wire_audit()


def test_upgrade_task_record_spend_index_only_drops_legacy_definition() -> None:
    from sqlalchemy import text
    from sqlalchemy.pool import StaticPool
    from sqlalchemy.ext.asyncio import create_async_engine

    from RH_ComfyUI.utils.database.models import upgrade_task_record_spend_index
    from gsuid_core.utils.database.startup import exec_list

    assert not any(
        "DROP INDEX" in stmt.upper() and "ix_rhcomfyuitaskrecord_bot_created_user_spend" in stmt for stmt in exec_list
    )

    async def _run() -> None:
        engine = create_async_engine(
            "sqlite+aiosqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "CREATE TABLE rhcomfyuitaskrecord ("
                        "id INTEGER PRIMARY KEY, bot_id TEXT, created_at INTEGER, "
                        "user_id TEXT, status TEXT, point_cost INTEGER, "
                        "elapsed_ms INTEGER, task_type TEXT, task_name TEXT, backend_model TEXT)"
                    )
                )
                await conn.execute(
                    text(
                        "CREATE INDEX ix_rhcomfyuitaskrecord_bot_created_user_spend "
                        "ON rhcomfyuitaskrecord (bot_id, created_at, user_id, status, point_cost)"
                    )
                )
                assert await upgrade_task_record_spend_index(conn) is True
                remaining = (
                    await conn.execute(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'index' AND name = 'ix_rhcomfyuitaskrecord_bot_created_user_spend'"
                        )
                    )
                ).all()
                assert remaining == []

                await conn.execute(
                    text(
                        "CREATE INDEX ix_rhcomfyuitaskrecord_bot_created_user_spend "
                        "ON rhcomfyuitaskrecord "
                        "(bot_id, created_at, user_id, status, point_cost, elapsed_ms, task_type)"
                    )
                )
                assert await upgrade_task_record_spend_index(conn) is True

                await conn.execute(
                    text(
                        "CREATE INDEX ix_rhcomfyuitaskrecord_bot_created_user_spend "
                        "ON rhcomfyuitaskrecord "
                        "(bot_id, created_at, user_id, status, point_cost, elapsed_ms, "
                        "task_type, task_name, backend_model)"
                    )
                )
                assert await upgrade_task_record_spend_index(conn) is False
                kept = (
                    await conn.execute(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'index' AND name = 'ix_rhcomfyuitaskrecord_bot_created_user_spend'"
                        )
                    )
                ).all()
                assert len(kept) == 1
                plan = (
                    await conn.execute(
                        text(
                            "EXPLAIN QUERY PLAN "
                            "SELECT task_name, backend_model, task_type, COUNT(*), "
                            "SUM(CASE WHEN status = 'ok' THEN point_cost ELSE 0 END) "
                            "FROM rhcomfyuitaskrecord "
                            "WHERE bot_id = 'canvas' AND created_at >= 100 AND created_at <= 200 "
                            "GROUP BY task_name, backend_model, task_type"
                        )
                    )
                ).all()
                assert any(
                    "COVERING INDEX ix_rhcomfyuitaskrecord_bot_created_user_spend" in str(row[-1]) for row in plan
                )
        finally:
            await engine.dispose()

    asyncio.run(_run())
