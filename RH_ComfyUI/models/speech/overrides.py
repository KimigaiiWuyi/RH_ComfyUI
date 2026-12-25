"""语音模态的编程式模型类 — 参考音频一等公民 + 各家情绪风格声明

情绪处理已上移到基类(DigitalHumanSpeechBase.normalize),这里各模型只声明
emotion_style(内联/自然语言/枚举),新增模型挑一个风格即可,无需重写逻辑。
"""

from __future__ import annotations

from ..bridge import SpeechPipelineModel
from ...core.base.errors import ValidationError
from ...core.schema.card import ModelCard
from ...core.base.emotion import EmotionStyle
from ...utils.core.request import GenerationRequest
from ...utils.core.pipeline import NodeDef
from ...utils.mappers.seed_audio import validate_seed_audio_request
from ...utils.mappers.doubao_tts3 import validate_doubao_tts3_request
from ...utils.backends.minimax.config import (
    minimax_disabled_reason,
    is_minimax_model_enabled,
)
from ...utils.mappers.qwen_tts_billing import QWEN_INSTRUCTION_LIMIT, qwen_weighted_chars
from ...utils.backends.dashscope.config import (
    dashscope_disabled_reason,
    is_dashscope_model_enabled,
)
from ...utils.mappers.seed_audio_billing import normalize_seed_audio_non_audio_mentions
from ...utils.backends.gemini_image.config import (
    gemini_disabled_reason,
    is_gemini_model_enabled,
)


class IndexTTS2Model(SpeechPipelineModel):
    """IndexTTS2:自然中文 TTS,支持参考音频音色克隆与情绪指令

    参考音频数据流:音频输入口 → HTTP payload.reference_audio
    → GenerationRequest.reference_audio → 本模型 schema 的 reference_audio 端口
    → 工作流的 LoadAudio 节点(由既有 mapper 消费)。
    """

    emotion_style = EmotionStyle.NATURAL_LANGUAGE

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supports_voice_clone = True
        self.supports_mood = True
        self.card = ModelCard(
            description=node.description or "本地 IndexTTS2 语音合成,中文发音准确,支持音色克隆与情绪",
            strengths=["中文自然", "参考音频克隆", "情绪/语气控制", "本地零 API 费"],
            categories=["有声内容", "配音", "数字人语音"],
            weaknesses=["不适合唱歌与方言"],
            languages=["zh"],
        )


class IndexTTS25Model(SpeechPipelineModel):
    """IndexTTS2.5: RunningHub AI 应用上的 IndexTTS 2.5

    参考音频数据流:音频输入口 → HTTP payload.reference_audio
    → GenerationRequest.reference_audio → schema 的 reference_audio 端口
    → rh_app 声明式映射 type=upload_audio,写入 AI 应用节点 2.audio。
    情绪走独立自由文本(节点 8.text),如「开心」「高兴」。
    """

    emotion_style = EmotionStyle.NATURAL_LANGUAGE

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supports_voice_clone = True
        self.supports_mood = True
        self.card = ModelCard(
            description=node.description or "IndexTTS2.5 云端语音合成,中文发音准确,支持音色克隆与情绪",
            strengths=["中文自然", "参考音频克隆", "情绪/语气控制", "云端无需本地 GPU"],
            categories=["有声内容", "配音", "数字人语音"],
            weaknesses=["不适合唱歌与方言"],
            languages=["zh"],
        )


class MinimaxSpeechModel(SpeechPipelineModel):
    """MiniMax T2A:情绪走固定枚举 —— 枚举外的情绪(含中文自由描述)自动收敛/丢弃"""

    emotion_style = EmotionStyle.ENUM
    emotion_enum = [
        "happy",
        "sad",
        "angry",
        "fearful",
        "disgusted",
        "surprised",
        "calm",
        "fluent",
        "whisper",
    ]

    async def check_available(self) -> bool:
        if not is_minimax_model_enabled(self.name):
            return False
        return await super().check_available()

    async def unavailable_reason(self) -> str:
        disabled = minimax_disabled_reason(self.name, self.display_name)
        if disabled is not None:
            return disabled
        return await super().unavailable_reason()


class FishTtsModel(SpeechPipelineModel):
    """Fish Audio S2:情绪用正文内联 [tag],支持句中定位与叠加;自动音色克隆"""

    emotion_style = EmotionStyle.INLINE_BRACKET

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = ModelCard(
            description=node.description or "Fish Audio S2 语音合成,多语言,内联情绪细粒度可控,自动音色克隆",
            strengths=["多语言", "内联情绪细粒度可控", "自动音色克隆", "自然韵律"],
            categories=["有声内容", "配音", "数字人语音"],
            languages=["zh", "en", "ja"],
        )


class GeminiTtsModel(SpeechPipelineModel):
    """Gemini 3.8 Flash-Lite TTS:风格走 mood,不进正文。"""

    emotion_style = EmotionStyle.NATURAL_LANGUAGE
    max_text_length = 4000

    async def check_available(self) -> bool:
        if not is_gemini_model_enabled(self.name):
            return False
        return await super().check_available()

    async def unavailable_reason(self) -> str:
        disabled = gemini_disabled_reason(self.name, self.display_name)
        if disabled is not None:
            return disabled
        return await super().unavailable_reason()


