"""并发闸 — 两层两档优先级闸（前台 <= 0 优先插队 + 后台 > 0 槽位上限保护）。

  1. 供应商全局闸：key=channel.name，上限 Channel_Concurrency（默认 100），
     防同一供应商被多模型一起打爆。
     例外：RunningHub 相关通道（runninghub / rh_app / comfyui）共用同一把闸
     （key="rh"），上限 RH_Channel_Concurrency（默认 1）。
  2. (model, channel) 闸：key=(model.name, channel.name)，
     上限 = min(通道基线, model.max_concurrency)，
     防单一模型在单一 channel 上挤爆。

前后台两档隔离语义（_PriorityGate）：
  - 仅分为两档：priority <= 0 归一为前台（tier=0），priority > 0 归一为后台（tier=1）；
    同档内严格 FIFO，禁止未声明的任意多级插队。
  - limit >= 2 时为前台预留 fg_reserved（默认 max(1, limit // 3)，可配置），
    后台上限 bg_limit = max(1, limit - fg_reserved)。
  - limit == 1 时前台到达优先排在所有排队后台单之前。
  - 配置热更新先比较有效参数；未变时直接复用。存在在途许可或等待者时原地更新，
    严禁重建闸导致并发上限被突破。
"""

from __future__ import annotations

import heapq
import asyncio
import contextvars
from typing import Iterator, Protocol, Sequence, AsyncIterator, runtime_checkable
from contextlib import contextmanager, asynccontextmanager

from gsuid_core.logger import logger


@runtime_checkable
class _HasMaxConcurrency(Protocol):
    max_concurrency: int


@runtime_checkable
class _HasModelName(Protocol):
    name: str


_current_dispatch_priority: contextvars.ContextVar[int] = contextvars.ContextVar(
    "rh_dispatch_priority",
    default=0,
)


def _normalize_priority_tier(priority: int) -> int:
    """将调度优先级严格归一为两档：0=前台（<=0），1=后台（>0）。"""
    return 1 if int(priority) > 0 else 0


def current_dispatch_priority() -> int:
    """读取当前任务上下文的调度优先级档位（0=前台，1=后台）。"""
    return _current_dispatch_priority.get()


@contextmanager
def dispatch_priority_scope(priority: int) -> Iterator[None]:
    """仅作用于当前 asyncio task 的调度优先级上下文。"""
    tok = _current_dispatch_priority.set(_normalize_priority_tier(priority))
    try:
        yield
    finally:
        _current_dispatch_priority.reset(tok)


