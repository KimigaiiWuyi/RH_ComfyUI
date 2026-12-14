"""HappyWanChannel — DashScope 业务空间 HappyWan → 通用 ProviderChannel。

凭证复用 DashScope 总开关与 API Key,Base URL 专用 ``DashScope_Workspace_BaseURL``
(拒绝通用 dashscope.aliyuncs.com 域名),启用状态读 ``DashScope_Enabled_Models``。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from gsuid_core.logger import logger

from .classify import VENDOR_MODEL, classify_happywan
from .provider import HappyWanProvider
from ...core.request import GenerationRequest
from ..seedance.spec import VideoGenSpec
from ..dashscope.config import (
    DASHSCOPE_MODEL_HAPPYWAN,
    ProviderCredentials,
    is_generic_dashscope_url,
    dashscope_disabled_reason,
    is_dashscope_model_enabled,
    dashscope_workspace_url_reason,
    dashscope_workspace_credentials,
)
from ..seedance.provider import NormalizedTask
from ..dashscope.video_channel import (
    ConfigResolver,
    DryRunResolver,
    DashScopeVideoChannel,
    download_video_result,
)

_LOGICAL_ALIASES: frozenset[str] = frozenset({"", "happywan", "happy-wan", "happy_wan"})


def resolve_happywan_mime_type(final: NormalizedTask, *, requested_format: str | None = None) -> str:
    """按请求格式、上游回包字段(output/usage)及下载 URL 后缀推断视频 MIME。"""
    if isinstance(requested_format, str) and requested_format.strip().lower() == "mov":
        return "video/quicktime"
    raw = final.raw
    if isinstance(raw, dict):
        for section_key in ("output", "usage"):
            if section_key not in raw:
                continue
            section = raw[section_key]
            if isinstance(section, dict) and "output_format" in section:
                fmt = section["output_format"]
                if isinstance(fmt, str) and fmt.strip().lower() == "mov":
                    return "video/quicktime"
    if final.video_url and urlsplit(final.video_url).path.lower().endswith(".mov"):
        return "video/quicktime"
    return "video/mp4"


class HappyWanChannel(DashScopeVideoChannel):
    """HappyWan 通道:默认走阿里云百炼业务空间专属域名。"""

    name = "dashscope"
    weight = 1
    accepts_model_field = True
    dashscope_model = DASHSCOPE_MODEL_HAPPYWAN
    display_name = "HappyWan"
    log_tag = "HappyWan"
    progress_tag = "hw"

    def __init__(
        self,
        provider_cls: type[HappyWanProvider] = HappyWanProvider,
        *,
        weight: int = 1,
        credentials_resolver: ConfigResolver | None = None,
        name: str | None = None,
        dry_run_resolver: DryRunResolver | None = None,
        dashscope_model: str | None = None,
        display_name: str | None = None,
    ) -> None:
        super().__init__(
            provider_cls,
            weight=weight,
            credentials_resolver=credentials_resolver,
            name=name,
            dry_run_resolver=dry_run_resolver,
        )
        if dashscope_model:
            self.dashscope_model = dashscope_model
        if display_name:
            self.display_name = display_name

    @staticmethod
    def _default_credentials() -> ProviderCredentials:
        return dashscope_workspace_credentials()

    def _is_model_enabled(self) -> bool:
        return is_dashscope_model_enabled(self.dashscope_model)

    def _disabled_reason(self) -> str | None:
        return dashscope_disabled_reason(self.dashscope_model, self.display_name)

    async def check_available(self) -> bool:
        creds = self._resolve_creds()
        if not (creds.enabled and creds.api_key and creds.base_url):
            return False
        if not self._has_custom_creds and is_generic_dashscope_url(creds.base_url):
            return False
        return self._is_model_enabled()

    async def unavailable_reason(self) -> str:
        disabled = self._disabled_reason()
        if disabled is not None:
            return disabled
        if not self._has_custom_creds:
            ws_reason = dashscope_workspace_url_reason(self.display_name)
            if ws_reason is not None:
                return ws_reason
        return f"供应商 {self.name} 未配置(需要启用开关 + API Key + 业务空间 Base URL)"

    def _classify(self, request: GenerationRequest) -> VideoGenSpec:
        return classify_happywan(request)

    def _resolve_model_id(self, spec: VideoGenSpec, vendor_model: str | None) -> str:
        _ = spec
        raw = (vendor_model or "").strip()
        if not raw:
            return self.dashscope_model or VENDOR_MODEL
        if raw.lower() in _LOGICAL_ALIASES:
            return VENDOR_MODEL
        return raw

    async def _download_extra_outputs(self, final: NormalizedTask) -> dict[str, bytes]:
        if not final.last_frame_url:
            return {}
        try:
            frame = await download_video_result(
                final.last_frame_url,
                timeout=120.0,
                label="HappyWan-last_frame",
            )
            return {"last_frame": frame}
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[HappyWan] 尾帧下载失败(忽略): {exc}")
            return {}

    def _resolve_mime_type(self, spec: VideoGenSpec, final: NormalizedTask) -> str:
        return resolve_happywan_mime_type(final, requested_format=spec.output_format)


_BUILTIN_CHANNELS: dict[str, dict[str, HappyWanChannel]] = {}


def builtin_happywan_channels(
    dashscope_model: str = DASHSCOPE_MODEL_HAPPYWAN,
    *,
    display_name: str = "HappyWan",
) -> dict[str, HappyWanChannel]:
    key = dashscope_model or DASHSCOPE_MODEL_HAPPYWAN
    if key not in _BUILTIN_CHANNELS:
        _BUILTIN_CHANNELS[key] = {
            "dashscope": HappyWanChannel(
                weight=1,
                dashscope_model=key,
                display_name=display_name,
            ),
        }
    return _BUILTIN_CHANNELS[key]


__all__ = [
    "HappyWanChannel",
    "builtin_happywan_channels",
    "resolve_happywan_mime_type",
]
