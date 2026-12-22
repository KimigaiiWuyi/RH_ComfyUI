"""Doubao-Seed-TTS-3.0 请求映射与多产物解包。

支持全部 3.0 特性:
- 82 个行内情感/副语言标签(经基类 EmotionStyle.HYBRID 展开 <<EMO:...>> 并保留 mood)
- voice_settings(speed / volume / pitch / instructions / fidelity_boost / similarity_boost / dialect_boost)
- 100+ 语种与 17 种中文方言(language_code)
- 字词级字幕对齐(enable_subtitle → outputs["subtitles_json"] + metadata["alignments"])
- SSML(与 text 互斥)、发音词典(pronunciation_dictionary.tone)、session_id、文本归一化、Markdown/LaTeX 过滤、
  括号过滤(max_length_to_filter_parenthesis)、尾静音(silence_duration)、水印(watermark.aigc_watermark)
"""

from __future__ import annotations

import json
from collections.abc import Callable, Awaitable

from ..core.types import NodeOutput
from ..core.request import GenerationRequest
from ...core.base.errors import ValidationError
from ..backends.doubao_tts.api import DoubaoTts3API
from ..backends.doubao_tts.config import DOUBAO_TTS3_MODEL_NAME
from ..backends.doubao_tts.voices import DOUBAO_TTS3_DEFAULT_VOICE

DOUBAO_TTS3_FORMATS: tuple[str, ...] = ("mp3", "pcm", "ogg_opus")
DOUBAO_TTS3_SAMPLE_RATES: tuple[int, ...] = (8000, 16000, 22050, 24000, 32000, 44100, 48000)
DOUBAO_TTS3_BIT_RATES: tuple[int, ...] = (64000, 160000)
DOUBAO_TTS3_MAX_TEXT_LEN: int = 10_000


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _as_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _as_bool(value: object, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return default


def _resolve_ssml(params: dict[str, object]) -> str:
    if "ssml" in params and isinstance(params["ssml"], str):
        return params["ssml"].strip()
    return ""


def _resolve_voice_id(request: GenerationRequest) -> str:
    if isinstance(request.voice_id, str) and request.voice_id.strip():
        return request.voice_id.strip()
    return DOUBAO_TTS3_DEFAULT_VOICE


def _resolve_language_code(request: GenerationRequest) -> str:
    params = request.params
    if "language_code" in params and isinstance(params["language_code"], str) and params["language_code"].strip():
        return params["language_code"].strip()
    if isinstance(request.language_boost, str) and request.language_boost.strip():
        return request.language_boost.strip()
    return "auto"


def _resolve_instructions(request: GenerationRequest) -> list[str]:
    items: list[str] = []
    if isinstance(request.mood, str) and request.mood.strip():
        items.append(request.mood.strip())
    params = request.params
    if "instructions" in params:
        raw = params["instructions"]
        if isinstance(raw, str) and raw.strip():
            if raw.strip() not in items:
                items.append(raw.strip())
        elif isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, str) and entry.strip() and entry.strip() not in items:
                    items.append(entry.strip())
    return items


def _resolve_output_format(params: dict[str, object]) -> tuple[str, int, int | None]:
    raw_fmt = params["output_format"] if "output_format" in params else "mp3"
    fmt = raw_fmt.strip().lower() if isinstance(raw_fmt, str) and raw_fmt.strip() else "mp3"
    default_sr = 48000 if fmt == "ogg_opus" else 24000
    sr_raw = params["sample_rate"] if "sample_rate" in params else None
    sr = _as_int(sr_raw) if sr_raw is not None else default_sr
    if sr_raw is not None and sr is None:
        raise ValidationError(f"Doubao-Seed-TTS-3.0 sample_rate 必须为整数,当前: {sr_raw!r}")
    assert sr is not None

    br_raw = params["bit_rate"] if "bit_rate" in params else None
    if fmt == "pcm":
        if br_raw is not None:
            raise ValidationError("Doubao-Seed-TTS-3.0 输出格式 pcm 不支持指定 bit_rate")
        return (fmt, sr, None)
    br = _as_int(br_raw) if br_raw is not None else 64000
    if br_raw is not None and br is None:
        raise ValidationError(f"Doubao-Seed-TTS-3.0 bit_rate 必须为整数,当前: {br_raw!r}")
    assert br is not None
    return (fmt, sr, br)


