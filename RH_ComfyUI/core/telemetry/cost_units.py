"""按模态提取归一化单位积分（视频/音乐每秒、语音每千字、识别每分钟、图片每张）。

单次任务实耗会因时长、文本长度或批量出图数剧烈波动；本模块将实耗积分折算到
同模态可横比的标准单位，并兼顾热路径（内存对象）与冷启动回填（窄列 DB 记录）。
"""

from __future__ import annotations

import json
import math
import struct
from typing import TYPE_CHECKING, Literal
from collections.abc import Mapping

if TYPE_CHECKING:
    from ..schema.types import NodeOutput
    from ..schema.request import GenerationResult, GenerationRequest
    from ..base.generation import AIGCGenerationBase

CostUnit = Literal["per_second", "per_1k_chars", "per_minute", "per_image", "per_task"]

VALID_COST_UNITS: frozenset[str] = frozenset({"per_second", "per_1k_chars", "per_minute", "per_image", "per_task"})

_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".tif", ".tiff"}
)
_RAW_DURATION_KEYS: tuple[str, ...] = ("duration_seconds", "duration", "video_duration", "audio_duration")
_RAW_NESTED_DICT_KEYS: tuple[str, ...] = ("data", "output", "result", "video", "audio", "usage")
_RAW_NESTED_LIST_KEYS: tuple[str, ...] = ("choices", "videos", "results")
# GenerationRequest.duration 缺省为 5（视频默认），非时长音乐历史行应忽略该默认值
_DEFAULT_REQUEST_DURATION_SEC: int = 5


def resolve_task_cost_unit(task_type: str) -> CostUnit:
    """按任务输出模态返回归一化单位。"""
    norm = task_type.strip().lower()
    if norm in ("video", "music"):
        return "per_second"
    if norm == "speech":
        return "per_1k_chars"
    if norm == "asr":
        return "per_minute"
    if norm == "image":
        return "per_image"
    return "per_task"


def _parse_positive_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num > 0.0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) and num > 0.0 else None
    return None


def _normalize_duration_seconds(raw_val: float, *, assume_ms_above: float) -> float:
    # 厂商偶发以毫秒返回时长（如 Mureka 返回 188270ms），超过阈值自动折算为秒
    if raw_val > assume_ms_above:
        return raw_val / 1000.0
    return raw_val


def extract_duration_from_raw(
    raw: object,
    *,
    assume_ms_above: float = 600.0,
    _depth: int = 0,
) -> float | None:
    """从上游原始响应字典递归提取真实音视频时长（秒）。"""
    if _depth > 4 or not isinstance(raw, Mapping):
        return None

    for key in _RAW_DURATION_KEYS:
        if key in raw:
            parsed = _parse_positive_float(raw[key])
            if parsed is not None:
                return _normalize_duration_seconds(parsed, assume_ms_above=assume_ms_above)

    if "frames" in raw and "framespersecond" in raw:
        frames = _parse_positive_float(raw["frames"])
        fps = _parse_positive_float(raw["framespersecond"])
        if frames is not None and fps is not None:
            return frames / fps

    for key in _RAW_NESTED_DICT_KEYS:
        if key in raw:
            sub = raw[key]
            if isinstance(sub, Mapping):
                found = extract_duration_from_raw(sub, assume_ms_above=assume_ms_above, _depth=_depth + 1)
                if found is not None:
                    return found

    for key in _RAW_NESTED_LIST_KEYS:
        if key in raw:
            seq = raw[key]
            if isinstance(seq, list) and seq:
                first = seq[0]
                if isinstance(first, Mapping):
                    found = extract_duration_from_raw(first, assume_ms_above=assume_ms_above, _depth=_depth + 1)
                    if found is not None:
                        return found

    return None


def _extract_duration_from_metadata(meta: Mapping[str, object] | None) -> float | None:
    if not meta:
        return None
    for key in ("duration_seconds", "duration"):
        if key in meta:
            parsed = _parse_positive_float(meta[key])
            if parsed is not None:
                return _normalize_duration_seconds(parsed, assume_ms_above=3600.0)
    return None


