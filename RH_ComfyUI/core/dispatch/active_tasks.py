"""进行中生成任务注册表 — 发单前本地取消 + vendor_task_id 落库

设计:
- ``dispatch()`` 进入执行时把当前 asyncio.Task 登记进来(按 record_id / trace_id 索引);
- 拿到并发槽、真正向上游发请求前调用 ``mark_vendor_dispatched`` 锁定不可取消态;
- 异步后端创建成功后 ``bind_vendor_task`` 写入 vendor_task_id(供 resume_poll),
  同时确保锁定 ``vendor_dispatched=True``;
- ``cancel_generation`` 仅允许在请求尚未发往上游前(``vendor_dispatched=False`` 且无
  ``vendor_task_id``)取消本进程 asyncio.Task,dispatch 走 CancelledError → 退款路径。
  请求一旦发往上游即拒绝取消,保护已扣上游费用与正在执行的任务。

进程内有效;resume_poll 由宿主传入 vendor_task_id,不依赖 extra_params 落库。
"""

from __future__ import annotations

import json
import asyncio
from typing import Any
from contextvars import Token, ContextVar
from dataclasses import field, dataclass
from collections.abc import Callable, Awaitable

from gsuid_core.logger import logger

CancelRemote = Callable[[], Awaitable[None]]

# 上游 cancel 挂起时不应拖死本地 cancel_generation HTTP
REMOTE_CANCEL_TIMEOUT_S = 15.0


@dataclass
class ActiveGeneration:
    """一次正在执行的 dispatch / resume 任务句柄。"""

    model_name: str
    trace_id: str = ""
    record_id: int | None = None
    user_id: str = ""
    task: asyncio.Task[Any] | None = None
    vendor_task_id: str | None = None
    channel_name: str = ""
    cancel_remote: CancelRemote | None = None
    remote_cancel_attempted: bool = False
    # 仅允许发往上游前取消;进入 execute_on_channel 或 bind vendor_task_id 后锁定为 True
    allow_cancel: bool = True
    vendor_dispatched: bool = False
    cancel_claimed: bool = False
    # wire 镜像:ContextVar 丢失时(子任务) record_task 仍可读最终载荷
    wire_prompt: str | None = None
    wire_request: Any | None = None
    # 厂商回包镜像;wait_for 子任务里的 ContextVar 写不回父任务
    vendor_raw: dict[str, object] | None = None
    _token: int = field(default=0, repr=False)
    _ctx_token: Token["ActiveGeneration | None"] | None = field(default=None, repr=False)


# 3.10/3.11 的 wait_for 会把协程包进子 Task，登记却在父任务上。
# ContextVar 随子任务拷贝，current() 才能看见这次登记。
_CURRENT_AG: ContextVar[ActiveGeneration | None] = ContextVar("rh_active_generation", default=None)


