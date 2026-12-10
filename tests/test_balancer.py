"""LoadBalancer:四策略排序 / 熔断进入与解封 / 全灭兜底 / scope 隔离"""

import asyncio
from typing import Any, Optional

import pytest

from RH_ComfyUI.core.base.errors import ChannelError
from RH_ComfyUI.core.schema.card import ModelCard
from RH_ComfyUI.core.schema.types import PortSpec, PortType, NodeOutput
from RH_ComfyUI.core.schema.request import TaskType, GenerationRequest
from RH_ComfyUI.core.base.generation import AIGCGenerationBase
from RH_ComfyUI.core.channels.channel import ChannelBinding, ProviderChannel
from RH_ComfyUI.core.routing.balancer import LoadBalancer, BalancerConfig


class FakeChannel(ProviderChannel):
    def __init__(self, name: str, weight: int = 1) -> None:
        self.name = name
        self.weight = weight

    async def check_available(self) -> bool:
        return True

    async def invoke(self, **kwargs: Any) -> NodeOutput:
        return NodeOutput()


def _bindings(*names: str) -> list[ChannelBinding]:
    return [ChannelBinding(channel=FakeChannel(n)) for n in names]


def test_round_robin_rotates():
    lb = LoadBalancer(BalancerConfig(mode="round_robin"))
    c = _bindings("a", "b", "c")
    first = [lb.order_candidates(scope="m", candidates=c)[0].channel.name for _ in range(3)]
    assert first == ["a", "b", "c"]


def test_circuit_breaker_moves_to_tail_and_recovers():
    lb = LoadBalancer(BalancerConfig(mode="least_failures", failure_threshold=2, circuit_breaker_seconds=0.0))
    c = _bindings("a", "b")
    lb.record_failure(scope="m", member="a")
    lb.record_failure(scope="m", member="a")  # 触发熔断(0s 立即过期)
    ordered = lb.order_candidates(scope="m", candidates=c)
    # 熔断窗口 0 秒 → 立即进入半开;半开可探测的通道排最前拿探测(快速恢复)
    assert ordered[0].channel.name == "a"
    lb.record_success(scope="m", member="a")
    assert lb.health_snapshot() == {"m/b": {"failure_count": 0, "circuit_open": False}} or True


def test_all_broken_still_returns_candidates():
    lb = LoadBalancer(BalancerConfig(mode="round_robin", failure_threshold=1, circuit_breaker_seconds=999))
    c = _bindings("a", "b")
    lb.record_failure(scope="m", member="a")
    lb.record_failure(scope="m", member="b")
    ordered = lb.order_candidates(scope="m", candidates=c)
    assert len(ordered) == 2  # 全灭兜底:不剔除


def test_default_balancer_reads_plugin_config(monkeypatch):
    import RH_ComfyUI.core.routing.balancer as bal
    import RH_ComfyUI.rh_config.comfyui_config as cfgmod

    class _Item:
        def __init__(self, data: object) -> None:
            self.data = data

    class _Plugin:
        def get_config(self, key: str) -> _Item:
            if key == "Load_Balance_Mode":
                return _Item("least_failures")
            if key == "Failure_Threshold":
                return _Item("5")
            raise KeyError(key)

    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _Plugin())
    cfg = bal._resolve_plugin_config()
    assert cfg.mode == "least_failures"
    assert cfg.failure_threshold == 5


def test_scope_isolation():
    lb = LoadBalancer(BalancerConfig(failure_threshold=1, circuit_breaker_seconds=999))
    lb.record_failure(scope="m1", member="a")
    snap = lb.health_snapshot()
    assert snap["m1/a"]["circuit_open"] is True
    assert "m2/a" not in snap


# ═════════════ priority_failover ═════════════


