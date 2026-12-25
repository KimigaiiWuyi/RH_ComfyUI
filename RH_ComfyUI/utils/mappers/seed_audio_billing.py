"""Doubao-Seed-Audio-1.5 动态积分计价与按 usage.duration_ms 实扣结算。

官方刊例价(1 元 = 100 积分,按 usage.duration_ms 实际秒数折算,不做整分钟取整,向上取整最少 1 积分):
  - 文生音频: 1.00 元/分钟 = 100 积分/分钟
  - 多模态参考生音频(不含视频 TA2A / TI2A): 1.00 元/分钟 = 100 积分/分钟
  - 多模态参考生音频(含视频 TV2A / TAV2A): 6.00 元/分钟 = 600 积分/分钟
  - 视频翻配(dubbing): 4.00 元/分钟 = 400 积分/分钟
  - 音频分轨(separate): 0.35 元/分钟 = 35 积分/分钟(usage.duration_ms 为各轨累计时长)
"""

from __future__ import annotations

import re
from typing import Literal

from ..core.types import MediaKind, ContentItemType
from ..core.request import GenerationRequest
from .fishaudio_asr_billing import probe_audio_duration_seconds, estimate_audio_duration_seconds
from ...core.telemetry.cost_units import extract_mp4_duration_seconds

SeedAudioTaskMode = Literal["text_to_audio", "reference", "separate", "dubbing"]

_NON_AUDIO_MENTION_RE = re.compile(r"\[@参考(视频|图片)\d+\]")
_LEADING_MENTION_RE = re.compile(r"^(?:\s*\[@参考(?:视频|图片)\d+\])+(?:\s+|[,，:：、]+\s*)")
_TRAILING_MENTION_RE = re.compile(r"\s+(?:\[@参考(?:视频|图片)\d+\]\s*)+$")
_EMPTY_JSON_ARRAY_RE = re.compile(r"^\[\s*\]$")
_INLINE_SPACE_RE = re.compile(r"[ \t]{2,}")
_INLINE_EOL_RE = re.compile(r"[ \t]+\n")
_BLANK_LINE_RE = re.compile(r"\n{3,}")
_REFERENCE_ROLES: frozenset[str] = frozenset({"reference_video", "reference_audio", "reference_image"})


def _collapse_prompt_spacing(text: str) -> str:
    cleaned = _INLINE_SPACE_RE.sub(" ", text)
    cleaned = _INLINE_EOL_RE.sub("\n", cleaned)
    return _BLANK_LINE_RE.sub("\n\n", cleaned).strip()


def normalize_seed_audio_non_audio_mentions(prompt: str) -> str:
    """规范化 [@参考视频N]/[@参考图片N]:纯提及或首尾独立附着剥离,其余转为「该视频/该图片」。"""
    if not prompt or not _NON_AUDIO_MENTION_RE.search(prompt):
        return prompt
    if not _collapse_prompt_spacing(_NON_AUDIO_MENTION_RE.sub("", prompt)):
        return ""

    # 仅剥离首尾独立附着(首部后接空白/顿逗冒号、尾部前接空白);句中或紧贴实词保留指代避免残句
    trimmed = _LEADING_MENTION_RE.sub("", prompt)
    trimmed = _TRAILING_MENTION_RE.sub("", trimmed)
    replaced = _NON_AUDIO_MENTION_RE.sub(
        lambda m: "该视频" if m.group(1) == "视频" else "该图片",
        trimmed,
    )
    return _collapse_prompt_spacing(replaced)


def is_empty_glossary_value(raw: object) -> bool:
    """判断 glossaries 入参是否为空(None / [] / 空白串 / '[]')。"""
    if raw is None:
        return True
    if isinstance(raw, list):
        return len(raw) == 0
    if isinstance(raw, str):
        text = raw.strip()
        return not text or bool(_EMPTY_JSON_ARRAY_RE.match(text))
    return False


