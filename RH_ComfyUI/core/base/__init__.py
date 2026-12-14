"""core.base — 抽象基类层(七个 ABC + 错误族 + 通用校验器)"""

from .asr import AsrGenerationBase
from .cover import CoverGenerationBase
from .image import ImageGenerationBase
from .music import MusicGenerationBase
from .video import VideoTaskShape, VideoGenerationBase
from .errors import (
    ChannelError,
    DryRunInterrupt,
    GenerationError,
    ValidationError,
    BillingDeniedError,
    ModelUnavailableError,
    AllChannelsFailedError,
)
from .speech import DigitalHumanSpeechBase
from .generation import AIGCGenerationBase
from .schema_validator import schema_supports_request, validate_against_schema

__all__ = [
    "AIGCGenerationBase",
    "ImageGenerationBase",
    "VideoGenerationBase",
    "MusicGenerationBase",
    "CoverGenerationBase",
    "DigitalHumanSpeechBase",
    "AsrGenerationBase",
    "VideoTaskShape",
    "GenerationError",
    "ValidationError",
    "ModelUnavailableError",
    "ChannelError",
    "AllChannelsFailedError",
    "BillingDeniedError",
    "DryRunInterrupt",
    "validate_against_schema",
    "schema_supports_request",
]
