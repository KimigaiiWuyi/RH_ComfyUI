"""Doubao-Seed-Audio-1.5 请求映射与多产物解包。

覆盖四类互斥任务:
1. 文生音频(text_to_audio): 文本 → 音频 + 可选字幕
2. 多模态参考生音频(reference): 文本 + (图片≤1 | 视频≤1 + 音频/音色≤6) → 音频 + 可选视频/字幕
3. 音频分轨(separate): 文本 + 1 段待分轨音频 → 最多 6 条音轨(speaker/sfx/bgm/composite)
4. 视频翻配(dubbing): 1 段待翻配视频 + dubbing_config(30 语种/外部字幕/术语词/人声增强)
   → 音频 + 可选配音视频 + 源/目标语言字幕
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Awaitable

from ..core.types import MediaRef, MediaKind, NodeOutput, ContentItemType, sniff_mime_for_kind_known
from ..core.request import GenerationRequest
from ...core.media_host import MediaPublishError, materialize
from ...core.base.errors import ChannelError, ValidationError
from .seed_audio_billing import SeedAudioTaskMode, resolve_seed_audio_task_mode
from ...core.channels.failure import Phase, FailureKind
from ..backends.ark_audio.api import ArkAudioAPI
from ..backends.ark_audio.config import ARK_AUDIO_UPSTREAM_MODEL

SEED_AUDIO_OUTPUT_FORMATS: tuple[str, ...] = ("wav", "mp3", "pcm", "ogg_opus")
SEED_AUDIO_SAMPLE_RATES: tuple[int, ...] = (8000, 16000, 24000, 32000, 44100, 48000)

SEED_AUDIO_DUBBING_LANGUAGES: tuple[str, ...] = (
    "zh",
    "en",
    "ja",
    "ko",
    "de",
    "fr",
    "pt-BR",
    "th",
    "id",
    "vi",
    "ms",
    "fil",
    "it",
    "ru",
    "nl",
    "pl",
    "tr",
    "sv",
    "es-ES",
    "es-MX",
    "ar",
    "pt-PT",
    "fi",
    "da",
    "no",
    "cs",
    "hu",
    "el",
    "ro",
    "hi",
)

SEED_AUDIO_DIALOGUE_ENHANCEMENT: tuple[str, ...] = ("off", "low", "medium", "high")

SEED_AUDIO_INCLUDE_OPTIONS: tuple[str, ...] = (
    "video_url",
    "subtitles.srt",
    "subtitles.jsonl",
    "subtitles_source.srt",
    "subtitles_source.jsonl",
)

_GENERATION_INCLUDES: frozenset[str] = frozenset({"subtitles.srt", "subtitles.jsonl"})
_VIDEO_REF_INCLUDES: frozenset[str] = frozenset({"video_url", "subtitles.srt", "subtitles.jsonl"})
_DUBBING_INCLUDES: frozenset[str] = frozenset(SEED_AUDIO_INCLUDE_OPTIONS)
_MAX_PROMPT_CHARS: int = 10_000
_MAX_REF_AUDIOS: int = 6
_MAX_GLOSSARIES: int = 20
_MAX_REF_AUDIO_BYTES: int = 15 * 1024 * 1024
_MAX_SEPARATE_AUDIO_BYTES: int = 90 * 1024 * 1024
_MAX_REF_IMAGE_BYTES: int = 10 * 1024 * 1024


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, object] = {}
    for key, item in value.items():
        if isinstance(key, str):
            out[key] = item
    return out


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


def _parse_include(params: dict[str, object]) -> list[str]:
    if "include" not in params:
        return []
    raw = params["include"]
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return parts
    if isinstance(raw, list):
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    return []


def _format_voice_uri(raw: str) -> str:
    """归一化固定音色引用:支持 speaker:// / file:// / 裸 file-v-... / 裸 speaker_id。"""
    token = raw.strip()
    if token.startswith(("speaker://", "file://", "http://", "https://", "data:")):
        return token
    if token.startswith("file-"):
        return f"file://{token}"
    return f"speaker://{token}"


def _collect_speaker_uris(request: GenerationRequest) -> list[str]:
    uris: list[str] = []
    if isinstance(request.voice_id, str) and request.voice_id.strip():
        uris.append(_format_voice_uri(request.voice_id))
    params = request.params
    if "speaker_ids" in params:
        raw = params["speaker_ids"]
        if isinstance(raw, str) and raw.strip():
            for part in raw.split(","):
                if part.strip():
                    uris.append(_format_voice_uri(part))
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    uris.append(_format_voice_uri(item))
    return uris


