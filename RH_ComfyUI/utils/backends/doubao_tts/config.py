"""豆包语音合成 3.0(Doubao-Seed-TTS-3.0)凭证与启用列表配置。"""

from __future__ import annotations

from dataclasses import dataclass

DOUBAO_TTS3_MODEL_NAME = "doubao-seed-tts-3.0"
DOUBAO_TTS3_DEFAULT_BASE_URL = "https://voice.cn-beijing.volces.com"
DOUBAO_TTS_MODEL_OPTIONS: tuple[str, ...] = (DOUBAO_TTS3_MODEL_NAME,)

_ENABLE_KEY = "Doubao_TTS_Enable"
_BASE_URL_KEY = "Doubao_TTS_BaseURL"
_API_KEY_KEY = "Doubao_TTS_apikey"
_ENABLED_LIST_KEY = "Doubao_TTS_Enabled_Models"
_PANEL_NAME = "豆包语音合成 3.0 栏"


@dataclass(frozen=True)
class DoubaoTtsCredentials:
    enabled: bool
    api_key: str
    base_url: str


def doubao_tts_credentials() -> DoubaoTtsCredentials:
    """实时读取豆包语音合成 3.0 凭证,绝不在对象初始化期冻结。"""
    from ....rh_config.comfyui_config import SERVICE_CONFIG

    enabled = bool(SERVICE_CONFIG.get_config(_ENABLE_KEY).data)
    raw_key = SERVICE_CONFIG.get_config(_API_KEY_KEY).data
    api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    raw_url = SERVICE_CONFIG.get_config(_BASE_URL_KEY).data
    base_url = raw_url.strip().rstrip("/") if isinstance(raw_url, str) and raw_url.strip() else ""
    return DoubaoTtsCredentials(
        enabled=enabled,
        api_key=api_key,
        base_url=base_url or DOUBAO_TTS3_DEFAULT_BASE_URL,
    )


def is_doubao_tts_model_enabled(model_name: str = DOUBAO_TTS3_MODEL_NAME) -> bool:
    from ..enabled_list import is_model_enabled, is_vendor_enabled

    if not is_vendor_enabled(_ENABLE_KEY):
        return False
    return is_model_enabled(_ENABLED_LIST_KEY, model_name)


def doubao_tts_disabled_reason(model_name: str, display_name: str) -> str | None:
    from ..enabled_list import disabled_reason, is_model_enabled, is_vendor_enabled, vendor_disabled_reason

    if not is_vendor_enabled(_ENABLE_KEY):
        return vendor_disabled_reason(display_name, _PANEL_NAME)
    if not is_model_enabled(_ENABLED_LIST_KEY, model_name):
        return disabled_reason(_ENABLED_LIST_KEY, model_name, display_name, _PANEL_NAME)
    return None


__all__ = [
    "DOUBAO_TTS3_MODEL_NAME",
    "DOUBAO_TTS3_DEFAULT_BASE_URL",
    "DOUBAO_TTS_MODEL_OPTIONS",
    "DoubaoTtsCredentials",
    "doubao_tts_credentials",
    "is_doubao_tts_model_enabled",
    "doubao_tts_disabled_reason",
]
