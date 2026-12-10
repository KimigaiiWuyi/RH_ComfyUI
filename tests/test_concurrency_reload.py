"""并发闸热更新与两档优先级 — Channel / RH_Channel / (model, channel) 闸

新架构:
  1. 供应商全局闸 key=channel.name,上限 Channel_Concurrency(默认 100)
     例外:runninghub / rh_app / comfyui 归一到共享 key=`rh`,
     上限 RH_Channel_Concurrency(默认 1)——共用同一 RH 账户配额,必须串行化排队
  2. (model, channel) 闸 key=(model.name, channel.name),
     上限 = min(通道基线, model.max_concurrency)
  3. priority<=0 为前台、priority>0 为后台;后台受前台预留槽约束
"""

import asyncio
import importlib
from types import SimpleNamespace
from collections.abc import Callable

import pytest

conc = importlib.import_module("RH_ComfyUI.core.dispatch.concurrency")
cfgmod = importlib.import_module("RH_ComfyUI.rh_config.comfyui_config")


class _FakeCfg:
    """按 key 返回配置值的假 PLUGIN_CONFIG(缺省键返回 None 触发回落)。"""

    def __init__(self, **values) -> None:
        self._values = values

    def get_config(self, key: str):
        return SimpleNamespace(data=self._values.get(key))


def _reset(monkeypatch):
    monkeypatch.setattr(conc, "_channel_semaphores", {})
    monkeypatch.setattr(conc, "_pair_semaphores", {})


def _channel_snapshot(name: str) -> dict[str, int]:
    return conc.channel_load_snapshot([name])[name]


async def _wait_until(predicate: Callable[[], bool], message: str) -> None:
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError(message)


def test_rh_channels_share_low_concurrency_pool(monkeypatch):
    """RH 相关通道共享一把闸,默认 RH_Channel_Concurrency=1;其它供应商走 Channel_Concurrency"""
    _reset(monkeypatch)
    monkeypatch.setattr(
        cfgmod,
        "PLUGIN_CONFIG",
        _FakeCfg(Channel_Concurrency=10, RH_Channel_Concurrency=1),
    )

    rh_app_sem = conc._get_channel_semaphore("rh_app")
    runninghub_sem = conc._get_channel_semaphore("runninghub")
    comfyui_sem = conc._get_channel_semaphore("comfyui")
    ark_sem = conc._get_channel_semaphore("ark")
    gw_sem = conc._get_channel_semaphore("gateway")
    fish_sem = conc._get_channel_semaphore("fishaudio")

    # RH 三通道共享同一并发闸对象,上限 1
    assert rh_app_sem is runninghub_sem is comfyui_sem
    assert rh_app_sem.limit == 1
    # 非 RH 各自独立,上限 10
    assert ark_sem.limit == 10 and gw_sem.limit == 10 and fish_sem.limit == 10
    assert len({id(ark_sem), id(gw_sem), id(fish_sem), id(rh_app_sem)}) == 4
    # 同名 channel 复用
    assert conc._get_channel_semaphore("ark") is ark_sem
    assert conc._get_channel_semaphore("rh_app") is rh_app_sem


def test_channel_gate_hot_reload_and_default(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=10))
    sem1 = conc._get_channel_semaphore("fishaudio")
    assert sem1.limit == 10

    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=20))
    sem2 = conc._get_channel_semaphore("fishaudio")
    assert sem2 is not sem1 and sem2.limit == 20  # 热更新换新闸

    # 缺省/非法配置回落默认 Channel_Concurrency=100;空通道名归入 "unknown"
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg())
    assert conc._get_channel_semaphore("fishaudio").limit == 100
    assert conc._get_channel_semaphore("") is conc._get_channel_semaphore("unknown")

    # RH 缺省回落 RH_Channel_Concurrency=1
    assert conc._get_channel_semaphore("rh_app").limit == 1