def _compute_fg_reserved(limit: int, configured_fg_reserved: int) -> int:
    if limit <= 1:
        return 0
    if configured_fg_reserved > 0:
        return min(configured_fg_reserved, limit - 1)
    return max(1, limit // 3)


def _compute_bg_limit(limit: int, fg_reserved: int) -> int:
    if limit < 2:
        return limit
    return max(1, limit - fg_reserved)


class _PriorityGate:
    """最小堆两档优先级并发闸：前台（tier=0）优先插队，后台（tier=1）受 bg_limit 保护。"""

    def __init__(self, limit: int, fg_reserved: int = 0) -> None:
        self.limit = max(1, int(limit))
        self.fg_reserved = _compute_fg_reserved(self.limit, int(fg_reserved))
        self.bg_limit = _compute_bg_limit(self.limit, self.fg_reserved)
        self._inflight_total = 0
        self._inflight_bg = 0
        self._seq = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []

    @property
    def inflight_total(self) -> int:
        return self._inflight_total

    @property
    def inflight_bg(self) -> int:
        return self._inflight_bg

    def has_active_waiters(self) -> bool:
        self._prune_waiters()
        return bool(self._waiters)

    @property
    def waiting_count(self) -> int:
        self._prune_waiters()
        return len(self._waiters)

    def reconfigure(self, limit: int, fg_reserved: int) -> bool:
        """原地更新有效上限与前台预留，保留在途计数与等待队列；有效值不变时返回 False。"""
        new_limit = max(1, int(limit))
        new_fg = _compute_fg_reserved(new_limit, int(fg_reserved))
        new_bg = _compute_bg_limit(new_limit, new_fg)
        if (new_limit, new_fg, new_bg) == (self.limit, self.fg_reserved, self.bg_limit):
            return False
        self.limit = new_limit
        self.fg_reserved = new_fg
        self.bg_limit = new_bg
        self._wake_next()
        return True

    def _can_grant(self, tier: int) -> bool:
        if self._inflight_total >= self.limit:
            return False
        if tier > 0 and self.limit >= 2 and self._inflight_bg >= self.bg_limit:
            return False
        return True

    def has_capacity(self, priority: int = 0) -> bool:
        return self._can_grant(_normalize_priority_tier(priority))

    def _prune_waiters(self) -> None:
        while self._waiters and self._waiters[0][2].done():
            heapq.heappop(self._waiters)

    def _has_higher_priority_waiter(self, tier: int) -> bool:
        self._prune_waiters()
        if not self._waiters:
            return False
        return self._waiters[0][0] < tier

    def _claim(self, tier: int) -> None:
        self._inflight_total += 1
        if tier > 0:
            self._inflight_bg += 1

    def _unclaim(self, tier: int) -> None:
        self._inflight_total = max(0, self._inflight_total - 1)
        if tier > 0:
            self._inflight_bg = max(0, self._inflight_bg - 1)

    def _wake_next(self) -> None:
        deferred: list[tuple[int, int, asyncio.Future[None]]] = []
        while self._waiters and self._inflight_total < self.limit:
            tier, seq, fut = heapq.heappop(self._waiters)
            if fut.done():
                continue
            if self._can_grant(tier):
                self._claim(tier)
                fut.set_result(None)
            else:
                deferred.append((tier, seq, fut))
                # 不变量：循环条件保证 inflight_total < limit，前台(tier=0)目前不会走此分支；
                # 若日后为前台引入独立上限，此处同样需 break，防止后台越过被延后的前台等待者。
                if tier > 0:
                    # 最小堆保证剩余 waiter 档位均 >= tier（1），无前台等待者可放行。
                    break
        for item in deferred:
            heapq.heappush(self._waiters, item)

    async def acquire(self, priority: int = 0) -> None:
        tier = _normalize_priority_tier(priority)
        if self._can_grant(tier) and not self._has_higher_priority_waiter(tier):
            self._claim(tier)
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (tier, self._seq, fut))
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                self._unclaim(tier)
                self._wake_next()
            else:
                fut.cancel()
                self._waiters = [w for w in self._waiters if not w[2].done()]
                heapq.heapify(self._waiters)
            raise

    def release(self, priority: int = 0) -> None:
        self._unclaim(_normalize_priority_tier(priority))
        self._wake_next()


# 供应商全局闸（按 channel.name；RH 通道归一到共享 key）: key -> (gate, limit, eff_fg)
_channel_semaphores: dict[str, tuple[_PriorityGate, int, int]] = {}

# (model, channel) 闸: (model_name, channel_name) -> (gate, limit, eff_fg)
_pair_semaphores: dict[tuple[str, str], tuple[_PriorityGate, int, int]] = {}

# RunningHub 相关通道：共用同一 RH 账户并发配额，必须共享一把闸。
_RH_CHANNELS = frozenset({"runninghub", "rh_app", "comfyui"})
_RH_SHARED_KEY = "rh"


def _read_int_config(key: str, default: int, *, min_value: int = 1) -> int:
    from ...rh_config.comfyui_config import PLUGIN_CONFIG

    raw = PLUGIN_CONFIG.get_config(key).data
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= min_value:
        return raw
    return default


def _fg_reserved_config() -> int:
    return _read_int_config("FG_Reserved_Slots", 0, min_value=0)


def _normalize_channel_key(channel_name: str) -> str:
    """RH 相关通道归一到共享 key，其余保持原名。"""
    key = channel_name or "unknown"
    if key in _RH_CHANNELS:
        return _RH_SHARED_KEY
    return key


def _limit_for_pool_key(pool_key: str) -> int:
    """并发上限（按归一化后的通道池 key）：RH 共享池一档，其余供应商一档。"""
    if pool_key == _RH_SHARED_KEY:
        return _read_int_config("RH_Channel_Concurrency", 1)
    return _read_int_config("Channel_Concurrency", 100)


def _channel_limit(channel_name: str) -> int:
    """通道并发上限：RH 共享池一档，其余供应商一档。"""
    return _limit_for_pool_key(_normalize_channel_key(channel_name))


def _channel_baseline() -> int:
    """非 RH 供应商闸基线（兼容旧调用/测试名）。"""
    return _read_int_config("Channel_Concurrency", 100)


def _pair_limit(model: object, channel_name: str = "") -> int:
    """(model, channel) 闸上限 = min(通道基线, model.max_concurrency)。"""
    base = _channel_limit(channel_name) if channel_name else _channel_baseline()
    raw_cap = model.max_concurrency if isinstance(model, _HasMaxConcurrency) else 0
    model_cap = raw_cap if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) else 0
    if model_cap <= 0:
        return base
    return min(base, model_cap)


