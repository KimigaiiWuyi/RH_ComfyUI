"""取消生成:活跃任务注册表 + Ark delete + seedance2_mini 补全"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Optional
from unittest.mock import AsyncMock
from collections.abc import Callable, Awaitable

import pytest

from RH_ComfyUI.core.dispatch.active_tasks import (
    ActiveTaskRegistry,
    cancel_generation,
    get_active_task_registry,
)


def test_cancel_by_trace_id_cancels_pre_vendor_and_blocks_post_dispatch():
    """发往上游前可取消排队任务；一旦绑定 vendor_task_id 或 mark_vendor_dispatched 则拒绝取消且不杀任务。"""

    async def _run() -> None:
        reg = ActiveTaskRegistry()

        async def _worker() -> None:
            await asyncio.sleep(60)

        # 1) 发单前排队中 → 允许取消
        queued = asyncio.create_task(_worker())
        await reg.register(
            model_name="seedance2",
            trace_id="trace-queued-1",
            record_id=41,
            task=queued,
        )
        res_queued = await reg.cancel(trace_id="trace-queued-1", reason="test")
        assert res_queued["ok"] is True
        assert res_queued["found"] is True
        assert res_queued["cancelled_local"] is True
        assert res_queued["cancelled_remote"] is False
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert queued.cancelled() or queued.done()

        # 2) 已发往上游(bind_vendor_cancel) → 拒绝取消，不调 remote，不杀本地任务
        dispatched = asyncio.create_task(_worker())
        await reg.register(
            model_name="seedance2",
            trace_id="trace-cancel-1",
            record_id=42,
            task=dispatched,
        )
        remote = AsyncMock()
        await reg.bind_vendor_cancel(
            vendor_task_id="cgt-123",
            cancel_remote=remote,
            channel_name="ark",
            ag=reg.get_by_trace("trace-cancel-1"),
        )
        res_dispatched = await reg.cancel(trace_id="trace-cancel-1", reason="test")
        assert res_dispatched["ok"] is False
        assert res_dispatched["found"] is True
        assert res_dispatched["cancelled_local"] is False
        assert res_dispatched["cancelled_remote"] is False
        assert res_dispatched["vendor_task_id"] == "cgt-123"
        remote.assert_not_awaited()
        assert not dispatched.done()
        dispatched.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispatched

        # 3) 先 cancel 后进入 mark_vendor_dispatched → 立刻抛 CancelledError 阻止发单
        raced = asyncio.create_task(_worker())
        ag_raced = await reg.register(
            model_name="seedance2",
            trace_id="trace-race-1",
            record_id=43,
            task=raced,
        )
        res_race = await reg.cancel(trace_id="trace-race-1", reason="race")
        assert res_race["ok"] is True
        with pytest.raises(asyncio.CancelledError):
            await reg.mark_vendor_dispatched(ag=ag_raced)
        with pytest.raises(asyncio.CancelledError):
            await raced

    asyncio.run(_run())


def test_cancel_missing_task():
    result = asyncio.run(cancel_generation(trace_id="does-not-exist"))
    assert result["found"] is False
    assert result["ok"] is False


def test_cancel_already_done_task_not_ok():
    """任务已结束后 cancel 不得 ok=true,也不得再 remote DELETE。"""

    async def _run() -> None:
        reg = ActiveTaskRegistry()

        async def _worker() -> None:
            return None

        task = asyncio.create_task(_worker())
        await task  # 先完成
        await reg.register(
            model_name="seedance2",
            trace_id="trace-done-1",
            record_id=99,
            task=task,
        )
        remote = AsyncMock()
        await reg.bind_vendor_cancel(
            vendor_task_id="cgt-done",
            cancel_remote=remote,
            channel_name="ark",
            ag=reg.get_by_trace("trace-done-1"),
        )
        result = await reg.cancel(trace_id="trace-done-1")
        assert result["found"] is True
        assert result["ok"] is False
        assert result["cancelled_local"] is False
        assert result["cancelled_remote"] is False
        remote.assert_not_awaited()

    asyncio.run(_run())


def test_channel_remote_cancel_uniformly_false():
    """请求发往上游后一律不允许用户取消，所有通道 supports_remote_cancel / channel_supports_cancel 均 False。"""
    from RH_ComfyUI.models.bridge import AdapterChannel
    from RH_ComfyUI.rh_models.api import channel_supports_cancel, _channel_supports_remote_cancel
    from RH_ComfyUI.utils.backends.seedance.channel import SeedanceProviderChannel
    from RH_ComfyUI.utils.backends.seedance.providers.ark import ArkSeedanceProvider
    from RH_ComfyUI.utils.backends.seedance.providers.runninghub import (
        RunningHubSeedanceProvider,
    )

    class _ComfyModel:
        supports_cancel = True
        supports_remote_cancel = True
        node = type("N", (), {"backend": "comfyui"})()

    class _RhAppModel:
        supports_cancel = True
        supports_remote_cancel = True
        node = type("N", (), {"backend": "rh_app"})()

    class _SeedanceModel:
        supports_cancel = True
        supports_remote_cancel = True
        node = type("N", (), {"backend": "seedance"})()

    for model_obj, ch_name in (
        (_ComfyModel(), "comfyui"),
        (_RhAppModel(), "rh_app"),
        (_SeedanceModel(), "ark"),
        (_SeedanceModel(), "runninghub"),
        (_ComfyModel(), "runninghub"),
        (_SeedanceModel(), "unknown_vendor_xyz"),
        (_SeedanceModel(), ""),
        (_SeedanceModel(), "gateway_slot1_seedance"),
        (_ComfyModel(), "gateway_slot1_gpt_image_2"),
        (_ComfyModel(), "gateway_slot1_seedream5"),
    ):
        assert channel_supports_cancel(model_obj, ch_name) is False
        assert _channel_supports_remote_cancel(model_obj, ch_name) is False

    ark_ch = SeedanceProviderChannel(ArkSeedanceProvider)
    rh_ch = SeedanceProviderChannel(RunningHubSeedanceProvider)
    assert ark_ch.supports_remote_cancel() is False
    assert rh_ch.supports_remote_cancel() is False
    assert _channel_supports_remote_cancel(_SeedanceModel(), "ark", channel=ark_ch) is False
    assert _channel_supports_remote_cancel(_SeedanceModel(), "runninghub", channel=rh_ch) is False
    assert AdapterChannel("comfyui").supports_remote_cancel() is False
    assert AdapterChannel("rh_app").supports_remote_cancel() is False


def test_can_resume_requires_vendor_task_id():
    from RH_ComfyUI.core.dispatch.resume import can_resume

    assert can_resume(backend="seedance", vendor_task_id="tid-1") is True
    assert can_resume(backend="rh_app", vendor_task_id="tid-1") is True
    assert can_resume(backend="comfyui", vendor_task_id="pid") is True
    assert can_resume(backend="minimax-h3", vendor_task_id="tid-1") is True
    assert can_resume(backend="kling", vendor_task_id="v:tid-1") is True
    assert can_resume(backend="seedance", vendor_task_id="") is False


def test_prompt_in_comfy_queue_parses_shapes():
    from RH_ComfyUI.utils.backends.comfyui.api import ComfyUIAPI

    q = [[1, "pid-a", {}], [2, "pid-b", {}]]
    assert ComfyUIAPI._prompt_in_comfy_queue(q, "pid-a") is True
    assert ComfyUIAPI._prompt_in_comfy_queue(q, "pid-z") is False
    assert ComfyUIAPI._prompt_in_comfy_queue([{"prompt_id": "pid-c"}], "pid-c") is True
    assert ComfyUIAPI._prompt_in_comfy_queue(None, "x") is False


def test_resume_client_from_channel_prefers_public_protocol():
    """get_resume_client 优先于私有 _client。"""
    from RH_ComfyUI.core.dispatch.resume import (
        ResumeNotSupportedError,
        _resume_client_from_channel,
    )

    class _Public:
        def get_resume_client(self) -> object:
            return {"kind": "public"}

        _client = {"kind": "private"}

    class _LegacyOnly:
        _client = {"kind": "legacy"}

    class _Empty:
        pass

    assert _resume_client_from_channel(_Public(), "ch") == {"kind": "public"}
    assert _resume_client_from_channel(_LegacyOnly(), "ch") == {"kind": "legacy"}
    try:
        _resume_client_from_channel(_Empty(), "ch")
        raise AssertionError("expected ResumeNotSupportedError")
    except ResumeNotSupportedError as exc:
        assert "ch" in str(exc)


def test_infer_backend_channel_over_node_backend():
    """gateway 通道优先于 node.backend;gpt-image-2 不伪装成 gemini。"""
    from RH_ComfyUI.core.dispatch.resume import can_resume, _infer_backend

    assert (
        _infer_backend(
            backend="gemini-image",
            model="banana2",
            channel="gateway_slot1_gemini_2_5_flash_image",
        )
        == "gateway-image"
    )
    assert (
        _infer_backend(
            backend="gpt-image-2",
            model="gpt-image-2",
            channel="gateway_slot1_gpt_image_2",
        )
        == "gateway-image"
    )
    assert _infer_backend(backend="gpt-image-2", model="gpt-image-2", channel="") == "gpt-image-2"
    assert can_resume(backend="gpt-image-2", vendor_task_id="x") is False
    assert can_resume(channel="gateway_slot1_gpt_image_2", vendor_task_id="x") is True
    assert _infer_backend(backend="", model="seedance2", channel="gateway_slot1_seedance") == "seedance"
    assert _infer_backend(backend="", model="minimax_h3", channel="") == "minimax-h3"
    assert _infer_backend(backend="", model="minimax_h3", channel="minimax-h3") == "minimax-h3"
    # omni:vendor_channel 记的是 gemini-ai-studio/vertex,backend 优先才不误判
    assert _infer_backend(backend="gemini-omni", model="gemini_omni12", channel="gemini") == "gemini-omni"
    assert _infer_backend(backend="", model="gemini_omni12", channel="gemini-ai-studio") == "gemini-omni"


def test_resolve_seedance_channel_hard_fail_on_missing():
    from RH_ComfyUI.core.dispatch.resume import (
        ResumeNotSupportedError,
        _resolve_seedance_channel,
    )

    try:
        _resolve_seedance_channel("gateway_slot99_nope", "seedance2")
        raise AssertionError("expected ResumeNotSupportedError")
    except ResumeNotSupportedError as exc:
        assert "gateway_slot99_nope" in str(exc)


def test_cancel_without_remote_reports_skip():
    """发往上游前取消:仅本地 cancel,message 标明尚未发往上游。"""

    async def _run() -> None:
        reg = ActiveTaskRegistry()

        async def _worker() -> None:
            await asyncio.sleep(60)

        task = asyncio.create_task(_worker())
        await reg.register(
            model_name="seedance2",
            trace_id="trace-no-remote",
            record_id=7,
            task=task,
        )
        result = await reg.cancel(trace_id="trace-no-remote", reason="test")
        assert result["ok"] is True
        assert result["found"] is True
        assert result["cancelled_local"] is True
        assert result["cancelled_remote"] is False
        assert result.get("remote_skip")
        assert "尚未发往上游" in str(result.get("remote_skip") or result.get("message"))
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())


def test_ark_provider_overrides_delete():
    from RH_ComfyUI.utils.backends.seedance.provider import SeedanceProvider
    from RH_ComfyUI.utils.backends.seedance.providers.ark import ArkSeedanceProvider

    assert ArkSeedanceProvider.delete is not SeedanceProvider.delete
    p = ArkSeedanceProvider(api_key="k", base_url=ArkSeedanceProvider.DEFAULT_BASE_URL)
    assert p.supports_remote_cancel() is True


def test_seedance2_mini_aligned_with_ark():
    from RH_ComfyUI.models.video.defs import Seedance2FastDef, Seedance2MiniDef

    mini = Seedance2MiniDef()
    fast = Seedance2FastDef()
    assert mini.name == "seedance2_mini"
    assert mini.node.backend_model == "doubao-seedance-2-0-mini-260615"
    assert mini.node.backend_models.get("ark") == "doubao-seedance-2-0-mini-260615"
    assert "ark" in (mini.node.backend_models or {})
    # 分辨率面与 Fast 一致(无 1080p)
    res_values = list(mini.node.inputs["resolution"].values or [])
    assert "1080p" not in res_values
    assert set(res_values) == set(fast.node.inputs["resolution"].values or [])
    assert mini.supports_cancel is False
    assert mini.supports_remote_cancel is False
    assert mini.execution_mode == "async_poll"


def test_seedance_models_disable_static_cancel():
    from RH_ComfyUI.models.video.defs import (
        Seedance2Def,
        Seedance25Def,
        Seedance2FastDef,
        Seedance2MiniDef,
        Seedance15ProDef,
    )

    for cls in (Seedance2Def, Seedance25Def, Seedance2FastDef, Seedance15ProDef, Seedance2MiniDef):
        m = cls()
        assert m.supports_cancel is False
        assert m.supports_remote_cancel is False


def test_comfyui_and_gemini_models_disable_static_cancel():
    """所有内置模型发往上游后均不允许取消：supports_cancel / supports_remote_cancel 均为 False。"""
    from RH_ComfyUI.models.image.defs import (
        AnimaDef,
        Banana2Def,
        Qwen2512Def,
        MossImageDef,
        CameraAngleDef,
    )
    from RH_ComfyUI.models.music.defs import AceStep15Def
    from RH_ComfyUI.models.video.defs import Wan22VideogenDef
    from RH_ComfyUI.models.speech.defs import IndexTTS2Def, IndexTTS25Def

    for cls in (
        Qwen2512Def,
        MossImageDef,
        Wan22VideogenDef,
        IndexTTS2Def,
        AceStep15Def,
        Banana2Def,
        AnimaDef,
        CameraAngleDef,
        IndexTTS25Def,
    ):
        m = cls()
        assert m.supports_cancel is False, m.name
        assert m.supports_remote_cancel is False, f"{m.name} backend={m.node.backend}"


def test_comfyui_api_has_cancel_paths():
    from RH_ComfyUI.utils.backends.comfyui.api import ComfyUIAPI

    assert callable(ComfyUIAPI.cancel_task)
    assert callable(ComfyUIAPI._cancel_local)
    assert callable(ComfyUIAPI._cancel_runninghub)
    # /task/openapi/cancel 仅 ComfyUI 工作流,不在 rh_app AI 应用客户端
    from RH_ComfyUI.utils.backends.rh_app import api as rh_api

    assert not hasattr(rh_api.RHAppAPI, "cancel_task")


def test_gemini_generate_content_uses_canonical_model(monkeypatch):
    """生图走 generate_content,并把误带的 -agent 后缀剥掉。"""
    import RH_ComfyUI.utils.backends.gemini_image.api as gapi

    seen: dict[str, object] = {}

    class _Part:
        def __init__(self) -> None:
            self.inline_data = type("D", (), {"data": b"\x89PNG", "uri": None})()
            self.file_data = None
            self.text = None

    class _AioModels:
        async def generate_content(self, **kwargs):
            seen.update(kwargs)
            return type(
                "R",
                (),
                {"candidates": [type("C", (), {"content": type("K", (), {"parts": [_Part()]})()})()]},
            )()

    class _Aio:
        models = _AioModels()

    class _Client:
        aio = _Aio()

    monkeypatch.setattr(gapi.GeminiImageAPI, "_build_client", lambda self: _Client())
    api = gapi.GeminiImageAPI()
    data = asyncio.run(api.generate(model="gemini-3.1-flash-image-agent", prompt="cat"))
    assert data == b"\x89PNG"
    assert seen["model"] == "gemini-3.1-flash-image"


def test_happyhorse_cancel_uses_dashscope_post_cancel():
    """DashScope 官方: POST /api/v1/tasks/{id}/cancel(仅 PENDING 可取消)。"""
    from RH_ComfyUI.utils.backends.happyhorse.provider import HappyHorseProvider

    p = HappyHorseProvider(api_key="sk-test", base_url=HappyHorseProvider.DEFAULT_BASE_URL)
    seen: dict = {}

    async def _fake_request(method, url, headers=None, json=None):
        seen["method"] = method
        seen["url"] = url
        seen["headers"] = headers
        return {"request_id": "req-1"}

    p._request = _fake_request  # type: ignore[method-assign]
    asyncio.run(p.delete("73205176-xxxx-xxxx-xxxx-16bd5d902219"))
    assert seen["method"] == "POST"
    assert seen["url"] == ("https://dashscope.aliyuncs.com/api/v1/tasks/73205176-xxxx-xxxx-xxxx-16bd5d902219/cancel")
    assert (seen["headers"] or {}).get("Authorization", "").startswith("Bearer ")


def test_dispatch_registers_and_cancel_only_before_vendor_submit(monkeypatch):
    """dispatch 并发槽排队期允许取消并退款；一旦进入 execute_on_channel 即锁定不可取消。"""
    import importlib

    dispatcher_mod = importlib.import_module("RH_ComfyUI.core.dispatch.dispatcher")
    recorder_mod = importlib.import_module("RH_ComfyUI.core.telemetry.recorder")

    from RH_ComfyUI.core.schema.card import ModelCard
    from RH_ComfyUI.core.schema.types import PortSpec, PortType, NodeOutput
    from RH_ComfyUI.core.billing.policy import BillingPolicy, BillingContext, BillingReservation
    from RH_ComfyUI.core.schema.request import TaskType, GenerationRequest
    from RH_ComfyUI.core.base.generation import AIGCGenerationBase
    from RH_ComfyUI.core.channels.channel import LocalChannel, ChannelBinding
    from RH_ComfyUI.core.dispatch.context import DispatchContext
    from RH_ComfyUI.core.routing.registry import model_registry

    dispatch = dispatcher_mod.dispatch
    entered = asyncio.Event()
    release = asyncio.Event()

    class _SlowModel(AIGCGenerationBase):
        name = "slow_cancel_model"
        display_name = "Slow"
        modality = TaskType.IMAGE
        card = ModelCard(description="test")
        point_cost = 1
        max_concurrency = 1

        def input_schema(self) -> dict[str, PortSpec]:
            return {"prompt": PortSpec(type=PortType.TEXT, required=True)}

        def channel_bindings(self) -> list[ChannelBinding]:
            return [ChannelBinding(LocalChannel("local_cancel_test"))]

        async def execute_on_channel(
            self, request: GenerationRequest, binding: ChannelBinding, *, on_progress: Optional[Any] = None
        ) -> NodeOutput:
            entered.set()
            await release.wait()
            return NodeOutput(status="ok", output_type="image", data=b"x", mime_type="image/png")

    class _Policy(BillingPolicy):
        def __init__(self) -> None:
            self.refunded_count = 0

        async def reserve(self, ctx: BillingContext, cost: int) -> BillingReservation:
            return BillingReservation(cost=cost, context=ctx)

        async def refund(self, reservation: BillingReservation) -> None:
            reservation.refunded = True
            self.refunded_count += 1

    model = _SlowModel()
    model_registry.register(model)
    try:
        monkeypatch.setattr(recorder_mod, "begin_dispatch", AsyncMock(return_value=99))
        monkeypatch.setattr(recorder_mod, "record_dispatch", AsyncMock())
        monkeypatch.setattr(dispatcher_mod, "_resolve_timeout", lambda: 0.0)

        policy1 = _Policy()
        policy2 = _Policy()
        req1 = GenerationRequest(task_type=TaskType.IMAGE, prompt="hi", model="slow_cancel_model")
        req1.trace_id = "dispatch-running-trace"
        ctx1 = DispatchContext(
            billing=BillingContext(user_id="u1", bot_id="b", entry_point="http"),
            policy=policy1,
            trace_id="dispatch-running-trace",
        )
        req2 = GenerationRequest(task_type=TaskType.IMAGE, prompt="hi2", model="slow_cancel_model")
        req2.trace_id = "dispatch-queued-trace"
        ctx2 = DispatchContext(
            billing=BillingContext(user_id="u2", bot_id="b", entry_point="http"),
            policy=policy2,
            trace_id="dispatch-queued-trace",
        )

        async def _run_and_cancel() -> None:
            # 任务 1 占住唯一槽并进入 execute_on_channel → 不可取消
            t1 = asyncio.create_task(dispatch(req1, ctx1))
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            res1 = await cancel_generation(trace_id="dispatch-running-trace")
            assert res1["found"] is True
            assert res1["ok"] is False
            assert res1["cancelled_local"] is False
            assert not t1.done()

            # 任务 2 卡在并发槽排队(尚未发单) → 允许取消并退款
            t2 = asyncio.create_task(dispatch(req2, ctx2))
            for _ in range(50):
                if get_active_task_registry().get_by_trace("dispatch-queued-trace"):
                    break
                await asyncio.sleep(0.01)
            res2 = await cancel_generation(trace_id="dispatch-queued-trace")
            assert res2["found"] is True
            assert res2["ok"] is True
            assert res2["cancelled_local"] is True
            with pytest.raises(asyncio.CancelledError):
                await t2
            assert policy2.refunded_count == 1

            # 放行任务 1 正常完成，未受取消影响
            release.set()
            done1 = await t1
            assert done1.data == b"x"
            assert policy1.refunded_count == 0

        asyncio.run(_run_and_cancel())
    finally:
        model_registry.unregister(model.name)


def test_seedance_bind_only_remote_when_delete_overridden():
    """no-op delete 的 provider 只落库 id,不挂 cancel_remote。"""
    from RH_ComfyUI.utils.backends.seedance.provider import SeedanceProvider

    class _Noop(SeedanceProvider):
        name = "noop-seedance"

        async def render_create(self, spec, *, model=None):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        def parse_create(self, resp):  # type: ignore[no-untyped-def]
            return ""

        async def get(self, task_id: str):  # type: ignore[no-untyped-def]
            raise NotImplementedError

    async def _run() -> None:
        reg = ActiveTaskRegistry()
        ag = await reg.register(model_name="seedance2", trace_id="t-noop", record_id=1)
        p = _Noop(api_key="k", base_url="https://example.com")
        from unittest.mock import patch

        with patch(
            "RH_ComfyUI.core.dispatch.active_tasks.get_active_task_registry",
            lambda: reg,
        ):
            await p._bind_active_cancel("tid-noop")
        assert ag.vendor_task_id == "tid-noop"
        assert ag.cancel_remote is None
        assert p.supports_remote_cancel() is False

    asyncio.run(_run())


def _make_finalize_session_factory(
    *,
    row: object,
    update_rowcount: int = 1,
    updates: list | None = None,
):
    """构造 async_maker 替身:select 返回 row,Update 记 values 并返回 rowcount。

    按 stmt 类型区分(两阶段 finalize 会开第二个 session 只跑 UPDATE)。
    """

    class _SelectResult:
        def scalar_one_or_none(self):
            return row

    class _UpdateResult:
        def __init__(self, n: int):
            self.rowcount = n

    def _is_update(stmt: object) -> bool:
        try:
            from sqlalchemy.sql.dml import Update as SAUpdate

            if isinstance(stmt, SAUpdate):
                return True
        except Exception:  # noqa: BLE001
            pass
        return type(stmt).__name__ == "Update"

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def execute(self, stmt):
            if _is_update(stmt):
                if updates is not None:
                    try:
                        updates.append(dict(stmt.compile().params))
                    except Exception:  # noqa: BLE001
                        updates.append({"raw": str(stmt)})
                return _UpdateResult(update_rowcount)
            return _SelectResult()

        async def commit(self):
            return None

    class _Maker:
        def __call__(self):
            return _Session()

    return _Maker()


def test_resume_finalize_refunds_points(monkeypatch):
    """resume 失败:running + 非 http → 先 CAS 终态,钱包成功后再 mark refunded。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    refund_calls: list[dict] = []
    updates: list = []

    class _Row:
        status = "running"
        refunded = False
        point_cost = 12
        user_id = "u1"
        bot_id = "bot"
        entry_point = "command"

    async def fake_refund(user_id, bot_id, amount, *, vip_tier=None, reason=""):
        # 钱包调用时终态 UPDATE 应已发生,且尚未写 refunded=True
        assert updates, "退款前应已 CAS 终态"
        assert not any(u.get("refunded") is True for u in updates if isinstance(u, dict))
        refund_calls.append({"user_id": user_id, "bot_id": bot_id, "amount": amount, "reason": reason})
        return {"available": 1}

    monkeypatch.setattr(
        "RH_ComfyUI.core.billing.points_api.refund_points",
        fake_refund,
    )
    monkeypatch.setattr(
        "gsuid_core.utils.database.base_models.async_maker",
        _make_finalize_session_factory(row=_Row(), updates=updates),
    )

    asyncio.run(resume_mod._finalize_record(11, status="failed", error="x", elapsed_ms=1))
    assert len(refund_calls) == 1
    assert refund_calls[0]["amount"] == 12
    assert refund_calls[0]["user_id"] == "u1"
    assert len(updates) >= 2, "应有终态 UPDATE + refunded UPDATE"
    assert any(u.get("refunded") is True for u in updates if isinstance(u, dict))


