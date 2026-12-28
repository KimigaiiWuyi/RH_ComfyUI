"""可灵请求组装。按模型能力选路径,校验零网络。

视频新接口:文生用顶层 prompt,图生 / Omni 用 contents[]。
图片仍走 /v1,body 里带 model_name。
``/image-to-video/kling-3.0`` 的字段按同系列图生接口推断,官方该页本次没有取到。
"""

from __future__ import annotations

import re
import base64
from decimal import Decimal
from dataclasses import dataclass

from .draft import (
    is_kling_draft_flag,
    is_valid_kling_draft_id,
    kling_draft_id_from_request,
    ordered_content_is_kling_draft_only,
)
from .billing import image_yuan, video_yuan
from .catalog import (
    POLL_TASKS,
    IMAGE_RATIOS,
    POLL_IMAGE_OMNI,
    VIDEO_RATIOS_45,
    POLL_IMAGE_MULTI,
    POLL_IMAGE_EXPAND,
    KLING_IMAGE_MODELS,
    KLING_VIDEO_MODELS,
    POLL_IMAGE_SUBJECT,
    IMAGE_RATIOS_WITH_AUTO,
    POLL_IMAGE_GENERATIONS,
)
from ....core.base.errors import ValidationError
from ....utils.core.types import MediaKind, ContentItemType, media_ref_cache_key
from ....utils.core.request import GenerationRequest
from ....utils.core.media_labels import labeled_prompt_from_ordered_content
from ....utils.mappers.seedance_billing import (
    resolve_input_video_duration,
    input_video_duration_from_params,
)

JsonScalar = str | int | float | bool | None
JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

_VIDEO_NAMES = {name for name, _title in KLING_VIDEO_MODELS}
_IMAGE_NAMES = {name for name, _title in KLING_IMAGE_MODELS}
_TITLES = dict(KLING_VIDEO_MODELS + KLING_IMAGE_MODELS)
_VIDEO_RATIO_SET = {"16:9", "9:16", "1:1"}
_VIDEO_RATIO_40_SET = {"16:9", "9:16", "1:1", "21:9"}
_VIDEO_RATIO_40_OMNI = {*_VIDEO_RATIO_40_SET, "adaptive"}
_VIDEO_RATIO_45_SET = set(VIDEO_RATIOS_45)
_PROMPT_MODE_45_SET = {"director", "precision"}
_FRAME_MODE_45_SET = {"auto", "first_last", "reference"}
_FIRST_ROLE_45 = {"first", "first_frame"}
_LAST_ROLE_45 = {"last", "last_frame"}
_KEYFRAME_ROLE_45 = _FIRST_ROLE_45 | _LAST_ROLE_45
_REFER_ROLE_45 = {"refer", "refer_image", "reference"}
_IMAGE_RATIO_SET = set(IMAGE_RATIOS)
_IMAGE_RATIO_AUTO = set(IMAGE_RATIOS_WITH_AUTO)


@dataclass(frozen=True)
class KlingSubmit:
    """一次上游创建请求。``yuan`` 是这一单的人民币,积分由调用方换算。"""

    path: str
    poll_token: str
    body: dict[str, JsonValue]
    kind: str
    prompt: str
    yuan: Decimal
    is_draft: bool = False


def prepare(model_name: str, request: GenerationRequest, *, for_estimate: bool = False) -> KlingSubmit:
    """组装并校验。``for_estimate`` 时允许空提示词,能力冲突仍然拒绝。"""
    if model_name in _VIDEO_NAMES:
        return _prepare_video(model_name, request, for_estimate=for_estimate)
    if model_name in _IMAGE_NAMES:
        return _prepare_image(model_name, request, for_estimate=for_estimate)
    raise ValidationError(f"未知可灵模型 {model_name}")


def _title(model_name: str) -> str:
    return _TITLES[model_name] if model_name in _TITLES else model_name


def _reject_ordered_media(request: GenerationRequest, label: str) -> None:
    for item in request.ordered_content:
        if item.media is not None:
            raise ValidationError(f"{label} 请把图片放在 images,视频放在 video_refs")


def _b64(blob: bytes, label: str) -> str:
    if not blob:
        raise ValidationError(f"{label} 的参考图是空的")
    return base64.b64encode(blob).decode("ascii")


def _images(request: GenerationRequest, *, maximum: int, label: str, for_estimate: bool = False) -> list[str]:
    if len(request.images) > maximum:
        raise ValidationError(f"{label} 最多 {maximum} 张参考图,当前 {len(request.images)} 张")
    if for_estimate:
        # 估价路径用空 bytes 占位只传数量,不校验内容也不做 base64。
        return ["" for _ in request.images]
    return [_b64(blob, label) for blob in request.images]


def _video_urls(request: GenerationRequest, label: str, maximum: int = 1, *, for_estimate: bool = False) -> list[str]:
    if len(request.video_refs) > maximum:
        raise ValidationError(f"{label} 最多 {maximum} 段参考视频")
    urls: list[str] = []
    for ref in request.video_refs:
        url = ref.url.strip() if isinstance(ref.url, str) else ""
        if not url:
            if for_estimate:
                urls.append("https://placeholder.invalid/video.mp4")
                continue
            raise ValidationError(f"{label} 的参考视频只接受可访问的 URL")
        urls.append(url)
    return urls


def _prompt(request: GenerationRequest, *, limit: int, required: bool, label: str) -> str:
    text = request.prompt or ""
    if required and not text.strip():
        raise ValidationError(f"{label} 必须填写提示词")
    if len(text) > limit:
        raise ValidationError(f"{label} 提示词最长 {limit} 个字符,当前 {len(text)} 个")
    return text


def _duration(request: GenerationRequest, allowed: set[int], label: str) -> int:
    value = int(request.duration)
    if value not in allowed:
        shown = ", ".join(str(item) for item in sorted(allowed))
        raise ValidationError(f"{label} 时长不支持 {value} 秒,可选: {shown}")
    return value


def _resolution(request: GenerationRequest, allowed: set[str], *, default: str, label: str) -> str:
    raw = (request.resolution or "").strip().lower()
    if not raw:
        raw = default
    if raw not in allowed:
        shown = ", ".join(sorted(allowed))
        raise ValidationError(f"{label} 不支持分辨率 {raw},可选: {shown}")
    return raw


def _ratio(request: GenerationRequest, allowed: set[str], *, default: str, label: str) -> str:
    raw = (request.ratio or "").strip()
    if not raw:
        return default
    if raw not in allowed:
        shown = ", ".join(sorted(allowed))
        raise ValidationError(f"{label} 不支持宽高比 {raw},可选: {shown}")
    return raw


def _bool_param(request: GenerationRequest, key: str, default: bool, label: str) -> bool:
    if key not in request.params:
        return default
    raw = request.params[key]
    if isinstance(raw, bool):
        return raw
    raise ValidationError(f"{label} 的 {key} 必须是布尔值")


def _int_param(request: GenerationRequest, key: str, default: int, low: int, high: int, label: str) -> int:
    if key not in request.params:
        return default
    raw = request.params[key]
    if isinstance(raw, bool):
        raise ValidationError(f"{label} 的 {key} 必须是整数")
    value: int
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        value = int(raw.strip())
    else:
        raise ValidationError(f"{label} 的 {key} 必须是整数")
    if value < low or value > high:
        raise ValidationError(f"{label} 的 {key} 须在 {low}~{high},当前 {value}")
    return value