def _collect_media_refs(
    request: GenerationRequest,
) -> tuple[list[MediaRef], list[MediaRef], list[MediaRef]]:
    """收集 (images, videos, audios) 列表,保留传入顺序。"""
    images: list[MediaRef] = []
    videos: list[MediaRef] = []
    audios: list[MediaRef] = []

    if request.ordered_content:
        for item in request.ordered_content:
            if item.media is None:
                continue
            if item.type == ContentItemType.IMAGE:
                images.append(item.media)
            elif item.type == ContentItemType.VIDEO:
                videos.append(item.media)
            elif item.type == ContentItemType.AUDIO:
                audios.append(item.media)

    if not images and request.images:
        for img_bytes in request.images:
            if img_bytes:
                images.append(MediaRef(kind=MediaKind.IMAGE, data=img_bytes))
    if not videos and request.video_refs:
        videos.extend(request.video_refs)
    if not audios:
        if request.audio_refs:
            audios.extend(request.audio_refs)
        elif request.reference_audios:
            for clip in request.reference_audios:
                if clip:
                    audios.append(MediaRef(kind=MediaKind.AUDIO, data=clip))
        elif request.reference_audio:
            audios.append(MediaRef(kind=MediaKind.AUDIO, data=request.reference_audio))
    return (images, videos, audios)


def _collect_separate_audio(request: GenerationRequest) -> MediaRef | None:
    if isinstance(request.source_audio, bytes) and request.source_audio:
        return MediaRef(kind=MediaKind.AUDIO, data=request.source_audio)
    if isinstance(request.audio_payload, bytes) and request.audio_payload:
        return MediaRef(kind=MediaKind.AUDIO, data=request.audio_payload)
    if isinstance(request.reference_audio, bytes) and request.reference_audio:
        return MediaRef(kind=MediaKind.AUDIO, data=request.reference_audio)
    if request.audio_refs:
        return request.audio_refs[0]
    for item in request.ordered_content:
        if item.type == ContentItemType.AUDIO and item.media is not None:
            return item.media
    return None


def _resolve_output_format(params: dict[str, object]) -> str:
    raw = params["output_format"] if "output_format" in params else "wav"
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return "wav"


def _resolve_sample_rate(params: dict[str, object], output_format: str) -> int:
    default_sr = 48000 if output_format == "ogg_opus" else 44100
    if "sample_rate" not in params or params["sample_rate"] is None:
        return default_sr
    parsed = _as_int(params["sample_rate"])
    if parsed is None:
        raise ValidationError(f"sample_rate 必须为整数,当前: {params['sample_rate']!r}")
    return parsed


def _resolve_speech_rate(request: GenerationRequest) -> tuple[int, bool]:
    """解析语速 speech_rate([-50, 100]);返回 (值, 是否显式设置非零)。"""
    params = request.params
    if "speech_rate" in params and params["speech_rate"] is not None:
        val = _as_int(params["speech_rate"])
        if val is None:
            raise ValidationError(f"speech_rate 必须为整数,当前: {params['speech_rate']!r}")
        return (val, True)
    if request.speed != 1.0:
        mapped = int(round((request.speed - 1.0) * 100.0))
        return (mapped, True)
    return (0, False)


def _resolve_dubbing_config(params: dict[str, object]) -> dict[str, object]:
    """合并 dubbing_config 与顶层翻配参数(target_language / dialogue_enhancement / custom_subtitle / glossaries)。"""
    cfg: dict[str, object] = {}
    if "dubbing_config" in params:
        raw_cfg = _as_dict(params["dubbing_config"])
        if raw_cfg is not None:
            cfg.update(raw_cfg)
    for key in ("target_language", "dialogue_enhancement", "custom_subtitle", "glossaries"):
        if key in params and params[key] is not None and key not in cfg:
            cfg[key] = params[key]
    return cfg