def extract_mp4_duration_seconds(data: bytes | bytearray | None) -> float | None:
    """纯标准库解析 MP4/MOV 容器 moov->mvhd 时长（秒）；非 MP4 或残缺字节返回 None。"""
    if not data or len(data) < 16:
        return None
    buf = bytes(data)
    total = len(buf)

    def _find_box(start: int, end: int, target: bytes) -> tuple[int, int] | None:
        pos = start
        while pos + 8 <= end:
            size, box_type = struct.unpack_from(">I4s", buf, pos)
            header = 8
            if size == 1:
                if pos + 16 > end:
                    return None
                size = struct.unpack_from(">Q", buf, pos + 8)[0]
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                return None
            if box_type == target:
                return (pos + header, pos + size)
            pos += size
        return None

    moov = _find_box(0, total, b"moov")
    if moov is None:
        return None
    mvhd = _find_box(moov[0], moov[1], b"mvhd")
    if mvhd is None:
        return None
    payload_start, payload_end = mvhd
    if payload_start + 4 > payload_end:
        return None
    version = buf[payload_start]
    if version == 0:
        if payload_start + 20 > payload_end:
            return None
        timescale, duration = struct.unpack_from(">II", buf, payload_start + 12)
    elif version == 1:
        if payload_start + 32 > payload_end:
            return None
        timescale, duration = struct.unpack_from(">IQ", buf, payload_start + 20)
    else:
        return None
    if timescale <= 0 or duration <= 0:
        return None
    seconds = duration / timescale
    return seconds if math.isfinite(seconds) and seconds > 0.0 else None


