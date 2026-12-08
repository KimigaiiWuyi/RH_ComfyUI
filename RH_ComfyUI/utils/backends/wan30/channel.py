"""Wan30Channel — DashScope 万相 3.0 → 通用 ProviderChannel

凭证复用 HappyHorse_*_dashscope;可用性还要求
DashScope_Enabled_Models 勾选了 wan3.0。
"""

from __future__ import annotations

from typing import Optional

from .classify import VENDOR_MODEL, classify_wan30
from .provider import Wan30Provider
from ...core.types import ProgressCallback
from ...core.request import GenerationRequest
from ..seedance.spec import VideoGenSpec
from ..dashscope.config import (
    DASHSCOPE_MODEL_WAN30,
    dashscope_credentials,
    dashscope_disabled_reason,
    is_dashscope_model_enabled,
)
from ..happyhorse.channel import _evt, _download, _safe_emit, _dry_run_enabled
from ..dashscope.video_channel import (
    ConfigResolver,
    DryRunResolver,
    DashScopeVideoChannel,
    make_dashscope_progress_cb,
)


class Wan30Channel(DashScopeVideoChannel):
    """万相 3.0 通道,与 HappyHorse 共用 dashscope 通道名与凭证。"""

    name = "dashscope"
    weight = 1
    accepts_model_field = True
    dashscope_model = DASHSCOPE_MODEL_WAN30
    display_name = "万相 3.0"
    log_tag = "Wan30"
    progress_tag = "wan30"

    def __init__(
        self,
        provider_cls: type[Wan30Provider] = Wan30Provider,
        *,
        weight: int = 1,
        credentials_resolver: Optional[ConfigResolver] = None,
        name: Optional[str] = None,
        dry_run_resolver: Optional[DryRunResolver] = None,
    ) -> None:
        super().__init__(
            provider_cls,
            weight=weight,
            credentials_resolver=credentials_resolver or dashscope_credentials,
            name=name,
            dry_run_resolver=dry_run_resolver,
        )

    def _is_model_enabled(self) -> bool:
        return is_dashscope_model_enabled(self.dashscope_model)

    def _disabled_reason(self) -> str | None:
        return dashscope_disabled_reason(self.dashscope_model, self.display_name)

    def _classify(self, request: GenerationRequest) -> VideoGenSpec:
        return classify_wan30(request)

    def _resolve_model_id(self, spec: VideoGenSpec, vendor_model: str | None) -> str:
        _ = spec
        model_id = (vendor_model or "").strip() or VENDOR_MODEL
        if model_id in ("wan3.0", "wan30", "wan3", ""):
            return VENDOR_MODEL
        return model_id

    async def _download_primary(self, url: str) -> bytes:
        return await _download(url)


_BUILTIN_CHANNELS: Optional[dict[str, Wan30Channel]] = None


def builtin_wan30_channels() -> dict[str, Wan30Channel]:
    global _BUILTIN_CHANNELS
    if _BUILTIN_CHANNELS is None:
        _BUILTIN_CHANNELS = {
            "dashscope": Wan30Channel(weight=1),
        }
    return _BUILTIN_CHANNELS


def _make_progress_cb(on_progress: ProgressCallback | None, provider_name: Optional[str] = None):
    return make_dashscope_progress_cb(
        on_progress,
        display_name="万相 3.0",
        provider_name=provider_name,
        fallback_tag="wan30",
    )


__all__ = [
    "Wan30Channel",
    "builtin_wan30_channels",
    "_evt",
    "_download",
    "_safe_emit",
    "_dry_run_enabled",
    "_make_progress_cb",
]