def _resolve_pronunciation_tone(params: dict[str, object]) -> list[str]:
    if "pronunciation_dictionary" not in params or params["pronunciation_dictionary"] is None:
        return []
    raw = params["pronunciation_dictionary"]
    if isinstance(raw, dict):
        raw_tone = raw["tone"] if "tone" in raw else None
        if isinstance(raw_tone, list):
            return [t.strip() for t in raw_tone if isinstance(t, str) and t.strip()]
        raise ValidationError("Doubao-Seed-TTS-3.0 pronunciation_dictionary.tone 必须为字符串数组")
    if isinstance(raw, list):
        return [t.strip() for t in raw if isinstance(t, str) and t.strip()]
    raise ValidationError("Doubao-Seed-TTS-3.0 pronunciation_dictionary 必须为 {tone: [...]} 或规则数组")


def validate_doubao_tts3_request(
    request: GenerationRequest,
    *,
    display_name: str = "Doubao-Seed-TTS-3.0",
) -> None:
    """无网络、无副作用校验豆包语音合成 3.0 全部参数约束。"""
    params = request.params
    prompt = (request.prompt or "").strip()
    ssml = _resolve_ssml(params)

    if prompt and ssml:
        raise ValidationError(f"{display_name} 的 text(prompt) 与 ssml 互斥,不能同时传入")
    if not prompt and not ssml:
        raise ValidationError(f"{display_name} 必须提供合成文本(prompt)或 ssml")
    if prompt and len(prompt) > DOUBAO_TTS3_MAX_TEXT_LEN:
        raise ValidationError(f"{display_name} 文本长度 {len(prompt)} 超过上限 {DOUBAO_TTS3_MAX_TEXT_LEN} 字符")

    if not (0.5 <= request.speed <= 2.0):
        raise ValidationError(f"{display_name} speed 须在 [0.5, 2.0],当前 {request.speed}")

    if "volume" in params and params["volume"] is not None:
        vol = _as_float(params["volume"])
        if vol is None or not (0.5 <= vol <= 2.0):
            raise ValidationError(f"{display_name} volume 须在 [0.5, 2.0],当前 {params['volume']!r}")

    if "pitch" in params and params["pitch"] is not None:
        pitch = _as_int(params["pitch"])
        if pitch is None or not (-12 <= pitch <= 12):
            raise ValidationError(f"{display_name} pitch 须为 [-12, 12] 整数,当前 {params['pitch']!r}")

    fmt, sr, br = _resolve_output_format(params)
    if fmt not in DOUBAO_TTS3_FORMATS:
        raise ValidationError(f"{display_name} 不支持输出格式 {fmt!r},可选: {list(DOUBAO_TTS3_FORMATS)}")
    if fmt == "ogg_opus":
        if sr != 48000:
            raise ValidationError(f"{display_name} 输出格式 ogg_opus 采样率固定为 48000 Hz,当前 {sr}")
    elif sr not in DOUBAO_TTS3_SAMPLE_RATES:
        raise ValidationError(f"{display_name} 不支持采样率 {sr},可选: {list(DOUBAO_TTS3_SAMPLE_RATES)}")

    if br is not None:
        if br not in DOUBAO_TTS3_BIT_RATES:
            raise ValidationError(f"{display_name} 不支持码率 {br},可选: {list(DOUBAO_TTS3_BIT_RATES)}")
        if fmt == "mp3" and sr == 8000 and br != 64000:
            raise ValidationError(f"{display_name} mp3 采样率 8000 Hz 时码率仅支持 64000 bps")

    if "max_length_to_filter_parenthesis" in params and params["max_length_to_filter_parenthesis"] is not None:
        mlen = _as_int(params["max_length_to_filter_parenthesis"])
        if mlen is None or not (0 <= mlen <= 100):
            raise ValidationError(f"{display_name} max_length_to_filter_parenthesis 须在 [0, 100]")

    if "silence_duration" in params and params["silence_duration"] is not None:
        sil = _as_int(params["silence_duration"])
        if sil is None or not (0 <= sil <= 30000):
            raise ValidationError(f"{display_name} silence_duration 须在 [0, 30000] ms")

    _resolve_pronunciation_tone(params)


