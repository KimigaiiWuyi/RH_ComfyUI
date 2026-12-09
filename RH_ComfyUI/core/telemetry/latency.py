"""模型运行指标滑动窗口、今日活跃统计、实时拥堵评估与本地原子快照。

热路径读/写全部在内存 O(1) 完成，零数据库写锁开销：
- 耗时窗口：每模型定长队列（最近 60 次成功耗时），抗毛刺截尾均值；
- 积分窗口：每模型定长队列（最近 60 次成功实耗积分），计算截尾均值与中位数；
- 稳定窗口：每模型定长队列（最近 60 次 ok/failed 终态），计算近期失败率；
- 今日热度：按 UTC+8 自然日自动翻转，记录今日调用次数与去重用户短哈希；
- 持久化：后台节流异步原子写盘（v3 快照，兼容读取 v1/v2），关机钩子兜底刷盘；
- 启动：优先毫秒级读取本地快照（零查库）；仅快照缺失、跨日或旧版时后台只读分页回填一次。
"""

from __future__ import annotations

import os
import json
import time
import uuid
import asyncio
import hashlib
from typing import Literal, TypeVar, TypedDict, TypeGuard
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import deque
from dataclasses import dataclass
from collections.abc import Callable, Sequence

from gsuid_core.logger import logger

LATENCY_WINDOW_SIZE: int = 60
TRIM_MIN_SAMPLES: int = 10
TRIM_RATIO: float = 0.1
FAILURE_RATE_MIN_SAMPLES: int = 5
BUSY_FAILURE_RATE: float = 0.10
CONGESTED_FAILURE_RATE: float = 0.25
BUSY_LOAD_RATIO: float = 0.70
BUSY_ACTIVE_TASKS: int = 5
FLUSH_MIN_INTERVAL_SEC: float = 60.0
FLUSH_BATCH_THRESHOLD: int = 20
STALE_RETENTION_DAYS: int = 90
BACKFILL_PAGE_SIZE: int = 500
BACKFILL_MAX_SCAN_ROWS: int = 20_000
SNAPSHOT_SCHEMA_VERSION: int = 3
SNAPSHOT_FILENAME: str = "model_latency_snapshot.json"

_BEIJING_TZ = timezone(timedelta(hours=8))
_TERMINAL_STATUSES = frozenset({"ok", "failed", "cancelled"})
_OUTCOME_STATUSES = frozenset({"ok", "failed"})

CongestionLevel = Literal["idle", "busy", "congested"]


class ModelLatencySummary(TypedDict):
    """单个模型的只读运行指标汇总视图。"""

    avg_elapsed_ms: int | None
    sample_count: int
    avg_point_cost: int | None
    median_point_cost: int | None
    point_cost_sample_count: int
    today_users: int
    today_calls: int
    recent_failure_rate: float
    recent_terminal_count: int
    updated_at: int


class ModelMetricsPayloadItem(ModelLatencySummary):
    """轻量指标端点的单模型条目（叠加实时在途与拥堵等级）。"""

    active_tasks: int
    congestion_level: CongestionLevel


class LatencySnapshotModelData(TypedDict):
    """快照文件中单个模型的窗口与今日统计数据。"""

    samples: list[int]
    cost_samples: list[int]
    outcomes: list[int]
    today_calls: int
    today_user_hashes: list[str]
    updated_at: int


class LatencySnapshotFile(TypedDict):
    """本地 JSON 快照文件的顶层结构（v3）。"""

    version: int
    window_size: int
    today_date: str
    updated_at: int
    models: dict[str, LatencySnapshotModelData]


class LatencyEndpointPayload(TypedDict):
    """轻量耗时与拥堵查询端点的 JSON 响应结构。"""

    window_size: int
    today_date: str
    updated_at: int
    models: dict[str, ModelMetricsPayloadItem]


@dataclass
class _ModelWindow:
    samples: deque[int]
    cost_samples: deque[int]
    outcomes: deque[bool]
    today_user_hashes: set[str]
    today_calls: int
    updated_at: int
    avg_elapsed_ms: int | None


@dataclass(frozen=True)
class _HistoricalModelBucket:
    samples: list[int]
    cost_samples: list[int]
    outcomes: list[bool]
    today_user_hashes: set[str]
    today_calls: int
    updated_at: int


@dataclass(frozen=True)
class _ParsedSnapshot:
    version: int
    today_date: str
    models: dict[str, _HistoricalModelBucket]


_TaskT = TypeVar("_TaskT")


def _is_valid_positive_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_valid_non_negative_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _resolve_now_ts(now_ts: int | None) -> int:
    if now_ts is not None and _is_valid_non_negative_int(now_ts):
        return now_ts
    return int(time.time())


def _cancel_task(task: asyncio.Task[_TaskT] | None) -> None:
    if task is not None and not task.done():
        task.cancel()


def beijing_date_str(now_ts: int | None = None) -> str:
    """UTC+8 自然日（YYYY-MM-DD），与按日聚合统计口径一致。"""
    ts = _resolve_now_ts(now_ts)
    return datetime.fromtimestamp(ts, tz=_BEIJING_TZ).strftime("%Y-%m-%d")


def beijing_day_start_ts(date_str: str) -> int:
    """UTC+8 自然日 00:00:00 对应的 Unix 秒时间戳。"""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=_BEIJING_TZ)
    return int(dt.timestamp())


