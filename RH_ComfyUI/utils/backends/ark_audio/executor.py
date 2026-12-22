"""火山方舟音频生成 Adapter(name="ark_audio")。"""

from __future__ import annotations

from .api import ArkAudioAPI
from ..base import Adapter
from .config import ark_audio_credentials
from ...audit_key import mask_api_key
from ...core.types import NodeOutput, ProgressEvent, CapabilityManifest
from ...core.request import GenerationResult, GenerationRequest
from ...core.pipeline import NodeDef


class ArkAudioAdapter(Adapter):
    """火山方舟 Seed-Audio-1.5 同步音频生成后端适配器。"""

    name = "ark_audio"

    def __init__(self) -> None:
        self.api = ArkAudioAPI()

    async def check_available(self) -> bool:
        return self.api.is_configured()

    async def get_unavailable_reason(self) -> str:
        creds = ark_audio_credentials()
        if not creds.enabled:
            return "未启用火山 ARK 供应商,请在 Web 控制台启用 Seedance_Enable_ark"
        if not creds.api_key:
            return "未配置火山 ARK API Key,请在 Web 控制台配置 Seedance_apikey_ark"
        return "火山方舟音频服务暂不可用"

    def audit_key_prefix(self) -> str:
        return mask_api_key(ark_audio_credentials().api_key)

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            supported_tasks=["speech"],
            supported_params=[
                "prompt",
                "task_mode",
                "images",
                "video_refs",
                "audio_refs",
                "reference_audio",
                "source_audio",
                "voice_id",
                "speaker_ids",
                "speed",
                "output_format",
                "sample_rate",
                "speech_rate",
                "loudness_rate",
                "pitch_rate",
                "include",
                "target_language",
                "dialogue_enhancement",
                "custom_subtitle",
                "glossaries",
                "dubbing_config",
                "watermark",
            ],
            output_mime=["audio/wav", "audio/mpeg", "audio/pcm", "audio/ogg"],
            mode="sync",
            priority=72,
        )

    async def execute(
        self,
        request: GenerationRequest,
        node: NodeDef,
        *,
        on_progress=None,
    ) -> NodeOutput:
        if node.mapper_func is None:
            raise RuntimeError(f"ArkAudio 节点 {node.name} 缺少 mapper_func")
        if on_progress is not None:
            await on_progress(ProgressEvent(stage="running", percent=20, message="火山方舟音频生成中"))
        result = await node.mapper_func(request, self.api)
        if on_progress is not None:
            await on_progress(ProgressEvent(stage="done", percent=100, message="完成"))
        if isinstance(result, NodeOutput):
            return result
        if not isinstance(result, GenerationResult):
            raise RuntimeError(f"ArkAudio 节点 {node.name} 返回了无法处理的类型: {type(result)}")
        out = NodeOutput.from_result(result)
        for key, value in result.usage.items():
            out.usage[key] = value
        for key, value in result.raw.items():
            out.raw[key] = value
        return out


__all__ = ["ArkAudioAdapter"]