class QwenTtsModel(SpeechPipelineModel):
    """Qwen-Audio TTS:风格走 instruction,汉字按 2 计,上限 100。"""

    emotion_style = EmotionStyle.NATURAL_LANGUAGE
    max_text_length = 20000

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        mood = request.mood
        if not isinstance(mood, str) or not mood.strip():
            return
        units = qwen_weighted_chars(mood)
        if units > QWEN_INSTRUCTION_LIMIT:
            raise ValidationError(
                f"{self.display_name} 的风格指令长度为 {units},超过 {QWEN_INSTRUCTION_LIMIT}(汉字按 2 计)"
            )

    async def check_available(self) -> bool:
        if not is_dashscope_model_enabled(self.name):
            return False
        return await super().check_available()

    async def unavailable_reason(self) -> str:
        disabled = dashscope_disabled_reason(self.name, self.display_name)
        if disabled is not None:
            return disabled
        return await super().unavailable_reason()


class DoubaoSeedAudio15Model(SpeechPipelineModel):
    """Doubao-Seed-Audio-1.5:多模态音频生成、音频分轨(≤6轨)、视频翻配(30语种)。

    通过基类 audio_mention_template 把 [@参考音频N] 归一为 @音频N 并保留完整
    audio_refs 列表,支持图片/视频/多音频参考、成品视频与 SRT/JSONL 字幕输出。
    """

    emotion_style = EmotionStyle.NATURAL_LANGUAGE
    max_text_length = 10000
    allow_empty_prompt = True
    audio_mention_template = "@音频{index}"

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = ModelCard(
            description=node.description or "火山方舟多模态音频生成:文生/音视频参考/音频分轨/视频翻配",
            strengths=[
                "单次最长 6 分钟",
                "多模态参考(图/视频/最多6段音频或音色)",
                "音频分轨(人声/音效/BGM/复合轨)",
                "30语种视频翻配与双语字幕",
                "全要素时间线编排",
            ],
            categories=["有声内容", "配音", "音效配乐", "音频分轨", "视频翻配"],
            weaknesses=["非流式模型,不适合实时对话", "参考图片不能与音视频同传"],
            languages=["zh", "en", "ja", "ko", "de", "fr", "es-MX", "pt-BR"],
        )

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        """规范化 [@参考视频N]/[@参考图片N](纯提及剥离,句中转「该视频/该图片」),保留 @音频N。"""
        request = super().normalize(request)
        if request.prompt:
            request.prompt = normalize_seed_audio_non_audio_mentions(request.prompt)
        return request

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        validate_seed_audio_request(request, display_name=self.display_name)

    async def unavailable_reason(self) -> str:
        notes: list[str] = []
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            notes.append(f"{binding.channel.name}: {await binding.channel.unavailable_reason()}")
        if notes:
            return f"{self.display_name} 不可用({'; '.join(notes)})"
        return f"{self.display_name} 无可用供应商"


class DoubaoSeedTts3Model(SpeechPipelineModel):
    """Doubao-Seed-TTS-3.0:行内情感/副语言标签 + 自然语言指令混合模式。

    emotion_style=HYBRID:把显式情绪块 <<EMO:...>> 展开为行内 [tag],
    同时完整保留 mood 给 voice_settings.instructions。
    """

    emotion_style = EmotionStyle.HYBRID
    max_text_length = 10000
    allow_empty_prompt = True

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = ModelCard(
            description=node.description or "豆包语音合成大模型 3.0:82 种行内标签、100+ 语种与 17 种中文方言",
            strengths=[
                "82种行内情感与副语言标签",
                "自然语言指令与方言增强",
                "100+语种与17种中文方言",
                "字词级字幕对齐与SSML支持",
                "发音词典与多轮上下文一致",
            ],
            categories=["有声内容", "配音", "数字人语音", "多语种播报"],
            weaknesses=["3.0仅兼容3.0预置音色或账号自有复刻音色(不兼容2.0/1.0音色)"],
            languages=["zh", "en", "ja", "ko", "yue", "de", "fr", "es", "ru"],
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        validate_doubao_tts3_request(request, display_name=self.display_name)

    async def unavailable_reason(self) -> str:
        notes: list[str] = []
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            notes.append(f"{binding.channel.name}: {await binding.channel.unavailable_reason()}")
        if notes:
            return f"{self.display_name} 不可用({'; '.join(notes)})"
        return f"{self.display_name} 无可用供应商"


__all__ = [
    "IndexTTS2Model",
    "IndexTTS25Model",
    "MinimaxSpeechModel",
    "FishTtsModel",
    "GeminiTtsModel",
    "QwenTtsModel",
    "DoubaoSeedAudio15Model",
    "DoubaoSeedTts3Model",
]