def hash_user_id(user_id: str) -> str:
    """将用户标识单向映射为 12 位短哈希用于今日去重计数，快照不落明文。"""
    cleaned = user_id.strip()
    if not cleaned or cleaned.lower() == "unknown":
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]


def compute_trimmed_mean_ms(samples: Sequence[int]) -> int | None:
    """计算抗毛刺均值：样本数达到阈值时去掉首尾各 10%，否则取算术平均。"""
    valid = [value for value in samples if _is_valid_positive_int(value)]
    count = len(valid)
    if count == 0:
        return None
    if count >= TRIM_MIN_SAMPLES:
        trim = int(count * TRIM_RATIO)
        if trim > 0 and count > trim * 2:
            ordered = sorted(valid)
            core = ordered[trim : count - trim]
            return round(sum(core) / len(core))
    return round(sum(valid) / count)


def compute_median_int(samples: Sequence[int]) -> int | None:
    """计算正整数样本中位数（偶数个样本取中间两值四舍五入）。"""
    valid = [value for value in samples if _is_valid_positive_int(value)]
    count = len(valid)
    if count == 0:
        return None
    ordered = sorted(valid)
    mid = count // 2
    if count % 2 == 1:
        return ordered[mid]
    return round((ordered[mid - 1] + ordered[mid]) / 2)


def compute_failure_rate(outcomes: Sequence[bool]) -> float:
    """根据近期 ok/failed 布尔窗口计算失败率（保留 4 位小数）。"""
    total = len(outcomes)
    if total == 0:
        return 0.0
    failed = sum(1 for ok in outcomes if not ok)
    return round(failed / total, 4)


def compute_congestion_level(
    *,
    active_tasks: int,
    waiting_tasks: int,
    load_ratio: float,
    all_circuits_open: bool,
    recent_failure_rate: float,
    recent_terminal_count: int,
) -> CongestionLevel:
    """综合实时排队、在途占比、熔断状态与近期失败率给出三档拥堵等级。"""
    reliable_failures = recent_terminal_count >= FAILURE_RATE_MIN_SAMPLES
    if all_circuits_open or waiting_tasks >= 2 or (reliable_failures and recent_failure_rate >= CONGESTED_FAILURE_RATE):
        return "congested"
    if (
        waiting_tasks >= 1
        or load_ratio >= BUSY_LOAD_RATIO
        or active_tasks >= BUSY_ACTIVE_TASKS
        or (reliable_failures and recent_failure_rate >= BUSY_FAILURE_RATE)
    ):
        return "busy"
    return "idle"


def default_snapshot_path() -> Path:
    from ...utils.resource.RESOURCE_PATH import MAIN_PATH

    return MAIN_PATH / SNAPSHOT_FILENAME


def _parse_snapshot_payload(raw: object, *, window_size: int) -> _ParsedSnapshot | None:
    """校验不可信磁盘快照 JSON（支持 v3 与旧版 v1/v2 升级），异常返回 None。"""
    if not isinstance(raw, dict):
        return None
    if "version" not in raw or "models" not in raw:
        return None
    version = raw["version"]
    if not _is_valid_positive_int(version) or version not in (1, 2, SNAPSHOT_SCHEMA_VERSION):
        return None
    models_raw = raw["models"]
    if not isinstance(models_raw, dict):
        return None

    today_raw = raw["today_date"] if "today_date" in raw else ""
    today_date = today_raw.strip() if isinstance(today_raw, str) else ""

    parsed: dict[str, _HistoricalModelBucket] = {}
    for model_name, item in models_raw.items():
        if not isinstance(model_name, str) or not model_name.strip() or not isinstance(item, dict):
            continue
        samples_raw = item["samples"] if "samples" in item else []
        valid_samples: list[int] = (
            [val for val in samples_raw if _is_valid_positive_int(val)][-window_size:]
            if isinstance(samples_raw, list)
            else []
        )
        costs_raw = item["cost_samples"] if "cost_samples" in item else []
        valid_costs: list[int] = (
            [val for val in costs_raw if _is_valid_positive_int(val)][-window_size:]
            if isinstance(costs_raw, list)
            else []
        )
        outcomes_raw = item["outcomes"] if "outcomes" in item else []
        valid_outcomes: list[bool] = []
        if isinstance(outcomes_raw, list):
            for entry in outcomes_raw[-window_size:]:
                if isinstance(entry, bool):
                    valid_outcomes.append(entry)
                elif isinstance(entry, int) and entry in (0, 1):
                    valid_outcomes.append(bool(entry))
        hashes_raw = item["today_user_hashes"] if "today_user_hashes" in item else []
        valid_hashes: set[str] = set()
        if isinstance(hashes_raw, list):
            for h in hashes_raw:
                if isinstance(h, str) and h.strip():
                    valid_hashes.add(h.strip()[:16])
        calls_raw = item["today_calls"] if "today_calls" in item else 0
        today_calls = calls_raw if _is_valid_non_negative_int(calls_raw) else 0
        updated_raw = item["updated_at"] if "updated_at" in item else 0
        updated_at = updated_raw if _is_valid_non_negative_int(updated_raw) else 0

        if not valid_samples and not valid_costs and not valid_outcomes and not valid_hashes and today_calls == 0:
            continue
        parsed[model_name.strip()] = _HistoricalModelBucket(
            samples=valid_samples,
            cost_samples=valid_costs,
            outcomes=valid_outcomes,
            today_user_hashes=valid_hashes,
            today_calls=today_calls,
            updated_at=updated_at,
        )
    return _ParsedSnapshot(version=version, today_date=today_date, models=parsed)