def resolve_seed_audio_dubbing_config(params: dict[str, object]) -> dict[str, object]:
    """合并 dubbing_config 与顶层翻配参数(含扁平 custom_subtitle_url),校验与计费共用。"""
    cfg: dict[str, object] = {}
    if "dubbing_config" in params:
        raw_cfg = _as_dict(params["dubbing_config"])
        if raw_cfg is not None:
            cfg.update(raw_cfg)
    for key in ("target_language", "dialogue_enhancement", "custom_subtitle", "glossaries"):
        if key not in params or params[key] is None:
            continue
        if key in cfg and not (key == "glossaries" and is_empty_glossary_value(cfg[key])):
            continue
        val = params[key]
        if key == "glossaries" and is_empty_glossary_value(val):
            continue
        if isinstance(val, str) and not val.strip():
            continue
        if isinstance(val, list) and not val:
            continue
        cfg[key] = val
    if "custom_subtitle" not in cfg and "custom_subtitle_url" in params:
        raw_url = params["custom_subtitle_url"]
        if isinstance(raw_url, str) and raw_url.strip():
            cfg["custom_subtitle"] = {"format": "srt", "url": raw_url.strip()}
    return cfg


def has_meaningful_dubbing_config(cfg: dict[str, object]) -> bool:
    """判断翻配配置是否含有效项(忽略空值、空 glossaries='[]' 与默认 dialogue_enhancement='off')。"""
    for key, val in cfg.items():
        if val is None:
            continue
        if key == "glossaries":
            if not is_empty_glossary_value(val):
                return True
            continue
        if key == "dialogue_enhancement":
            if isinstance(val, str) and val.strip().lower() in ("", "off"):
                continue
            return True
        if isinstance(val, str):
            if val.strip():
                return True
            continue
        if isinstance(val, (dict, list)):
            if len(val) > 0:
                return True
            continue
        return True
    return False


SEED_AUDIO_TEXT_POINTS_PER_MIN: int = 100
SEED_AUDIO_REF_NO_VIDEO_POINTS_PER_MIN: int = 100
SEED_AUDIO_REF_VIDEO_POINTS_PER_MIN: int = 600
SEED_AUDIO_DUBBING_POINTS_PER_MIN: int = 400
SEED_AUDIO_SEPARATE_POINTS_PER_MIN: int = 35

_MS_PER_MIN: int = 60_000
_DEFAULT_VIDEO_SEC: float = 15.0
_DEFAULT_SEPARATE_SEC: float = 30.0
_DEFAULT_SEPARATE_TRACKS: int = 3
_MAX_SINGLE_SEC: float = 360.0


def _param_float(params: dict[str, object], key: str) -> float | None:
    if key not in params:
        return None
    raw = params[key]
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0.0 else None
    if isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
        except ValueError:
            return None
        return val if val > 0.0 else None
    return None


def _param_int(params: dict[str, object], key: str) -> int | None:
    if key not in params:
        return None
    raw = params[key]
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None


def _has_video_input(request: GenerationRequest) -> bool:
    if request.video_refs:
        return True
    for item in request.ordered_content:
        if item.type == ContentItemType.VIDEO and item.media is not None:
            return True
    return False


def _has_image_input(request: GenerationRequest) -> bool:
    if request.images:
        return True
    for item in request.ordered_content:
        if item.type == ContentItemType.IMAGE and item.media is not None:
            return True
    return False


def _has_speaker_preset(request: GenerationRequest) -> bool:
    if isinstance(request.voice_id, str) and request.voice_id.strip():
        return True
    params = request.params
    if "speaker_ids" in params:
        raw = params["speaker_ids"]
        if isinstance(raw, list) and any(isinstance(x, str) and x.strip() for x in raw):
            return True
        if isinstance(raw, str) and raw.strip():
            return True
    return False


def _has_audio_input(request: GenerationRequest) -> bool:
    if request.audio_refs or request.reference_audio or request.reference_audios:
        return True
    for item in request.ordered_content:
        if item.type == ContentItemType.AUDIO and item.media is not None:
            return True
    return False


def _has_separate_role(request: GenerationRequest) -> bool:
    for ref in request.audio_refs:
        if (ref.role or "").strip().lower() == "separate_audio":
            return True
    for item in request.ordered_content:
        if item.type == ContentItemType.AUDIO and (item.role or "").strip().lower() == "separate_audio":
            return True
    return False