def build_doubao_tts3_payload(
    request: GenerationRequest,
    *,
    model_id: str = DOUBAO_TTS3_MODEL_NAME,
) -> tuple[str, dict[str, object]]:
    """构造豆包语音合成 3.0 HTTP 流式接口 (voice_id, JSON body)。"""
    validate_doubao_tts3_request(request)
    params = request.params
    voice_id = _resolve_voice_id(request)
    ssml = _resolve_ssml(params)
    fmt, sr, br = _resolve_output_format(params)

    output_format_obj: dict[str, object] = {
        "format": fmt,
        "sample_rate": sr,
    }
    if br is not None:
        output_format_obj["bit_rate"] = br

    vol = _as_float(params["volume"]) if "volume" in params and params["volume"] is not None else 1.0
    pitch = _as_int(params["pitch"]) if "pitch" in params and params["pitch"] is not None else 0
    instructions = _resolve_instructions(request)
    fidelity_boost = _as_bool(params["fidelity_boost"] if "fidelity_boost" in params else True, default=True)
    similarity_boost = _as_bool(params["similarity_boost"] if "similarity_boost" in params else False, default=False)
    dialect_boost = _as_bool(params["dialect_boost"] if "dialect_boost" in params else False, default=False)

    voice_settings: dict[str, object] = {
        "speed": float(request.speed),
        "volume": vol if vol is not None else 1.0,
        "pitch": pitch if pitch is not None else 0,
        "instructions": instructions,
        "fidelity_boost": fidelity_boost,
        "similarity_boost": similarity_boost,
        "dialect_boost": dialect_boost,
    }

    body: dict[str, object] = {
        "model_id": model_id,
        "language_code": _resolve_language_code(request),
        "output_format": output_format_obj,
        "voice_settings": voice_settings,
    }
    if ssml:
        body["ssml"] = ssml
    else:
        body["text"] = (request.prompt or "").strip()

    enable_subtitle = _as_bool(params["enable_subtitle"] if "enable_subtitle" in params else False, default=False)
    if enable_subtitle:
        body["enable_subtitle"] = True

    tone_rules = _resolve_pronunciation_tone(params)
    if tone_rules:
        body["pronunciation_dictionary"] = {"tone": tone_rules}

    if "session_id" in params and isinstance(params["session_id"], str) and params["session_id"].strip():
        body["session_id"] = params["session_id"].strip()

    if request.watermark:
        body["watermark"] = {"aigc_watermark": True}

    if "text_normalization" in params and params["text_normalization"] is not None:
        body["text_normalization"] = _as_bool(params["text_normalization"], default=True)
    if "enable_markdown_filter" in params and params["enable_markdown_filter"] is not None:
        body["enable_markdown_filter"] = _as_bool(params["enable_markdown_filter"], default=False)
    if not ssml and "enable_inline_tag" in params and params["enable_inline_tag"] is not None:
        body["enable_inline_tag"] = _as_bool(params["enable_inline_tag"], default=True)
    if "max_length_to_filter_parenthesis" in params and params["max_length_to_filter_parenthesis"] is not None:
        mlen = _as_int(params["max_length_to_filter_parenthesis"])
        if mlen is not None and mlen > 0:
            body["max_length_to_filter_parenthesis"] = mlen
    if "silence_duration" in params and params["silence_duration"] is not None:
        sil = _as_int(params["silence_duration"])
        if sil is not None and sil > 0:
            body["silence_duration"] = sil

    return (voice_id, body)


async def doubao_tts3_mapper(
    request: GenerationRequest,
    api: DoubaoTts3API,
    *,
    model: str = DOUBAO_TTS3_MODEL_NAME,
) -> NodeOutput:
    """调用豆包语音合成 3.0 流式接口并装配音频与可选字词时间戳。"""
    voice_id, body = build_doubao_tts3_payload(request, model_id=model)
    result = await api.synthesize(voice_id, body)

    outputs: dict[str, object] = {"main": result.audio}
    metadata: dict[str, object] = {
        "voice_id": voice_id,
        "output_format": result.output_format,
    }
    if result.session_id:
        metadata["session_id"] = result.session_id
    if result.alignments:
        outputs["subtitles_json"] = json.dumps(result.alignments, ensure_ascii=False).encode("utf-8")
        metadata["alignments"] = result.alignments

    return NodeOutput(
        status="ok",
        output_type="audio",
        data=result.audio,
        mime_type=result.mime_type,
        outputs=outputs,
        usage=dict(result.usage),
        raw=dict(result.raw),
        metadata=metadata,
    )


def doubao_tts3_mapper_for(
    model: str = DOUBAO_TTS3_MODEL_NAME,
) -> Callable[[GenerationRequest, DoubaoTts3API], Awaitable[NodeOutput]]:
    async def _mapper(request: GenerationRequest, api: DoubaoTts3API) -> NodeOutput:
        return await doubao_tts3_mapper(request, api, model=model)

    return _mapper


__all__ = [
    "DOUBAO_TTS3_FORMATS",
    "DOUBAO_TTS3_SAMPLE_RATES",
    "DOUBAO_TTS3_BIT_RATES",
    "DOUBAO_TTS3_MAX_TEXT_LEN",
    "validate_doubao_tts3_request",
    "build_doubao_tts3_payload",
    "doubao_tts3_mapper",
    "doubao_tts3_mapper_for",
]