def validate_seed_audio_request(
    request: GenerationRequest,
    *,
    display_name: str = "Doubao-Seed-Audio-1.5",
) -> SeedAudioTaskMode:
    """无网络、无副作用校验 Seed-Audio-1.5 的所有跨字段约束,返回解析后的任务模式。"""
    params = request.params
    raw_mode = params["task_mode"] if "task_mode" in params else None
    if (
        isinstance(raw_mode, str)
        and raw_mode.strip()
        and raw_mode.strip().lower()
        not in (
            "auto",
            "text_to_audio",
            "reference",
            "separate",
            "dubbing",
        )
    ):
        raise ValidationError(
            f"{display_name} 不支持的 task_mode={raw_mode!r},"
            "可选: auto / text_to_audio / reference / separate / dubbing"
        )

    mode = resolve_seed_audio_task_mode(request)
    prompt = (request.prompt or "").strip()
    images, videos, audios = _collect_media_refs(request)
    speakers = _collect_speaker_uris(request)
    includes = _parse_include(params)
    output_format = _resolve_output_format(params)
    sample_rate = _resolve_sample_rate(params, output_format)

    if output_format not in SEED_AUDIO_OUTPUT_FORMATS:
        opts = ", ".join(SEED_AUDIO_OUTPUT_FORMATS)
        raise ValidationError(f"{display_name} 不支持输出格式 {output_format!r},可选: {opts}")
    if output_format == "ogg_opus":
        if sample_rate != 48000:
            raise ValidationError(f"{display_name} 输出格式 ogg_opus 仅支持采样率 48000 Hz,当前 {sample_rate}")
    elif sample_rate not in SEED_AUDIO_SAMPLE_RATES:
        raise ValidationError(f"{display_name} 不支持采样率 {sample_rate},可选: {list(SEED_AUDIO_SAMPLE_RATES)}")

    speech_rate, speech_rate_set = _resolve_speech_rate(request)
    loudness_raw = params["loudness_rate"] if "loudness_rate" in params else None
    pitch_raw = params["pitch_rate"] if "pitch_rate" in params else None
    loudness_rate = _as_int(loudness_raw) if loudness_raw is not None else 0
    pitch_rate = _as_int(pitch_raw) if pitch_raw is not None else 0
    if loudness_raw is not None and loudness_rate is None:
        raise ValidationError(f"{display_name} loudness_rate 必须为整数")
    if pitch_raw is not None and pitch_rate is None:
        raise ValidationError(f"{display_name} pitch_rate 必须为整数")
    assert loudness_rate is not None and pitch_rate is not None

    if not (-50 <= speech_rate <= 100):
        raise ValidationError(f"{display_name} speech_rate 须在 [-50, 100],当前 {speech_rate}")
    if not (-50 <= loudness_rate <= 100):
        raise ValidationError(f"{display_name} loudness_rate 须在 [-50, 100],当前 {loudness_rate}")
    if not (-12 <= pitch_rate <= 12):
        raise ValidationError(f"{display_name} pitch_rate 须在 [-12, 12],当前 {pitch_rate}")

    has_prosody_override = speech_rate_set or loudness_raw is not None or pitch_raw is not None
    dubbing_cfg = _resolve_dubbing_config(params)

    for inc in includes:
        if inc not in SEED_AUDIO_INCLUDE_OPTIONS:
            raise ValidationError(
                f"{display_name} 不支持的 include 项 {inc!r},可选: {list(SEED_AUDIO_INCLUDE_OPTIONS)}"
            )

    if mode != "dubbing" and dubbing_cfg:
        raise ValidationError(f"{display_name} 仅视频翻配任务(dubbing)支持 dubbing_config / target_language")

    if mode == "text_to_audio":
        if not prompt:
            raise ValidationError(f"{display_name} 文生音频任务必须提供提示词(prompt)")
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise ValidationError(f"{display_name} 提示词长度 {len(prompt)} 超过上限 {_MAX_PROMPT_CHARS} 字符")
        if images or videos or audios or speakers:
            raise ValidationError(
                f"{display_name} text_to_audio 模式不允许传入参考媒体;多模态参考请使用 reference 模式"
            )
        for inc in includes:
            if inc not in _GENERATION_INCLUDES:
                raise ValidationError(f"{display_name} 文生音频不支持 include={inc!r}")
        return mode

    if mode == "reference":
        if not prompt:
            raise ValidationError(f"{display_name} 多模态参考生音频任务必须提供提示词(prompt)")
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise ValidationError(f"{display_name} 提示词长度 {len(prompt)} 超过上限 {_MAX_PROMPT_CHARS} 字符")
        total_audio_refs = len(audios) + len(speakers)
        if not images and not videos and total_audio_refs == 0:
            raise ValidationError(f"{display_name} reference 模式至少需要提供 1 个参考音频/音色、图片或视频")
        if len(images) > 1:
            raise ValidationError(f"{display_name} 多模态参考生音频最多支持 1 张图片,当前 {len(images)} 张")
        if len(videos) > 1:
            raise ValidationError(f"{display_name} 多模态参考生音频最多支持 1 段视频,当前 {len(videos)} 段")
        if total_audio_refs > _MAX_REF_AUDIOS:
            raise ValidationError(
                f"{display_name} 多模态参考音频(含音色 ID)最多 {_MAX_REF_AUDIOS} 段,当前 {total_audio_refs} 段"
            )
        if images and (videos or total_audio_refs > 0):
            raise ValidationError(f"{display_name} 参考图片不能与参考音频或参考视频同时传入")
        for ref in images:
            if ref.data is not None and len(ref.data) > _MAX_REF_IMAGE_BYTES:
                raise ValidationError(f"{display_name} 单张参考图片不能超过 10 MB")
        for ref in audios:
            if ref.data is not None and len(ref.data) > _MAX_REF_AUDIO_BYTES:
                raise ValidationError(f"{display_name} 单段参考音频不能超过 15 MB")
        allowed_inc = _VIDEO_REF_INCLUDES if videos else _GENERATION_INCLUDES
        for inc in includes:
            if inc not in allowed_inc:
                raise ValidationError(f"{display_name} 当前多模态参考组合不支持 include={inc!r}")
        if "video_url" in includes and speech_rate != 0:
            raise ValidationError(f"{display_name} 输出成品视频(include 包含 video_url)时不支持调整语速 speech_rate")
        return mode

    if mode == "separate":
        if not prompt:
            raise ValidationError(f"{display_name} 音频分轨任务必须提供拆分要求提示词(prompt)")
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise ValidationError(f"{display_name} 提示词长度 {len(prompt)} 超过上限 {_MAX_PROMPT_CHARS} 字符")
        sep_audio = _collect_separate_audio(request)
        if sep_audio is None:
            raise ValidationError(f"{display_name} 音频分轨任务必须提供 1 段待分轨音频(source_audio / audio_refs)")
        if images or videos or speakers:
            raise ValidationError(f"{display_name} 音频分轨任务不支持传入图片、视频或音色 ID")
        if len(request.audio_refs) > 1:
            raise ValidationError(f"{display_name} 音频分轨任务仅支持传入 1 段待分轨音频")
        if sep_audio.data is not None and len(sep_audio.data) > _MAX_SEPARATE_AUDIO_BYTES:
            raise ValidationError(f"{display_name} 待分轨音频不能超过 90 MB")
        if has_prosody_override:
            raise ValidationError(f"{display_name} 音频分轨任务不支持调整 speech_rate / loudness_rate / pitch_rate")
        if includes:
            raise ValidationError(f"{display_name} 音频分轨任务不支持 include 附加产物")
        return mode

    # dubbing
    if prompt:
        raise ValidationError(f"{display_name} 视频翻配任务不支持输入提示词(prompt 须留空)")
    if images or audios or speakers:
        raise ValidationError(f"{display_name} 视频翻配任务仅支持传入 1 段视频,不能传入图片、音频或音色 ID")
    if len(videos) != 1:
        raise ValidationError(f"{display_name} 视频翻配任务必须提供恰好 1 段待翻配视频(video_refs)")
    if has_prosody_override:
        raise ValidationError(f"{display_name} 视频翻配任务不支持调整 speech_rate / loudness_rate / pitch_rate")
    target_lang = dubbing_cfg["target_language"] if "target_language" in dubbing_cfg else None
    if not isinstance(target_lang, str) or not target_lang.strip():
        raise ValidationError(f"{display_name} 视频翻配任务必须指定 target_language(支持 30 种目标语言)")
    if target_lang.strip() not in SEED_AUDIO_DUBBING_LANGUAGES:
        raise ValidationError(
            f"{display_name} 不支持的翻配目标语言 {target_lang!r},可选: {', '.join(SEED_AUDIO_DUBBING_LANGUAGES)}"
        )
    if "dialogue_enhancement" in dubbing_cfg and dubbing_cfg["dialogue_enhancement"] is not None:
        enh = dubbing_cfg["dialogue_enhancement"]
        if not isinstance(enh, str) or enh.strip() not in SEED_AUDIO_DIALOGUE_ENHANCEMENT:
            raise ValidationError(
                f"{display_name} 不支持的 dialogue_enhancement={enh!r},可选: {list(SEED_AUDIO_DIALOGUE_ENHANCEMENT)}"
            )
    has_sub = "custom_subtitle" in dubbing_cfg and dubbing_cfg["custom_subtitle"] is not None
    has_gloss = "glossaries" in dubbing_cfg and bool(dubbing_cfg["glossaries"])
    if has_sub and has_gloss:
        raise ValidationError(f"{display_name} custom_subtitle 与 glossaries 互斥,不能同时传入")
    if has_sub:
        sub_obj = _as_dict(dubbing_cfg["custom_subtitle"])
        if sub_obj is None:
            raise ValidationError(f"{display_name} custom_subtitle 必须为对象 {{format: 'srt', url: '...'}}")
        sub_fmt = sub_obj["format"] if "format" in sub_obj else "srt"
        sub_url = sub_obj["url"] if "url" in sub_obj else ""
        if sub_fmt != "srt":
            raise ValidationError(f"{display_name} custom_subtitle.format 仅支持 'srt'")
        if not isinstance(sub_url, str) or not sub_url.strip().startswith(("http://", "https://", "tos://")):
            raise ValidationError(f"{display_name} custom_subtitle.url 必须为 HTTP(S) URL 或 TOS URI")
    if has_gloss:
        gloss = dubbing_cfg["glossaries"]
        if not isinstance(gloss, list) or len(gloss) > _MAX_GLOSSARIES:
            raise ValidationError(f"{display_name} glossaries 最多传入 {_MAX_GLOSSARIES} 个词对")
        for idx, pair in enumerate(gloss):
            pair_dict = _as_dict(pair)
            src = pair_dict["source"] if pair_dict is not None and "source" in pair_dict else None
            if not isinstance(src, str) or not src.strip():
                raise ValidationError(f"{display_name} glossaries[{idx}] 缺少非空 source 字段")
    for inc in includes:
        if inc not in _DUBBING_INCLUDES:
            raise ValidationError(f"{display_name} 视频翻配不支持 include={inc!r}")
    return mode