def _has_dubbing_role(request: GenerationRequest) -> bool:
    for ref in request.video_refs:
        if (ref.role or "").strip().lower() == "dubbing_video":
            return True
    for item in request.ordered_content:
        if item.type == ContentItemType.VIDEO and (item.role or "").strip().lower() == "dubbing_video":
            return True
    return False


def _has_reference_role(request: GenerationRequest) -> bool:
    for ref in (*request.video_refs, *request.audio_refs):
        if (ref.role or "").strip().lower() in _REFERENCE_ROLES:
            return True
    for item in request.ordered_content:
        if (item.role or "").strip().lower() in _REFERENCE_ROLES:
            return True
    return False


def _has_dubbing_params(params: dict[str, object]) -> bool:
    return has_meaningful_dubbing_config(resolve_seed_audio_dubbing_config(params))


def resolve_seed_audio_task_mode(request: GenerationRequest) -> SeedAudioTaskMode:
    """无副作用判定 Seed-Audio-1.5 的四类互斥任务之一。"""
    params = request.params
    raw_mode = params["task_mode"] if "task_mode" in params else None
    if isinstance(raw_mode, str):
        mode = raw_mode.strip().lower()
        if mode == "text_to_audio":
            return "text_to_audio"
        if mode == "reference":
            return "reference"
        if mode == "separate":
            return "separate"
        if mode == "dubbing":
            return "dubbing"

    if _has_dubbing_role(request) or _has_dubbing_params(params):
        return "dubbing"
    if request.source_audio is not None or request.audio_payload is not None or _has_separate_role(request):
        return "separate"
    if _has_reference_role(request):
        return "reference"
    effective_prompt = normalize_seed_audio_non_audio_mentions(request.prompt or "").strip()
    if _has_video_input(request) and not effective_prompt:
        return "dubbing"
    if (
        _has_image_input(request)
        or _has_video_input(request)
        or _has_audio_input(request)
        or _has_speaker_preset(request)
    ):
        return "reference"
    return "text_to_audio"


def seed_audio_rate_per_min(request: GenerationRequest) -> int:
    """根据任务类型与是否包含视频输入返回官方积分单价(积分/分钟)。"""
    mode = resolve_seed_audio_task_mode(request)
    if mode == "dubbing":
        return SEED_AUDIO_DUBBING_POINTS_PER_MIN
    if mode == "separate":
        return SEED_AUDIO_SEPARATE_POINTS_PER_MIN
    if mode == "reference" and _has_video_input(request):
        return SEED_AUDIO_REF_VIDEO_POINTS_PER_MIN
    if mode == "reference":
        return SEED_AUDIO_REF_NO_VIDEO_POINTS_PER_MIN
    return SEED_AUDIO_TEXT_POINTS_PER_MIN