def test_resume_finalize_skips_non_running(monkeypatch):
    """已终态行:不覆盖、不退款。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    refund_calls: list[dict] = []
    updates: list = []

    class _Row:
        status = "ok"
        refunded = False
        point_cost = 12
        user_id = "u1"
        bot_id = "bot"
        entry_point = "command"

    async def fake_refund(*a, **k):
        refund_calls.append({})
        return {}

    monkeypatch.setattr(
        "RH_ComfyUI.core.billing.points_api.refund_points",
        fake_refund,
    )
    monkeypatch.setattr(
        "gsuid_core.utils.database.base_models.async_maker",
        _make_finalize_session_factory(row=_Row(), updates=updates),
    )
    asyncio.run(resume_mod._finalize_record(11, status="failed", error="x"))
    assert refund_calls == []
    assert updates == []


def test_resume_finalize_http_no_rhbind_refund(monkeypatch):
    """entry_point=http(ExternalPrepaid):只写终态,不退 RHBind。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    refund_calls: list[dict] = []
    updates: list = []

    class _Row:
        status = "running"
        refunded = False
        point_cost = 12
        user_id = "u1"
        bot_id = "bot"
        entry_point = "http"

    async def fake_refund(*a, **k):
        refund_calls.append({})
        return {}

    monkeypatch.setattr(
        "RH_ComfyUI.core.billing.points_api.refund_points",
        fake_refund,
    )
    monkeypatch.setattr(
        "gsuid_core.utils.database.base_models.async_maker",
        _make_finalize_session_factory(row=_Row(), updates=updates),
    )
    asyncio.run(resume_mod._finalize_record(11, status="failed", error="x"))
    assert refund_calls == []
    assert len(updates) == 1


