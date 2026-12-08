"""fal alibaba/happy-wan 五端点请求组装。

端点映射(与 fal OpenAPI 严格对齐):
  - text-to-video:      prompt, resolution, aspect_ratio, duration(2~45|null), audio
  - image-to-video:     同上 + start_image_url / end_image_url
  - reference-to-video: 同上 + reference_image_urls / reference_video_urls / reference_audio_urls
  - edit-video:         prompt, video_url(视频1), reference_*_urls(视频2+最多9段), resolution, audio
  - extend-video:       prompt, video_url(视频1), reference_video_urls(视频2+最多9段), resolution, duration, audio

fal 表达不了的能力(watermark / return_last_frame / output_format=mov / seed / 空 prompt /
extend 带图或音频)抛 ValidationError,由 FalChannel 转成 CAPABILITY 自动换源。
"""

from __future__ import annotations

import re
from decimal import Decimal

from .catalog import (
    APP_PREFIXES,
    HAPPYWAN_FAL_RATIOS,
    HAPPYWAN_FAL_DURATION,
    HAPPYWAN_FAL_REF_CAPS,
    HAPPYWAN_FAL_ENDPOINTS,
    HAPPYWAN_FAL_RESOLUTIONS,
)
from .payload import FalSubmit, JsonValue, _label, _text_param
from .payload_h3 import _Media, _Inputs, _inputs, _bool_param
from ...core.types import MediaKind
from ....core.base.errors import ValidationError
from ....utils.core.request import GenerationRequest

_TASK_MODES = ("auto", "reference", "edit", "extend")
_FRAME_MODES = ("auto", "first_frame", "last_frame", "first_last", "reference")
_FRAME_ROLES = frozenset({"first_frame", "last_frame"})
_MAX_PROMPT_CHARS = 25000

_REF_IMG_MARKER = re.compile(r"\[\s*@?\s*参考图片\s*(\d+)\s*\]")
_REF_VID_MARKER = re.compile(r"\[\s*@?\s*参考视频\s*(\d+)\s*\]")
_REF_AUD_MARKER = re.compile(r"\[\s*@?\s*参考音频\s*(\d+)\s*\]")


def _rewrite_prompt_markers(prompt: str) -> str:
    if not prompt:
        return prompt
    out = _REF_IMG_MARKER.sub(lambda m: f"Image {m.group(1)}", prompt)
    out = _REF_VID_MARKER.sub(lambda m: f"Video {m.group(1)}", out)
    out = _REF_AUD_MARKER.sub(lambda m: f"Audio {m.group(1)}", out)
    return out


def _text_choice(request: GenerationRequest, key: str, allowed: tuple[str, ...], default: str, *, label: str) -> str:
    val = _text_param(request, key, label).lower()
    if not val:
        return default
    if val not in allowed:
        raise ValidationError(f"{label} 的 {key} 非法:{val!r};可选值:{', '.join(allowed)}")
    return val


def _duration(request: GenerationRequest, *, label: str) -> int | None:
    """双轨时长 → fal 整数秒(2~45)或 None(null=自动)。"""
    lo, hi = HAPPYWAN_FAL_DURATION
    raw: object = request.duration
    if raw is None:
        raw = request.params["duration"] if "duration" in request.params else 5
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("auto", "null", "none"):
            return None
        if text.lstrip("-").isdigit():
            raw = int(text)
        else:
            raise ValidationError(f"{label} 的时长非法:{raw!r}")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError(f"{label} 的时长必须是整数秒或 -1,实际收到 {raw!r}")
    if raw == -1:
        return None
    if raw < lo or raw > hi:
        raise ValidationError(f"{label} 的时长 {raw}s 超出 fal 通道支持范围 {lo}~{hi}s")
    return raw


def _resolution(request: GenerationRequest, *, label: str) -> str:
    raw = _text_param(request, "resolution", label).lower()
    if not raw and isinstance(request.resolution, str):
        raw = request.resolution.strip().lower()
    if not raw:
        return "1080p"
    if raw not in HAPPYWAN_FAL_RESOLUTIONS:
        raise ValidationError(f"{label} 在 fal 通道只支持 {'/'.join(HAPPYWAN_FAL_RESOLUTIONS)},实际收到 {raw!r}")
    return raw


def _ratio(request: GenerationRequest, *, label: str) -> str:
    raw = _text_param(request, "ratio", label).lower()
    if not raw and isinstance(request.ratio, str):
        raw = request.ratio.strip().lower()
    if not raw or raw == "auto":
        return "adaptive"
    if raw not in HAPPYWAN_FAL_RATIOS:
        raise ValidationError(f"{label} 的宽高比非法:{raw!r};可选值:{', '.join(HAPPYWAN_FAL_RATIOS)}")
    return raw


