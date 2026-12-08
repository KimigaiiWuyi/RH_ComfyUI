"""阿里云百炼 HappyWan 异步视频生成后端。"""

from __future__ import annotations

from .channel import HappyWanChannel, builtin_happywan_channels
from .classify import VENDOR_MODEL, VALID_TASK_MODES, VALID_FRAME_MODES, classify_happywan
from .provider import HappyWanProvider, HappyWanProviderError

__all__ = [
    "HappyWanChannel",
    "HappyWanProvider",
    "HappyWanProviderError",
    "VALID_FRAME_MODES",
    "VALID_TASK_MODES",
    "VENDOR_MODEL",
    "builtin_happywan_channels",
    "classify_happywan",
]