def test_rh_shared_slot_queues_second_request(monkeypatch):
    """RH 共享闸=1 时,第 2 个请求排队等待(不报错),跨 rh_app/runninghub 也串行"""
    _reset(monkeypatch)
    monkeypatch.setattr(
        cfgmod,
        "PLUGIN_CONFIG",
        _FakeCfg(Channel_Concurrency=10, RH_Channel_Concurrency=1),
    )

    async def _scenario():
        entered1 = asyncio.Event()
        release1 = asyncio.Event()
        entered2 = asyncio.Event()

        async def _hold_rh_app():
            async with conc.channel_slot("rh_app"):
                entered1.set()
                await release1.wait()

        async def _try_runninghub():
            async with conc.channel_slot("runninghub"):
                entered2.set()

        t1 = asyncio.create_task(_hold_rh_app())
        await entered1.wait()
        assert _channel_snapshot("rh_app")["inflight"] == 1
        assert not conc.channel_has_capacity("rh_app")
        assert not conc.channel_has_capacity("runninghub")  # 共享池,跨通道也满
        assert conc.channel_has_capacity("ark")  # 其它供应商不受影响

        t2 = asyncio.create_task(_try_runninghub())
        # 给若干 tick:t2 应阻塞在并发闸上,不能进入
        await asyncio.sleep(0.05)
        assert not entered2.is_set(), "RH 共享闸满时应排队,不应立刻进入"

        release1.set()
        await asyncio.gather(t1, t2)
        assert entered2.is_set(), "前一任务释放后,排队请求应成功进入"
        assert _channel_snapshot("rh_app")["inflight"] == 0
        assert conc.channel_has_capacity("rh_app")

    asyncio.run(_scenario())


