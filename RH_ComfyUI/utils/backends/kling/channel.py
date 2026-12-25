"""KlingChannel — 可灵视频和图片共用一个通道名。

没启用、没凭证或未勾选该模型则不可用。在途请求占满则暂时不可用。
同一账号下的模型共用在途计数。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .api import KlingAPI
from .config import api_key, access_key, max_concurrency, is_model_enabled, credentials_ready
from .payload import KlingSubmit, prepare
from ...audit_key import mask_api_key
from ...core.types import NodeOutput
from ...core.request import GenerationRequest
from ....core.base.errors import ChannelError, GenerationError
from ....core.channels.channel import ChannelBinding, ProviderChannel
from ....core.channels.failure import Phase, FailureKind
from ....core.channels.registry import channel_registry


class KlingRuntime:
    """同源可灵模型共享客户端和在途计数。"""

    def __init__(self, api: KlingAPI | None = None) -> None:
        self.api = api if api is not None else KlingAPI()
        self.inflight = 0


_RUNTIME = KlingRuntime()


class KlingChannel(ProviderChannel):
    """可灵官方通道(无远程取消)。外部兼容供应商继承并覆盖配置钩子即可。"""

    name = "kling"
    weight = 5

    def __init__(self, model_name: str, runtime: KlingRuntime | None = None) -> None:
        self._model_name = model_name
        self._runtime = runtime if runtime is not None else _RUNTIME

    def _credentials_ready(self) -> bool:
        return credentials_ready()

    def _is_model_enabled(self) -> bool:
        return is_model_enabled(self._model_name)

    def _max_concurrency(self) -> int:
        return max_concurrency()

    def _raw_audit_key(self) -> str:
        return api_key() or access_key()

    def health_group(self) -> str:
        raw = self._runtime.api.endpoint()
        host = urlsplit(raw).hostname if raw else None
        return host or self.name

    def get_resume_client(self) -> KlingAPI:
        return self._runtime.api

    async def check_available(self) -> bool:
        # 只读配置和在途计数,禁止网络探测。
        configured = self._credentials_ready() and self._is_model_enabled()
        return configured and self._runtime.inflight < self._max_concurrency()

    async def unavailable_reason(self) -> str:
        if not self._credentials_ready():
            return "可灵未配置(需启用,并填写 API Key,或 Access Key + Secret Key)"
        if not self._is_model_enabled():
            return f"可灵未勾选该模型({self._model_name})"
        return "可灵并发已占满,请稍后重试"

    def audit_key_prefix(self) -> str:
        return mask_api_key(self._raw_audit_key())

    def supports_remote_cancel(self) -> bool:
        return False

    async def _prepare_submit(self, request: GenerationRequest) -> KlingSubmit:
        """组装上游提交体;外部扩展子类可覆写以按需预处理输入媒体。"""
        return prepare(self._model_name, request)

    async def invoke(self, **kwargs: Any) -> NodeOutput:
        request = kwargs["request"]
        submit = await self._prepare_submit(request)
        self._runtime.inflight += 1
        try:
            return await self._runtime.api.run(submit, model_name=self._model_name)
        except GenerationError:
            raise
        except Exception as exc:
            raise ChannelError(
                f"可灵 {self._model_name} 失败: {exc}",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                retryable=True,
                channel=self.name,
                user_message=f"可灵 {self._model_name} 失败,请稍后重试。",
            ) from exc
        finally:
            self._runtime.inflight -= 1


def bindings_for(model_name: str) -> list[ChannelBinding]:
    bindings = [ChannelBinding(KlingChannel(model_name), vendor_model=model_name)]
    bindings.extend(channel_registry.bindings_for(model_name))
    return bindings


__all__ = ["KlingChannel", "KlingRuntime", "bindings_for"]