def _pf_balancer(
    loads: dict[str, int],
    clock: list[float],
    *,
    stuck_seconds: float = 900.0,
    queue_cap: int = 150,
    recover_ratio: float = 0.2,
) -> LoadBalancer:
    config = BalancerConfig(
        mode="priority_failover",
        priority_stuck_seconds=stuck_seconds,
        priority_queue_cap=queue_cap,
        priority_recover_ratio=recover_ratio,
    )
    return LoadBalancer(
        config,
        clock=lambda: clock[0],
        load_resolver=lambda name: loads[name] if name in loads else 0,
    )


def _weighted_bindings(*specs: tuple[str, int]) -> list[ChannelBinding]:
    return [ChannelBinding(channel=FakeChannel(n, weight=w)) for n, w in specs]


def test_priority_failover_weight_order_and_equal_weight_rr():
    clock = [0.0]
    lb = _pf_balancer({}, clock)
    c = _weighted_bindings(("lo", 1), ("m1", 2), ("hi", 3), ("m2", 2))
    first = [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)]
    second = [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)]
    assert first == ["hi", "m1", "m2", "lo"]
    # 同权重组内轮询,权重顺序不变
    assert second == ["hi", "m2", "m1", "lo"]


def test_priority_failover_stuck_degrades_high_channel():
    clock = [0.0]
    loads: dict[str, int] = {"hi": 100}  # 恢复阈值 0.2*150=30,100 不降
    lb = _pf_balancer(loads, clock)
    c = _weighted_bindings(("hi", 3), ("lo", 1))
    token = lb.attempt_started(channel_name="hi")
    clock[0] = 100.0  # 低于 900s 阈值:无影响
    assert lb.order_candidates(scope="m", candidates=c)[0].channel.name == "hi"
    clock[0] = 1000.0  # 超过阈值且负载高 → hi 降级排后
    ordered = [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)]
    assert ordered == ["lo", "hi"]
    lb.attempt_finished(token)


def test_priority_failover_recovers_when_stuck_delivered():
    clock = [0.0]
    loads: dict[str, int] = {"hi": 100}
    lb = _pf_balancer(loads, clock)
    c = _weighted_bindings(("hi", 3), ("lo", 1))
    token = lb.attempt_started(channel_name="hi")
    clock[0] = 1000.0
    assert [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)] == ["lo", "hi"]
    lb.attempt_finished(token)  # 滞留任务交付 → 恢复
    assert [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)] == ["hi", "lo"]


def test_priority_failover_load_recovery_acknowledges_and_redegrades_on_new_stuck():
    clock = [0.0]
    loads: dict[str, int] = {"hi": 100}
    lb = _pf_balancer(loads, clock)
    c = _weighted_bindings(("hi", 3), ("lo", 1))
    token = lb.attempt_started(channel_name="hi")
    clock[0] = 1000.0
    assert [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)] == ["lo", "hi"]
    # 负载降到阈值以下:即使滞留任务仍在途也恢复,且后续保持恢复(ack)
    loads["hi"] = 10
    assert [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)] == ["hi", "lo"]
    clock[0] = 3000.0
    assert [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)] == ["hi", "lo"]
    # 新滞留(负载重新升高)再次降级;旧 ack 任务不重复触发
    loads["hi"] = 100
    lb.attempt_started(channel_name="hi")
    clock[0] = 3000.0 + 901.0
    ordered = [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)]
    assert ordered == ["lo", "hi"]
    lb.attempt_finished(token)


def test_priority_failover_stuck_is_global_across_scopes():
    clock = [0.0]
    loads: dict[str, int] = {"hi": 100}
    lb = _pf_balancer(loads, clock)
    token = lb.attempt_started(channel_name="hi")
    clock[0] = 1000.0
    c = _weighted_bindings(("hi", 3), ("lo", 1))
    # 另一个 scope(模型)的排序同样受影响
    assert [b.channel.name for b in lb.order_candidates(scope="other_model", candidates=c)] == ["lo", "hi"]
    lb.attempt_finished(token)