def _looks_like_image_bytes(payload: bytes) -> bool:
    if len(payload) < 4:
        return False
    if payload[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if payload[:3] == b"\xff\xd8\xff":
        return True
    if payload[:4] == b"GIF8":
        return True
    if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return True
    if payload[:2] == b"BM":
        return True
    return False


def count_output_images(output: NodeOutput | None) -> int:
    """统计图片任务的实际产出张数（主图 + 附加独立图，至少 1 张）。"""
    if output is None:
        return 1
    primary = output.data
    count = 1 if primary else 0
    extras = output.outputs
    if extras:
        for payload in extras.values():
            if not isinstance(payload, (bytes, bytearray)) or not payload:
                continue
            raw_bytes = bytes(payload)
            if primary and (payload is primary or raw_bytes == primary):
                continue
            if _looks_like_image_bytes(raw_bytes):
                count += 1
    return max(1, count)


def count_saved_images_json(saved_files_json: str) -> int:
    """从落库 saved_files_json 统计产出图片张数；缺失或非法时回退 1 张。"""
    text = saved_files_json.strip()
    if not text:
        return 1
    try:
        parsed: object = json.loads(text)
    except ValueError:
        return 1
    if not isinstance(parsed, list):
        return 1
    img_count = 0
    for item in parsed:
        if not isinstance(item, str):
            continue
        lower = item.strip().lower()
        dot = lower.rfind(".")
        if dot >= 0 and lower[dot:] in _IMAGE_EXTENSIONS:
            img_count += 1
    return max(1, img_count)


def model_declares_duration_input(model: AIGCGenerationBase | None) -> bool:
    """判断模型输入面是否显式声明了 duration 参数。"""
    if model is None:
        return False
    return "duration" in model.input_schema()


def _resolve_request_audio_bytes(request: GenerationRequest) -> bytes | None:
    if request.audio_payload:
        return request.audio_payload
    if request.audio_refs:
        first_data = request.audio_refs[0].data
        if first_data:
            return first_data
    if request.reference_audio:
        return request.reference_audio
    return None


def _probe_audio_seconds(audio_bytes: bytes | None) -> float | None:
    if not audio_bytes:
        return None
    from ...utils.mappers.fishaudio_asr_billing import probe_audio_duration_seconds

    sec = probe_audio_duration_seconds(audio_bytes)
    if sec is None:
        return None
    return sec if math.isfinite(sec) and sec > 0.0 else None


def _estimate_audio_seconds_by_size(audio_bytes: bytes | None) -> float | None:
    if not audio_bytes:
        return None
    from ...utils.mappers.fishaudio_asr_billing import estimate_audio_duration_seconds

    sec = estimate_audio_duration_seconds(audio_bytes)
    return sec if math.isfinite(sec) and sec > 0.0 else None


def resolve_live_unit_cost(
    *,
    request: GenerationRequest,
    model: AIGCGenerationBase,
    output: NodeOutput | None,
    result: GenerationResult | None,
    point_cost: int,
) -> tuple[float | None, CostUnit | None, float | None]:
    """实时终态归一化计算。

    返回 ``(unit_point_cost, cost_unit, measured_media_duration_seconds)``。
    第三项只接受上游 raw、输出/结果元数据、mutagen 探测或 MP4 容器解析出的实测时长；
    请求参数声明值与按文件大小估算值可参与单位积分计算，但绝不作为实测时长返回。
    """
    if point_cost <= 0:
        return None, None, None

    task_type = request.task_type.value.strip().lower()
    unit = resolve_task_cost_unit(task_type)
    raw_primary: object = output.raw if output is not None and output.raw else None
    raw_secondary: object = result.raw if result is not None and result.raw else None
    meta_primary: Mapping[str, object] | None = output.metadata if output is not None else None
    meta_secondary: Mapping[str, object] | None = result.metadata if result is not None else None

    if task_type == "video":
        measured_dur = (
            extract_duration_from_raw(raw_primary)
            or extract_duration_from_raw(raw_secondary)
            or _extract_duration_from_metadata(meta_primary)
            or _extract_duration_from_metadata(meta_secondary)
        )
        dur = measured_dur
        if dur is None and request.duration > 0:
            dur = float(request.duration)
        if dur is None and "duration" in request.params:
            dur = _parse_positive_float(request.params["duration"])
        if dur is None and output is not None:
            mp4_dur = extract_mp4_duration_seconds(output.data)
            if mp4_dur is not None:
                dur = mp4_dur
                measured_dur = mp4_dur
        if dur is None or dur <= 0.0:
            return None, None, None
        return point_cost / dur, unit, measured_dur

    if task_type == "music":
        measured_dur = (
            extract_duration_from_raw(raw_primary)
            or extract_duration_from_raw(raw_secondary)
            or _extract_duration_from_metadata(meta_primary)
            or _extract_duration_from_metadata(meta_secondary)
        )
        if measured_dur is None and output is not None:
            measured_dur = _probe_audio_seconds(output.data)
        dur = measured_dur
        if dur is None and model_declares_duration_input(model):
            if request.duration > 0:
                dur = float(request.duration)
            elif "duration" in request.params:
                dur = _parse_positive_float(request.params["duration"])
        if dur is None and output is not None:
            dur = _estimate_audio_seconds_by_size(output.data)
        if dur is None or dur <= 0.0:
            return None, None, None
        return point_cost / dur, unit, measured_dur

    if task_type == "speech":
        chars = len((request.prompt or "").strip())
        if chars <= 0:
            return None, None, None
        return (point_cost * 1000.0) / chars, unit, None

    if task_type == "asr":
        measured_dur = (
            _extract_duration_from_metadata(meta_primary)
            or _extract_duration_from_metadata(meta_secondary)
            or extract_duration_from_raw(raw_primary)
            or extract_duration_from_raw(raw_secondary)
        )
        request_audio = _resolve_request_audio_bytes(request)
        if measured_dur is None:
            measured_dur = _probe_audio_seconds(request_audio)
        dur = measured_dur
        if dur is None:
            dur = _estimate_audio_seconds_by_size(request_audio)
        if dur is None or dur <= 0.0:
            return None, None, None
        return (point_cost * 60.0) / dur, unit, measured_dur

    if task_type == "image":
        n_imgs = count_output_images(output)
        return point_cost / n_imgs, unit, None

    return float(point_cost), unit, None


def resolve_backfill_unit_cost(
    *,
    task_type: str,
    point_cost: int,
    duration_seconds: int | None,
    prompt_chars: int,
    saved_files_json: str,
    model_has_duration_input: bool = False,
) -> tuple[float | None, CostUnit | None]:
    """冷启动回填时的纯内存归一化计算（仅消费窄列，不读大 JSON）。"""
    if point_cost <= 0:
        return None, None

    norm = task_type.strip().lower()
    unit = resolve_task_cost_unit(norm)

    if norm == "video":
        if duration_seconds is not None and duration_seconds > 0:
            return point_cost / duration_seconds, unit
        return None, None

    if norm == "music":
        if duration_seconds is None or duration_seconds <= 0:
            return None, None
        if not model_has_duration_input and duration_seconds == _DEFAULT_REQUEST_DURATION_SEC:
            return None, None
        return point_cost / duration_seconds, unit

    if norm == "speech":
        if prompt_chars > 0:
            return (point_cost * 1000.0) / prompt_chars, unit
        return None, None

    if norm == "asr":
        if duration_seconds is not None and duration_seconds > 0:
            return (point_cost * 60.0) / duration_seconds, unit
        return None, None

    if norm == "image":
        n_imgs = count_saved_images_json(saved_files_json)
        return point_cost / n_imgs, unit

    return float(point_cost), unit


__all__ = [
    "CostUnit",
    "VALID_COST_UNITS",
    "resolve_task_cost_unit",
    "extract_duration_from_raw",
    "extract_mp4_duration_seconds",
    "count_output_images",
    "count_saved_images_json",
    "model_declares_duration_input",
    "resolve_live_unit_cost",
    "resolve_backfill_unit_cost",
]