class ActiveTaskRegistry:
    """进程级进行中任务表。"""

    def __init__(self) -> None:
        self._by_record: dict[int, ActiveGeneration] = {}
        self._by_trace: dict[str, ActiveGeneration] = {}
        # 当前 Task id → ActiveGeneration(provider 无 ctx 时绑定 vendor task)
        self._local: dict[int, ActiveGeneration] = {}
        self._seq = 0
        self._lock = asyncio.Lock()

    def _next_token(self) -> int:
        self._seq += 1
        return self._seq

    async def register(
        self,
        *,
        model_name: str,
        trace_id: str = "",
        record_id: int | None = None,
        user_id: str = "",
        task: asyncio.Task[Any] | None = None,
        allow_cancel: bool = True,
        vendor_dispatched: bool = False,
    ) -> ActiveGeneration:
        """登记一次进行中的生成。"""
        ag = ActiveGeneration(
            model_name=model_name,
            trace_id=(trace_id or "").strip(),
            record_id=record_id,
            user_id=user_id or "",
            task=task or asyncio.current_task(),
            allow_cancel=allow_cancel,
            vendor_dispatched=vendor_dispatched,
            _token=self._next_token(),
        )
        async with self._lock:
            if ag.record_id is not None:
                self._by_record[ag.record_id] = ag
            if ag.trace_id:
                self._by_trace[ag.trace_id] = ag
            t = ag.task
            if t is not None:
                self._local[id(t)] = ag
            ag._ctx_token = _CURRENT_AG.set(ag)
        return ag

    async def unregister(self, ag: ActiveGeneration) -> None:
        async with self._lock:
            if ag.record_id is not None and self._by_record.get(ag.record_id) is ag:
                self._by_record.pop(ag.record_id, None)
            if ag.trace_id and self._by_trace.get(ag.trace_id) is ag:
                self._by_trace.pop(ag.trace_id, None)
            t = ag.task
            if t is not None and self._local.get(id(t)) is ag:
                self._local.pop(id(t), None)
            token = ag._ctx_token
            if token is not None and _CURRENT_AG.get() is ag:
                _CURRENT_AG.reset(token)
                ag._ctx_token = None

    def _owns(self, ag: ActiveGeneration) -> bool:
        if ag.record_id is not None and self._by_record.get(ag.record_id) is ag:
            return True
        if ag.trace_id and self._by_trace.get(ag.trace_id) is ag:
            return True
        task = ag.task
        return task is not None and self._local.get(id(task)) is ag

    def current(self) -> ActiveGeneration | None:
        """取当前协程登记的 ActiveGeneration(无则 None)。"""
        ag = _CURRENT_AG.get()
        if ag is not None and self._owns(ag):
            return ag
        t = asyncio.current_task()
        if t is None:
            return None
        return self._local.get(id(t))

    async def mark_vendor_dispatched(self, *, ag: ActiveGeneration | None = None) -> None:
        """真正向上游发请求前原子锁死取消边界;若已先被取消则立刻中止。"""
        async with self._lock:
            target = ag or self.current()
            if target is None:
                return
            if target.cancel_claimed:
                raise asyncio.CancelledError("任务在发往上游前已取消")
            target.vendor_dispatched = True

    async def bind_vendor_task(
        self,
        *,
        vendor_task_id: str,
        channel_name: str = "",
        cancel_remote: CancelRemote | None = None,
        ag: ActiveGeneration | None = None,
    ) -> None:
        """写入上游 task_id 并 await 落库;同时锁定 vendor_dispatched=True。

        进行中的消费行同时把 ``channel_name`` 写入 ``backend_provider``。
        """
        target = ag or self.current()
        if target is None:
            from .vendor_gate import is_task_record_required

            # 子任务找不到登记时，要求消费行就不能当成可忽略。
            if is_task_record_required():
                from ..base.errors import VendorTaskNotDurable

                raise VendorTaskNotDurable(
                    f"厂商任务号未能挂到进行中的消费记录 vendor_task_id={vendor_task_id}",
                    record_id=0,
                    vendor_task_id=vendor_task_id,
                    channel=channel_name,
                )
            logger.debug(f"[ActiveTasks] bind_vendor_task 时无进行中任务,忽略: vendor_task_id={vendor_task_id}")
            return
        async with self._lock:
            target.vendor_dispatched = True
            target.vendor_task_id = vendor_task_id
            if cancel_remote is not None:
                target.cancel_remote = cancel_remote
            if channel_name:
                target.channel_name = channel_name
        logger.info(
            f"[ActiveTasks] 已绑定 vendor 任务: model={target.model_name}, "
            f"vendor_task_id={vendor_task_id}, channel={target.channel_name}, "
            f"has_remote_cancel={cancel_remote is not None}, "
            f"trace_id={target.trace_id}, record_id={target.record_id}"
        )
        from .vendor_gate import is_task_record_required

        saved = True
        if target.record_id is not None:
            try:
                saved = await _persist_vendor_task_id(
                    record_id=int(target.record_id),
                    vendor_task_id=vendor_task_id,
                    channel_name=channel_name or target.channel_name,
                )
            except Exception as exc:
                # 未要求消费行时，统计失败不打断生成。要求落账则必须中止。
                if not is_task_record_required():
                    logger.warning(
                        f"[ActiveTasks] persist vendor_task_id 失败 record_id={target.record_id} "
                        f"vendor_task_id={vendor_task_id}: {exc}"
                    )
                    saved = False
                else:
                    from ..base.errors import VendorTaskNotDurable

                    raise VendorTaskNotDurable(
                        f"厂商任务号未能写入消费记录 record_id={target.record_id} vendor_task_id={vendor_task_id}",
                        record_id=int(target.record_id),
                        vendor_task_id=vendor_task_id,
                        channel=channel_name or target.channel_name,
                    ) from exc

        # 厂商已经接单。没有消费行或任务号没落库，重启后无法召回。
        if is_task_record_required() and (target.record_id is None or not saved):
            from ..base.errors import VendorTaskNotDurable

            raise VendorTaskNotDurable(
                f"厂商任务号未能写入消费记录 record_id={target.record_id} vendor_task_id={vendor_task_id}",
                record_id=int(target.record_id or 0),
                vendor_task_id=vendor_task_id,
                channel=channel_name or target.channel_name,
            )

    async def bind_vendor_cancel(
        self,
        *,
        vendor_task_id: str,
        cancel_remote: CancelRemote | None = None,
        channel_name: str = "",
        ag: ActiveGeneration | None = None,
    ) -> None:
        """兼容别名:等同 ``bind_vendor_task``(cancel_remote 可省略)。"""
        await self.bind_vendor_task(
            vendor_task_id=vendor_task_id,
            cancel_remote=cancel_remote,
            channel_name=channel_name,
            ag=ag,
        )

    def get_by_trace(self, trace_id: str) -> ActiveGeneration | None:
        return self._by_trace.get((trace_id or "").strip())

    def get_by_record(self, record_id: int) -> ActiveGeneration | None:
        return self._by_record.get(int(record_id))

    def inflight_counts_by_model(self) -> dict[str, int]:
        """只读统计本进程当前按模型分组的在途任务数（纯内存同步快照）。"""
        counts: dict[str, int] = {}
        for ag in self._local.values():
            name = ag.model_name.strip()
            if not name:
                continue
            counts[name] = (counts[name] + 1) if name in counts else 1
        return counts

    async def cancel(
        self,
        *,
        trace_id: str | None = None,
        record_id: int | None = None,
        reason: str = "user_cancel",
    ) -> dict[str, Any]:
        """取消一次尚未发往上游的排队中生成任务。

        请求一旦越过 ``mark_vendor_dispatched`` 或已绑定 ``vendor_task_id``，
        直接拒绝取消且不中断本地轮询，避免上游照常计费却丢失结果。
        """
        async with self._lock:
            ag: ActiveGeneration | None = None
            if record_id is not None:
                ag = self.get_by_record(int(record_id))
            if ag is None and trace_id:
                ag = self.get_by_trace(trace_id)
            if ag is None:
                return {
                    "ok": False,
                    "found": False,
                    "cancelled_local": False,
                    "cancelled_remote": False,
                    "model": "",
                    "vendor_task_id": "",
                    "message": "未找到进行中的任务(可能已结束或不在本进程)",
                }

            t = ag.task
            if t is not None and t.done():
                logger.info(
                    f"[ActiveTasks] 取消跳过(任务已结束): model={ag.model_name}, "
                    f"trace_id={ag.trace_id}, record_id={ag.record_id}, "
                    f"vendor_task_id={ag.vendor_task_id or ''}, channel={ag.channel_name}"
                )
                return {
                    "ok": False,
                    "found": True,
                    "cancelled_local": False,
                    "cancelled_remote": False,
                    "model": ag.model_name,
                    "vendor_task_id": ag.vendor_task_id or "",
                    "channel": ag.channel_name,
                    "trace_id": ag.trace_id,
                    "record_id": ag.record_id,
                    "message": "任务已结束,无法取消",
                }

            if ag.vendor_dispatched or ag.vendor_task_id:
                logger.info(
                    f"[ActiveTasks] 取消拒绝(请求已发往上游): model={ag.model_name}, "
                    f"trace_id={ag.trace_id}, record_id={ag.record_id}, "
                    f"vendor_task_id={ag.vendor_task_id or ''}, channel={ag.channel_name or ''}, "
                    f"reason={reason}"
                )
                return {
                    "ok": False,
                    "found": True,
                    "cancelled_local": False,
                    "cancelled_remote": False,
                    "model": ag.model_name,
                    "vendor_task_id": ag.vendor_task_id or "",
                    "channel": ag.channel_name,
                    "trace_id": ag.trace_id,
                    "record_id": ag.record_id,
                    "message": "请求已发送至上游，无法取消(任务将继续完成)",
                }

            if not ag.allow_cancel:
                return {
                    "ok": False,
                    "found": True,
                    "cancelled_local": False,
                    "cancelled_remote": False,
                    "model": ag.model_name,
                    "vendor_task_id": ag.vendor_task_id or "",
                    "channel": ag.channel_name,
                    "trace_id": ag.trace_id,
                    "record_id": ag.record_id,
                    "message": "该任务不支持取消",
                }

            ag.cancel_claimed = True
            local_ok = False
            if t is not None and not t.done():
                t.cancel()
                local_ok = True
                logger.info(
                    f"[ActiveTasks] 已取消排队中任务(未发往上游): model={ag.model_name}, "
                    f"trace_id={ag.trace_id}, record_id={ag.record_id}, reason={reason}"
                )

            return {
                "ok": local_ok,
                "found": True,
                "cancelled_local": local_ok,
                "cancelled_remote": False,
                "model": ag.model_name,
                "vendor_task_id": "",
                "channel": ag.channel_name,
                "trace_id": ag.trace_id,
                "record_id": ag.record_id,
                "remote_skip": "尚未发往上游",
                "remote_error": "",
                "message": "已取消排队中的任务(未向上游发送请求)" if local_ok else "任务已结束或无法取消",
            }