def test_channel_slot_tracks_inflight_and_capacity(monkeypatch):
    """供应商全局闸(channel_slot):2 个并发 task 占用 ark 到满载,计数正确"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=2))

    async def _scenario():
        assert conc.channel_has_capacity("ark")  # 空载

        entered = asyncio.Event()
        release = asyncio.Event()

        async def _hold(name: str):
            async with conc.channel_slot(name):
                entered.set()
                await release.wait()

        t1 = asyncio.create_task(_hold("ark"))
        await entered.wait()
        assert _channel_snapshot("ark")["inflight"] == 1
        assert conc.channel_has_capacity("ark")  # 1/2

        entered.clear()
        t2 = asyncio.create_task(_hold("ark"))
        await entered.wait()
        assert _channel_snapshot("ark")["inflight"] == 2
        assert not conc.channel_has_capacity("ark")  # 2/2 满载
        assert conc.channel_has_capacity("gateway")  # 其他 channel 不受影响

        release.set()
        await asyncio.gather(t1, t2)
        assert _channel_snapshot("ark")["inflight"] == 0
        assert conc.channel_has_capacity("ark")

    asyncio.run(_scenario())


def test_pair_slot_respects_model_max_concurrency(monkeypatch):
    """(model, channel) 闸:上限 = min(通道基线, model.max_concurrency)"""
    _reset(monkeypatch)
    monkeypatch.setattr(
        cfgmod,
        "PLUGIN_CONFIG",
        _FakeCfg(Channel_Concurrency=10, RH_Channel_Concurrency=1),
    )

    # model.max_concurrency=3 → (model, channel) 闸 = min(10, 3) = 3
    model_a = SimpleNamespace(name="seedance10_pro_fast", max_concurrency=3)
    sem_a = conc._get_pair_semaphore(model_a.name, "aifoundation", conc._pair_limit(model_a, "aifoundation"))
    assert sem_a.limit == 3

    # model.max_concurrency=1 → (model, channel) 闸 = 1(本地 ComfyUI 工作流)
    model_b = SimpleNamespace(name="IndexTTS2", max_concurrency=1)
    sem_b = conc._get_pair_semaphore(model_b.name, "comfyui", conc._pair_limit(model_b, "comfyui"))
    assert sem_b.limit == 1

    # model.max_concurrency=0 在非 RH 通道 → 退化为 Channel_Concurrency
    model_c = SimpleNamespace(name="fish_tts", max_concurrency=0)
    sem_c = conc._get_pair_semaphore(model_c.name, "fishaudio", conc._pair_limit(model_c, "fishaudio"))
    assert sem_c.limit == 10

    # model.max_concurrency=0 在 RH 通道 → 退化为 RH_Channel_Concurrency=1
    model_d = SimpleNamespace(name="anima", max_concurrency=0)
    assert conc._pair_limit(model_d, "rh_app") == 1

    # 不同 (model, channel) 组合 → 独立闸
    assert sem_a is not sem_b and sem_b is not sem_c

    # 同一组合再次取 → 复用同一闸
    assert conc._get_pair_semaphore("seedance10_pro_fast", "aifoundation", 3) is sem_a


def test_pair_slot_isolation_per_model_and_channel(monkeypatch):
    """(model_a, ch) 满载不影响 (model_b, ch);(model, ch_a) 满载不影响 (model, ch_b)"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=1))

    async def _scenario():
        # m1+aifoundation 限 1,先占满
        entered_a = asyncio.Event()
        release_a = asyncio.Event()

        async def _hold_pair(model_name, channel_name, entered, release):
            model = SimpleNamespace(name=model_name, max_concurrency=0)
            async with conc.channel_slot_for_model(model, channel_name):
                entered.set()
                await release.wait()

        t_a = asyncio.create_task(_hold_pair("m1", "aifoundation", entered_a, release_a))
        await entered_a.wait()
        pair_gate = conc._pair_semaphores[("m1", "aifoundation")][0]
        assert pair_gate.inflight_total == 1

        # 验证:m2+aifoundation 是独立闸,不应被 m1 阻塞
        entered_b = asyncio.Event()

        async def _try_enter():
            async with conc.channel_slot_for_model(SimpleNamespace(name="m2", max_concurrency=0), "aifoundation"):
                entered_b.set()

        t_b = asyncio.create_task(_try_enter())
        # 给一个 tick 让 t_b 跑起来
        await asyncio.sleep(0.01)
        assert entered_b.is_set(), "m2+aifoundation 应能立即拿到许可(独立于 m1+aifoundation)"

        # 同时:m1 在另一非 RH 通道也是独立 pair 闸
        entered_c = asyncio.Event()

        async def _try_enter_other_ch():
            async with conc.channel_slot_for_model(SimpleNamespace(name="m1", max_concurrency=0), "gateway"):
                entered_c.set()

        t_c = asyncio.create_task(_try_enter_other_ch())
        await asyncio.sleep(0.01)
        assert entered_c.is_set(), "m1+gateway 应能立即拿到许可(独立于 m1+aifoundation)"

        # 释放所有
        release_a.set()
        await asyncio.gather(t_a, t_b, t_c)
        assert pair_gate.inflight_total == 0

    asyncio.run(_scenario())


