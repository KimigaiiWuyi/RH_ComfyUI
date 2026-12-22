"""火山方舟音频生成(Doubao-Seed-Audio-1.5)凭证与启用列表配置。

复用火山方舟 ARK 同源配置(Seedance_Enable_ark / Seedance_BaseURL_ark /
Seedance_apikey_ark / Seedance_Enabled_Models),每次调用实时读取以支持热更新。
"""

from __future__ import annotations

from dataclasses import dataclass

ARK_AUDIO_MODEL_NAME = "doubao-seed-audio-1.5"
ARK_AUDIO_UPSTREAM_MODEL = "doubao-seed-audio-1-5-261128"
ARK_AUDIO_DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

_ENABLE_KEY = "Seedance_Enable_ark"
_BASE_URL_KEY = "Seedance_BaseURL_ark"
_API_KEY_KEY = "Seedance_apikey_ark"
_ENABLED_LIST_KEY = "Seedance_Enabled_Models"
_PANEL_NAME = "火山官方 Seedance / Seedream 栏"


@dataclass(frozen=True)
class ArkAudioCredentials:
    enabled: bool
    api_key: str
    base_url: str


def ark_audio_credentials() -> ArkAudioCredentials:
    """实时读取 ARK 凭证,绝不在对象初始化期冻结。"""
    from ....rh_config.comfyui_config import SERVICE_CONFIG

    enabled = bool(SERVICE_CONFIG.get_config(_ENABLE_KEY).data)
    raw_key = SERVICE_CONFIG.get_config(_API_KEY_KEY).data
    api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    raw_url = SERVICE_CONFIG.get_config(_BASE_URL_KEY).data
    base_url = raw_url.strip().rstrip("/") if isinstance(raw_url, str) and raw_url.strip() else ""
    return ArkAudioCredentials(
        enabled=enabled,
        api_key=api_key,
        base_url=base_url or ARK_AUDIO_DEFAULT_BASE_URL,
    )


def is_ark_audio_model_enabled(model_name: str = ARK_AUDIO_MODEL_NAME) -> bool:
    from ..enabled_list import is_model_enabled, is_vendor_enabled

    if not is_vendor_enabled(_ENABLE_KEY):
        return False
    return is_model_enabled(_ENABLED_LIST_KEY, model_name)


def ark_audio_disabled_reason(model_name: str, display_name: str) -> str | None:
    from ..enabled_list import disabled_reason, is_model_enabled, is_vendor_enabled, vendor_disabled_reason

    if not is_vendor_enabled(_ENABLE_KEY):
        return vendor_disabled_reason(display_name, _PANEL_NAME)
    if not is_model_enabled(_ENABLED_LIST_KEY, model_name):
        return disabled_reason(_ENABLED_LIST_KEY, model_name, display_name, _PANEL_NAME)
    return None


__all__ = [
    "ARK_AUDIO_MODEL_NAME",
    "ARK_AUDIO_UPSTREAM_MODEL",
    "ARK_AUDIO_DEFAULT_BASE_URL",
    "ArkAudioCredentials",
    "ark_audio_credentials",
    "is_ark_audio_model_enabled",
    "ark_audio_disabled_reason",
]