def _bytes_to_data_url(data: bytes, mime: str) -> str:
    clean_mime = mime.strip().lower()
    if clean_mime == "audio/mpeg":
        clean_mime = "audio/mp3"
    elif clean_mime == "image/jpg":
        clean_mime = "image/jpeg"
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{clean_mime};base64,{b64}"


async def _resolve_image_url(ref: MediaRef) -> str:
    if ref.url and ref.url.strip():
        return ref.url.strip()
    assert ref.data is not None
    mime = sniff_mime_for_kind_known(ref.data, MediaKind.IMAGE, ref.mime_type) or ref.mime_type or "image/png"
    try:
        hosted = await materialize(ref.data, mime)
    except MediaPublishError as exc:
        raise ChannelError(
            f"[ArkAudio] 参考图外链化失败: {exc}",
            kind=FailureKind.PROVIDER_FAULT,
            phase=Phase.BEFORE_SEND,
            channel="ark_audio",
        ) from exc
    if hosted:
        return hosted
    return _bytes_to_data_url(ref.data, mime)


async def _resolve_audio_url(ref: MediaRef) -> str:
    if ref.url and ref.url.strip():
        return ref.url.strip()
    assert ref.data is not None
    mime = sniff_mime_for_kind_known(ref.data, MediaKind.AUDIO, ref.mime_type) or ref.mime_type or "audio/wav"
    try:
        hosted = await materialize(ref.data, mime)
    except MediaPublishError as exc:
        raise ChannelError(
            f"[ArkAudio] 音频外链化失败: {exc}",
            kind=FailureKind.PROVIDER_FAULT,
            phase=Phase.BEFORE_SEND,
            channel="ark_audio",
        ) from exc
    if hosted:
        return hosted
    return _bytes_to_data_url(ref.data, mime)