def _text_param(request: GenerationRequest, key: str, label: str) -> str:
    if key not in request.params:
        return ""
    raw = request.params[key]
    if isinstance(raw, str):
        return raw.strip()
    raise ValidationError(f"{label} 的 {key} 必须是字符串")


def _choice(request: GenerationRequest, key: str, allowed: set[str], default: str, label: str) -> str:
    if key not in request.params:
        return default
    raw = request.params[key]
    if isinstance(raw, str) and raw in allowed:
        return raw
    shown = ", ".join(sorted(allowed))
    raise ValidationError(f"{label} 的 {key} 不支持 {raw!s},可选: {shown}")


def _element_ids(request: GenerationRequest, label: str) -> list[str]:
    if "element_ids" in request.params:
        raw = request.params["element_ids"]
        if not isinstance(raw, list):
            raise ValidationError(f"{label} 的 element_ids 必须是字符串列表")
        found: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValidationError(f"{label} 的 element_ids 含有空项")
            found.append(item.strip())
        return found
    single = _text_param(request, "element_id", label)
    return [single] if single else []


def _element_value(text: str) -> JsonValue:
    if text.isdigit():
        return int(text)
    return text


def _voice_ids(request: GenerationRequest, label: str, maximum: int = 2) -> list[str]:
    found: list[str] = []
    if isinstance(request.voice_id, str) and request.voice_id.strip():
        found.append(request.voice_id.strip())
    extra = _text_param(request, "voice_id", label)
    if extra and extra not in found:
        found.append(extra)
    if "voice_ids" in request.params:
        raw = request.params["voice_ids"]
        if not isinstance(raw, list):
            raise ValidationError(f"{label} 的 voice_ids 必须是字符串列表")
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValidationError(f"{label} 的 voice_ids 含有空项")
            text = item.strip()
            if text not in found:
                found.append(text)
    if len(found) > maximum:
        raise ValidationError(f"{label} 最多 {maximum} 个音色,当前 {len(found)} 个")
    return found