def test_pair_slot_tracks_inflight_and_capacity(monkeypatch):
    """(model, channel) 闸的 in-flight 计数与配对隔离"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=10))

    async def _scenario():
        model = SimpleNamespace(name="m1", max_concurrency=2)  # pair 闸 = 2
        ch = "fishaudio"

        # inflight 用 channel_has_capacity 检查不了(pair 维度),直接读取 pair 闸计数
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _hold():
            async with conc.channel_slot_for_model(model, ch):
                entered.set()
                await release.wait()

        t1 = asyncio.create_task(_hold())
        await entered.wait()
        pair_gate = conc._pair_semaphores[("m1", ch)][0]
        assert pair_gate.inflight_total == 1

        entered.clear()
        t2 = asyncio.create_task(_hold())
        await entered.wait()
        assert pair_gate.inflight_total == 2  # 2/2 满载

        release.set()
        await asyncio.gather(t1, t2)
        assert pair_gate.inflight_total == 0

    asyncio.run(_scenario())


def test_background_slot_limit_and_capacity_awareness(monkeypatch):
    """后台 priority > 0 受 bg_limit 限制，前台保留槽位仍可用，且 channel_has_capacity 同步感知。"""
    _reset(monkeypatch)
    monkeypatch.setattr(
        cfgmod,
        "PLUGIN_CONFIG",
        _FakeCfg(Channel_Concurrency=3, FG_Reserved_Slots=1),
    )

    async def _scenario():
        entered_bg = asyncio.Event()
        release_bg = asyncio.Event()
        entered_bg3 = asyncio.Event()
        entered_fg = asyncio.Event()

        async def _hold_bg():
            async with conc.channel_slot("ark", priority=10):
                entered_bg.set()
                await release_bg.wait()

        t1 = asyncio.create_task(_hold_bg())
        await entered_bg.wait()
        entered_bg.clear()
        t2 = asyncio.create_task(_hold_bg())
        await entered_bg.wait()

        # limit=3, fg_reserved=1 -> bg_limit=2：后台已满，前台仍有 1 保留槽
        assert not conc.channel_has_capacity("ark", priority=10)
        assert conc.channel_has_capacity("ark", priority=0)
        snap = conc.channel_load_snapshot(["ark"])["ark"]
        assert snap == {"inflight": 2, "limit": 3, "inflight_bg": 2, "bg_limit": 2}

        async def _third_bg():
            async with conc.channel_slot("ark", priority=5):
                entered_bg3.set()

        async def _fg_task():
            async with conc.channel_slot("ark", priority=0):
                entered_fg.set()

        t_bg3 = asyncio.create_task(_third_bg())
        await asyncio.sleep(0.03)
        assert not entered_bg3.is_set(), "后台达到 bg_limit 后应排队等待"

        t_fg = asyncio.create_task(_fg_task())
        await asyncio.wait_for(entered_fg.wait(), timeout=1.0)
        assert not entered_bg3.is_set()

        release_bg.set()
        await asyncio.gather(t1, t2, t_bg3, t_fg)
        assert _channel_snapshot("ark")["inflight"] == 0

    asyncio.run(_scenario())


def test_limit_one_fg_preemption_and_two_tier_fifo(monkeypatch):
    """limit=1 时前台插队至排队后台之前，且前后台各自两档归一、同档内严格 FIFO。"""
    _reset(monkeypatch)
    monkeypatch.setattr(
        cfgmod,
        "PLUGIN_CONFIG",
        _FakeCfg(RH_Channel_Concurrency=1, FG_Reserved_Slots=0),
    )

    async def _scenario():
        order: list[str] = []
        entered_first = asyncio.Event()
        release_first = asyncio.Event()

        async def _hold_first():
            async with conc.channel_slot("rh_app", priority=10):
                entered_first.set()
                await release_first.wait()

        async def _waiter(label: str, prio: int):
            async with conc.channel_slot("rh_app", priority=prio):
                order.append(label)

        t0 = asyncio.create_task(_hold_first())
        await entered_first.wait()
        gate = conc._get_channel_semaphore("rh_app")

        # 后台两档值（10 与 1）应归一到同一后台档并按 FIFO 顺序执行
        t_bg1 = asyncio.create_task(_waiter("bg_10", 10))
        await _wait_until(lambda: len(gate._waiters) >= 1, "bg_10 未进入等待队列")
        t_bg2 = asyncio.create_task(_waiter("bg_1", 1))
        await _wait_until(lambda: len(gate._waiters) >= 2, "bg_1 未进入等待队列")
        # 前台两档值（0 与 -100）应归一到同一前台档并按 FIFO 顺序插队到后台之前
        t_fg1 = asyncio.create_task(_waiter("fg_0", 0))
        await _wait_until(lambda: len(gate._waiters) >= 3, "fg_0 未进入等待队列")
        t_fg2 = asyncio.create_task(_waiter("fg_-100", -100))
        await _wait_until(lambda: len(gate._waiters) >= 4, "fg_-100 未进入等待队列")

        release_first.set()
        await asyncio.gather(t0, t_bg1, t_bg2, t_fg1, t_fg2)
        assert order == ["fg_0", "fg_-100", "bg_10", "bg_1"]

    asyncio.run(_scenario())


def test_cancelled_and_timed_out_waiter_reclaims_permit(monkeypatch):
    """排队中被取消或超时（含已获唤醒瞬间取消）时许可正确回收，不泄漏给后续任务。"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(RH_Channel_Concurrency=1))

    async def _scenario():
        entered1 = asyncio.Event()
        release1 = asyncio.Event()

        async def _hold():
            async with conc.channel_slot("rh_app", priority=0):
                entered1.set()
                await release1.wait()

        t1 = asyncio.create_task(_hold())
        await entered1.wait()

        async def _queued_waiter():
            async with conc.channel_slot("rh_app", priority=10):
                pass

        try:
            await asyncio.wait_for(_queued_waiter(), timeout=0.03)
            raise AssertionError("expected queued waiter to time out")
        except TimeoutError:
            pass

        release1.set()
        await t1
        async with conc.channel_slot("rh_app", priority=0):
            pass
        channel_gate = conc._get_channel_semaphore("rh_app")
        assert channel_gate.inflight_total == 0 and channel_gate.inflight_bg == 0

        # 同步 release 后立刻 cancel，确定性覆盖“已获唤醒但尚未恢复运行”的取消路径。
        gate = conc._PriorityGate(1)
        await gate.acquire(0)
        woke = asyncio.Event()

        async def _racy_waiter():
            await gate.acquire(0)
            woke.set()

        t_race = asyncio.create_task(_racy_waiter())
        await _wait_until(gate.has_active_waiters, "racy waiter 未进入等待队列")
        gate.release(0)
        t_race.cancel()
        results = await asyncio.gather(t_race, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert not woke.is_set()
        assert gate.inflight_total == 0 and gate.inflight_bg == 0

        await asyncio.wait_for(gate.acquire(0), timeout=1.0)
        gate.release(0)

    asyncio.run(_scenario())


def test_hot_reload_preserves_hard_limit_for_inflight_tasks(monkeypatch):
    """热更新 FG_Reserved_Slots 或 Channel_Concurrency 时不丢弃在途闸，严守硬并发上限。"""
    _reset(monkeypatch)
    monkeypatch.setattr(
        cfgmod,
        "PLUGIN_CONFIG",
        _FakeCfg(RH_Channel_Concurrency=1, FG_Reserved_Slots=0),
    )

    async def _scenario():
        entered1 = asyncio.Event()
        release1 = asyncio.Event()
        entered2 = asyncio.Event()

        async def _hold_rh():
            async with conc.channel_slot("rh_app", priority=0):
                entered1.set()
                await release1.wait()

        t1 = asyncio.create_task(_hold_rh())
        await entered1.wait()
        gate_before = conc._get_channel_semaphore("rh_app")

        # 场景 A：limit=1 时把 FG_Reserved_Slots 从 0 改到 1（有效预留仍为 0）
        # 绝不能重建闸放行第 2 个并发任务！
        monkeypatch.setattr(
            cfgmod,
            "PLUGIN_CONFIG",
            _FakeCfg(RH_Channel_Concurrency=1, FG_Reserved_Slots=1),
        )
        assert conc._get_channel_semaphore("rh_app") is gate_before

        async def _second_rh():
            async with conc.channel_slot("rh_app", priority=0):
                entered2.set()

        t2 = asyncio.create_task(_second_rh())
        await _wait_until(
            lambda: entered2.is_set() or gate_before.has_active_waiters(),
            "第 2 个任务未进入并发闸",
        )
        assert not entered2.is_set(), "limit=1 语义未变时热更新不得放行第 2 个并发任务"
        assert gate_before.has_active_waiters()

        # 场景 B：有在途任务时把 RH_Channel_Concurrency 从 1 扩到 2，原地更新并立刻唤醒排队单
        monkeypatch.setattr(
            cfgmod,
            "PLUGIN_CONFIG",
            _FakeCfg(RH_Channel_Concurrency=2, FG_Reserved_Slots=0),
        )
        gate_after = conc._get_channel_semaphore("rh_app")
        assert gate_after is gate_before
        assert gate_after.limit == 2
        await asyncio.wait_for(entered2.wait(), timeout=1.0)

        release1.set()
        await asyncio.gather(t1, t2)
        assert gate_after.inflight_total == 0

    asyncio.run(_scenario())


def test_submit_rejects_non_int_dispatch_priority():
    """submit() 显式校验 dispatch_priority 必须为 int（拒绝 bool）。"""
    rh_api = importlib.import_module("RH_ComfyUI.api")

    with pytest.raises(ValueError, match="dispatch_priority"):
        asyncio.run(rh_api.submit(model="qwen_2512", prompt="hi", dispatch_priority=True))


def test_plain_priority_kwarg_remains_model_param_passthrough():
    """调度键改名后，普通 priority 仍保留给模型私有参数并进入 request.params。"""
    rh_api = importlib.import_module("RH_ComfyUI.api")

    request = asyncio.run(rh_api._build_request(task_type="image", prompt="hi", kwargs={"priority": 7}))
    assert request.params["priority"] == 7


def test_channel_has_capacity_uses_bg_inflight_after_hot_config_change(monkeypatch):
    """FG_Reserved_Slots 热更新后且尚未触发取闸前，后台容量判断只计后台在途而非误计前台。"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=4, FG_Reserved_Slots=1))

    async def _scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _hold_fg():
            async with conc.channel_slot("ark", priority=0):
                entered.set()
                await release.wait()

        t1 = asyncio.create_task(_hold_fg())
        await entered.wait()
        entered.clear()
        t2 = asyncio.create_task(_hold_fg())
        await entered.wait()

        # 2 个前台在途、0 个后台在途；此时把 FG_Reserved_Slots 从 1 改为 2（bg_limit=2）
        monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=4, FG_Reserved_Slots=2))
        assert conc.channel_has_capacity("ark", priority=10) is True
        assert conc.channel_has_capacity("ark", priority=0) is True

        release.set()
        await asyncio.gather(t1, t2)

    asyncio.run(_scenario())


def test_cancelled_non_head_waiter_is_pruned_immediately():
    """队头仍阻塞时，取消队列后部的等待者应立即从 _waiters 清理，不残留已完成 Future。"""

    async def _scenario():
        gate = conc._PriorityGate(1)
        await gate.acquire(0)
        t_head = asyncio.create_task(gate.acquire(10))
        await _wait_until(lambda: len(gate._waiters) == 1, "队头 waiter 未入队")

        tail_tasks = [asyncio.create_task(gate.acquire(10)) for _ in range(5)]
        await _wait_until(lambda: len(gate._waiters) == 6, "后部 waiter 未全部入队")

        for t in tail_tasks:
            t.cancel()
        results = await asyncio.gather(*tail_tasks, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in results)
        # 仅剩队头 1 个活跃等待者，已取消的 5 个不会滞留堆中
        assert len(gate._waiters) == 1

        gate.release(0)
        await asyncio.wait_for(t_head, timeout=1.0)
        gate.release(10)
        assert gate.inflight_total == 0 and len(gate._waiters) == 0

    asyncio.run(_scenario())


def test_hot_reload_syncs_on_release_for_queued_tasks(monkeypatch):
    """未有新请求到达时，在途任务释放许可前同步配置，使扩容/缩容在排队消化阶段立即生效。"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(RH_Channel_Concurrency=1, FG_Reserved_Slots=0))

    async def _scenario():
        entered1 = asyncio.Event()
        release1 = asyncio.Event()
        entered2 = asyncio.Event()
        entered3 = asyncio.Event()
        release_rest = asyncio.Event()

        async def _hold(entered: asyncio.Event, release: asyncio.Event):
            async with conc.channel_slot("rh_app", priority=0):
                entered.set()
                await release.wait()

        t1 = asyncio.create_task(_hold(entered1, release1))
        await entered1.wait()
        gate = conc._get_channel_semaphore("rh_app")

        t2 = asyncio.create_task(_hold(entered2, release_rest))
        t3 = asyncio.create_task(_hold(entered3, release_rest))
        await _wait_until(lambda: len(gate._waiters) == 2, "t2/t3 未进入等待队列")

        # 扩容到 2，不触发新的 _get_channel_semaphore；t1 释放时应同时放行 t2 和 t3
        monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(RH_Channel_Concurrency=2, FG_Reserved_Slots=0))
        release1.set()
        await t1
        await asyncio.wait_for(asyncio.gather(entered2.wait(), entered3.wait()), timeout=1.0)
        assert gate.limit == 2 and gate.inflight_total == 2

        # 缩容回 1，再排队 t4；释放 t2/t3 前 t4 不应越过新上限
        entered4 = asyncio.Event()
        t4 = asyncio.create_task(_hold(entered4, release_rest))
        await _wait_until(lambda: len(gate._waiters) == 1, "t4 未进入等待队列")
        monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(RH_Channel_Concurrency=1, FG_Reserved_Slots=0))
        release_rest.set()
        await asyncio.gather(t2, t3, t4)
        assert gate.limit == 1 and gate.inflight_total == 0

    asyncio.run(_scenario())


