"""DashScope 共用配置:复用 HappyHorse_* 凭证 + 模型启用列表。

网页控制台 ``DashScope_Enabled_Models``(GsListStrConfig)决定哪些内部
模型走 DashScope;列表为空则全部关闭。API Key / Base URL / 供应商总开关
仍读 ``HappyHorse_apikey_dashscope`` / ``HappyHorse_BaseURL_dashscope`` /
``HappyHorse_Enable_dashscope``,改完即时生效。图像走同步 HTTP,语音仍是 WebSocket。
"""

from __future__ import annotations

from typing import Any, Optional
from dataclasses import dataclass
from urllib.parse import urlsplit

DASHSCOPE_MODEL_HAPPYHORSE = "happyhorse1.1"
DASHSCOPE_MODEL_WAN30 = "wan3.0"
DASHSCOPE_MODEL_HAPPYWAN = "happywan"
DASHSCOPE_MODEL_HAPPYWAN_PRIME = "happywan-prime"
DASHSCOPE_MODEL_QWEN_TTS_FLASH = "qwen-audio-3.0-tts-flash"
DASHSCOPE_MODEL_QWEN_TTS_PLUS = "qwen-audio-3.0-tts-plus"
DASHSCOPE_MODEL_QWEN_TTS_31 = "qwen-audio-3.1-tts-flash"

# 图像名与目录 QWEN_IMAGE_NAMES 同序。不 import mappers,以免配置加载拉起整包。
DASHSCOPE_MODEL_OPTIONS: tuple[str, ...] = (
    DASHSCOPE_MODEL_HAPPYHORSE,
    DASHSCOPE_MODEL_WAN30,
    DASHSCOPE_MODEL_HAPPYWAN,
    DASHSCOPE_MODEL_HAPPYWAN_PRIME,
    DASHSCOPE_MODEL_QWEN_TTS_FLASH,
    DASHSCOPE_MODEL_QWEN_TTS_PLUS,
    DASHSCOPE_MODEL_QWEN_TTS_31,
    "qwen-image-3.0-pro",
    "qwen-image-3.0",
    "qwen-image-2.1-pro",
    "qwen-image-2.1-turbo",
    "qwen-image-2.0-pro",
    "qwen-image-2.0",
)

DASHSCOPE_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
_GENERIC_DASHSCOPE_HOSTS: frozenset[str] = frozenset(
    {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com",
    }
)


@dataclass(frozen=True)
class ProviderCredentials:
    enabled: bool = False
    api_key: str = ""
    base_url: Optional[str] = None


def _cfg(key: str) -> Any:
    from ....rh_config.comfyui_config import SERVICE_CONFIG

    try:
        return SERVICE_CONFIG.get_config(key).data
    except Exception:
        return None


def dashscope_credentials() -> ProviderCredentials:
    """读 HappyHorse_*_dashscope 键(万相 3.0 复用同一套 Key)。"""
    enabled = bool(_cfg("HappyHorse_Enable_dashscope"))
    api_key = str(_cfg("HappyHorse_apikey_dashscope") or "")
    base_url = str(_cfg("HappyHorse_BaseURL_dashscope") or "").strip() or None
    return ProviderCredentials(
        enabled=enabled,
        api_key=api_key,
        base_url=base_url or DASHSCOPE_DEFAULT_BASE_URL,
    )


def _hostname_of(url: str) -> str:
    raw = url.strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"https://{raw}"
    host = urlsplit(candidate).hostname
    return host.lower() if isinstance(host, str) else ""


def is_generic_dashscope_url(url: str) -> bool:
    """是否为通用 DashScope 域名(HappyWan 系列不支持,须走业务空间 maas 域名)。"""
    return _hostname_of(url) in _GENERIC_DASHSCOPE_HOSTS


def normalize_workspace_base_url(raw: str) -> str:
    """规范化业务空间 Base URL:补协议头,maas 根域名自动补 /api/v1。"""
    text = raw.strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host.endswith(".maas.aliyuncs.com") and parsed.path in ("", "/"):
        return f"{text}/api/v1"
    return text


def dashscope_workspace_credentials() -> ProviderCredentials:
    """读业务空间专属域名凭证(供 HappyWan 系列使用,拒绝通用 dashscope 域名)。"""
    enabled = bool(_cfg("HappyHorse_Enable_dashscope"))
    api_key = str(_cfg("HappyHorse_apikey_dashscope") or "").strip()
    raw_ws = str(_cfg("DashScope_Workspace_BaseURL") or "").strip()
    base_url: Optional[str] = None
    if raw_ws:
        norm = normalize_workspace_base_url(raw_ws)
        if norm and not is_generic_dashscope_url(norm):
            base_url = norm
    else:
        raw_main = str(_cfg("HappyHorse_BaseURL_dashscope") or "").strip()
        if raw_main and _hostname_of(raw_main).endswith(".maas.aliyuncs.com"):
            base_url = normalize_workspace_base_url(raw_main)
    return ProviderCredentials(
        enabled=enabled,
        api_key=api_key,
        base_url=base_url,
    )


def dashscope_workspace_url_reason(display_name: str) -> str | None:
    """检查业务空间域名配置;合法返回 None,否则返回可读提示。"""
    raw_ws = str(_cfg("DashScope_Workspace_BaseURL") or "").strip()
    if raw_ws and is_generic_dashscope_url(raw_ws):
        return (
            f"{display_name} 仅支持业务空间专属域名(不支持 dashscope.aliyuncs.com),"
            "请将 DashScope_Workspace_BaseURL 改为 https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1"
        )
    creds = dashscope_workspace_credentials()
    if not creds.base_url:
        return (
            f"{display_name} 未配置业务空间 Base URL:请在 Web 控制台 DashScope 栏填写"
            "「DashScope 业务空间 Base URL」(格式 https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1)"
        )
    return None


def dashscope_enabled_models() -> list[str]:
    """当前启用的内部模型名(去空白);默认空则全关。"""
    raw = _cfg("DashScope_Enabled_Models")
    if not raw:
        return []
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    out: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name:
            out.append(name)
    return out


def is_dashscope_model_enabled(name: str) -> bool:
    """``name`` 是否出现在启用列表中。列表为空则全部关闭。"""
    target = (name or "").strip()
    if not target:
        return False
    return target in set(dashscope_enabled_models())


def dashscope_disabled_reason(name: str, display_name: str) -> str | None:
    """未勾选时返回人话原因;已启用返回 None。"""
    if is_dashscope_model_enabled(name):
        return None
    return f"{display_name} 未启用:请在 Web 控制台 DashScope 栏的「启用的 DashScope 模型」中添加 {name}"


__all__ = [
    "DASHSCOPE_DEFAULT_BASE_URL",
    "DASHSCOPE_MODEL_HAPPYHORSE",
    "DASHSCOPE_MODEL_HAPPYWAN",
    "DASHSCOPE_MODEL_HAPPYWAN_PRIME",
    "DASHSCOPE_MODEL_OPTIONS",
    "DASHSCOPE_MODEL_QWEN_TTS_31",
    "DASHSCOPE_MODEL_QWEN_TTS_FLASH",
    "DASHSCOPE_MODEL_QWEN_TTS_PLUS",
    "DASHSCOPE_MODEL_WAN30",
    "ProviderCredentials",
    "dashscope_credentials",
    "dashscope_disabled_reason",
    "dashscope_enabled_models",
    "dashscope_workspace_credentials",
    "dashscope_workspace_url_reason",
    "is_dashscope_model_enabled",
    "is_generic_dashscope_url",
    "normalize_workspace_base_url",
]