async def _resolve_video_url(ref: MediaRef) -> str:
    """方舟视频输入仅支持 HTTP(S) URL 或 TOS URI,不支持 Base64。"""
    if ref.url and ref.url.strip():
        url = ref.url.strip()
        if url.startswith(("http://", "https://", "tos://")):
            return url
        raise ValidationError(f"Doubao-Seed-Audio-1.5 视频仅支持 HTTP(S) URL 或 TOS URI,收到: {url!r}")
    if ref.data is None:
        raise ValidationError("Doubao-Seed-Audio-1.5 视频引用缺少 url 或数据")
    mime = sniff_mime_for_kind_known(ref.data, MediaKind.VIDEO, ref.mime_type) or ref.mime_type or "video/mp4"
    try:
        hosted = await materialize(ref.data, mime)
    except MediaPublishError as exc:
        raise ChannelError(
            f"[ArkAudio] 参考视频外链化失败: {exc}",
            kind=FailureKind.PROVIDER_FAULT,
            phase=Phase.BEFORE_SEND,
            channel="ark_audio",
        ) from exc
    if not hosted:
        raise ValidationError(
            "Doubao-Seed-Audio-1.5 视频输入不支持 Base64,请传入公网 HTTP(S) / TOS 视频链接,或由宿主注册 media_publisher"
        )
    return hosted