_REGISTRY = ActiveTaskRegistry()


_EXTRA_PARAMS_MAX = 2048


def _dump_extra_params(extra: dict[str, Any]) -> str:
    return json.dumps(extra, ensure_ascii=False)


def _serialize_extra_params_keeping_vendor(
    extra: dict[str, Any],
    *,
    vendor_task_id: str,
    channel_name: str = "",
) -> str:
    """序列化 extra_params,优先保证 vendor_task_id / vendor_channel 完整可解析。

    禁止对 JSON 字符串盲目 ``[:2048]``(会截断成非法 JSON,丢 resume 键)。
    超长时先丢其它字段,仍超长则只写 vendor 两键。
    """
    extra["vendor_task_id"] = vendor_task_id
    if channel_name:
        extra["vendor_channel"] = channel_name
    elif "vendor_channel" not in extra:
        pass

    serialized = _dump_extra_params(extra)
    if len(serialized) <= _EXTRA_PARAMS_MAX:
        return serialized

    compact: dict[str, Any] = {"vendor_task_id": vendor_task_id}
    ch = channel_name or str(extra.get("vendor_channel") or "")
    if ch:
        compact["vendor_channel"] = ch
    for key, value in extra.items():
        if key in compact:
            continue
        trial = dict(compact)
        trial[key] = value
        if len(_dump_extra_params(trial)) <= _EXTRA_PARAMS_MAX:
            compact[key] = value
    serialized = _dump_extra_params(compact)
    if len(serialized) <= _EXTRA_PARAMS_MAX:
        return serialized
    # vendor_task_id 本身异常过长时仍保证合法 JSON(截断值而非截断文档)
    tid = vendor_task_id[:512]
    only: dict[str, Any] = {"vendor_task_id": tid}
    if ch:
        only["vendor_channel"] = str(ch)[:64]
    return _dump_extra_params(only)


