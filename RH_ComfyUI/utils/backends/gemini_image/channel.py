"""GeminiImageChannel — 把 Gemini generate_content 接成一个通用 ProviderChannel

挂在 banana1 / banana2 / banana2.1 / banana2.lite / banana3 / banana_pro 上:对外仍是目录名,
vendor model id(如 gemini-nano-banana-3 / gemini-3.1-flash-lite-image)只在内部请求里出现。
没填 key → 不可用自动让路;出错抛可重试 ChannelError 切下一通道。
429/503 标 transient,由 run() 做最长 1 小时的原通道排队退避。
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .api import gemini_image_api
from .config import gemini_disabled_reason, is_gemini_model_enabled
from ...audit_key import mask_api_key
from ...core.types import NodeOutput
from ....core.base.errors import ChannelError
from ...mappers.gemini_image import gemini_flash_image_mapper
from ....core.channels.channel import ProviderChannel
from ....core.channels.failure import Phase, FailureKind

# 调用方按 finish_reason= / block_reason= 映射文案，不要改写成笼统「请稍后重试」。
_IMAGE_STOP_RE = re.compile(r"\b(finish_reason|block_reason)=([A-Z0-9_]+)")
# 换通道也出不了图：策略/安全/版权拦截是这条请求的问题。
_NON_RETRY_CODES = frozenset(
    {
        "PROHIBITED_CONTENT",
        "IMAGE_PROHIBITED_CONTENT",
        "SAFETY",
        "IMAGE_SAFETY",
        "RECITATION",
        "IMAGE_RECITATION",
        "BLOCKLIST",
        "SPII",
    }
)


def _image_stop_signal(exc: BaseException) -> tuple[str, str] | None:
    found = _IMAGE_STOP_RE.search(str(exc))
    if found is None:
        return None
    return found.group(1), found.group(2)


def _is_rate_limited(exc: BaseException) -> bool:
    """上游限流/配额耗尽:Resource exhausted、HTTP 429/503 等。"""
    text = str(exc).lower()
    if "resource exhausted" in text or "resource_exhausted" in text:
        return True
    if "rate limit" in text or "too many requests" in text:
        return True
    if "429" in text or "503" in text:
        return True
    # google-genai / grpc 常见码
    code = getattr(exc, "code", None)
    if code is not None and str(code) in {"429", "8", "RESOURCE_EXHAUSTED"}:
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    return status in (429, 503)


# invoke 写进 metadata 的名字;run() 的 setdefault 不会再覆盖成通道名 gemini
GEMINI_AI_STUDIO_PROVIDER = "gemini-ai-studio"
GEMINI_VERTEX_PROVIDER = "gemini-vertex"


class GeminiImageChannel(ProviderChannel):
    """Gemini 生图通道(VertexAI / AI Studio 双模;vendor_model 区分 Flash / Pro)"""

    name = "gemini"
    weight = 2

    def __init__(self, logical_model: str = "") -> None:
        self._api = gemini_image_api
        self._logical_model = logical_model

    def supports_remote_cancel(self) -> bool:
        """generate_content 是单次请求,没有可 DELETE 的上游 task。"""
        return False

    async def check_available(self) -> bool:
        if self._logical_model and not is_gemini_model_enabled(self._logical_model):
            return False
        return self._api.is_configured()

    async def unavailable_reason(self) -> str:
        if self._logical_model:
            disabled = gemini_disabled_reason(self._logical_model, self._logical_model)
            if disabled is not None:
                return disabled
        return "未配置 Gemini(AI Studio 需 Gemini_Image_apikey;Vertex 需 Gemini_Image_Project_ID)"

    def audit_key_prefix(self) -> str:
        # AI Studio 记 key 脱敏;Vertex 无 key,记 project 脱敏
        return mask_api_key(self._api.api_key or self._api.project_id or "")

    def audit_prefix_names(self) -> dict[str, str]:
        """历史行的供应商名是 gemini-ai-studio / gemini-vertex,不是通道名。"""
        key = mask_api_key(self._api.api_key or "")
        project = mask_api_key(self._api.project_id or "")
        current = key or project
        found: dict[str, str] = {}
        if self.name.strip() and current:
            found[self.name.strip()] = project if self._api.is_vertex and project else current
        if current:
            found[GEMINI_AI_STUDIO_PROVIDER] = key or current
            found[GEMINI_VERTEX_PROVIDER] = project or current
        return found

    async def invoke(self, **kwargs: Any) -> NodeOutput:
        request = kwargs["request"]
        vendor_model: Optional[str] = kwargs.get("vendor_model")
        if self._logical_model:
            disabled = gemini_disabled_reason(self._logical_model, self._logical_model)
            if disabled is not None:
                raise ChannelError(
                    disabled,
                    kind=FailureKind.CAPABILITY,
                    phase=Phase.BEFORE_SEND,
                    retryable=True,
                    channel=self.name,
                    user_message=disabled,
                )
        # Vertex 模式合法地没有 api_key(走 ADC / 服务账号),守卫必须与
        # check_available 同源用 is_configured(),否则 Vertex 永远打不通
        if not self._api.is_configured():
            raise ChannelError(
                "Gemini 生图未配置(AI Studio 需 API Key;Vertex 需 Project ID)",
                kind=FailureKind.AUTH_OR_QUOTA,
                phase=Phase.BEFORE_SEND,
                retryable=True,
                channel=self.name,
                user_message="该供应商未配置完整凭证。",
            )
        if vendor_model:
            request.params["model"] = vendor_model

        try:
            output = await gemini_flash_image_mapper(request, self._api)
        except Exception as exc:  # noqa: BLE001 - 统一翻译成可切换/可排队的通道错误
            rate_limited = _is_rate_limited(exc)
            signal = None if rate_limited else _image_stop_signal(exc)
            if signal is not None:
                kind, code = signal
                # block_reason 与策略类 finish 都是内容决定，换通道不会出图。
                policy = kind == "block_reason" or code in _NON_RETRY_CODES
                raise ChannelError(
                    f"Gemini 生图失败: {exc}",
                    kind=FailureKind.INVALID_REQUEST if policy else FailureKind.PROVIDER_FAULT,
                    phase=Phase.REJECTED,
                    retryable=not policy,
                    transient=False,
                    channel=self.name,
                    code=code,
                    user_message=f"Gemini {kind}={code}",
                ) from exc
            err_msg = str(exc)
            low_err = err_msg.lower()
            if "Server disconnected" in err_msg or "ServerDisconnected" in type(exc).__name__:
                detail = "网络连接断开，请稍后重试"
            elif (
                "Timeout" in type(exc).__name__
                or "timed out" in low_err
                or "504 gateway time-out" in low_err
                or "<html" in low_err
            ):
                detail = "上游响应超时，请稍后重试"
            elif (
                "transferencodingerror" in low_err
                or "clientpayloaderror" in low_err
                or "response payload is not completed" in low_err
            ):
                detail = "网络传输中断，请稍后重试"
            elif "invalid_argument" in low_err or "invalid argument" in low_err:
                detail = "请求参数或参考图有误，请检查后重试"
            elif err_msg:
                detail = err_msg[:120]
            else:
                detail = type(exc).__name__

            raise ChannelError(
                f"Gemini 生图失败: {exc}",
                kind=FailureKind.RATE_LIMITED if rate_limited else FailureKind.PROVIDER_FAULT,
                phase=Phase.REJECTED,
                retryable=True,
                transient=rate_limited or None,
                channel=self.name,
                code="RATE_LIMITED" if rate_limited else "GEMINI_FAILED",
                user_message=("Gemini 生图繁忙,正在排队重试…" if rate_limited else f"Gemini 生图失败: {detail}"),
            ) from exc

        # 消费统计维度:区分 VertexAI / AI Studio
        stored = GEMINI_VERTEX_PROVIDER if self._api.is_vertex else GEMINI_AI_STUDIO_PROVIDER
        output.metadata.setdefault("channel", stored)
        return output


__all__ = ["GeminiImageChannel"]