def points_for_duration_ms(duration_ms: int, rate_per_min: int) -> int:
    """按毫秒时长精确折算积分(不做整分钟向上取整,精确至毫秒向上取整,最少 1 积分)。"""
    if duration_ms <= 0 or rate_per_min <= 0:
        return 1
    return max(1, (duration_ms * rate_per_min + _MS_PER_MIN - 1) // _MS_PER_MIN)


def _first_video_bytes(request: GenerationRequest) -> bytes | None:
    for ref in request.video_refs:
        if ref.kind == MediaKind.VIDEO and isinstance(ref.data, bytes) and ref.data:
            return ref.data
    for item in request.ordered_content:
        if item.type == ContentItemType.VIDEO and item.media is not None and item.media.data:
            return item.media.data
    return None


def _first_separate_audio_bytes(request: GenerationRequest) -> bytes | None:
    if isinstance(request.source_audio, bytes) and request.source_audio:
        return request.source_audio
    if isinstance(request.audio_payload, bytes) and request.audio_payload:
        return request.audio_payload
    if isinstance(request.reference_audio, bytes) and request.reference_audio:
        return request.reference_audio
    for ref in request.audio_refs:
        if isinstance(ref.data, bytes) and ref.data:
            return ref.data
    for item in request.ordered_content:
        if item.type == ContentItemType.AUDIO and item.media is not None and item.media.data:
            return item.media.data
    return None


def estimate_seed_audio_points(request: GenerationRequest) -> int:
    """预扣积分估算(纯函数,不发网络请求);成功后由 settle_seed_audio_points 按真实 duration_ms 结算。"""
    mode = resolve_seed_audio_task_mode(request)
    rate = seed_audio_rate_per_min(request)
    params = request.params

    if mode == "dubbing" or (mode == "reference" and _has_video_input(request)):
        sec = _param_float(params, "input_video_duration")
        if sec is None:
            vid_bytes = _first_video_bytes(request)
            if vid_bytes is not None:
                sec = extract_mp4_duration_seconds(vid_bytes)
        if sec is None:
            sec = _param_float(params, "duration")
        if sec is None:
            sec = _DEFAULT_VIDEO_SEC
        sec = max(4.0, min(_MAX_SINGLE_SEC, sec))
        return points_for_duration_ms(int(round(sec * 1000.0)), rate)

    if mode == "separate":
        sec = _param_float(params, "input_audio_duration")
        if sec is None:
            aud_bytes = _first_separate_audio_bytes(request)
            if aud_bytes is not None:
                sec = probe_audio_duration_seconds(aud_bytes) or estimate_audio_duration_seconds(aud_bytes)
        if sec is None:
            sec = _param_float(params, "duration")
        if sec is None:
            sec = _DEFAULT_SEPARATE_SEC
        sec = max(2.0, min(_MAX_SINGLE_SEC, sec))
        tracks = _param_int(params, "track_count")
        track_count = max(1, min(6, tracks)) if tracks is not None else _DEFAULT_SEPARATE_TRACKS
        total_ms = int(round(sec * track_count * 1000.0))
        return points_for_duration_ms(total_ms, rate)

    sec = _param_float(params, "duration")
    if sec is None:
        text_len = len((request.prompt or "").strip())
        if text_len <= 0:
            return 1
        sec = max(5.0, min(_MAX_SINGLE_SEC, text_len / 4.0))
    else:
        sec = max(1.0, min(_MAX_SINGLE_SEC, sec))
    return points_for_duration_ms(int(round(sec * 1000.0)), rate)


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, object] = {}
    for key, item in value.items():
        if isinstance(key, str):
            out[key] = item
    return out


def _extract_duration_ms(payload: object) -> int | None:
    """递归提取 usage.duration_ms(官方计费口径,严禁使用 final_duration_ms)。"""
    seen: set[int] = set()

    def walk(node: object) -> int | None:
        blob = _as_dict(node)
        if blob is None:
            return None
        oid = id(blob)
        if oid in seen:
            return None
        seen.add(oid)
        if "duration_ms" in blob:
            raw = blob["duration_ms"]
            if not isinstance(raw, bool) and isinstance(raw, (int, float)):
                val = int(raw)
                if val > 0:
                    return val
        for key in ("usage", "raw_task", "raw", "result", "payload"):
            if key not in blob:
                continue
            found = walk(blob[key])
            if found is not None:
                return found
        return None

    return walk(payload)


def settle_seed_audio_points(request: GenerationRequest, usage: dict[str, object]) -> int | None:
    """按响应 usage.duration_ms 实扣结算;拿不到有效 duration_ms 时返回 None 维持预扣。"""
    duration_ms = _extract_duration_ms(usage)
    if duration_ms is None:
        return None
    rate = seed_audio_rate_per_min(request)
    return points_for_duration_ms(duration_ms, rate)


__all__ = [
    "SeedAudioTaskMode",
    "SEED_AUDIO_TEXT_POINTS_PER_MIN",
    "SEED_AUDIO_REF_NO_VIDEO_POINTS_PER_MIN",
    "SEED_AUDIO_REF_VIDEO_POINTS_PER_MIN",
    "SEED_AUDIO_DUBBING_POINTS_PER_MIN",
    "SEED_AUDIO_SEPARATE_POINTS_PER_MIN",
    "normalize_seed_audio_non_audio_mentions",
    "is_empty_glossary_value",
    "resolve_seed_audio_dubbing_config",
    "has_meaningful_dubbing_config",
    "resolve_seed_audio_task_mode",
    "seed_audio_rate_per_min",
    "points_for_duration_ms",
    "estimate_seed_audio_points",
    "settle_seed_audio_points",
]