def _read_snapshot_file(path: Path, window_size: int) -> _ParsedSnapshot | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        raw: object = json.loads(text)
    except (OSError, ValueError) as exc:
        logger.warning(f"[ModelLatency] 读取本地快照失败({path}): {exc}")
        return None
    parsed = _parse_snapshot_payload(raw, window_size=window_size)
    if parsed is None:
        logger.warning(f"[ModelLatency] 本地快照格式异常，将重新回填: {path}")
    return parsed


def _write_snapshot_atomic(path: Path, payload: LatencySnapshotFile) -> None:
    """原子落盘：写同目录唯一临时文件、fsync 后 os.replace 覆盖。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def collect_live_congestion(
    model_channels: dict[str, list[str]],
    summaries: dict[str, ModelLatencySummary],
) -> dict[str, tuple[int, CongestionLevel]]:
    """纯内存汇总各模型实时在途数与拥堵等级（零查库、零网络）。"""
    from ..routing.balancer import get_default_balancer
    from ..dispatch.concurrency import channel_load_snapshot, channel_waiting_snapshot
    from ..dispatch.active_tasks import get_active_task_registry

    active_by_model = get_active_task_registry().inflight_counts_by_model()

    all_channels: list[str] = []
    seen_ch: set[str] = set()
    for ch_list in model_channels.values():
        for ch_name in ch_list:
            if ch_name and ch_name not in seen_ch:
                seen_ch.add(ch_name)
                all_channels.append(ch_name)

    load_map = channel_load_snapshot(all_channels) if all_channels else {}
    waiting_map = channel_waiting_snapshot(all_channels) if all_channels else {}
    health_map = get_default_balancer().health_snapshot()

    out: dict[str, tuple[int, CongestionLevel]] = {}
    all_names = set(model_channels.keys()) | set(summaries.keys()) | set(active_by_model.keys())
    for name in all_names:
        active_tasks = active_by_model[name] if name in active_by_model else 0
        channels = model_channels[name] if name in model_channels else []

        waiting_tasks = 0
        ratios: list[float] = []
        open_count = 0
        for ch_name in channels:
            if ch_name in waiting_map and waiting_map[ch_name] > waiting_tasks:
                waiting_tasks = waiting_map[ch_name]
            if ch_name in load_map:
                pool = load_map[ch_name]
                limit = pool["limit"] if "limit" in pool else 0
                inflight = pool["inflight"] if "inflight" in pool else 0
                if limit > 0:
                    ratios.append(inflight / limit)
            h_key = f"{name}/{ch_name}"
            if h_key in health_map and bool(health_map[h_key]["circuit_open"]):
                open_count += 1

        # 多通道路由优先选最空闲通道，取最小负载率避免误报拥堵
        load_ratio = min(ratios) if ratios else 0.0
        all_open = bool(channels) and open_count == len(channels)
        if name in summaries:
            summary = summaries[name]
            fail_rate = summary["recent_failure_rate"]
            term_count = summary["recent_terminal_count"]
        else:
            fail_rate = 0.0
            term_count = 0

        level = compute_congestion_level(
            active_tasks=active_tasks,
            waiting_tasks=waiting_tasks,
            load_ratio=load_ratio,
            all_circuits_open=all_open,
            recent_failure_rate=fail_rate,
            recent_terminal_count=term_count,
        )
        out[name] = (active_tasks, level)
    return out


class ModelLatencyTracker:
    """进程级模型运行指标跟踪器（纯内存读写 + 异步节流快照 + 自然日翻转）。"""

    def __init__(
        self,
        *,
        window_size: int = LATENCY_WINDOW_SIZE,
        flush_interval_sec: float = FLUSH_MIN_INTERVAL_SEC,
        flush_batch_threshold: int = FLUSH_BATCH_THRESHOLD,
        stale_retention_days: int = STALE_RETENTION_DAYS,
    ) -> None:
        self._window_size = max(1, int(window_size))
        self._flush_interval_sec = max(0.0, float(flush_interval_sec))
        self._flush_batch_threshold = max(1, int(flush_batch_threshold))
        self._stale_retention_days = max(1, int(stale_retention_days))

        self._today_date: str = beijing_date_str()
        self._windows: dict[str, _ModelWindow] = {}
        self._summaries: dict[str, ModelLatencySummary] = {}
        self._revision: int = 0
        self._dirty: bool = False
        self._dirty_count: int = 0
        self._last_flush_mono: float = 0.0

        self._snapshot_path_override: Path | None = None
        self._active_models_provider: Callable[[], frozenset[str]] | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._debounce_task: asyncio.Task[None] | None = None
        self._backfill_task: asyncio.Task[int] | None = None
        self._flush_lock: asyncio.Lock | None = None
        self._flush_lock_loop: asyncio.AbstractEventLoop | None = None
        # 回填期间实时到达的终态事件队列：避免旧版/跨日快照合并时重复计数，也不丢新事件
        self._backfill_live_events: list[tuple[str, str, int, int, str, bool, int]] | None = None
        # 从旧版/跨日快照临时预填的模型集合：回填命中时应整体替换防重复
        self._provisional_models: set[str] = set()

    @property
    def window_size(self) -> int:
        return self._window_size

    @property
    def today_date(self) -> str:
        return self._today_date

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def set_active_models_provider(self, provider: Callable[[], frozenset[str]] | None) -> None:
        self._active_models_provider = provider

    def snapshot_path(self) -> Path:
        if self._snapshot_path_override is not None:
            return self._snapshot_path_override
        return default_snapshot_path()

    def _ensure_today_date(self, now_ts: int | None = None) -> None:
        """跨过 UTC+8 零点向前翻转时清空今日计数；不因乱序旧时间戳回滚。"""
        current_day = beijing_date_str(now_ts)
        if current_day <= self._today_date:
            return
        self._today_date = current_day
        changed = False
        for name, window in self._windows.items():
            if window.today_calls > 0 or window.today_user_hashes:
                window.today_calls = 0
                window.today_user_hashes.clear()
                self._rebuild_summary(name, window)
                changed = True
        if changed:
            self._bump_revision()
            self._dirty = True

    def _rebuild_summary(self, model_name: str, window: _ModelWindow) -> None:
        avg = compute_trimmed_mean_ms(window.samples)
        avg_cost = compute_trimmed_mean_ms(window.cost_samples)
        med_cost = compute_median_int(window.cost_samples)
        window.avg_elapsed_ms = avg
        has_any = (
            avg is not None
            or avg_cost is not None
            or bool(window.outcomes)
            or window.today_calls > 0
            or bool(window.today_user_hashes)
        )
        if not has_any:
            self._summaries.pop(model_name, None)
            return
        self._summaries[model_name] = ModelLatencySummary(
            avg_elapsed_ms=avg,
            sample_count=len(window.samples),
            avg_point_cost=avg_cost,
            median_point_cost=med_cost,
            point_cost_sample_count=len(window.cost_samples),
            today_users=len(window.today_user_hashes),
            today_calls=window.today_calls,
            recent_failure_rate=compute_failure_rate(window.outcomes),
            recent_terminal_count=len(window.outcomes),
            updated_at=window.updated_at,
        )

    def _bump_revision(self) -> None:
        self._revision += 1

    def _get_or_create_window(self, name: str, ts: int) -> _ModelWindow:
        if name in self._windows:
            window = self._windows[name]
            if ts >= window.updated_at:
                window.updated_at = ts
            return window
        window = _ModelWindow(
            samples=deque(maxlen=self._window_size),
            cost_samples=deque(maxlen=self._window_size),
            outcomes=deque(maxlen=self._window_size),
            today_user_hashes=set(),
            today_calls=0,
            updated_at=ts,
            avg_elapsed_ms=None,
        )
        self._windows[name] = window
        return window

    def record_outcome(
        self,
        model_name: str,
        *,
        status: str,
        elapsed_ms: int = 0,
        point_cost: int = 0,
        user_id: str = "",
        is_resumed: bool = False,
        now_ts: int | None = None,
    ) -> bool:
        """同步记录一次终态事件（ok/failed/cancelled）：更新耗时、实耗积分、失败率与今日热度。"""
        name = model_name.strip()
        norm_status = status.strip().lower()
        if not name or norm_status not in _TERMINAL_STATUSES:
            return False
        ts = _resolve_now_ts(now_ts)
        self._ensure_today_date(ts)
        window = self._get_or_create_window(name, ts)

        if norm_status == "ok" and not is_resumed and _is_valid_positive_int(elapsed_ms):
            window.samples.append(elapsed_ms)
        if norm_status == "ok" and _is_valid_positive_int(point_cost):
            window.cost_samples.append(point_cost)
        if norm_status in _OUTCOME_STATUSES:
            window.outcomes.append(norm_status == "ok")
        window.today_calls += 1
        uid_hash = hash_user_id(user_id)
        if uid_hash:
            window.today_user_hashes.add(uid_hash)
        if self._backfill_live_events is not None:
            self._backfill_live_events.append((name, norm_status, elapsed_ms, point_cost, user_id, is_resumed, ts))

        self._rebuild_summary(name, window)
        self._bump_revision()
        self._dirty = True
        self._dirty_count += 1
        self._schedule_throttled_flush()
        return True

    def record(
        self,
        model_name: str,
        elapsed_ms: int,
        *,
        point_cost: int = 0,
        user_id: str = "",
        now_ts: int | None = None,
    ) -> bool:
        """兼容入口：记录一次成功生成耗时与实耗积分（纯内存 O(1)）。"""
        if not _is_valid_positive_int(elapsed_ms):
            return False
        return self.record_outcome(
            model_name,
            status="ok",
            elapsed_ms=elapsed_ms,
            point_cost=point_cost,
            user_id=user_id,
            now_ts=now_ts,
        )

    def _merge_buckets(
        self,
        historical: dict[str, _HistoricalModelBucket],
        *,
        include_today: bool,
        mark_dirty: bool,
    ) -> int:
        """按「历史在前、实时在后」合并样本与今日去重集合，防止覆盖运行期新数据。"""
        merged_models = 0
        for raw_name, bucket in historical.items():
            name = raw_name.strip()
            if not name:
                continue
            valid_samples = [val for val in bucket.samples if _is_valid_positive_int(val)]
            valid_costs = [val for val in bucket.cost_samples if _is_valid_positive_int(val)]
            valid_outcomes = list(bucket.outcomes)
            hist_hashes = bucket.today_user_hashes if include_today else set()
            hist_calls = bucket.today_calls if include_today else 0
            if not valid_samples and not valid_costs and not valid_outcomes and not hist_hashes and hist_calls == 0:
                continue
            ts = bucket.updated_at if _is_valid_non_negative_int(bucket.updated_at) else 0
            if name in self._windows:
                live = self._windows[name]
                if valid_samples:
                    combined_s = (valid_samples + list(live.samples))[-self._window_size :]
                    live.samples = deque(combined_s, maxlen=self._window_size)
                if valid_costs:
                    combined_c = (valid_costs + list(live.cost_samples))[-self._window_size :]
                    live.cost_samples = deque(combined_c, maxlen=self._window_size)
                if valid_outcomes:
                    combined_o = (valid_outcomes + list(live.outcomes))[-self._window_size :]
                    live.outcomes = deque(combined_o, maxlen=self._window_size)
                if include_today:
                    live.today_user_hashes.update(hist_hashes)
                    live.today_calls += hist_calls
                live.updated_at = max(live.updated_at, ts)
                window = live
            else:
                window = _ModelWindow(
                    samples=deque(valid_samples[-self._window_size :], maxlen=self._window_size),
                    cost_samples=deque(valid_costs[-self._window_size :], maxlen=self._window_size),
                    outcomes=deque(valid_outcomes[-self._window_size :], maxlen=self._window_size),
                    today_user_hashes=set(hist_hashes),
                    today_calls=hist_calls,
                    updated_at=ts,
                    avg_elapsed_ms=None,
                )
                self._windows[name] = window
            self._rebuild_summary(name, window)
            merged_models += 1

        if merged_models > 0:
            self._bump_revision()
            if mark_dirty:
                self._dirty = True
        return merged_models

    def get_summary(self, model_name: str, *, now_ts: int | None = None) -> ModelLatencySummary | None:
        self._ensure_today_date(now_ts)
        if model_name in self._summaries:
            return self._summaries[model_name]
        return None

    def get_avg_and_count(self, model_name: str) -> tuple[int | None, int]:
        summary = self.get_summary(model_name)
        if summary is not None:
            return summary["avg_elapsed_ms"], summary["sample_count"]
        return None, 0

    def all_summaries(self, *, now_ts: int | None = None) -> dict[str, ModelLatencySummary]:
        self._ensure_today_date(now_ts)
        return dict(self._summaries)

    def build_endpoint_payload(
        self,
        *,
        live_congestion: dict[str, tuple[int, CongestionLevel]] | None = None,
        now_ts: int | None = None,
    ) -> LatencyEndpointPayload:
        """构建有序只读响应字典（合并窗口指标与实时拥堵状态）。"""
        summaries = self.all_summaries(now_ts=now_ts)
        live = live_congestion if live_congestion is not None else {}
        ordered_models: dict[str, ModelMetricsPayloadItem] = {}
        max_updated = 0
        all_names = sorted(set(summaries.keys()) | set(live.keys()))
        for name in all_names:
            active_tasks, level = live[name] if name in live else (0, "idle")
            if name in summaries:
                item = summaries[name]
                if item["updated_at"] > max_updated:
                    max_updated = item["updated_at"]
                ordered_models[name] = ModelMetricsPayloadItem(
                    avg_elapsed_ms=item["avg_elapsed_ms"],
                    sample_count=item["sample_count"],
                    avg_point_cost=item["avg_point_cost"],
                    median_point_cost=item["median_point_cost"],
                    point_cost_sample_count=item["point_cost_sample_count"],
                    today_users=item["today_users"],
                    today_calls=item["today_calls"],
                    recent_failure_rate=item["recent_failure_rate"],
                    recent_terminal_count=item["recent_terminal_count"],
                    updated_at=item["updated_at"],
                    active_tasks=active_tasks,
                    congestion_level=level,
                )
            elif active_tasks > 0 or level != "idle":
                ordered_models[name] = ModelMetricsPayloadItem(
                    avg_elapsed_ms=None,
                    sample_count=0,
                    avg_point_cost=None,
                    median_point_cost=None,
                    point_cost_sample_count=0,
                    today_users=0,
                    today_calls=0,
                    recent_failure_rate=0.0,
                    recent_terminal_count=0,
                    updated_at=0,
                    active_tasks=active_tasks,
                    congestion_level=level,
                )
        return LatencyEndpointPayload(
            window_size=self._window_size,
            today_date=self._today_date,
            updated_at=max_updated,
            models=ordered_models,
        )

    def export_snapshot(
        self,
        *,
        active_models: frozenset[str] | None = None,
        now_ts: int | None = None,
    ) -> LatencySnapshotFile:
        """在事件循环中复制不可变快照供后台线程安全落盘，并裁剪长期僵尸键。"""
        ts = _resolve_now_ts(now_ts)
        self._ensure_today_date(ts)
        cutoff = ts - self._stale_retention_days * 86400
        models_out: dict[str, LatencySnapshotModelData] = {}
        stale_names: list[str] = []
        for name, window in self._windows.items():
            has_data = (
                bool(window.samples)
                or bool(window.cost_samples)
                or bool(window.outcomes)
                or window.today_calls > 0
                or bool(window.today_user_hashes)
            )
            if not has_data:
                stale_names.append(name)
                continue
            if active_models is not None and name not in active_models and 0 < window.updated_at < cutoff:
                stale_names.append(name)
                continue
            models_out[name] = LatencySnapshotModelData(
                samples=list(window.samples),
                cost_samples=list(window.cost_samples),
                outcomes=[1 if ok else 0 for ok in window.outcomes],
                today_calls=window.today_calls,
                today_user_hashes=sorted(window.today_user_hashes),
                updated_at=window.updated_at,
            )
        for stale in stale_names:
            self._windows.pop(stale, None)
            self._summaries.pop(stale, None)
        if stale_names:
            self._bump_revision()
        return LatencySnapshotFile(
            version=SNAPSHOT_SCHEMA_VERSION,
            window_size=self._window_size,
            today_date=self._today_date,
            updated_at=ts,
            models=models_out,
        )

    def _resolve_active_models(self) -> frozenset[str] | None:
        if self._active_models_provider is None:
            return None
        return self._active_models_provider()

    def _get_flush_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._flush_lock is None or self._flush_lock_loop is not loop:
            self._flush_lock = asyncio.Lock()
            self._flush_lock_loop = loop
        return self._flush_lock

    def _schedule_throttled_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now_mono = time.monotonic()
        elapsed = now_mono - self._last_flush_mono if self._last_flush_mono > 0.0 else 0.0
        due_now = self._dirty_count >= self._flush_batch_threshold or (
            self._last_flush_mono > 0.0 and elapsed >= self._flush_interval_sec
        )
        if due_now:
            self._cancel_debounce()
            self._spawn_flush(loop)
            return
        if self._debounce_task is not None and not self._debounce_task.done():
            return
        delay = (
            max(0.05, self._flush_interval_sec - elapsed)
            if self._last_flush_mono > 0.0
            else max(0.05, self._flush_interval_sec)
        )

        async def _delayed() -> None:
            await asyncio.sleep(delay)
            await self.flush()

        task = loop.create_task(_delayed(), name="rh-model-latency-debounce")
        task.add_done_callback(_log_bg_task_error)
        self._debounce_task = task

    def _cancel_debounce(self) -> None:
        _cancel_task(self._debounce_task)
        self._debounce_task = None

    def _spawn_flush(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            return
        task = loop.create_task(self._flush_bg(), name="rh-model-latency-flush")
        task.add_done_callback(_log_bg_task_error)
        self._flush_task = task

    async def _flush_bg(self) -> None:
        try:
            await self.flush()
        finally:
            if self._flush_task is not None and self._flush_task.done():
                self._flush_task = None

    async def flush(
        self,
        *,
        force: bool = False,
        active_models: frozenset[str] | None = None,
        now_ts: int | None = None,
    ) -> bool:
        """串行原子落盘到快照文件。无脏数据且非 force 时直接跳过。"""
        async with self._get_flush_lock():
            if not force and not self._dirty:
                return False
            active = active_models if active_models is not None else self._resolve_active_models()
            payload = self.export_snapshot(active_models=active, now_ts=now_ts)
            rev_at_export = self._revision
            target = self.snapshot_path()
            try:
                await asyncio.to_thread(_write_snapshot_atomic, target, payload)
            except OSError as exc:
                logger.warning(f"[ModelLatency] 写入本地快照失败({target}): {exc}")
                return False
            self._last_flush_mono = time.monotonic()
            if self._revision == rev_at_export:
                self._dirty = False
                self._dirty_count = 0
            else:
                # 写盘期间又有新样本进来：保持脏态等待下一轮节流刷盘
                self._dirty = True
                self._dirty_count = 1
            return True

    async def load_snapshot(self, path: Path | None = None, *, now_ts: int | None = None) -> bool:
        """启动快路径：毫秒级读取本地快照。

        仅当快照为最新 v2 且今日日期一致时返回 True（零查库）；
        旧版 v1 或跨日快照会先恢复历史耗时窗口，再返回 False 触发一次性后台补齐。
        """
        target = path if path is not None else self.snapshot_path()
        parsed = await asyncio.to_thread(_read_snapshot_file, target, self._window_size)
        if parsed is None:
            return False
        current_day = beijing_date_str(now_ts)
        self._today_date = current_day
        same_day = parsed.version == SNAPSHOT_SCHEMA_VERSION and parsed.today_date == current_day
        self._merge_buckets(parsed.models, include_today=same_day, mark_dirty=False)
        self._last_flush_mono = time.monotonic()
        if same_day:
            self._provisional_models.clear()
            logger.info(f"[ModelLatency] 已从本地 v3 快照恢复 {len(parsed.models)} 个模型的指标窗口")
            return True
        self._provisional_models = set(parsed.models.keys())
        logger.info(
            f"[ModelLatency] 本地快照需补齐(version={parsed.version}, date={parsed.today_date or '-'});"
            " 已先恢复历史指标，将后台只读补齐耗时、实耗积分、今日热度与失败率"
        )
        return False

    async def backfill_from_database(
        self,
        *,
        target_models: frozenset[str] | None = None,
        page_size: int = BACKFILL_PAGE_SIZE,
        max_scan_rows: int = BACKFILL_MAX_SCAN_ROWS,
        now_ts: int | None = None,
    ) -> int:
        """冷启动只读分页回填：一次扫窄列同时补齐耗时、实耗积分、近期失败率与今日活跃。"""
        from ...utils.database.models import RHComfyuiTaskRecord

        current_day = beijing_date_str(now_ts)
        self._ensure_today_date(now_ts)
        today_start = beijing_day_start_ts(current_day)

        samples_desc: dict[str, list[int]] = {}
        costs_desc: dict[str, list[int]] = {}
        outcomes_desc: dict[str, list[bool]] = {}
        today_hashes: dict[str, set[str]] = {}
        today_calls: dict[str, int] = {}
        latest_ts: dict[str, int] = {}
        remaining_targets: set[str] | None = set(target_models) if target_models else None

        self._backfill_live_events = []
        before_id: int | None = None
        scanned = 0
        passed_today_boundary = False
        step = max(1, int(page_size))
        budget = max(step, int(max_scan_rows))

        try:
            while scanned < budget:
                fetch_limit = min(step, budget - scanned)
                rows = await RHComfyuiTaskRecord.list_recent_latency_page(
                    before_id=before_id,
                    limit=fetch_limit,
                )
                if not rows:
                    break
                scanned += len(rows)
                for row_id, task_name, status, elapsed_ms, point_cost, user_id, created_ts in rows:
                    before_id = row_id
                    if created_ts > 0 and created_ts < today_start:
                        passed_today_boundary = True
                    norm_status = status.strip().lower()
                    if norm_status not in _TERMINAL_STATUSES:
                        continue
                    name = task_name.strip()
                    if not name:
                        continue
                    if name not in latest_ts or created_ts > latest_ts[name]:
                        latest_ts[name] = created_ts

                    if norm_status == "ok" and _is_valid_positive_int(elapsed_ms):
                        s_bucket = samples_desc[name] if name in samples_desc else []
                        if name not in samples_desc:
                            samples_desc[name] = s_bucket
                        if len(s_bucket) < self._window_size:
                            s_bucket.append(elapsed_ms)

                    if norm_status == "ok" and _is_valid_positive_int(point_cost):
                        c_bucket = costs_desc[name] if name in costs_desc else []
                        if name not in costs_desc:
                            costs_desc[name] = c_bucket
                        if len(c_bucket) < self._window_size:
                            c_bucket.append(point_cost)

                    if norm_status in _OUTCOME_STATUSES:
                        o_bucket = outcomes_desc[name] if name in outcomes_desc else []
                        if name not in outcomes_desc:
                            outcomes_desc[name] = o_bucket
                        if len(o_bucket) < self._window_size:
                            o_bucket.append(norm_status == "ok")

                    if created_ts >= today_start:
                        today_calls[name] = (today_calls[name] + 1) if name in today_calls else 1
                        uh = hash_user_id(user_id)
                        if uh:
                            if name in today_hashes:
                                today_hashes[name].add(uh)
                            else:
                                today_hashes[name] = {uh}

                    if remaining_targets is not None and name in remaining_targets:
                        s_len = len(samples_desc[name]) if name in samples_desc else 0
                        o_len = len(outcomes_desc[name]) if name in outcomes_desc else 0
                        if s_len >= self._window_size and o_len >= self._window_size:
                            remaining_targets.discard(name)

                if passed_today_boundary and remaining_targets is not None and not remaining_targets:
                    break
                await asyncio.sleep(0)

            live_events = self._backfill_live_events
        finally:
            self._backfill_live_events = None
        provisional = set(self._provisional_models)
        self._provisional_models.clear()

        all_names = (
            set(samples_desc.keys()) | set(costs_desc.keys()) | set(outcomes_desc.keys()) | set(today_calls.keys())
        )
        # 旧快照预填的模型按 DB 基线替换防重复；无旧快照时的启动期实时样本拼接在历史之后
        merged = 0
        for name in all_names:
            s_list = list(reversed(samples_desc[name])) if name in samples_desc else []
            c_list = list(reversed(costs_desc[name])) if name in costs_desc else []
            o_list = list(reversed(outcomes_desc[name])) if name in outcomes_desc else []
            h_set = today_hashes[name] if name in today_hashes else set()
            c_val = today_calls[name] if name in today_calls else 0
            u_ts = latest_ts[name] if name in latest_ts else 0
            prev = self._windows[name] if name in self._windows else None
            is_provisional = name in provisional
            if prev is not None and not is_provisional:
                # 排除回填期间记录的事件（下方统一重放），保留回填启动前的实时样本
                pre_samples = list(prev.samples)
                pre_costs = list(prev.cost_samples)
                pre_outcomes = list(prev.outcomes)
                final_samples = (s_list + pre_samples)[-self._window_size :]
                final_costs = (c_list + pre_costs)[-self._window_size :]
                final_outcomes = (o_list + pre_outcomes)[-self._window_size :]
                final_hashes = set(h_set) | set(prev.today_user_hashes)
                final_calls = c_val + prev.today_calls
            else:
                final_samples = (
                    s_list[-self._window_size :] if s_list else (list(prev.samples) if prev is not None else [])
                )
                final_costs = (
                    c_list[-self._window_size :] if c_list else (list(prev.cost_samples) if prev is not None else [])
                )
                final_outcomes = (
                    o_list[-self._window_size :] if o_list else (list(prev.outcomes) if prev is not None else [])
                )
                final_hashes = set(h_set)
                final_calls = c_val
            window = _ModelWindow(
                samples=deque(final_samples, maxlen=self._window_size),
                cost_samples=deque(final_costs, maxlen=self._window_size),
                outcomes=deque(final_outcomes, maxlen=self._window_size),
                today_user_hashes=final_hashes,
                today_calls=final_calls,
                updated_at=max(u_ts, prev.updated_at if prev is not None else 0),
                avg_elapsed_ms=None,
            )
            self._windows[name] = window
            self._rebuild_summary(name, window)
            merged += 1
        replaced_models = provisional & all_names

        # 仅重放回填期间落在被替换模型上的实时事件（其余已在 prev 中保留）
        if live_events:
            for ev_name, ev_status, ev_ms, ev_cost, ev_uid, ev_resumed, ev_ts in live_events:
                if ev_name not in replaced_models:
                    continue
                self.record_outcome(
                    ev_name,
                    status=ev_status,
                    elapsed_ms=ev_ms,
                    point_cost=ev_cost,
                    user_id=ev_uid,
                    is_resumed=ev_resumed,
                    now_ts=ev_ts,
                )

        if merged > 0:
            self._bump_revision()
            self._dirty = True
        await self.flush(force=True, now_ts=now_ts)
        logger.info(f"[ModelLatency] 冷启动回填完成: 扫描 {scanned} 行, 恢复 {merged} 个模型并已写入本地 v3 快照")
        return merged

    async def initialize_on_start(self, *, active_models: frozenset[str] | None = None) -> None:
        """启动入口：当日 v2 快照则零查库恢复；缺失/旧版/跨日时后台异步补齐一次。"""
        if await self.load_snapshot():
            return
        if self._backfill_task is not None and not self._backfill_task.done():
            return
        task = asyncio.create_task(
            self.backfill_from_database(target_models=active_models),
            name="rh-model-latency-backfill",
        )
        task.add_done_callback(_log_bg_task_error)
        self._backfill_task = task

    async def shutdown_flush(self) -> None:
        """优雅关机：停止定时任务并把内存中尚未落盘的变更原子写盘。"""
        self._cancel_debounce()
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
            try:
                await self._backfill_task
            except asyncio.CancelledError:
                pass
        self._backfill_task = None
        if self._flush_task is not None and not self._flush_task.done():
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
        self._flush_task = None
        if self._dirty:
            await self.flush(force=True)

    def reset_for_tests(
        self,
        *,
        snapshot_path: Path | None = None,
        window_size: int | None = None,
        today_date: str | None = None,
    ) -> None:
        """单测隔离钩子：取消后台任务、清空内存状态并重定向快照路径。"""
        self._cancel_debounce()
        _cancel_task(self._flush_task)
        self._flush_task = None
        _cancel_task(self._backfill_task)
        self._backfill_task = None
        if window_size is not None:
            self._window_size = max(1, int(window_size))
        self._today_date = today_date if today_date is not None else beijing_date_str()
        self._windows.clear()
        self._summaries.clear()
        self._revision += 1
        self._dirty = False
        self._dirty_count = 0
        self._last_flush_mono = 0.0
        self._snapshot_path_override = snapshot_path
        self._flush_lock = None
        self._flush_lock_loop = None
        self._backfill_live_events = None
        self._provisional_models.clear()


def _log_bg_task_error(task: asyncio.Task[_TaskT]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(f"[ModelLatency] 后台任务异常: {type(exc).__name__}: {exc}")


model_latency_tracker = ModelLatencyTracker()


def record_model_latency(model_name: str, elapsed_ms: int, *, user_id: str = "") -> bool:
    """便捷函数：记录单次成功生成耗时（纯内存 O(1)）。"""
    return model_latency_tracker.record(model_name, elapsed_ms, user_id=user_id)


def record_model_outcome(
    model_name: str,
    *,
    status: str,
    elapsed_ms: int = 0,
    point_cost: int = 0,
    user_id: str = "",
    is_resumed: bool = False,
) -> bool:
    """便捷函数：记录单次终态（耗时/实耗积分/失败率/今日活跃，纯内存 O(1)）。"""
    return model_latency_tracker.record_outcome(
        model_name,
        status=status,
        elapsed_ms=elapsed_ms,
        point_cost=point_cost,
        user_id=user_id,
        is_resumed=is_resumed,
    )


def get_model_latency_summary(model_name: str) -> ModelLatencySummary | None:
    """便捷函数：O(1) 读取单模型运行指标汇总。"""
    return model_latency_tracker.get_summary(model_name)


__all__ = [
    "LATENCY_WINDOW_SIZE",
    "TRIM_MIN_SAMPLES",
    "FAILURE_RATE_MIN_SAMPLES",
    "CongestionLevel",
    "ModelLatencySummary",
    "ModelMetricsPayloadItem",
    "LatencySnapshotModelData",
    "LatencySnapshotFile",
    "LatencyEndpointPayload",
    "ModelLatencyTracker",
    "beijing_date_str",
    "beijing_day_start_ts",
    "hash_user_id",
    "compute_trimmed_mean_ms",
    "compute_median_int",
    "compute_failure_rate",
    "compute_congestion_level",
    "collect_live_congestion",
    "default_snapshot_path",
    "model_latency_tracker",
    "record_model_latency",
    "record_model_outcome",
    "get_model_latency_summary",
]