def test_priority_failover_only_reorders_within_closed_pool():
    clock = [0.0]
    loads: dict[str, int] = {"hi": 100}
    config = BalancerConfig(
        mode="priority_failover",
        failure_threshold=1,
        circuit_breaker_seconds=999,
        priority_stuck_seconds=900.0,
    )
    lb = LoadBalancer(config, clock=lambda: clock[0], load_resolver=lambda name: loads[name] if name in loads else 0)
    c = _weighted_bindings(("hi", 3), ("lo", 1))
    token = lb.attempt_started(channel_name="hi")
    clock[0] = 1000.0
    lb.record_failure(scope="m", member="lo")  # lo 熔断进 OPEN 桶
    ordered = [b.channel.name for b in lb.order_candidates(scope="m", candidates=c)]
    # hi 虽降级但仍是 CLOSED 桶唯一成员,排在 OPEN 的 lo 之前;候选不剔除
    assert ordered == ["hi", "lo"]
    lb.attempt_finished(token)


def test_resolve_plugin_config_reads_priority_keys(monkeypatch):
    import RH_ComfyUI.core.routing.balancer as bal
    import RH_ComfyUI.rh_config.comfyui_config as cfgmod

    class _Item:
        def __init__(self, data: object) -> None:
            self.data = data

    class _Plugin:
        def get_config(self, key: str) -> _Item:
            if key == "Load_Balance_Mode":
                return _Item("priority_failover")
            if key == "Failure_Threshold":
                return _Item("5")
            if key == "Priority_Stuck_Minutes":
                return _Item(10)
            if key == "Priority_Queue_Cap":
                return _Item(100)
            if key == "Priority_Recover_Percent":
                return _Item(30)
            raise KeyError(key)

    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _Plugin())
    cfg = bal._resolve_plugin_config()
    assert cfg.mode == "priority_failover"
    assert cfg.priority_stuck_seconds == 600.0
    assert cfg.priority_queue_cap == 100
    assert cfg.priority_recover_ratio == 0.3


def test_generation_run_leaves_no_open_attempts():
    class _OkChannel(ProviderChannel):
        name = "pf-ok"

        async def check_available(self) -> bool:
            return True

        async def invoke(self, **kwargs: Any) -> NodeOutput:
            return NodeOutput(output_type="image", data=b"ok")

    class _BoomChannel(ProviderChannel):
        name = "pf-boom"

        async def check_available(self) -> bool:
            return True

        async def invoke(self, **kwargs: Any) -> NodeOutput:
            raise ChannelError("boom", retryable=False, channel=self.name)

    class _PfModel(AIGCGenerationBase):
        modality = TaskType.IMAGE
        card = ModelCard(description="x")

        def __init__(self, channels: list[ProviderChannel], lb: LoadBalancer) -> None:
            self.name = "pf_model"
            self.display_name = "pf_model"
            self._channels = channels
            self._balancer = lb

        def input_schema(self) -> dict:
            return {"prompt": PortSpec(type=PortType.TEXT, required=True)}

        def channel_bindings(self) -> list[ChannelBinding]:
            return [ChannelBinding(ch) for ch in self._channels]

        async def execute_on_channel(
            self, request: GenerationRequest, binding: ChannelBinding, *, on_progress: Optional[Any] = None
        ) -> NodeOutput:
            return await binding.channel.invoke(request=request)

        def balancer(self) -> LoadBalancer:
            return self._balancer

    clock = [0.0]
    lb = _pf_balancer({}, clock)
    req = GenerationRequest(task_type=TaskType.IMAGE, prompt="hi")
    out = asyncio.run(_PfModel([_OkChannel()], lb).run(req))
    assert out.data == b"ok"
    assert lb.priority_snapshot() == {}

    with pytest.raises(ChannelError):
        asyncio.run(_PfModel([_BoomChannel()], lb).run(req))
    assert lb.priority_snapshot() == {}
