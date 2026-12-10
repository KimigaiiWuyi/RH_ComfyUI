"""内容审核/版权拦截 → INVALID_REQUEST 分类(离线)

契约:
- is_content_violation_message 保守子串匹配(ark 英文 message/错误码、
  网关安全拦截串、中文文案);裸「审核」/「版权」不匹配,空串不匹配;
- Seedance 轮询终态 FAILED:命中 → kind=INVALID_REQUEST、retryable=False,
  其余字段(vendor_msg 透传 / code / phase)保持不变;普通失败保持 TASK_FAILED;
- EXPIRED 分支仅在过期文案本身命中时翻转(正常不命中,保持 TASK_FAILED)。
"""

import asyncio

import pytest

from RH_ComfyUI.core.channels.failure import Phase, FailureKind, is_content_violation_message
from RH_ComfyUI.utils.backends.seedance.provider import (
    NormalizedTask,
    NormalizedStatus,
    SeedanceProvider,
    SeedanceProviderError,
)

# ── 匹配器:阳性(每族标记至少一例) ──


@pytest.mark.parametrize(
    "message",
    [
        # ark 英文 message 片段
        "The input text may contain sensitive information",
        "The input image may be related to copyright restrictions",
        "The input video may contain severe violation",
        "The input text may contain violence information",
        "The input image may contain real person",
        # ark 英文错误码(拼进 message,大小写不敏感)
        "error code: SensitiveContentDetected, request id: abc",
        "PolicyViolation: input rejected",
        "PrivacyInformation detected in prompt",
        # 网关安全拦截
        "Your request was rejected as a result of our safety system. safety_violations=[violence]",
        "safety_violations=[sexual]",
        # 中文文案
        "内容未通过安全审核",
        "内容审核未通过",
        "审核未通过",
        "输入可能包含敏感信息",
        "该内容涉及版权限制",
        "包含违规内容,请修改后重试",
    ],
)
def test_matcher_positive(message: str) -> None:
    assert is_content_violation_message(message) is True


@pytest.mark.parametrize(
    "message",
    [
        "审核服务暂时不可用",  # 裸「审核」不匹配:上游故障文案
        "版权信息登记失败",  # 裸「版权」不匹配
        "internal error",
        "task queue full",
        "generate video failed: unknown reason",
        "",
        "   ",
    ],
)
def test_matcher_negative(message: str) -> None:
    assert is_content_violation_message(message) is False


# ── Seedance 轮询终态 ──


class _TerminalProvider(SeedanceProvider):
    """get() 直接返回脚本化终态任务的 fake provider(不走网络)。"""

    name = "fake"
    DEFAULT_BASE_URL = "http://fake.local"

    def __init__(self, task: NormalizedTask) -> None:
        super().__init__(api_key="k", base_url=self.DEFAULT_BASE_URL)
        self._task = task

    async def render_create(self, spec, *, model):  # pragma: no cover - 不会被调用
        return "POST", self.base_url, {}, {}

    def parse_create(self, resp_json):  # pragma: no cover
        return "tid-1"

    async def get(self, task_id):
        return self._task


def _failed_task(error: str) -> NormalizedTask:
    return NormalizedTask(id="tid-1", status=NormalizedStatus.FAILED, error=error)


def test_poll_terminal_copyright_failure_is_invalid_request() -> None:
    vendor_msg = "The input image may be related to copyright restrictions"
    provider = _TerminalProvider(_failed_task(vendor_msg))
    with pytest.raises(SeedanceProviderError) as ei:
        asyncio.run(provider.poll_until_done("tid-1", interval=0.001))
    err = ei.value
    assert err.kind is FailureKind.INVALID_REQUEST
    assert err.retryable is False
    assert err.code == "TASK_FAILED"
    assert err.phase is Phase.ACCEPTED
    assert err.user_message == vendor_msg  # vendor 原文透传不变


def test_poll_terminal_chinese_moderation_is_invalid_request() -> None:
    provider = _TerminalProvider(_failed_task("内容未通过安全审核,请调整提示词"))
    with pytest.raises(SeedanceProviderError) as ei:
        asyncio.run(provider.poll_until_done("tid-1", interval=0.001))
    assert ei.value.kind is FailureKind.INVALID_REQUEST
    assert ei.value.retryable is False


def test_poll_terminal_normal_failure_stays_task_failed() -> None:
    provider = _TerminalProvider(_failed_task("upstream internal error"))
    with pytest.raises(SeedanceProviderError) as ei:
        asyncio.run(provider.poll_until_done("tid-1", interval=0.001))
    err = ei.value
    assert err.kind is FailureKind.TASK_FAILED
    assert err.retryable is True  # TASK_FAILED+ACCEPTED 非 strict 仍可换源
    assert err.phase is Phase.ACCEPTED


def test_poll_terminal_expired_normal_stays_task_failed() -> None:
    provider = _TerminalProvider(NormalizedTask(id="tid-1", status=NormalizedStatus.EXPIRED))
    with pytest.raises(SeedanceProviderError) as ei:
        asyncio.run(provider.poll_until_done("tid-1", interval=0.001))
    assert ei.value.kind is FailureKind.TASK_FAILED
    assert ei.value.code == "TASK_EXPIRED"


def test_poll_terminal_expired_with_violation_error_is_invalid_request() -> None:
    task = NormalizedTask(id="tid-1", status=NormalizedStatus.EXPIRED, error="审核未通过")
    provider = _TerminalProvider(task)
    with pytest.raises(SeedanceProviderError) as ei:
        asyncio.run(provider.poll_until_done("tid-1", interval=0.001))
    assert ei.value.kind is FailureKind.INVALID_REQUEST
    assert ei.value.retryable is False