def test_resume_finalize_claim_miss_no_refund(monkeypatch):
    """条件 UPDATE rowcount=0(并发已抢占):不退款。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    refund_calls: list[dict] = []

    class _Row:
        status = "running"
        refunded = False
        point_cost = 12
        user_id = "u1"
        bot_id = "bot"
        entry_point = "command"

    async def fake_refund(*a, **k):
        refund_calls.append({})
        return {}

    monkeypatch.setattr(
        "RH_ComfyUI.core.billing.points_api.refund_points",
        fake_refund,
    )
    monkeypatch.setattr(
        "gsuid_core.utils.database.base_models.async_maker",
        _make_finalize_session_factory(row=_Row(), update_rowcount=0),
    )
    asyncio.run(resume_mod._finalize_record(11, status="failed", error="x"))
    assert refund_calls == []


def test_resume_finalize_refund_fail_does_not_mark_refunded(monkeypatch):
    """钱包退款失败:已写终态但不得标 refunded=True。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    updates: list = []

    class _Row:
        status = "running"
        refunded = False
        point_cost = 12
        user_id = "u1"
        bot_id = "bot"
        entry_point = "command"

    async def boom_refund(*a, **k):
        raise RuntimeError("wallet down")

    monkeypatch.setattr(
        "RH_ComfyUI.core.billing.points_api.refund_points",
        boom_refund,
    )
    monkeypatch.setattr(
        "gsuid_core.utils.database.base_models.async_maker",
        _make_finalize_session_factory(row=_Row(), updates=updates),
    )
    asyncio.run(resume_mod._finalize_record(11, status="failed", error="x"))
    assert updates, "应已写终态"
    assert not any(u.get("refunded") is True for u in updates if isinstance(u, dict))


