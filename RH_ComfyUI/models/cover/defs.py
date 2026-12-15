"""models/cover/defs.py — 翻唱(音乐 / 音色翻唱)编程式模型定义

当前内置模型:
- RhVoiceCoverDef (`rh_voice_cover`): RunningHub AI App 2132385327657603074
  - 节点 2.audio = source_audio(需要模仿的原曲音频)
  - 节点 3.audio = reference_audio(角色干声,用于参考音色)
"""

from __future__ import annotations

from ..bridge import CoverPipelineModel
from ...core.schema.card import ModelCard
from ...utils.core.types import PortSpec, PortType, CapabilityManifest
from ...utils.core.request import TaskType, GenerationRequest
from ...utils.core.pipeline import NodeDef


class RhVoiceCoverDef(CoverPipelineModel):
    """RH AI翻唱 — RunningHub AI App 2132385327657603074

    走 rh_app OpenAPI v2(nodeInfoList),凭证复用 RH_apikey。
    节点 2.audio = 原曲音频(source_audio),节点 3.audio = 角色干声(reference_audio)。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())
        self.card = ModelCard(
            description=self.node.description or "输入原曲与角色干声,进行 AI 音色翻唱",
            strengths=["保留原曲旋律与唱法", "还原角色干声音色", "云端无需本地 GPU"],
            categories=["翻唱", "AI翻唱", "音乐翻唱", "音色翻唱", "AI唱歌"],
            weaknesses=["不支持纯文本朗读(请用语音合成模型)", "不支持纯文本原创作曲(请用音乐生成模型)"],
            languages=["zh", "en", "ja"],
        )

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="rh_voice_cover",
            display_name="RH AI翻唱",
            task_type=TaskType("cover"),
            backend="rh_app",
            point_cost=10,
            description="原曲 + 角色干声，AI 音色翻唱",
            knowledge_content=(
                "RH AI翻唱(rh_voice_cover)是基于 RunningHub AI 应用 2132385327657603074 实现的音乐/音色翻唱模型。"
                "\n"
                "优势：保留原曲的旋律、节奏与演唱风格，同时将人声替换为目标角色的干声音色。"
                "\n"
                "输入：source_audio(节点 2)为需要模仿翻唱的原曲音频；"
                "reference_audio(节点 3)为角色干声(用来参考目标音色)。两路音频均为必填，无需文本提示词。"
                "\n"
                "适用场景：AI 翻唱、音乐翻唱、音色翻唱、AI 唱歌、让指定角色唱某首原曲。"
                "\n"
                "不适用场景：纯文本朗读/配音（请用语音合成模型如 s2.1-pro / IndexTTS2.5）；"
                "无原曲的纯文本原创作曲/配乐（请用音乐生成模型 ace_step1.5）。"
                "\n"
                "凭证：复用 RH_apikey（RunningHub 通用 key）。"
                "\n"
            ),
            requirements=["rh_apikey"],
            workflow_file="2132385327657603074",
            mode="declarative",
            mappings=[
                {
                    "source": "source_audio",
                    "target": "2.audio",
                    "type": "upload_audio",
                    "description": "audio",
                },
                {
                    "source": "reference_audio",
                    "target": "3.audio",
                    "type": "upload_audio",
                    "description": "audio",
                },
            ],
            inputs={
                "source_audio": PortSpec(
                    type=PortType.AUDIO,
                    required=True,
                    mime_types=["audio/mpeg", "audio/wav", "audio/ogg", "audio/flac", "audio/mp4"],
                    title="原曲音频",
                    description="需要模仿翻唱的原曲音频（节点 2，支持 mp3/wav/flac 等）",
                ),
                "reference_audio": PortSpec(
                    type=PortType.AUDIO,
                    required=True,
                    mime_types=["audio/mpeg", "audio/wav", "audio/ogg", "audio/flac", "audio/mp4"],
                    title="角色干声",
                    description="用于参考音色的角色干声音频（节点 3，纯净人声，支持 wav/mp3 等）",
                ),
            },
            outputs={
                "audio": PortSpec(type=PortType.OUTPUT_AUDIO, description="翻唱生成的音频"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["cover"],
                mode="async_poll",
                priority=80,
            ),
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """固定价格:10 积分/次。"""
        return self.point_cost

    def point_range(self) -> tuple[int, int]:
        """积分范围:固定值(min=max=point_cost)。"""
        return (self.point_cost, self.point_cost)


ALL_MODELS = [RhVoiceCoverDef]