async def build_seed_audio_payload(
    request: GenerationRequest,
    *,
    model_id: str = ARK_AUDIO_UPSTREAM_MODEL,
) -> tuple[SeedAudioTaskMode, dict[str, object]]:
    """按任务模式拼装方舟 POST /contents/generations 请求体。"""
    mode = validate_seed_audio_request(request)
    params = request.params
    output_format = _resolve_output_format(params)
    sample_rate = _resolve_sample_rate(params, output_format)
    includes = _parse_include(params)
    prompt = (request.prompt or "").strip()

    content: list[dict[str, object]] = []
    audio_config: dict[str, object] = {"sample_rate": sample_rate}

    if mode == "text_to_audio":
        content.append({"type": "text", "text": prompt})
        speech_rate, _ = _resolve_speech_rate(request)
        loud_raw = params["loudness_rate"] if "loudness_rate" in params else None
        pitch_raw = params["pitch_rate"] if "pitch_rate" in params else None
        loudness = _as_int(loud_raw) if loud_raw is not None else 0
        pitch = _as_int(pitch_raw) if pitch_raw is not None else 0
        audio_config["speech_rate"] = speech_rate
        audio_config["loudness_rate"] = loudness if loudness is not None else 0
        audio_config["pitch_rate"] = pitch if pitch is not None else 0

    elif mode == "reference":
        images, videos, audios = _collect_media_refs(request)
        speakers = _collect_speaker_uris(request)
        content.append({"type": "text", "text": prompt})
        for img_ref in images:
            img_url = await _resolve_image_url(img_ref)
            content.append({"type": "image_url", "image_url": {"url": img_url}, "role": "reference_image"})
        for vid_ref in videos:
            vid_url = await _resolve_video_url(vid_ref)
            content.append({"type": "video_url", "video_url": {"url": vid_url}, "role": "reference_video"})
        for aud_ref in audios:
            aud_url = await _resolve_audio_url(aud_ref)
            content.append({"type": "audio_url", "audio_url": {"url": aud_url}, "role": "reference_audio"})
        for spk_uri in speakers:
            content.append({"type": "audio_url", "audio_url": {"url": spk_uri}, "role": "reference_audio"})

        speech_rate, _ = _resolve_speech_rate(request)
        loud_raw = params["loudness_rate"] if "loudness_rate" in params else None
        pitch_raw = params["pitch_rate"] if "pitch_rate" in params else None
        loudness = _as_int(loud_raw) if loud_raw is not None else 0
        pitch = _as_int(pitch_raw) if pitch_raw is not None else 0
        if "video_url" not in includes:
            audio_config["speech_rate"] = speech_rate
        audio_config["loudness_rate"] = loudness if loudness is not None else 0
        audio_config["pitch_rate"] = pitch if pitch is not None else 0

    elif mode == "separate":
        sep_audio = _collect_separate_audio(request)
        assert sep_audio is not None
        aud_url = await _resolve_audio_url(sep_audio)
        content.append({"type": "text", "text": prompt})
        content.append({"type": "audio_url", "audio_url": {"url": aud_url}, "role": "separate_audio"})

    else:  # dubbing
        _imgs, videos, _auds = _collect_media_refs(request)
        vid_url = await _resolve_video_url(videos[0])
        content.append({"type": "video_url", "video_url": {"url": vid_url}, "role": "dubbing_video"})

    body: dict[str, object] = {
        "model": model_id,
        "content": content,
        "output_format": output_format,
        "audio_config": audio_config,
        "watermark": bool(request.watermark),
    }
    if includes:
        body["include"] = includes
    if mode == "dubbing":
        dub_cfg = _resolve_dubbing_config(params)
        wire_dub: dict[str, object] = {
            "target_language": str(dub_cfg["target_language"]).strip(),
        }
        if "dialogue_enhancement" in dub_cfg and isinstance(dub_cfg["dialogue_enhancement"], str):
            wire_dub["dialogue_enhancement"] = dub_cfg["dialogue_enhancement"].strip()
        if "custom_subtitle" in dub_cfg and dub_cfg["custom_subtitle"] is not None:
            sub_obj = _as_dict(dub_cfg["custom_subtitle"])
            if sub_obj is not None:
                wire_dub["custom_subtitle"] = {
                    "format": "srt",
                    "url": str(sub_obj["url"]).strip(),
                }
        elif "glossaries" in dub_cfg and isinstance(dub_cfg["glossaries"], list) and dub_cfg["glossaries"]:
            clean_gloss: list[dict[str, str]] = []
            for item in dub_cfg["glossaries"]:
                pair = _as_dict(item)
                if pair is None or "source" not in pair or not isinstance(pair["source"], str):
                    continue
                entry: dict[str, str] = {"source": pair["source"].strip()}
                if "target" in pair and isinstance(pair["target"], str) and pair["target"].strip():
                    entry["target"] = pair["target"].strip()
                clean_gloss.append(entry)
            if clean_gloss:
                wire_dub["glossaries"] = clean_gloss
        body["dubbing_config"] = wire_dub

    return (mode, body)