def test_resume_seedance_cancelled_raises_resume_cancelled(monkeypatch):
    """上游 CANCELLED → ResumeCancelledError(由 resume_poll 记 status=cancelled)。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod
    from RH_ComfyUI.utils.backends.seedance.provider import NormalizedStatus

    class _Task:
        status = NormalizedStatus.CANCELLED
        error = None
        raw = {"status": "cancelled"}
        video_url = None
        last_frame_url = None
        usage = {}
        id = "t1"

    class _Provider:
        api_key = "k"

        async def poll_until_done(self, *a, **k):
            return _Task()

    monkeypatch.setattr(
        resume_mod,
        "_resolve_seedance_channel",
        lambda channel, model: (object(), "ark"),
    )
    monkeypatch.setattr(
        resume_mod,
        "_provider_from_channel",
        lambda ch, ch_name: _Provider(),
    )

    async def _run():
        try:
            await resume_mod._resume_seedance(
                vendor_task_id="t1",
                channel="ark",
                model="seedance2",
                on_progress=None,
            )
            raise AssertionError("should raise")
        except resume_mod.ResumeCancelledError as e:
            assert "取消" in str(e)

    asyncio.run(_run())


def test_resume_poll_upstream_cancelled_finalizes_cancelled(monkeypatch):
    """resume_poll 捕获 ResumeCancelledError → finalize status=cancelled。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    finals: list[dict] = []

    async def fake_finalize(record_id, *, status, error="", elapsed_ms=0):
        finals.append({"record_id": record_id, "status": status, "error": error})

    async def boom(**kwargs):
        raise resume_mod.ResumeCancelledError("upstream cancelled")

    monkeypatch.setattr(resume_mod, "_finalize_record", fake_finalize)
    monkeypatch.setattr(resume_mod, "_infer_backend", lambda **k: "seedance")
    monkeypatch.setattr(resume_mod, "_kind_for_model", lambda m, b: "video")
    monkeypatch.setattr(resume_mod, "_resume_seedance_with_cancel", boom)

    async def _run():
        try:
            await resume_mod.resume_poll(
                model="seedance2",
                vendor_task_id="t1",
                channel="ark",
                record_id=99,
            )
            raise AssertionError("should raise")
        except resume_mod.ResumeCancelledError:
            pass

    asyncio.run(_run())
    assert finals == [
        {
            "record_id": 99,
            "status": "cancelled",
            "error": "upstream cancelled",
        }
    ]