def _sync_or_create_gate(
    existing: tuple[_PriorityGate, int, int] | None,
    limit: int,
    fg_cfg: int,
    log_label: str,
) -> tuple[_PriorityGate, int, int]:
    """按有效 (limit, fg_reserved) 复用或原地热更新闸；仅在空载且 limit 变更时替换对象。"""
    eff_limit = max(1, int(limit))
    eff_fg = _compute_fg_reserved(eff_limit, int(fg_cfg))
    if existing is None:
        gate = _PriorityGate(eff_limit, fg_reserved=eff_fg)
        logger.info(
            f"[Dispatch] {log_label} 优先级并发限制生效: limit={gate.limit}, "
            f"fg_reserved={gate.fg_reserved}, bg_limit={gate.bg_limit}"
        )
        return (gate, eff_limit, eff_fg)

    gate, prev_limit, prev_fg = existing
    if prev_limit == eff_limit and prev_fg == eff_fg:
        return existing

    # 有在途任务或等待队列时严禁丢弃旧闸，必须原地更新以守住硬并发上限。
    if gate.inflight_total > 0 or gate.has_active_waiters() or prev_limit == eff_limit:
        if gate.reconfigure(eff_limit, eff_fg):
            logger.info(
                f"[Dispatch] {log_label} 优先级并发限制原地热更新: limit={gate.limit}, "
                f"fg_reserved={gate.fg_reserved}, bg_limit={gate.bg_limit}, "
                f"inflight={gate.inflight_total}"
            )
        return (gate, eff_limit, eff_fg)

    new_gate = _PriorityGate(eff_limit, fg_reserved=eff_fg)
    logger.info(
        f"[Dispatch] {log_label} 优先级并发限制生效: limit={new_gate.limit}, "
        f"fg_reserved={new_gate.fg_reserved}, bg_limit={new_gate.bg_limit}"
    )
    return (new_gate, eff_limit, eff_fg)


def _get_channel_semaphore(channel_name: str) -> _PriorityGate:
    """供应商全局闸：每个规范化 channel key 一把（RH 通道共享）。"""
    key = _normalize_channel_key(channel_name)
    limit = _channel_limit(channel_name)
    fg_cfg = _fg_reserved_config()
    existing = _channel_semaphores[key] if key in _channel_semaphores else None
    updated = _sync_or_create_gate(existing, limit, fg_cfg, f"供应商 {key}")
    if updated is not existing:
        _channel_semaphores[key] = updated
    return updated[0]


def _get_pair_semaphore(model_name: str, channel_name: str, limit: int) -> _PriorityGate:
    """(model, channel) 闸：每个组合一把。"""
    key = (model_name or "unknown", channel_name or "unknown")
    fg_cfg = _fg_reserved_config()
    existing = _pair_semaphores[key] if key in _pair_semaphores else None
    updated = _sync_or_create_gate(existing, limit, fg_cfg, f"模型×供应商 {key[0]}/{key[1]}")
    if updated is not existing:
        _pair_semaphores[key] = updated
    return updated[0]


def _sync_active_channel_gate(channel_name: str, gate: _PriorityGate) -> None:
    """释放许可前原地同步最新配置，使热更新在排队消化阶段即可生效。"""
    key = _normalize_channel_key(channel_name)
    entry = _channel_semaphores[key] if key in _channel_semaphores else None
    if entry is None or entry[0] is not gate:
        return
    eff_limit = max(1, _channel_limit(channel_name))
    eff_fg = _compute_fg_reserved(eff_limit, _fg_reserved_config())
    if entry[1] == eff_limit and entry[2] == eff_fg:
        return
    if gate.reconfigure(eff_limit, eff_fg):
        logger.info(
            f"[Dispatch] 供应商 {key} 优先级并发限制原地热更新: limit={gate.limit}, "
            f"fg_reserved={gate.fg_reserved}, bg_limit={gate.bg_limit}, "
            f"inflight={gate.inflight_total}"
        )
    _channel_semaphores[key] = (gate, eff_limit, eff_fg)