def _unit_float(request: GenerationRequest, key: str, default: float, label: str) -> float:
    if key not in request.params:
        return default
    raw = request.params[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValidationError(f"{label} 的 {key} 必须是 0~1 的数字")
    if isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise ValidationError(f"{label} 的 {key} 必须是 0~1 的数字") from exc
    else:
        value = float(raw)
    if value < 0 or value > 1:
        raise ValidationError(f"{label} 的 {key} 须在 0~1,当前 {value}")
    return value


def _expansion(request: GenerationRequest, key: str, label: str) -> float:
    if key not in request.params:
        return 0.1
    raw = request.params[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValidationError(f"{label} 的 {key} 必须是 0~2 的数字")
    if isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise ValidationError(f"{label} 的 {key} 必须是 0~2 的数字") from exc
    else:
        value = float(raw)
    if value < 0 or value > 2:
        raise ValidationError(f"{label} 的 {key} 须在 0~2,当前 {value}")
    return value


def _image_size(request: GenerationRequest, allowed: set[str], label: str) -> str:
    raw = ""
    for key in ("image_size", "resolution"):
        if key not in request.params:
            continue
        value = request.params[key]
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{label} 的 {key} 必须是分辨率档位")
        raw = value.strip().lower()
        break
    if not raw:
        raw = "1k"
    if raw not in allowed:
        shown = ", ".join(sorted(allowed))
        raise ValidationError(f"{label} 不支持画质 {raw},可选: {shown}")
    return raw


def _series_amount(request: GenerationRequest, label: str) -> int | str:
    if "series_amount" not in request.params:
        return 4
    raw = request.params["series_amount"]
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        return "auto"
    if isinstance(raw, bool):
        raise ValidationError(f"{label} 的 series_amount 须为 2~9 或 auto")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValidationError(f"{label} 的 series_amount 须为 2~9 或 auto")
    if value < 2 or value > 9:
        raise ValidationError(f"{label} 的 series_amount 须为 2~9 或 auto,当前 {value}")
    return value


def _options(request: GenerationRequest, label: str) -> dict[str, JsonValue]:
    options: dict[str, JsonValue] = {"watermark_info": {"enabled": bool(request.watermark)}}
    external = _text_param(request, "external_task_id", label)
    callback = _text_param(request, "callback_url", label)
    if external:
        options["external_task_id"] = external
    if callback:
        options["callback_url"] = callback
    return options


def _legacy_extra(request: GenerationRequest, label: str) -> dict[str, JsonValue]:
    extra: dict[str, JsonValue] = {"watermark_info": {"enabled": bool(request.watermark)}}
    external = _text_param(request, "external_task_id", label)
    callback = _text_param(request, "callback_url", label)
    if external:
        extra["external_task_id"] = external
    if callback:
        extra["callback_url"] = callback
    return extra


_MENTION_RE = re.compile(r"\[@参考?(图片|视频)(\d+)\]")


def _normalize_media_mentions(text: str) -> str:
    """[@参考图片N]/[@参考视频N] 引用标记转成上游认的 @image_N/@video_N 字面量。"""

    def _sub(m: re.Match[str]) -> str:
        kind = "image" if m.group(1) == "图片" else "video"
        return f"@{kind}_{m.group(2)}"

    return _MENTION_RE.sub(_sub, text)


def _prompt_item(text: str) -> dict[str, JsonValue]:
    return {"type": "prompt", "text": text}


def _frame_item(kind: str, blob: str, index: int) -> dict[str, JsonValue]:
    return {"type": kind, "url": blob, "id": f"image_{index}"}


def _video_item(kind: str, url: str, index: int = 1) -> dict[str, JsonValue]:
    return {"type": kind, "url": url, "id": f"video_{index}"}


def _element_item(element_id: str, index: int) -> dict[str, JsonValue]:
    return {"type": "element", "element_id": _element_value(element_id), "id": f"element_{index}"}


def _voice_item(voice_id: str, index: int) -> dict[str, JsonValue]:
    return {"type": "voice", "voice_id": voice_id, "id": f"voice_{index}"}


def _submit(
    *,
    path: str,
    poll_token: str,
    body: dict[str, JsonValue],
    kind: str,
    prompt: str,
    yuan: Decimal,
    is_draft: bool = False,
) -> KlingSubmit:
    return KlingSubmit(
        path=path,
        poll_token=poll_token,
        body=body,
        kind=kind,
        prompt=prompt,
        yuan=yuan,
        is_draft=is_draft,
    )


def _prepare_video(model: str, request: GenerationRequest, *, for_estimate: bool) -> KlingSubmit:
    label = _title(model)
    if request.audio_refs:
        raise ValidationError(f"{label} 不支持参考音频")
    if model == "kling-4.5-preview":
        return _video_45(request, label, for_estimate=for_estimate)
    _reject_ordered_media(request, label)
    if model == "kling-4.0":
        prompt = _prompt_40(request, required=not for_estimate, label=label)
        return _video_40(request, prompt, label, flash=False, for_estimate=for_estimate)
    if model == "kling-4.0-flash":
        prompt = _prompt_40(request, required=not for_estimate, label=label)
        return _video_40(request, prompt, label, flash=True, for_estimate=for_estimate)
    limit = 3072 if model in {"kling-3.0-turbo", "kling-3.0"} else 2500
    prompt = _prompt(request, limit=limit, required=not for_estimate, label=label)
    if model in {"kling-3.0", "kling-o1"}:
        prompt = _normalize_media_mentions(prompt)
    if model == "kling-3.0-turbo":
        return _video_turbo(request, prompt, label, for_estimate=for_estimate)
    if model == "kling-3.0":
        return _video_30(request, prompt, label, for_estimate=for_estimate)
    if model == "kling-o1":
        return _video_o1(request, prompt, label, for_estimate=for_estimate)
    if model == "kling-2.6":
        return _video_26(request, prompt, label, for_estimate=for_estimate)
    return _video_25(request, prompt, label, for_estimate=for_estimate)


def _video_turbo(request: GenerationRequest, prompt: str, label: str, *, for_estimate: bool = False) -> KlingSubmit:
    if request.video_refs:
        raise ValidationError(f"{label} 不支持参考视频")
    if _element_ids(request, label):
        raise ValidationError(f"{label} 不支持主体")
    blobs = _images(request, maximum=1, label=label, for_estimate=for_estimate)
    resolution = _resolution(request, {"720p", "1080p"}, default="720p", label=label)
    duration = _duration(request, set(range(3, 16)), label)
    yuan = video_yuan("kling-3.0-turbo", resolution=resolution, seconds=duration, sound="always", ref_video=False)
    if not blobs:
        ratio = _ratio(request, _VIDEO_RATIO_SET, default="16:9", label=label)
        body: dict[str, JsonValue] = {
            "prompt": prompt,
            "settings": {"resolution": resolution, "aspect_ratio": ratio, "duration": duration},
            "options": _options(request, label),
        }
        return _submit(
            path="/text-to-video/kling-3.0-turbo",
            poll_token=POLL_TASKS,
            body=body,
            kind="video",
            prompt=prompt,
            yuan=yuan,
        )
    contents: list[JsonValue] = [_prompt_item(prompt), _frame_item("first_frame", blobs[0], 1)]
    body = {
        "contents": contents,
        "settings": {"resolution": resolution, "duration": duration},
        "options": _options(request, label),
    }
    return _submit(
        path="/image-to-video/kling-3.0-turbo",
        poll_token=POLL_TASKS,
        body=body,
        kind="video",
        prompt=prompt,
        yuan=yuan,
    )


def _weighted_prompt(text: str, *, max_en: int, max_other: int, required: bool, label: str) -> str:
    """按字符加权计长:E/max_en + N/max_other ≤ 1,并归一媒体引用标记。"""
    if required and not text.strip():
        raise ValidationError(f"{label} 必须填写提示词")
    english = sum(1 for ch in text if ord(ch) < 128)
    others = len(text) - english
    if english / max_en + others / max_other > 1:
        raise ValidationError(f"{label} 提示词超长(英文 ≤{max_en} 字符,非英文 ≤{max_other} 字符)")
    return _normalize_media_mentions(text)


def _prompt_45(text: str, *, required: bool, label: str) -> str:
    return _weighted_prompt(text, max_en=52000, max_other=22000, required=required, label=label)


def _media_url_for_kling(url: str | None, data: bytes | None, *, label: str, for_estimate: bool) -> str:
    if for_estimate:
        return ""
    if data:
        return _b64(data, label)
    clean = (url or "").strip()
    if not clean:
        raise ValidationError(f"{label} 的参考图是空的")
    if clean.lower().startswith("data:") and "," in clean:
        payload = clean.split(",", 1)[1].strip()
        if not payload:
            raise ValidationError(f"{label} 的参考图是空的")
        return payload
    if clean.lower().startswith(("http://", "https://")):
        return clean
    raise ValidationError(f"{label} 的参考图只接受图片数据或可访问的 http(s) URL")


def _images_45(request: GenerationRequest, *, label: str, for_estimate: bool) -> tuple[list[str], list[str]]:
    """提取 4.5 Preview 图片与角色列表(支持 ordered_content 与扁平 images)。

    ordered_content 有图片项时以其为准并按内容去重,与 labeled_prompt_from_ordered_content 的
    [@参考图片N] 序号严格对齐;拒绝参考视频/音频。
    """
    oc_blobs: list[str] = []
    oc_roles: list[str] = []
    seen_keys: set[str] = set()
    for item in request.ordered_content:
        if item.type == ContentItemType.TEXT:
            continue
        media = item.media
        if media is None:
            continue
        if media.kind == MediaKind.VIDEO:
            raise ValidationError(f"{label} 不支持参考视频")
        if media.kind == MediaKind.AUDIO:
            raise ValidationError(f"{label} 不支持参考音频")
        key = media_ref_cache_key(media)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        oc_blobs.append(_media_url_for_kling(media.url, media.data, label=label, for_estimate=for_estimate))
        role = (media.role or item.role or "").strip().lower()
        oc_roles.append(role)
    # ordered_content 的图片是权威来源;OC 有图时扁平 images 被忽略
    # (与 Seedance 一致,画布侧本来就双写两份)。
    if oc_blobs:
        if len(oc_blobs) > 9:
            raise ValidationError(f"{label} 最多 9 张参考图,当前 {len(oc_blobs)} 张")
        return oc_blobs, oc_roles
    return _images(request, maximum=9, label=label, for_estimate=for_estimate), []


def _resolve_45_reference_mode(
    request: GenerationRequest,
    *,
    count: int,
    oc_roles: list[str],
    label: str,
) -> bool:
    """判定 4.5 Preview 图生走多图参考(True)还是首尾帧(False)。"""
    frame_mode = _choice(request, "frame_mode", _FRAME_MODE_45_SET, "auto", label)
    if count == 0:
        return False
    has_keyframe = any(role in _KEYFRAME_ROLE_45 for role in oc_roles)
    has_refer = any(role in _REFER_ROLE_45 for role in oc_roles)
    if has_keyframe and has_refer:
        raise ValidationError(f"{label} 首尾帧与多图参考不可混用")
    if frame_mode == "reference":
        if has_keyframe:
            raise ValidationError(f"{label} 首尾帧与多图参考不可混用")
        return True
    if frame_mode == "first_last" or has_keyframe:
        if has_refer:
            raise ValidationError(f"{label} 首尾帧与多图参考不可混用")
        if count > 2:
            raise ValidationError(
                f"{label} 首尾帧模式最多 2 张图片(首帧+尾帧),当前 {count} 张;多图请切换 frame_mode=reference"
            )
        return False
    # auto: 显式 refer 角色或 3~9 张图走多图参考;1~2 张默认首尾帧
    return has_refer or count >= 3


def _order_keyframes_45(blobs: list[str], roles: list[str], label: str) -> list[int]:
    """首尾帧按角色归位:显式 first/last 各占其位,无角色图按序补空位(先首后尾)。返回原下标序列。"""
    if not roles:
        return list(range(len(blobs)))
    first_idx: int | None = None
    last_idx: int | None = None
    for idx, role in enumerate(roles):
        if role in _FIRST_ROLE_45:
            if first_idx is not None:
                raise ValidationError(f"{label} 首帧/尾帧各最多 1 张")
            first_idx = idx
        elif role in _LAST_ROLE_45:
            if last_idx is not None:
                raise ValidationError(f"{label} 首帧/尾帧各最多 1 张")
            last_idx = idx
    for idx, role in enumerate(roles):
        if role in _KEYFRAME_ROLE_45:
            continue
        if first_idx is None:
            first_idx = idx
        elif last_idx is None:
            last_idx = idx
    if first_idx is None:
        raise ValidationError(f"{label} 不支持仅传尾帧")
    ordered = [first_idx]
    if last_idx is not None:
        ordered.append(last_idx)
    return ordered


def _video_45(request: GenerationRequest, label: str, *, for_estimate: bool) -> KlingSubmit:
    """4.5 Preview 四路分发:文生 / 首尾帧图生 / 多图参考图生 / 样片生正片(固定 1080p)。"""
    draft_id = kling_draft_id_from_request(request)
    drafting = is_kling_draft_flag(request.params)
    if draft_id and drafting:
        raise ValidationError(f"{label} 不能同时提交样片和正片")
    if draft_id:
        if not is_valid_kling_draft_id(draft_id):
            raise ValidationError(f"{label} 的样片 ID 无效")
        if not for_estimate:
            if (request.prompt or "").strip():
                raise ValidationError(f"{label} 正片不能再传提示词,上游会复用样片")
            has_media = bool(
                request.images
                or request.video_refs
                or request.audio_refs
                or _element_ids(request, label)
                or _voice_ids(request, label)
            )
            if has_media or not ordered_content_is_kling_draft_only(request, draft_id):
                raise ValidationError(f"{label} 正片不能再传参考素材,上游会复用样片")
            raw_ratio = request.params["ratio"] if "ratio" in request.params else ""
            if (request.ratio or "").strip() or (isinstance(raw_ratio, str) and raw_ratio.strip()):
                raise ValidationError(f"{label} 正片不能再传宽高比,上游会复用样片")
            if "prompt_mode" in request.params:
                raw_pm = request.params["prompt_mode"]
                if isinstance(raw_pm, str) and raw_pm.strip():
                    raise ValidationError(f"{label} 正片不能再传 prompt_mode,上游会复用样片")
        duration = _duration(request, set(range(3, 46)), label)
        yuan = video_yuan("kling-4.5-preview", resolution="1080p", seconds=duration, sound="", ref_video=False)
        body: dict[str, JsonValue] = {
            "draft_id": draft_id,
            "settings": {"resolution": "1080p"},
            "options": _options(request, label),
        }
        return _submit(
            path="/draft-to-video/kling-4.5-preview",
            poll_token=POLL_TASKS,
            body=body,
            kind="video",
            prompt="",
            yuan=yuan,
            is_draft=False,
        )
    if request.video_refs:
        raise ValidationError(f"{label} 不支持参考视频")
    if _element_ids(request, label):
        raise ValidationError(f"{label} 不支持主体")
    if _voice_ids(request, label):
        raise ValidationError(f"{label} 不支持音色")
    blobs, oc_roles = _images_45(request, label=label, for_estimate=for_estimate)
    raw_prompt = request.prompt or ""
    if not raw_prompt.strip() and request.ordered_content:
        raw_prompt = labeled_prompt_from_ordered_content(request.ordered_content)
    prompt = _prompt_45(raw_prompt, required=not for_estimate, label=label)
    use_reference = _resolve_45_reference_mode(request, count=len(blobs), oc_roles=oc_roles, label=label)
    resolution = "480p" if drafting else _resolution(request, {"480p", "1080p"}, default="1080p", label=label)
    duration = _duration(request, set(range(3, 46)), label)
    prompt_mode = ""
    if "prompt_mode" in request.params and request.params["prompt_mode"] is not None:
        raw_mode = request.params["prompt_mode"]
        if not isinstance(raw_mode, str) or raw_mode.strip():
            prompt_mode = _choice(request, "prompt_mode", _PROMPT_MODE_45_SET, "director", label)
    yuan = video_yuan("kling-4.5-preview", resolution=resolution, seconds=duration, sound="", ref_video=False)
    is_draft_out = resolution == "480p"
    if not blobs:
        ratio = _ratio(request, _VIDEO_RATIO_45_SET, default="adaptive", label=label)
        settings: dict[str, JsonValue] = {"resolution": resolution, "aspect_ratio": ratio, "duration": duration}
        if prompt_mode:
            settings["prompt_mode"] = prompt_mode
        body = {
            "prompt": prompt,
            "settings": settings,
            "options": _options(request, label),
        }
        return _submit(
            path="/text-to-video/kling-4.5-preview",
            poll_token=POLL_TASKS,
            body=body,
            kind="video",
            prompt=prompt,
            yuan=yuan,
            is_draft=is_draft_out,
        )
    settings = {"resolution": resolution, "duration": duration}
    if use_reference:
        contents: list[JsonValue] = [
            _prompt_item(prompt),
            *(_frame_item("refer_image", blob, idx) for idx, blob in enumerate(blobs, start=1)),
        ]
        settings["aspect_ratio"] = _ratio(request, _VIDEO_RATIO_45_SET, default="adaptive", label=label)
    else:
        order = _order_keyframes_45(blobs, oc_roles, label)
        ordered = [blobs[idx] for idx in order]
        if order != list(range(len(order))):
            # 图片换了位置,提示词里的 @image_N 也要从 OC 序号映射到线上序号。
            mention_map = {orig + 1: pos + 1 for pos, orig in enumerate(order)}

            def _remap(m: re.Match[str]) -> str:
                num = int(m.group(1))
                return f"@image_{mention_map[num]}" if num in mention_map else m.group(0)

            prompt = re.sub(r"@image_(\d+)", _remap, prompt)
        contents = [_prompt_item(prompt), _frame_item("first_frame", ordered[0], 1)]
        if len(ordered) == 2:
            contents.append(_frame_item("last_frame", ordered[1], 2))
    if prompt_mode:
        settings["prompt_mode"] = prompt_mode
    body = {
        "contents": contents,
        "settings": settings,
        "options": _options(request, label),
    }
    return _submit(
        path="/image-to-video/kling-4.5-preview",
        poll_token=POLL_TASKS,
        body=body,
        kind="video",
        prompt=prompt,
        yuan=yuan,
        is_draft=is_draft_out,
    )


def _prompt_40(request: GenerationRequest, *, required: bool, label: str) -> str:
    return _weighted_prompt(request.prompt or "", max_en=26000, max_other=11000, required=required, label=label)


_FRAME_ROLE_ALIASES: dict[str, str] = {
    "first": "first_frame",
    "first_frame": "first_frame",
    "middle": "middle_frame",
    "middle_frame": "middle_frame",
    "last": "last_frame",
    "last_frame": "last_frame",
    "refer": "refer_image",
    "refer_image": "refer_image",
    "reference": "refer_image",
}


def _frame_roles(request: GenerationRequest, count: int, label: str, *, flash: bool = False) -> list[str]:
    """每张参考图的角色。缺省按位置:首图首帧、末图尾帧、其余中间帧。Flash 只有首帧/参考图。"""
    if count == 0:
        if "frame_roles" in request.params:
            raise ValidationError(f"{label} 的 frame_roles 需要至少 1 张参考图")
        return []
    if "frame_roles" not in request.params:
        if count == 1:
            return ["first_frame"]
        if flash:
            return ["first_frame", *(["refer_image"] * (count - 1))]
        return ["first_frame", *(["middle_frame"] * (count - 2)), "last_frame"]
    raw = request.params["frame_roles"]
    if not isinstance(raw, list):
        raise ValidationError(f"{label} 的 frame_roles 必须是字符串列表")
    if len(raw) != count:
        raise ValidationError(f"{label} 的 frame_roles 须与参考图片一一对应(当前 {count} 张图,{len(raw)} 个角色)")
    roles: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValidationError(f"{label} 的 frame_roles 必须是字符串列表")
        role = _FRAME_ROLE_ALIASES.get(item.strip().lower())
        if role is None or (flash and role in {"middle_frame", "last_frame"}):
            allowed = "first/refer" if flash else "first/middle/last/refer"
            raise ValidationError(f"{label} 的 frame_roles 只支持 {allowed}")
        roles.append(role)
    if flash:
        head = 1 if roles[0] == "first_frame" else 0
        if roles != ["first_frame"] * head + ["refer_image"] * (count - head):
            raise ValidationError(f"{label} 的首帧最多 1 张且只能在第 1 位,其余为参考图 refer")
        return roles
    keyframes = [role for role in roles if role != "refer_image"]
    expected = (
        (["first_frame"] if "first_frame" in keyframes else [])
        + ["middle_frame"] * keyframes.count("middle_frame")
        + (["last_frame"] if "last_frame" in keyframes else [])
    )
    if keyframes != expected:
        raise ValidationError(f"{label} 的关键帧顺序须为 首帧→中间帧→尾帧,首帧与尾帧各最多 1 张")
    return roles


def _video_40(
    request: GenerationRequest, prompt: str, label: str, *, flash: bool, for_estimate: bool = False
) -> KlingSubmit:
    blobs = _images(request, maximum=10, label=label, for_estimate=for_estimate)
    videos = _video_urls(request, label, maximum=5, for_estimate=for_estimate)
    elements = _element_ids(request, label)
    voices = _voice_ids(request, label, maximum=3)
    if flash and voices:
        raise ValidationError(f"{label} 不支持音色参考")
    roles = _frame_roles(request, len(blobs), label, flash=flash)
    if len(elements) > 7:
        raise ValidationError(f"{label} 最多 7 个主体,当前 {len(elements)} 个")
    role = ""
    if videos:
        role = _choice(request, "video_role", {"feature", "base"}, "feature", label)
        if role == "base":
            if len(videos) > 1:
                raise ValidationError(f"{label} 的待编辑视频只能传 1 段")
            if any(item != "refer_image" for item in roles):
                raise ValidationError(f"{label} 的待编辑视频不能同时传关键帧")
        input_seconds = resolve_input_video_duration(
            request.video_refs,
            input_video_duration=input_video_duration_from_params(request.params),
        )
        input_high = 20 if flash else 30
        if not 3 <= input_seconds <= input_high:
            raise ValidationError(f"{label} 的输入视频总时长须为 3~{input_high} 秒")
    total = len(blobs) + len(videos) + len(elements) + len(voices)
    if total > 15:
        raise ValidationError(f"{label} 图片、视频、主体与音色合计最多 15 个,当前 {total} 个")
    resolutions = {"720p"} if flash else {"720p", "1080p"}
    resolution = _resolution(request, resolutions, default="720p" if flash else "1080p", label=label)
    duration = _duration(request, set(range(3, 21)) if flash else set(range(3, 31)), label)
    has_refer = "refer_image" in roles
    if not (videos or elements or voices or has_refer):
        if not blobs:
            explicit = (request.ratio or "").strip()
            if explicit != "adaptive":
                ratio = _ratio(request, _VIDEO_RATIO_40_SET, default="16:9", label=label)
                yuan = _video_40_yuan(request, flash=flash, resolution=resolution, seconds=duration, has_video=False)
                body: dict[str, JsonValue] = {
                    "prompt": prompt,
                    "settings": {"resolution": resolution, "aspect_ratio": ratio, "duration": duration},
                    "options": _options(request, label),
                }
                return _submit(
                    path="/text-to-video/kling-4.0-flash" if flash else "/text-to-video/kling-4.0",
                    poll_token=POLL_TASKS,
                    body=body,
                    kind="video",
                    prompt=prompt,
                    yuan=yuan,
                )
            # 文生 + adaptive:Omni 同样接受纯提示词,且只有它认 adaptive。
            return _video_40_omni(
                request,
                prompt,
                label,
                flash=flash,
                blobs=blobs,
                roles=roles,
                videos=videos,
                elements=elements,
                voices=voices,
                resolution=resolution,
                duration=duration,
                video_role=role,
            )
        return _video_40_i2v(
            request,
            prompt,
            label,
            flash=flash,
            blobs=blobs,
            roles=roles,
            resolution=resolution,
            duration=duration,
        )
    return _video_40_omni(
        request,
        prompt,
        label,
        flash=flash,
        blobs=blobs,
        roles=roles,
        videos=videos,
        elements=elements,
        voices=voices,
        resolution=resolution,
        duration=duration,
        video_role=role,
    )


def _video_40_yuan(
    request: GenerationRequest, *, flash: bool, resolution: str, seconds: int, has_video: bool
) -> Decimal:
    model = "kling-4.0-flash" if flash else "kling-4.0"
    if not has_video:
        return video_yuan(model, resolution=resolution, seconds=seconds, sound="", ref_video=False)
    input_seconds = resolve_input_video_duration(
        request.video_refs,
        input_video_duration=input_video_duration_from_params(request.params),
    )
    return video_yuan(
        model,
        resolution=resolution,
        seconds=seconds,
        sound="",
        ref_video=True,
        input_seconds=input_seconds,
    )


def _video_40_i2v(
    request: GenerationRequest,
    prompt: str,
    label: str,
    *,
    flash: bool,
    blobs: list[str],
    roles: list[str],
    resolution: str,
    duration: int,
) -> KlingSubmit:
    # 官方:首帧/中间帧/尾帧合计 ≤ 时长+1;refer 不占关键帧名额(有 refer 已走 Omni)
    keyframes = sum(1 for role in roles if role != "refer_image")
    if keyframes > duration + 1:
        raise ValidationError(f"{label} 的关键帧最多 时长+1 帧(当前 {keyframes} 帧,{duration} 秒)")
    contents: list[JsonValue] = [_prompt_item(prompt)]
    for index, (blob, kind) in enumerate(zip(blobs, roles), start=1):
        contents.append(_frame_item(kind, blob, index))
    yuan = _video_40_yuan(request, flash=flash, resolution=resolution, seconds=duration, has_video=False)
    body: dict[str, JsonValue] = {
        "contents": contents,
        "settings": {"resolution": resolution, "duration": duration},
        "options": _options(request, label),
    }
    return _submit(
        path="/image-to-video/kling-4.0-flash" if flash else "/image-to-video/kling-4.0",
        poll_token=POLL_TASKS,
        body=body,
        kind="video",
        prompt=prompt,
        yuan=yuan,
    )


def _video_40_omni(
    request: GenerationRequest,
    prompt: str,
    label: str,
    *,
    flash: bool,
    blobs: list[str],
    roles: list[str],
    videos: list[str],
    elements: list[str],
    voices: list[str],
    resolution: str,
    duration: int,
    video_role: str,
) -> KlingSubmit:
    contents: list[JsonValue] = [_prompt_item(prompt)]
    for index, (blob, kind) in enumerate(zip(blobs, roles), start=1):
        contents.append(_frame_item(kind, blob, index))
    video_kind = "base_video" if video_role == "base" else "feature_video"
    for index, url in enumerate(videos, start=1):
        contents.append(_video_item(video_kind, url, index))
    for index, element_id in enumerate(elements, start=1):
        contents.append(_element_item(element_id, index))
    for index, voice_id in enumerate(voices, start=1):
        contents.append(_voice_item(voice_id, index))
    ratio = _ratio(request, _VIDEO_RATIO_40_OMNI, default="adaptive", label=label)
    settings: dict[str, JsonValue] = {"resolution": resolution, "aspect_ratio": ratio, "duration": duration}
    if flash:
        # Flash 没有静音档:关有声且有参考视频时保留原声,其余音画同出。
        if request.generate_audio:
            settings["audio"] = "native"
        elif videos:
            settings["audio"] = "original"
        else:
            raise ValidationError(f"{label} 没有静音档,关闭有声仅在传入参考视频时生效(保留原声)")
    yuan = _video_40_yuan(request, flash=flash, resolution=resolution, seconds=duration, has_video=bool(videos))
    body: dict[str, JsonValue] = {"contents": contents, "settings": settings, "options": _options(request, label)}
    return _submit(
        path="/omni-video/kling-4.0-flash" if flash else "/omni-video/kling-4.0",
        poll_token=POLL_TASKS,
        body=body,
        kind="video",
        prompt=prompt,
        yuan=yuan,
    )


def _standard_audio(request: GenerationRequest) -> str:
    return "native" if request.generate_audio else "off"


def _video_30(request: GenerationRequest, prompt: str, label: str, *, for_estimate: bool = False) -> KlingSubmit:
    blobs = _images(request, maximum=7, label=label, for_estimate=for_estimate)
    videos = _video_urls(request, label, for_estimate=for_estimate)
    elements = _element_ids(request, label)
    resolution = _resolution(request, {"720p", "1080p", "4k"}, default="720p", label=label)
    duration = _duration(request, set(range(3, 16)), label)
    force_omni = _bool_param(request, "omni", False, label)
    if videos or elements or len(blobs) > 2 or force_omni:
        return _video_omni(
            model="kling-3.0",
            path="/omni-video/kling-3.0-omni",
            request=request,
            prompt=prompt,
            label=label,
            blobs=blobs,
            videos=videos,
            elements=elements,
            resolution=resolution,
            duration=duration,
            native_audio=True,
        )
    audio = _standard_audio(request)
    multi = _bool_param(request, "multi_shot", True, label)
    sound = "native" if audio == "native" else "silent"
    yuan = video_yuan(
        "kling-3.0",
        resolution=resolution,
        seconds=duration,
        sound=sound,
        ref_video=False,
        omni=False,
    )
    if not blobs:
        ratio = _ratio(request, _VIDEO_RATIO_SET, default="16:9", label=label)
        body: dict[str, JsonValue] = {
            "prompt": prompt,
            "settings": {
                "multi_shot": multi,
                "audio": audio,
                "resolution": resolution,
                "aspect_ratio": ratio,
                "duration": duration,
            },
            "options": _options(request, label),
        }
        return _submit(
            path="/text-to-video/kling-3.0",
            poll_token=POLL_TASKS,
            body=body,
            kind="video",
            prompt=prompt,
            yuan=yuan,
        )
    contents: list[JsonValue] = [_prompt_item(prompt), _frame_item("first_frame", blobs[0], 1)]
    if len(blobs) == 2:
        contents.append(_frame_item("last_frame", blobs[1], 2))
    body = {
        "contents": contents,
        "settings": {
            "multi_shot": multi,
            "audio": audio,
            "resolution": resolution,
            "duration": duration,
        },
        "options": _options(request, label),
    }
    return _submit(
        path="/image-to-video/kling-3.0",
        poll_token=POLL_TASKS,
        body=body,
        kind="video",
        prompt=prompt,
        yuan=yuan,
    )


def _video_o1(request: GenerationRequest, prompt: str, label: str, *, for_estimate: bool = False) -> KlingSubmit:
    blobs = _images(request, maximum=7, label=label, for_estimate=for_estimate)
    videos = _video_urls(request, label, for_estimate=for_estimate)
    elements = _element_ids(request, label)
    if request.resolution and request.resolution.strip().lower() == "4k":
        raise ValidationError(f"{label} 不支持 4k")
    resolution = _resolution(request, {"720p", "1080p"}, default="720p", label=label)
    plain = (len(blobs) == 0 and not videos and not elements) or (len(blobs) == 1 and not videos and not elements)
    duration = _duration(request, {5, 10} if plain else set(range(3, 11)), label)
    return _video_omni(
        model="kling-o1",
        path="/omni-video/kling-o1",
        request=request,
        prompt=prompt,
        label=label,
        blobs=blobs,
        videos=videos,
        elements=elements,
        resolution=resolution,
        duration=duration,
        native_audio=False,
    )


def _video_omni(
    *,
    model: str,
    path: str,
    request: GenerationRequest,
    prompt: str,
    label: str,
    blobs: list[str],
    videos: list[str],
    elements: list[str],
    resolution: str,
    duration: int,
    native_audio: bool,
) -> KlingSubmit:
    role = ""
    if videos:
        role = _choice(request, "video_role", {"feature", "base"}, "feature", label)
        if role == "base" and blobs:
            raise ValidationError(f"{label} 的待编辑视频不能同时传首帧或尾帧")
        if role == "feature" and len(blobs) > 1:
            raise ValidationError(f"{label} 的特征参考视频只支持首帧,不能带尾帧")
    if len(blobs) == 2 and elements:
        raise ValidationError(f"{label} 使用首尾帧时不能再传主体")
    cap = 4 if videos else 7
    if len(blobs) + len(elements) > cap:
        raise ValidationError(f"{label} 参考图与主体合计最多 {cap} 个,当前 {len(blobs) + len(elements)} 个")

    explicit_multi = "multi_shot" in request.params
    multi: bool | None
    if videos and role == "feature" and native_audio:
        if explicit_multi and not _bool_param(request, "multi_shot", True, label):
            raise ValidationError(f"{label} 的特征参考视频必须开启多镜头")
        # 特征参考视频没有有声档,默认的有声开关不能把请求打成 400。
        audio = "off"
        multi = True
    elif videos and role == "base" and native_audio:
        if explicit_multi and _bool_param(request, "multi_shot", True, label):
            raise ValidationError(f"{label} 的待编辑视频不支持多镜头")
        audio = "original" if request.generate_audio else "off"
        multi = False
    elif native_audio:
        audio = "native" if request.generate_audio else "off"
        multi = _bool_param(request, "multi_shot", True, label)
    else:
        audio = "original" if videos and request.generate_audio else "off"
        multi = None

    contents: list[JsonValue] = [_prompt_item(prompt)]
    if len(blobs) == 1 or len(blobs) >= 3:
        contents.append(_frame_item("first_frame", blobs[0], 1))
        for offset, blob in enumerate(blobs[1:], start=2):
            contents.append(_frame_item("refer_image", blob, offset))
    elif len(blobs) == 2:
        contents.append(_frame_item("first_frame", blobs[0], 1))
        contents.append(_frame_item("last_frame", blobs[1], 2))
    if videos:
        kind = "base_video" if role == "base" else "feature_video"
        contents.append(_video_item(kind, videos[0]))
    for index, element_id in enumerate(elements, start=1):
        contents.append(_element_item(element_id, index))

    settings: dict[str, JsonValue] = {"audio": audio, "resolution": resolution, "duration": duration}
    if multi is not None:
        settings["multi_shot"] = multi
    if not blobs and not videos:
        settings["aspect_ratio"] = _ratio(request, _VIDEO_RATIO_SET, default="16:9", label=label)
    elif request.ratio and not blobs and videos:
        # 有参考视频时纵横比不是必填,调用方传了才带上。
        settings["aspect_ratio"] = _ratio(request, _VIDEO_RATIO_SET, default="16:9", label=label)

    sound = "native" if audio == "native" else "silent"
    yuan = video_yuan(
        model,
        resolution=resolution,
        seconds=duration,
        sound=sound,
        ref_video=bool(videos),
        omni=model == "kling-3.0",
    )
    body: dict[str, JsonValue] = {"contents": contents, "settings": settings, "options": _options(request, label)}
    return _submit(path=path, poll_token=POLL_TASKS, body=body, kind="video", prompt=prompt, yuan=yuan)


def _video_26(request: GenerationRequest, prompt: str, label: str, *, for_estimate: bool = False) -> KlingSubmit:
    if request.video_refs:
        raise ValidationError(f"{label} 不支持参考视频")
    if _element_ids(request, label):
        raise ValidationError(f"{label} 不支持主体")
    blobs = _images(request, maximum=2, label=label, for_estimate=for_estimate)
    voices = _voice_ids(request, label)
    duration = _duration(request, {5, 10}, label)
    explicit = (request.resolution or "").strip().lower()
    if len(blobs) == 2:
        if request.generate_audio or voices:
            raise ValidationError(f"{label} 首尾帧只支持 1080p,并且不能开声音或音色")
        if explicit and explicit != "1080p":
            raise ValidationError(f"{label} 首尾帧只支持 1080p")
        resolution = "1080p"
        audio = "off"
        sound = "silent"
    elif request.generate_audio or voices:
        if not blobs and voices:
            raise ValidationError(f"{label} 的音色只支持图生视频")
        if explicit == "720p":
            raise ValidationError(f"{label} 有声只支持 1080p")
        resolution = (
            "1080p"
            if explicit in {"", "1080p"}
            else _resolution(request, {"720p", "1080p"}, default="1080p", label=label)
        )
        if resolution != "1080p":
            raise ValidationError(f"{label} 有声只支持 1080p")
        audio = "native"
        sound = "voice" if voices else "native"
    else:
        resolution = _resolution(request, {"720p", "1080p"}, default="720p", label=label)
        audio = "off"
        sound = "silent"
    yuan = video_yuan("kling-2.6", resolution=resolution, seconds=duration, sound=sound, ref_video=False)
    if not blobs:
        ratio = _ratio(request, _VIDEO_RATIO_SET, default="16:9", label=label)
        body: dict[str, JsonValue] = {
            "prompt": prompt,
            "settings": {"audio": audio, "resolution": resolution, "aspect_ratio": ratio, "duration": duration},
            "options": _options(request, label),
        }
        return _submit(
            path="/text-to-video/kling-2.6",
            poll_token=POLL_TASKS,
            body=body,
            kind="video",
            prompt=prompt,
            yuan=yuan,
        )
    contents: list[JsonValue] = [_prompt_item(prompt), _frame_item("first_frame", blobs[0], 1)]
    if len(blobs) == 2:
        contents.append(_frame_item("last_frame", blobs[1], 2))
    for index, voice_id in enumerate(voices, start=1):
        contents.append(_voice_item(voice_id, index))
    body = {
        "contents": contents,
        "settings": {"audio": audio, "resolution": resolution, "duration": duration},
        "options": _options(request, label),
    }
    return _submit(
        path="/image-to-video/kling-2.6",
        poll_token=POLL_TASKS,
        body=body,
        kind="video",
        prompt=prompt,
        yuan=yuan,
    )


def _video_25(request: GenerationRequest, prompt: str, label: str, *, for_estimate: bool = False) -> KlingSubmit:
    if request.video_refs:
        raise ValidationError(f"{label} 不支持参考视频")
    if _element_ids(request, label):
        raise ValidationError(f"{label} 不支持主体")
    blobs = _images(request, maximum=2, label=label, for_estimate=for_estimate)
    duration = _duration(request, {5, 10}, label)
    explicit = (request.resolution or "").strip().lower()
    if len(blobs) == 2:
        if explicit and explicit != "1080p":
            raise ValidationError(f"{label} 首尾帧只支持 1080p")
        resolution = "1080p"
    else:
        resolution = _resolution(request, {"720p", "1080p"}, default="720p", label=label)
    yuan = video_yuan("kling-2.5-turbo", resolution=resolution, seconds=duration, sound="silent", ref_video=False)
    if not blobs:
        ratio = _ratio(request, _VIDEO_RATIO_SET, default="16:9", label=label)
        body: dict[str, JsonValue] = {
            "prompt": prompt,
            "settings": {"resolution": resolution, "aspect_ratio": ratio, "duration": duration},
            "options": _options(request, label),
        }
        path = "/text-to-video/kling-2.5-turbo"
    else:
        contents: list[JsonValue] = [_prompt_item(prompt), _frame_item("first_frame", blobs[0], 1)]
        if len(blobs) == 2:
            contents.append(_frame_item("last_frame", blobs[1], 2))
        body = {
            "contents": contents,
            "settings": {"resolution": resolution, "duration": duration},
            "options": _options(request, label),
        }
        path = "/image-to-video/kling-2.5-turbo"
    return _submit(path=path, poll_token=POLL_TASKS, body=body, kind="video", prompt=prompt, yuan=yuan)


def _prepare_image(model: str, request: GenerationRequest, *, for_estimate: bool) -> KlingSubmit:
    label = _title(model)
    _reject_ordered_media(request, label)
    if request.video_refs or request.audio_refs:
        raise ValidationError(f"{label} 不支持视频或音频参考")
    if model == "kling-image-common":
        return _image_common(request, label, for_estimate=for_estimate)
    if model == "kling-image-2.1":
        return _image_21(request, label, for_estimate=for_estimate)
    if model == "kling-image-o1":
        return _image_omni_model(request, label, for_estimate=for_estimate)
    return _image_30(request, label, for_estimate=for_estimate)


def _image_30(request: GenerationRequest, label: str, *, for_estimate: bool) -> KlingSubmit:
    blobs = _images(request, maximum=10, label=label, for_estimate=for_estimate)
    elements = _element_ids(request, label)
    size = _image_size(request, {"1k", "2k", "4k"}, label)
    ratio = _ratio(request, _IMAGE_RATIO_AUTO, default="16:9", label=label)
    result_type = _choice(request, "result_type", {"single", "series"}, "single", label)
    if len(blobs) > 1 or size == "4k" or result_type == "series" or ratio == "auto" or elements:
        if result_type == "single" and not blobs and ratio == "auto":
            raise ValidationError(f"{label} 文生图单张不支持宽高比 auto")
        return _image_omni(
            request,
            label,
            vendor_model="kling-v3-omni",
            blobs=blobs,
            elements=elements,
            size=size,
            ratio=ratio,
            result_type=result_type,
            for_estimate=for_estimate,
            allow_series=True,
        )
    if ratio == "auto":
        raise ValidationError(f"{label} 文生图不支持宽高比 auto")
    return _image_generations(
        request,
        label,
        vendor_model="kling-v3",
        blobs=blobs,
        elements=elements,
        size=size,
        ratio=ratio,
        for_estimate=for_estimate,
        allow_reference=False,
    )


def _image_omni_model(request: GenerationRequest, label: str, *, for_estimate: bool) -> KlingSubmit:
    blobs = _images(request, maximum=10, label=label, for_estimate=for_estimate)
    elements = _element_ids(request, label)
    size = _image_size(request, {"1k", "2k"}, label)
    ratio = _ratio(request, _IMAGE_RATIO_AUTO, default="16:9", label=label)
    result_type = _choice(request, "result_type", {"single", "series"}, "single", label)
    if result_type == "series":
        raise ValidationError(f"{label} 不支持组图")
    return _image_omni(
        request,
        label,
        vendor_model="kling-image-o1",
        blobs=blobs,
        elements=elements,
        size=size,
        ratio=ratio,
        result_type="single",
        for_estimate=for_estimate,
        allow_series=False,
    )


def _image_generations(
    request: GenerationRequest,
    label: str,
    *,
    vendor_model: str,
    blobs: list[str],
    elements: list[str],
    size: str,
    ratio: str,
    for_estimate: bool,
    allow_reference: bool,
) -> KlingSubmit:
    if len(blobs) > 1:
        raise ValidationError(f"{label} 这一路只接受 1 张参考图")
    if len(elements) + len(blobs) > 10:
        raise ValidationError(f"{label} 参考图与主体合计最多 10 个")
    prompt = _prompt(request, limit=2500, required=not for_estimate, label=label)
    negative = request.negative_prompt or ""
    if blobs and negative.strip():
        raise ValidationError(f"{label} 图生图不支持负向提示词")
    if len(negative) > 2500:
        raise ValidationError(f"{label} 负向提示词最长 2500 个字符")
    reference = _choice(request, "image_reference", {"", "subject", "face"}, "", label)
    if reference and not allow_reference:
        raise ValidationError(f"{label} 不支持角色或长相参考")
    if reference and not blobs:
        raise ValidationError(f"{label} 使用参考类型时必须上传图片")
    count = _int_param(request, "n", 1, 1, 9, label)
    body: dict[str, JsonValue] = {
        "model_name": vendor_model,
        "prompt": prompt,
        "resolution": size,
        "n": count,
        "aspect_ratio": ratio,
    }
    if negative.strip():
        body["negative_prompt"] = negative
    if blobs:
        body["image"] = blobs[0]
    if reference:
        body["image_reference"] = reference
        body["image_fidelity"] = _unit_float(request, "image_fidelity", 0.5, label)
        if reference == "subject":
            body["human_fidelity"] = _unit_float(request, "human_fidelity", 0.45, label)
    if elements:
        body["element_list"] = [{"element_id": _element_value(item)} for item in elements]
    body.update(_legacy_extra(request, label))
    tier = "i2i" if blobs else "t2i"
    priced_as = "kling-image-2.1" if vendor_model == "kling-v2-1" else "kling-image-3.0"
    yuan = image_yuan(priced_as, tier=tier, resolution=size, count=count)
    return _submit(
        path="/v1/images/generations",
        poll_token=POLL_IMAGE_GENERATIONS,
        body=body,
        kind="image",
        prompt=prompt,
        yuan=yuan,
    )


def _image_omni(
    request: GenerationRequest,
    label: str,
    *,
    vendor_model: str,
    blobs: list[str],
    elements: list[str],
    size: str,
    ratio: str,
    result_type: str,
    for_estimate: bool,
    allow_series: bool,
) -> KlingSubmit:
    if result_type == "series" and not allow_series:
        raise ValidationError(f"{label} 不支持组图")
    if len(blobs) + len(elements) > 10:
        raise ValidationError(f"{label} 参考图与主体合计最多 10 个")
    prompt = _prompt(request, limit=2500, required=not for_estimate, label=label)
    body: dict[str, JsonValue] = {
        "model_name": vendor_model,
        "prompt": prompt,
        "resolution": size,
        "aspect_ratio": ratio,
        "result_type": result_type,
    }
    if blobs:
        body["image_list"] = [{"image": blob} for blob in blobs]
    if elements:
        body["element_list"] = [{"element_id": _element_value(item)} for item in elements]
    if result_type == "series":
        amount = _series_amount(request, label)
        body["series_amount"] = amount
        count = 4 if amount == "auto" or not isinstance(amount, int) else amount
    else:
        count = _int_param(request, "n", 1, 1, 9, label)
        body["n"] = count
    body.update(_legacy_extra(request, label))
    model_key = "kling-image-o1" if vendor_model == "kling-image-o1" else "kling-image-3.0"
    yuan = image_yuan(model_key, tier="omni", resolution=size, count=count)
    return _submit(
        path="/v1/images/omni-image",
        poll_token=POLL_IMAGE_OMNI,
        body=body,
        kind="image",
        prompt=prompt,
        yuan=yuan,
    )


def _image_21(request: GenerationRequest, label: str, *, for_estimate: bool) -> KlingSubmit:
    blobs = _images(request, maximum=4, label=label, for_estimate=for_estimate)
    if _element_ids(request, label):
        raise ValidationError(f"{label} 不支持主体 ID,多图请直接传参考图")
    size = _image_size(request, {"1k", "2k"}, label)
    ratio = _ratio(request, _IMAGE_RATIO_SET, default="16:9", label=label)
    if len(blobs) >= 2:
        reference = _choice(request, "image_reference", {"", "subject", "face"}, "", label)
        if reference:
            raise ValidationError(f"{label} 多图参考不支持角色或长相参考")
        prompt = _prompt(request, limit=2500, required=False, label=label)
        count = _int_param(request, "n", 1, 1, 9, label)
        listed: list[JsonValue] = [{"subject_image": blob} for blob in blobs]
        body: dict[str, JsonValue] = {
            "model_name": "kling-v2-1",
            "subject_image_list": listed,
            "n": count,
            "aspect_ratio": ratio,
        }
        if prompt.strip():
            body["prompt"] = prompt
        yuan = image_yuan("kling-image-2.1", tier="multi", resolution=size, count=count)
        return _submit(
            path="/v1/images/multi-image2image",
            poll_token=POLL_IMAGE_MULTI,
            body=body,
            kind="image",
            prompt=prompt,
            yuan=yuan,
        )
    return _image_generations(
        request,
        label,
        vendor_model="kling-v2-1",
        blobs=blobs,
        elements=[],
        size=size,
        ratio=ratio,
        for_estimate=for_estimate,
        allow_reference=True,
    )


def _image_common(request: GenerationRequest, label: str, *, for_estimate: bool) -> KlingSubmit:
    mode = _choice(request, "task_mode", {"expand", "subject"}, "expand", label)
    blobs = _images(request, maximum=1, label=label, for_estimate=for_estimate)
    if len(blobs) != 1:
        action = "主体补全" if mode == "subject" else "扩图"
        raise ValidationError(f"{label} 的{action}需要 1 张图片")
    if mode == "subject":
        body: dict[str, JsonValue] = {"element_frontal_image": blobs[0]}
        external = _text_param(request, "external_task_id", label)
        callback = _text_param(request, "callback_url", label)
        if external:
            body["external_task_id"] = external
        if callback:
            body["callback_url"] = callback
        yuan = image_yuan("kling-image-common", tier="subject", resolution="1k", count=1)
        return _submit(
            path="/v1/general/ai-multi-shot",
            poll_token=POLL_IMAGE_SUBJECT,
            body=body,
            kind="image",
            prompt="",
            yuan=yuan,
        )
    up = _expansion(request, "up_expansion_ratio", label)
    down = _expansion(request, "down_expansion_ratio", label)
    left = _expansion(request, "left_expansion_ratio", label)
    right = _expansion(request, "right_expansion_ratio", label)
    if (1 + up + down) * (1 + left + right) > 3:
        raise ValidationError(f"{label} 扩图新增面积不能超过原图的 3 倍")
    prompt = _prompt(request, limit=2500, required=False, label=label)
    count = _int_param(request, "n", 1, 1, 9, label)
    body = {
        "image": blobs[0],
        "up_expansion_ratio": up,
        "down_expansion_ratio": down,
        "left_expansion_ratio": left,
        "right_expansion_ratio": right,
        "n": count,
    }
    if prompt.strip():
        body["prompt"] = prompt
    body.update(_legacy_extra(request, label))
    yuan = image_yuan("kling-image-common", tier="outpaint", resolution="1k", count=count)
    return _submit(
        path="/v1/images/editing/expand",
        poll_token=POLL_IMAGE_EXPAND,
        body=body,
        kind="image",
        prompt=prompt,
        yuan=yuan,
    )


__all__ = ["KlingSubmit", "prepare"]