async def seed_audio_mapper(
    request: GenerationRequest,
    api: ArkAudioAPI,
    *,
    model: str = ARK_AUDIO_UPSTREAM_MODEL,
) -> NodeOutput:
    """执行 Seed-Audio-1.5 请求并把多轨音频、成品视频、双语字幕装配进 NodeOutput。"""
    mode, body = await build_seed_audio_payload(request, model_id=model)
    result = await api.generate(body)

    outputs: dict[str, object] = {"main": result.audio}
    tracks_meta: list[dict[str, str]] = []
    for idx, track in enumerate(result.tracks):
        suffix = track.track_type or f"track_{idx}"
        key = f"track_{idx}_{suffix}"
        outputs[key] = track.data
        tracks_meta.append(
            {
                "key": key,
                "type": track.track_type,
                "description": track.description,
                "url": track.url,
            }
        )

    if result.video is not None:
        outputs["video"] = result.video

    subtitles_meta: list[dict[str, str]] = []
    for sub in result.subtitles:
        prefix = "subtitles_source" if sub.is_source else "subtitles"
        key = f"{prefix}_{sub.format}"
        outputs[key] = sub.data
        subtitles_meta.append(
            {
                "key": key,
                "format": sub.format,
                "source": "source" if sub.is_source else "target",
                "url": sub.url,
            }
        )

    metadata: dict[str, object] = {
        "task_mode": mode,
        "output_format": result.output_format,
        "request_id": result.request_id,
        "tracks": tracks_meta,
    }
    if result.video_url:
        metadata["video_url"] = result.video_url
    if subtitles_meta:
        metadata["subtitles"] = subtitles_meta
    if "duration_ms" in result.usage:
        dur_ms = result.usage["duration_ms"]
        if not isinstance(dur_ms, bool) and isinstance(dur_ms, (int, float)) and dur_ms > 0:
            metadata["duration_seconds"] = float(dur_ms) / 1000.0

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


def seed_audio_mapper_for(
    model: str = ARK_AUDIO_UPSTREAM_MODEL,
) -> Callable[[GenerationRequest, ArkAudioAPI], Awaitable[NodeOutput]]:
    async def _mapper(request: GenerationRequest, api: ArkAudioAPI) -> NodeOutput:
        return await seed_audio_mapper(request, api, model=model)

    return _mapper


__all__ = [
    "SEED_AUDIO_OUTPUT_FORMATS",
    "SEED_AUDIO_SAMPLE_RATES",
    "SEED_AUDIO_DUBBING_LANGUAGES",
    "SEED_AUDIO_DIALOGUE_ENHANCEMENT",
    "SEED_AUDIO_INCLUDE_OPTIONS",
    "validate_seed_audio_request",
    "build_seed_audio_payload",
    "seed_audio_mapper",
    "seed_audio_mapper_for",
]
