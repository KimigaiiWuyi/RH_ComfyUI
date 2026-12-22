"""豆包语音合成 3.0 Adapter(name="doubao_tts")。"""

from __future__ import annotations

from .api import DoubaoTts3API
from ..base import Adapter
from .config import doubao_tts_credentials
from ...audit_key import mask_api_key
from ...core.types import NodeOutput, ProgressEvent, CapabilityManifest
from ...core.request import GenerationResult, GenerationRequest
from ...core.pipeline import NodeDef


class DoubaoTts3Adapter(Adapter):
    """豆包语音合成 3.0 后端适配器。"""

    name = "doubao_tts"

    def __init__(self) -> None:
        self.api = DoubaoTts3API()

    async def check_available(self) -> bool:
        return self.api.is_configured()

    async def get_unavailable_reason(self) -> str:
        creds = doubao_tts_credentials()
        if not creds.enabled:
            return "未启用豆包语音合成 3.0,请在 Web 控制台启用 Doubao_TTS_Enable"
        if not creds.api_key:
            return "未配置豆包语音合成 3.0 API Key,请在 Web 控制台配置 Doubao_TTS_apikey"
        return "豆包语音合成 3.0 暂不可用"

    def audit_key_prefix(self) -> str:
        return mask_api_key(doubao_tts_credentials().api_key)

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            supported_tasks=["speech"],
            supported_params=[
                "prompt",
                "ssml",
                "voice_id",
                "mood",
                "speed",
                "language_boost",
                "language_code",
                "output_format",
                "sample_rate",
                "bit_rate",
                "volume",
                "pitch",
                "instructions",
                "fidelity_boost",
                "similarity_boost",
                "dialect_boost",
                "enable_subtitle",
                "pronunciation_dictionary",
                "session_id",
                "text_normalization",
                "enable_markdown_filter",
                "enable_inline_tag",
                "max_length_to_filter_parenthesis",
                "silence_duration",
                "watermark",
            ],
            output_mime=["audio/mpeg", "audio/pcm", "audio/ogg"],
            mode="sync",
            priority=70,
        )

    async def execute(
        self,
        request: GenerationRequest,
        node: NodeDef,
        *,
        on_progress=None,
    ) -> NodeOutput:
        if node.mapper_func is None:
            raise RuntimeError(f"DoubaoTTS3 节点 {node.name} 缺少 mapper_func")
        if on_progress is not None:
            await on_progress(ProgressEvent(stage="running", percent=20, message="豆包语音合成 3.0 合成中"))
        result = await node.mapper_func(request, self.api)
        if on_progress is not None:
            await on_progress(ProgressEvent(stage="done", percent=100, message="完成"))
        if isinstance(result, NodeOutput):
            return result
        if not isinstance(result, GenerationResult):
            raise RuntimeError(f"DoubaoTTS3 节点 {node.name} 返回了无法处理的类型: {type(result)}")
        out = NodeOutput.from_result(result)
        for key, value in result.usage.items():
            out.usage[key] = value
        for key, value in result.raw.items():
            out.raw[key] = value
        return out


__all__ = ["DoubaoTts3Adapter"]