def test_serialize_extra_params_keeps_vendor_keys_when_oversized():
    """extra_params 超长时不得截出非法 JSON,且 vendor_task_id 必保留。"""
    import json

    from RH_ComfyUI.core.dispatch.active_tasks import _serialize_extra_params_keeping_vendor

    bulky = {"vendor_task_id": "old", "blob": "x" * 3000, "other": {"a": 1}}
    out = _serialize_extra_params_keeping_vendor(
        bulky,
        vendor_task_id="cgt-keep-me",
        channel_name="ark",
    )
    parsed = json.loads(out)
    assert parsed["vendor_task_id"] == "cgt-keep-me"
    assert parsed.get("vendor_channel") == "ark"
    assert len(out) <= 2048


def test_resume_not_supported_does_not_invent_failure_or_refund(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少引用只代表无法查询，不能据此把旧订单失败并退费。"""
    from RH_ComfyUI.core.dispatch import resume as resume_mod

    calls: list[dict] = []

    async def _fake_finalize(record_id, *, status, error="", elapsed_ms=0):
        calls.append(
            {
                "record_id": record_id,
                "status": status,
                "error": error,
                "elapsed_ms": elapsed_ms,
            }
        )

    monkeypatch.setattr(resume_mod, "_finalize_record", _fake_finalize)

    async def _run() -> None:
        with pytest.raises(resume_mod.ResumeNotSupportedError):
            await resume_mod.resume_poll(
                model="seedance2",
                vendor_task_id="",
                record_id=99,
            )

    asyncio.run(_run())
    assert calls == []


@pytest.mark.parametrize("failure_kind", ["network", "artifact", "unsupported"])
def test_resume_uncertain_does_not_finalize_a_record(monkeypatch: pytest.MonkeyPatch, failure_kind: str) -> None:
    import httpx

    from RH_ComfyUI.api import GenerationResult
    from RH_ComfyUI.core.dispatch import resume as resume_mod
    from RH_ComfyUI.utils.core.types import ProgressCallback

    finals: list[tuple[int | None, str]] = []

    async def capture(
        record_id: int | None,
        *,
        status: str,
        error: str = "",
        elapsed_ms: int = 0,
        actual_cost: int | None = None,
    ) -> None:
        finals.append((record_id, status))

    async def fail(
        *,
        vendor_task_id: str,
        channel: str,
        model: str,
        on_progress: ProgressCallback | None,
        trace_id: str,
        record_id: int | None,
    ) -> GenerationResult:
        if failure_kind == "network":
            raise httpx.ReadError("query response lost")
        if failure_kind == "artifact":
            raise resume_mod.ResumeFailedError("provider succeeded but artifact unavailable")
        raise resume_mod.ResumeNotSupportedError("query channel unavailable")

    monkeypatch.setattr(resume_mod, "_finalize_record", capture)
    monkeypatch.setattr(resume_mod, "_resume_seedance_with_cancel", fail)

    async def run() -> None:
        with pytest.raises((resume_mod.ResumeFailedError, resume_mod.ResumeNotSupportedError)):
            await resume_mod.resume_poll(
                model="seedance2.5",
                vendor_task_id="synthetic-reference",
                channel="synthetic-channel",
                backend="seedance",
                kind="video",
                record_id=99,
            )

    asyncio.run(run())
    assert finals == []


@pytest.mark.parametrize("family", ["seedance", "happyhorse"])
@pytest.mark.parametrize("outcome", ["failed", "cancelled", "network", "artifact", "expired"])
def test_real_provider_poll_preserves_confirmed_and_uncertain_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    family: str,
) -> None:
    import httpx

    from RH_ComfyUI.core.dispatch import resume as resume_mod
    from RH_ComfyUI.utils.backends.seedance.spec import VideoGenSpec
    from RH_ComfyUI.utils.backends.seedance.provider import NormalizedTask, NormalizedStatus, SeedanceProvider
    from RH_ComfyUI.utils.backends.happyhorse.provider import HappyHorseProvider

    class FixtureProvider(SeedanceProvider):
        name = "isolated-resume-fixture"
        poll_interval = 0.01
        # network 场景下真实容忍窗是 600s;压到一次退避即放弃
        poll_error_window_s = 0.05

        async def render_create(
            self, spec: VideoGenSpec, *, model: Optional[str]
        ) -> tuple[str, str, dict[str, str], dict[str, Any]]:
            raise AssertionError("resume must never create")

        def parse_create(self, resp_json: dict[str, Any]) -> str:
            raise AssertionError("resume must never create")

        async def get(self, task_id: str) -> NormalizedTask:
            assert task_id == "synthetic-vendor-reference"
            if outcome == "network":
                raise httpx.ReadError("synthetic query failure")
            return NormalizedTask(
                id=task_id,
                status=NormalizedStatus.SUCCEEDED if outcome == "artifact" else NormalizedStatus(outcome),
                error="synthetic confirmed status",
            )

    provider = FixtureProvider(api_key="synthetic-not-a-real-key")
    if family == "happyhorse":
        from types import MethodType

        provider.poll_until_done = MethodType(HappyHorseProvider.poll_until_done, provider)
    monkeypatch.setattr(resume_mod, "_resolve_seedance_channel", lambda channel, model: (provider, "fixture"))
    monkeypatch.setattr(resume_mod, "_provider_from_channel", lambda channel, name: provider)
    final_statuses: list[str] = []

    async def capture(
        record_id: Optional[int],
        *,
        status: str,
        error: str = "",
        elapsed_ms: int = 0,
        actual_cost: Optional[int] = None,
    ) -> None:
        final_statuses.append(status)

    monkeypatch.setattr(resume_mod, "_finalize_record", capture)

    async def run() -> None:
        with pytest.raises(resume_mod.ResumeFailedError) as failure:
            await resume_mod.resume_poll(
                model="seedance2.5",
                vendor_task_id="synthetic-vendor-reference",
                channel="fixture",
                backend="seedance",
                kind="video",
            )
        assert failure.value.definitive is (outcome in ("failed", "cancelled"))
        assert final_statuses == (
            ["cancelled" if outcome == "cancelled" else "failed"] if outcome in ("failed", "cancelled") else []
        )

    asyncio.run(run())


def test_gateway_task_failed_is_definitive_resume_error() -> None:
    import sys
    import types

    class GatewayUnifiedError(RuntimeError):
        def __init__(
            self,
            message: str,
            *,
            code: str = "",
            retryable: bool = False,
            user_message: str | None = None,
        ) -> None:
            super().__init__(message)
            self.code = code
            self.retryable = retryable
            self.user_message = message if user_message is None else user_message

    # resume 按模块名认已加载的网关异常,单测不硬导入宿主插件。
    module_name = "_rh_gateway_fixture.seedance_gateway.unified"
    module = types.ModuleType(module_name)
    setattr(module, "GatewayUnifiedError", GatewayUnifiedError)
    sys.modules[module_name] = module
    try:
        from RH_ComfyUI.core.dispatch.resume import provider_terminal_error

        failed = GatewayUnifiedError(
            "Invalid value: 'webp'",
            code="TASK_FAILED",
            retryable=True,
            user_message="Invalid value: 'webp'",
        )
        terminal = provider_terminal_error(failed)
        assert terminal is not None and terminal.definitive is True
        assert str(terminal) == "Invalid value: 'webp'"
        network = GatewayUnifiedError("poll down", code="POLL_NETWORK_ERROR", retryable=False)
        assert provider_terminal_error(network) is None
    finally:
        del sys.modules[module_name]


def test_best_effort_skips_when_remote_already_attempted():
    """cancel_generation 已尝试上游后,CancelledError 兜底不再二次 DELETE。"""

    async def _run() -> None:
        reg = get_active_task_registry()
        # 清空可能残留
        for ag in list(reg._by_trace.values()):
            await reg.unregister(ag)

        async def _worker() -> None:
            await asyncio.sleep(60)

        task = asyncio.create_task(_worker())
        ag = await reg.register(
            model_name="seedance2",
            trace_id="trace-double-del",
            task=task,
        )
        remote = AsyncMock()
        await reg.bind_vendor_cancel(
            vendor_task_id="cgt-dd",
            cancel_remote=remote,
            channel_name="ark",
            ag=ag,
        )
        # 模拟 cancel_generation 已 remote
        ag.remote_cancel_attempted = True
        from RH_ComfyUI.core.dispatch.active_tasks import remote_cancel_already_attempted

        # current() 绑定在 worker 任务上,不在本协程;直接断言 flag + 函数语义
        assert ag.remote_cancel_attempted is True
        # 把 current task 指到 ag 的 task,再在该 task 内检查
        checked: list[bool] = []

        async def _inside() -> None:
            # re-register local map for this task
            await reg.unregister(ag)
            ag.task = asyncio.current_task()
            await reg.register(
                model_name="seedance2",
                trace_id="trace-double-del-2",
                task=ag.task,
            )
            cur = reg.current()
            assert cur is not None
            cur.remote_cancel_attempted = True
            checked.append(remote_cancel_already_attempted())

        await _inside()
        assert checked == [True]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())


def test_rh_app_cannot_cancel_only_resume():
    """rh_app:落库 task_id 供 resume;cancel_generation 一律拒绝。"""

    async def _run() -> None:
        reg = ActiveTaskRegistry()
        ag = await reg.register(
            model_name="anima",
            trace_id="rh-t",
            record_id=3,
            allow_cancel=False,
        )
        await reg.bind_vendor_task(
            vendor_task_id="rh-task-1",
            channel_name="rh_app",
            cancel_remote=None,
            ag=ag,
        )
        assert ag.vendor_task_id == "rh-task-1"
        assert ag.cancel_remote is None
        assert ag.allow_cancel is False

        task = asyncio.create_task(asyncio.sleep(30))
        ag.task = task
        out = await reg.cancel(trace_id="rh-t")
        assert out["found"] is True
        assert out["ok"] is False
        assert out["cancelled_local"] is False
        assert out["cancelled_remote"] is False
        assert "无法取消" in out["message"]
        # 任务仍在跑
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())


def test_mark_last_failed_refunded_accepts_cancelled():
    """cancelled 终态也可 mark refunded(PointsBillingPolicy post_refund)。"""
    from sqlmodel import col, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from RH_ComfyUI.utils.database.models import RHComfyuiTaskRecord

    async def _run() -> None:
        engine = create_async_engine("sqlite+aiosqlite://", connect_args={"check_same_thread": False})
        async with engine.begin() as conn:
            await conn.run_sync(RHComfyuiTaskRecord.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as session:
            session.add(
                RHComfyuiTaskRecord(
                    user_id="u1",
                    bot_id="fixture",
                    task_type="image",
                    task_name="gpt-image-2.6-flare",
                    status="cancelled",
                    refunded=False,
                )
            )
            await session.commit()
            inner: Callable[..., Awaitable[bool]] = inspect.unwrap(RHComfyuiTaskRecord.mark_last_failed_refunded)
            ok = await inner(
                RHComfyuiTaskRecord,
                session,
                user_id="u1",
                bot_id="fixture",
                task_name="gpt-image-2.6-flare",
            )
            assert ok is True
            stmt = select(RHComfyuiTaskRecord).where(col(RHComfyuiTaskRecord.user_id) == "u1")
            row = (await session.execute(stmt)).scalar_one()
            assert row.refunded is True
        await engine.dispose()

    asyncio.run(_run())


def test_mark_host_wallet_refunded_running_to_cancelled():
    """宿主 cancel:running + trace → cancelled + refunded。"""
    from RH_ComfyUI.utils.database.models import RHComfyuiTaskRecord

    class _Row:
        status = "running"
        refunded = False

    row = _Row()

    class _Result:
        def scalar_one_or_none(self):
            return row

    class _Sess:
        async def execute(self, stmt):
            return _Result()

        def add(self, r):
            pass

    # with_session 包装:unwrap 出原函数手动注入 session
    inner: Callable[..., Awaitable[bool]] = inspect.unwrap(RHComfyuiTaskRecord.mark_host_wallet_refunded)
    ok = asyncio.run(
        inner(
            RHComfyuiTaskRecord,
            _Sess(),
            trace_id="job-1",
            record_id=None,
            terminal_status="cancelled",
        )
    )
    assert ok is True
    assert row.status == "cancelled"
    assert row.refunded is True


def test_child_task_sees_parent_registration():
    """3.10/3.11 wait_for 的子 Task 不在 _local 里，仍要找到登记。"""

    async def _run() -> None:
        reg = ActiveTaskRegistry()
        ag = await reg.register(model_name="seedance2", trace_id="child-sees", record_id=8)
        seen: list[int | None] = []

        async def _child() -> None:
            current = reg.current()
            seen.append(None if current is None else current.record_id)

        await asyncio.create_task(_child())
        assert seen == [8]
        await reg.unregister(ag)

    asyncio.run(_run())


def test_bind_without_registration_raises_when_record_required():
    from RH_ComfyUI.core.base.errors import VendorTaskNotDurable
    from RH_ComfyUI.core.dispatch.vendor_gate import task_record_required_scope

    async def _run() -> None:
        reg = ActiveTaskRegistry()

        async def _child() -> None:
            await reg.bind_vendor_task(vendor_task_id="cgt-orphan", channel_name="ark")

        with task_record_required_scope(True), pytest.raises(VendorTaskNotDurable):
            await asyncio.create_task(_child())

    asyncio.run(_run())


def test_seedance_bind_reraises_vendor_task_not_durable(monkeypatch):
    from RH_ComfyUI.core.dispatch import active_tasks
    from RH_ComfyUI.core.base.errors import VendorTaskNotDurable
    from RH_ComfyUI.utils.backends.seedance.spec import VideoGenSpec
    from RH_ComfyUI.utils.backends.seedance.provider import NormalizedTask, NormalizedStatus, SeedanceProvider

    class _Provider(SeedanceProvider):
        name = "ark"

        async def render_create(
            self,
            spec: VideoGenSpec,
            *,
            model: str | None,
        ) -> tuple[str, str, dict[str, str], dict[str, Any]]:
            return ("POST", "http://example", {}, {})

        def parse_create(self, resp_json: dict[str, Any]) -> str:
            return ""

        async def get(self, task_id: str) -> NormalizedTask:
            return NormalizedTask(id=task_id, status=NormalizedStatus.RUNNING)

    class _Reg:
        async def bind_vendor_task(self, **kwargs: object) -> None:
            raise VendorTaskNotDurable("nope", record_id=1, vendor_task_id="cgt-1", channel="ark")

    monkeypatch.setattr(active_tasks, "get_active_task_registry", lambda: _Reg())
    with pytest.raises(VendorTaskNotDurable):
        asyncio.run(_Provider()._bind_active_cancel("cgt-1"))


def test_all_channels_failed_user_message_omits_unattempted_suffix():
    from RH_ComfyUI.core.base.errors import AllChannelsFailedError

    err = AllChannelsFailedError(
        "内容未通过安全审核",
        skipped_notes=["gw: 通道限流"],
    )
    assert err.user_message == "内容未通过安全审核"
    assert "备用通道未尝试" not in err.user_message


def test_provider_terminal_error_recognizes_definitive_failures():
    from RH_ComfyUI.core import ChannelError
    from RH_ComfyUI.core.base.errors import AllChannelsFailedError
    from RH_ComfyUI.core.dispatch.resume import ResumeFailedError, provider_terminal_error
    from RH_ComfyUI.core.channels.failure import Phase, FailureKind
    from RH_ComfyUI.utils.backends.seedance.provider import SeedanceProviderError

    # Gemini PROHIBITED_CONTENT inside AllChannelsFailedError -> definitive
    gemini_err = ChannelError(
        "blocked",
        channel="gemini",
        code="PROHIBITED_CONTENT",
        user_message="Gemini finish_reason=PROHIBITED_CONTENT",
        kind=FailureKind.INVALID_REQUEST,
        phase=Phase.ACCEPTED,
    )
    wrapped = AllChannelsFailedError("Gemini finish_reason=PROHIBITED_CONTENT", cause=gemini_err)
    term = provider_terminal_error(wrapped)
    assert isinstance(term, ResumeFailedError)

    # Seedance 400 REJECTED -> definitive; ACCEPTED poll 404 -> transient (None)
    from RH_ComfyUI.core.channels.failure import Phase, FailureKind

    sd_400 = SeedanceProviderError(
        "bad arg",
        code="HTTP_ERROR",
        http_status=400,
        phase=Phase.REJECTED,
        user_message="请求参数无效",
    )
    assert isinstance(provider_terminal_error(sd_400), ResumeFailedError)

    sd_poll_404 = SeedanceProviderError(
        "not found on poll",
        code="HTTP_ERROR",
        http_status=404,
        phase=Phase.ACCEPTED,
        kind=FailureKind.PROVIDER_FAULT,
        user_message="404",
    )
    assert provider_terminal_error(sd_poll_404) is None

    # External structured error (no plugin coupling) with INVALID_REQUEST or REJECTED 4xx -> definitive
    class _ExternalErr(RuntimeError):
        def __init__(
            self,
            *,
            code: str,
            user_message: str,
            kind: FailureKind | None,
            phase: Phase | None,
            http_status: int | None,
        ) -> None:
            super().__init__(user_message)
            self.code = code
            self.user_message = user_message
            self.kind = kind
            self.phase = phase
            self.http_status = http_status

    ext_400 = _ExternalErr(
        code="BAD_REQ",
        user_message="参数不符合要求",
        kind=FailureKind.INVALID_REQUEST,
        phase=Phase.REJECTED,
        http_status=400,
    )
    assert isinstance(provider_terminal_error(ext_400), ResumeFailedError)

    # Seedance 503 HTTP_ERROR -> transient (None)
    sd_503 = SeedanceProviderError("busy", code="HTTP_ERROR", http_status=503, user_message="busy")
    assert provider_terminal_error(sd_503) is None