def _reject_unsupported(request: GenerationRequest, *, label: str) -> None:
    """插件参数面上 fal 表达不了的能力(抛错由 FalChannel 转为换源)。"""
    if request.watermark or _bool_param(request, "watermark", False, label=label):
        raise ValidationError(f"{label} 的 watermark 在 fal 通道不支持")
    if request.return_last_frame or _bool_param(request, "return_last_frame", False, label=label):
        raise ValidationError(f"{label} 的 return_last_frame 在 fal 通道不支持")
    fmt = _text_param(request, "output_format", label).lower()
    if fmt and fmt != "mp4":
        raise ValidationError(f"{label} 的 output_format={fmt} 在 fal 通道不支持(只出 mp4)")
    if request.seed is not None:
        raise ValidationError(f"{label} 的 seed 在 fal 通道不支持")


def _oc_has_explicit_reference(inputs: _Inputs) -> bool:
    """OC 里至少一张图显式标 role=reference,且无首/尾帧位。"""
    if not inputs.oc_order:
        return False
    imgs = [m for m in inputs.media if m.kind == MediaKind.IMAGE]
    if not imgs or any(m.role in _FRAME_ROLES for m in imgs):
        return False
    return any(m.role == "reference" for m in imgs)


def _frame_roles(inputs: _Inputs, frame_mode: str, *, has_av: bool, label: str) -> dict[str, _Media]:
    for m in inputs.media:
        if m.role in _FRAME_ROLES and m.kind != MediaKind.IMAGE:
            raise ValidationError(f"{label} 的 {m.role} 帧位只能是图片,实际收到 {m.kind.value}")
    imgs = [m for m in inputs.media if m.kind == MediaKind.IMAGE]
    frames: dict[str, _Media] = {}
    if inputs.oc_order:
        for m in imgs:
            if m.role in _FRAME_ROLES:
                if m.role in frames:
                    raise ValidationError(f"{label} 的 {m.role} 只能有一张")
                frames[m.role] = m
        if frames:
            return frames
        if _oc_has_explicit_reference(inputs):
            return frames
    if frame_mode == "reference":
        return frames
    if frame_mode == "last_frame" and imgs:
        frames["last_frame"] = imgs[0]
        return frames
    if frame_mode == "first_frame" and imgs:
        frames["first_frame"] = imgs[0]
        return frames
    if frame_mode == "first_last" or (frame_mode == "auto" and not has_av and 1 <= len(imgs) <= 2):
        if imgs:
            frames["first_frame"] = imgs[0]
        if len(imgs) > 1:
            frames["last_frame"] = imgs[1]
    return frames


def _ref_buckets(inputs: _Inputs, *, label: str) -> tuple[list[JsonValue], list[JsonValue], list[JsonValue]]:
    imgs: list[JsonValue] = [m.uri for m in inputs.media if m.kind == MediaKind.IMAGE]
    vids: list[JsonValue] = [m.uri for m in inputs.media if m.kind == MediaKind.VIDEO]
    auds: list[JsonValue] = [m.uri for m in inputs.media if m.kind == MediaKind.AUDIO]
    cap_img, cap_vid, cap_aud, cap_total = HAPPYWAN_FAL_REF_CAPS
    if len(imgs) > cap_img:
        raise ValidationError(f"{label} 参考图最多 {cap_img} 张,实际收到 {len(imgs)}")
    if len(vids) > cap_vid:
        raise ValidationError(f"{label} 参考视频最多 {cap_vid} 段,实际收到 {len(vids)}")
    if len(auds) > cap_aud:
        raise ValidationError(f"{label} 参考音频最多 {cap_aud} 段,实际收到 {len(auds)}")
    if len(imgs) + len(vids) + len(auds) > cap_total:
        raise ValidationError(f"{label} 参考素材共 {len(imgs) + len(vids) + len(auds)} 个,超过上限 {cap_total} 个")
    return imgs, vids, auds