def _sync_active_pair_gate(model: object, channel_name: str, key: tuple[str, str], gate: _PriorityGate) -> None:
    """释放 pair 许可前原地同步最新配置，避免排队消化阶段沿用旧上限。"""
    entry = _pair_semaphores[key] if key in _pair_semaphores else None
    if entry is None or entry[0] is not gate:
        return
    eff_limit = max(1, _pair_limit(model, channel_name))
    eff_fg = _compute_fg_reserved(eff_limit, _fg_reserved_config())
    if entry[1] == eff_limit and entry[2] == eff_fg:
        return
    if gate.reconfigure(eff_limit, eff_fg):
        logger.info(
            f"[Dispatch] 模型×供应商 {key[0]}/{key[1]} 优先级并发限制原地热更新: limit={gate.limit}, "
            f"fg_reserved={gate.fg_reserved}, bg_limit={gate.bg_limit}, "
            f"inflight={gate.inflight_total}"
        )
    _pair_semaphores[key] = (gate, eff_limit, eff_fg)


@asynccontextmanager
async def channel_slot(channel_name: str, *, priority: int | None = None) -> AsyncIterator[None]:
    """供应商全局闸：model.run() 拿第一层许可。"""
    eff_tier = current_dispatch_priority() if priority is None else _normalize_priority_tier(priority)
    gate = _get_channel_semaphore(channel_name)
    await gate.acquire(eff_tier)
    try:
        yield
    finally:
        _sync_active_channel_gate(channel_name, gate)
        gate.release(eff_tier)


@asynccontextmanager
async def channel_slot_for_model(
    model: object,
    channel_name: str,
    *,
    priority: int | None = None,
) -> AsyncIterator[None]:
    """(model, channel) 闸：model.run() 嵌套在 channel_slot 内拿第二层许可。"""
    eff_tier = current_dispatch_priority() if priority is None else _normalize_priority_tier(priority)
    model_name = str(model.name or "unknown") if isinstance(model, _HasModelName) else "unknown"
    key = (model_name, channel_name or "unknown")
    limit = _pair_limit(model, channel_name)
    gate = _get_pair_semaphore(model_name, channel_name, limit)
    await gate.acquire(eff_tier)
    try:
        yield
    finally:
        _sync_active_pair_gate(model, channel_name, key, gate)
        gate.release(eff_tier)


def channel_has_capacity(channel_name: str, *, priority: int | None = None) -> bool:
    """供应商全局闸软排序（同步感知两档 priority 与 bg_limit）。"""
    eff_tier = current_dispatch_priority() if priority is None else _normalize_priority_tier(priority)
    key = _normalize_channel_key(channel_name)
    limit = _channel_limit(channel_name)
    fg_cfg = _fg_reserved_config()
    eff_fg = _compute_fg_reserved(limit, fg_cfg)
    entry = _channel_semaphores[key] if key in _channel_semaphores else None
    if entry is None:
        return True
    gate = entry[0]
    if entry[1] == limit and entry[2] == eff_fg:
        return gate.has_capacity(eff_tier)
    if gate.inflight_total >= limit:
        return False
    if eff_tier > 0 and limit >= 2:
        bg_limit = _compute_bg_limit(limit, eff_fg)
        return gate.inflight_bg < bg_limit
    return True


def channel_load_snapshot(channel_names: Sequence[str]) -> dict[str, dict[str, int]]:
    """供应商负载快照（只读）：通道名 → 总在途/总上限及后台在途/后台上限。"""
    fg_cfg = _fg_reserved_config()
    out: dict[str, dict[str, int]] = {}
    for name in channel_names:
        key = _normalize_channel_key(name)
        limit = _limit_for_pool_key(key)
        eff_fg = _compute_fg_reserved(limit, fg_cfg)
        entry = _channel_semaphores[key] if key in _channel_semaphores else None
        inflight_bg = entry[0].inflight_bg if entry is not None else 0
        bg_limit = (
            entry[0].bg_limit
            if entry is not None and entry[1] == limit and entry[2] == eff_fg
            else _compute_bg_limit(limit, eff_fg)
        )
        inflight = entry[0].inflight_total if entry is not None else 0
        out[name] = {
            "inflight": inflight,
            "limit": limit,
            "inflight_bg": inflight_bg,
            "bg_limit": bg_limit,
        }
    return out


def channel_waiting_snapshot(channel_names: Sequence[str]) -> dict[str, int]:
    """供应商当前排队等待数快照（只读，不改动 channel_load_snapshot 既有键集）。"""
    out: dict[str, int] = {}
    for name in channel_names:
        key = _normalize_channel_key(name)
        entry = _channel_semaphores[key] if key in _channel_semaphores else None
        out[name] = entry[0].waiting_count if entry is not None else 0
    return out


__all__ = [
    "channel_slot",
    "channel_slot_for_model",
    "channel_has_capacity",
    "channel_load_snapshot",
    "channel_waiting_snapshot",
    "current_dispatch_priority",
    "dispatch_priority_scope",
]