async def _persist_vendor_task_id(
    *,
    record_id: int,
    vendor_task_id: str,
    channel_name: str = "",
) -> bool:
    """把上游 task_id 合并进 RHComfyuiTaskRecord.extra_params_json。"""
    if record_id <= 0 or not vendor_task_id:
        return False
    from ...utils.database.models import RHComfyuiTaskRecord

    saved = await RHComfyuiTaskRecord.merge_vendor_task_id(
        record_id,
        vendor_task_id=vendor_task_id,
        channel_name=channel_name,
    )
    if not saved:
        logger.error(
            f"[ActiveTasks] persist vendor_task_id 找不到消费行 record_id={record_id} vendor_task_id={vendor_task_id}"
        )
    return saved


def get_active_task_registry() -> ActiveTaskRegistry:
    return _REGISTRY


def remote_cancel_already_attempted() -> bool:
    """当前协程任务是否已尝试过上游 cancel(供 CancelledError 兜底跳过二次 DELETE)。"""
    ag = _REGISTRY.current()
    return ag is not None and ag.remote_cancel_attempted


async def cancel_generation(
    *,
    trace_id: str | None = None,
    record_id: int | None = None,
    reason: str = "user_cancel",
) -> dict[str, Any]:
    """公开取消入口(core / RH_ComfyUI.api / HTTP 共用)。"""
    if not trace_id and record_id is None:
        return {
            "ok": False,
            "found": False,
            "cancelled_local": False,
            "cancelled_remote": False,
            "model": "",
            "vendor_task_id": "",
            "message": "必须提供 trace_id 或 record_id",
        }
    return await _REGISTRY.cancel(trace_id=trace_id, record_id=record_id, reason=reason)


__all__ = [
    "ActiveGeneration",
    "ActiveTaskRegistry",
    "CancelRemote",
    "REMOTE_CANCEL_TIMEOUT_S",
    "get_active_task_registry",
    "remote_cancel_already_attempted",
    "cancel_generation",
    "_serialize_extra_params_keeping_vendor",
]