def prepare_happywan(model_name: str, request: GenerationRequest, *, for_estimate: bool = False) -> FalSubmit:
    """校验 + 组装 fal alibaba/happy-wan/* 请求体(零网络)。"""
    label = _label(model_name)
    prompt = _rewrite_prompt_markers((request.prompt or "").strip())
    inputs = _inputs(request, label=label)
    for text in inputs.extra_text:
        rewritten = _rewrite_prompt_markers(text)
        if rewritten and rewritten != prompt:
            prompt = f"{prompt}\n{rewritten}".strip() if prompt else rewritten
    if not prompt and not for_estimate:
        raise ValidationError(f"{label} 在 fal 通道需要非空提示词")
    if len(prompt) > _MAX_PROMPT_CHARS:
        raise ValidationError(f"{label} 提示词最长 {_MAX_PROMPT_CHARS} 字符,当前 {len(prompt)}")
    _reject_unsupported(request, label=label)

    resolution = _resolution(request, label=label)
    ratio = _ratio(request, label=label)
    duration = _duration(request, label=label)
    audio = bool(request.generate_audio)
    frame_mode = _text_choice(request, "frame_mode", _FRAME_MODES, "auto", label=label)
    task_mode = _text_choice(request, "task_mode", _TASK_MODES, "auto", label=label)
    if task_mode == "auto":
        alt = _text_param(request, "reference_task_type", label).lower()
        if alt in _TASK_MODES:
            task_mode = alt

    n_images = sum(1 for m in inputs.media if m.kind == MediaKind.IMAGE)
    has_av = any(m.kind != MediaKind.IMAGE for m in inputs.media)
    has_explicit_ref = _oc_has_explicit_reference(inputs)
    frames = _frame_roles(inputs, frame_mode, has_av=has_av, label=label)

    if task_mode == "edit":
        mode = "edit_video"
    elif task_mode == "extend":
        mode = "extend_video"
    elif task_mode == "reference" or frame_mode == "reference" or has_av or n_images >= 3 or has_explicit_ref:
        mode = "reference_to_video" if (n_images or has_av) else "text_to_video"
    elif frame_mode in ("first_frame", "last_frame", "first_last"):
        mode = "image_to_video"
    elif n_images > 0 and frames:
        mode = "image_to_video"
    elif n_images > 0:
        mode = "reference_to_video"
    else:
        mode = "text_to_video"

    body: dict[str, JsonValue] = {
        "prompt": prompt or "(estimate)",
        "resolution": resolution,
        "audio": audio,
    }

    if mode == "text_to_video":
        body["aspect_ratio"] = ratio
        body["duration"] = duration
    elif mode == "image_to_video":
        if has_av:
            raise ValidationError(f"{label} 的首尾帧模式不能同时传参考视频或音频")
        if frame_mode in ("first_frame", "last_frame") and n_images > 1:
            raise ValidationError(f"{label} 的 {frame_mode} 模式仅支持 1 张图片")
        if n_images > 2:
            raise ValidationError(f"{label} 的图生模式最多支持 2 张图片(首帧/尾帧)")
        if "first_frame" in frames:
            body["start_image_url"] = frames["first_frame"].uri
        if "last_frame" in frames:
            body["end_image_url"] = frames["last_frame"].uri
        if "start_image_url" not in body and "end_image_url" not in body:
            raise ValidationError(f"{label} 的图生模式需要至少 1 张首帧或尾帧图片")
        body["aspect_ratio"] = ratio
        body["duration"] = duration
    elif mode == "reference_to_video":
        if frames:
            raise ValidationError(f"{label} 的全能参考模式不支持首/尾帧位")
        imgs, vids, auds = _ref_buckets(inputs, label=label)
        if imgs:
            body["reference_image_urls"] = imgs
        if vids:
            body["reference_video_urls"] = vids
        if auds:
            body["reference_audio_urls"] = auds
        body["aspect_ratio"] = ratio
        body["duration"] = duration
    elif mode == "edit_video":
        # fal edit-video 不接收 duration(跟随源视频),忽略缺省正数时长
        if ratio != "adaptive":
            raise ValidationError(f"{label} 的视频编辑模式宽高比必须为 adaptive")
        imgs, vids, auds = _ref_buckets(inputs, label=label)
        if not vids:
            raise ValidationError(f"{label} 的视频编辑模式需要至少 1 段参考视频")
        body["video_url"] = vids[0]
        if len(vids) > 1:
            body["reference_video_urls"] = vids[1:]
        if imgs:
            body["reference_image_urls"] = imgs
        if auds:
            body["reference_audio_urls"] = auds
    else:
        # extend_video: 仅支持视频素材,不收图片/音频,无 aspect_ratio
        if ratio != "adaptive":
            raise ValidationError(f"{label} 的视频续写模式宽高比必须为 adaptive")
        imgs, vids, auds = _ref_buckets(inputs, label=label)
        if not vids:
            raise ValidationError(f"{label} 的视频续写模式需要至少 1 段参考视频")
        if imgs or auds:
            raise ValidationError(f"{label} 的视频续写模式仅支持参考视频,不可传图片或音频")
        body["video_url"] = vids[0]
        if len(vids) > 1:
            body["reference_video_urls"] = vids[1:]
        body["duration"] = duration

    return FalSubmit(
        path=f"/{HAPPYWAN_FAL_ENDPOINTS[mode]}",
        app=APP_PREFIXES[model_name],
        body=body,
        prompt=prompt,
        usd=Decimal(0),
        mode=mode,
    )


__all__ = ["prepare_happywan"]
