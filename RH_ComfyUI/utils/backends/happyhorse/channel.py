"""HappyHorseChannel — DashScope HappyHorse → 通用 ProviderChannel

内置供应商 dashscope:凭证读 SERVICE_CONFIG 的 HappyHorse_* 键。
外部插件可通过构造 ``HappyHorseChannel(provider_cls=..., credentials_resolver=...)``
再 ``channel_registry.register_binding("happyhorse1.1", ch)`` 注入。
"""

from __future__ import annotations

from typing import Optional

from .classify import classify_happyhorse, resolve_vendor_model
from .provider import HappyHorseProvider
from ...core.types import ProgressCallback
from ...core.request import GenerationRequest
from ..seedance.spec import VideoGenSpec
from ..dashscope.config import (
    DASHSCOPE_MODEL_HAPPYHORSE,
    ProviderCredentials,
    dashscope_credentials,
    dashscope_disabled_reason,
    is_dashscope_model_enabled,
)
from ..dashscope.video_channel import (
    ConfigResolver,
    DryRunResolver,
    DashScopeVideoChannel,
    safe_emit as _safe_emit,
    progress_event as _evt,
    download_video_result,
    default_dry_run_enabled as _dry_run_enabled,
    make_dashscope_progress_cb,
)


def service_config_credentials() -> ProviderCredentials:
    """读 RH_ComfyUI SERVICE_CONFIG 的 HappyHorse_* 键(与万相 3.0 共用)。"""
    return dashscope_credentials()


class HappyHorseChannel(DashScopeVideoChannel):
    """HappyHorse 通道:包装任意 ``HappyHorseProvider`` 子类。"""

    name = "dashscope"
    weight = 1
    accepts_model_field = True
    dashscope_model = DASHSCOPE_MODEL_HAPPYHORSE
    display_name = "HappyHorse 1.1"
    log_tag = "HappyHorse"
    progress_tag = "hh"

    def __init__(
        self,
        provider_cls: type[HappyHorseProvider] = HappyHorseProvider,
        *,
        weight: int = 1,
        credentials_resolver: Optional[ConfigResolver] = None,
        name: Optional[str] = None,
        dry_run_resolver: Optional[DryRunResolver] = None,
    ) -> None:
        super().__init__(
            provider_cls,
            weight=weight,
            credentials_resolver=credentials_resolver or service_config_credentials,
            name=name,
            dry_run_resolver=dry_run_resolver,
        )

    def _is_model_enabled(self) -> bool:
        return is_dashscope_model_enabled(self.dashscope_model)

    def _disabled_reason(self) -> str | None:
        return dashscope_disabled_reason(self.dashscope_model, self.display_name)

    def _classify(self, request: GenerationRequest) -> VideoGenSpec:
        return classify_happyhorse(request)

    def _resolve_model_id(self, spec: VideoGenSpec, vendor_model: str | None) -> str:
        model_id = resolve_vendor_model(spec.shape, override=vendor_model or None)
        if model_id in ("happyhorse1.1", "happyhorse", "happyhorse1", ""):
            model_id = resolve_vendor_model(spec.shape)
        return model_id

    async def _download_primary(self, url: str) -> bytes:
        return await _download(url)


_BUILTIN_CHANNELS: Optional[dict[str, HappyHorseChannel]] = None


def builtin_happyhorse_channels() -> dict[str, HappyHorseChannel]:
    global _BUILTIN_CHANNELS
    if _BUILTIN_CHANNELS is None:
        _BUILTIN_CHANNELS = {
            "dashscope": HappyHorseChannel(weight=1),
        }
    return _BUILTIN_CHANNELS


def _make_progress_cb(on_progress: ProgressCallback | None, provider_name: Optional[str] = None):
    return make_dashscope_progress_cb(
        on_progress,
        display_name="HappyHorse",
        provider_name=provider_name,
        fallback_tag="hh",
    )


async def _download(
    url: str,
    *,
    timeout: float = 300.0,
    max_retries: int = 5,
    initial_backoff: float = 5.0,
) -> bytes:
    return await download_video_result(
        url,
        timeout=timeout,
        max_retries=max_retries,
        initial_backoff=initial_backoff,
        label="HappyHorse",
    )


__all__ = [
    "ProviderCredentials",
    "HappyHorseChannel",
    "service_config_credentials",
    "builtin_happyhorse_channels",
    "_evt",
    "_download",
    "_safe_emit",
    "_dry_run_enabled",
    "_make_progress_cb",
]