def test_load_snapshot_inflight_consistent_during_bg_handoff(monkeypatch):
    """排队后台任务刚被唤醒但尚未恢复协程时，channel_load_snapshot 不会出现 inflight < inflight_bg。"""
    _reset(monkeypatch)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Channel_Concurrency=3, FG_Reserved_Slots=1))

    async def _scenario():
        entered_bg = asyncio.Event()
        release_t1 = asyncio.Event()
        release_t2 = asyncio.Event()
        observed: list[dict[str, int]] = []

        async def _hold_t1():
            async with conc.channel_slot("ark", priority=10):
                entered_bg.set()
                await release_t1.wait()
            # 刚退出 channel_slot：release 已同步把许可移交给 t3；
            # 快照直接读取 gate 计数，必须与许可移交保持同一不变量。
            observed.append(conc.channel_load_snapshot(["ark"])["ark"])

        async def _hold_t2():
            async with conc.channel_slot("ark", priority=10):
                entered_bg.set()
                await release_t2.wait()

        t1 = asyncio.create_task(_hold_t1())
        await entered_bg.wait()
        entered_bg.clear()
        t2 = asyncio.create_task(_hold_t2())
        await entered_bg.wait()
        gate = conc._get_channel_semaphore("ark")

        async def _queued_bg():
            async with conc.channel_slot("ark", priority=10):
                await release_t2.wait()

        t3 = asyncio.create_task(_queued_bg())
        await _wait_until(lambda: len(gate._waiters) == 1, "t3 未进入等待队列")

        release_t1.set()
        await t1
        assert observed == [{"inflight": 2, "limit": 3, "inflight_bg": 2, "bg_limit": 2}]

        release_t2.set()
        await asyncio.gather(t2, t3)
        assert conc.channel_load_snapshot(["ark"])["ark"] == {
            "inflight": 0,
            "limit": 3,
            "inflight_bg": 0,
            "bg_limit": 2,
        }

    asyncio.run(_scenario())
