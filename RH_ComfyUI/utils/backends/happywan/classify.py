"""HappyWan 任务形态分类与参数归一化。

判定优先级:
  1. params["shape"] 显式覆盖
  2. task_mode (或 reference_task_type) = edit / extend / reference
  3. frame_mode = reference / first_frame / last_frame / first_last
  4. ordered_content 显式 role (first_frame / last_frame / reference)
  5. 含参考视频或音频 → MULTIMODAL
  6. 图片数量: >=3 MULTIMODAL / 2 FIRST_LAST_FRAME / 1 IMAGE2VIDEO / 0 TEXT2VIDEO
"""

from __future__ import annotations

from ...core.request import GenerationRequest
from ..seedance.spec import MediaRole, VideoGenSpec, VideoTaskShape
from ..wan30.classify import rewrite_prompt_for_wan30
from ..seedance.classify import classify_video_spec, oc_images_are_explicit_reference
from ..happyhorse.classify import to_api_resolution

VENDOR_MODEL = "happywan"
VALID_TASK_MODES: tuple[str, ...] = ("auto", "reference", "edit", "extend")
VALID_FRAME_MODES: tuple[str, ...] = ("auto", "first_frame", "last_frame", "first_last", "reference")


def _str_param(params: dict[str, object], *keys: str) -> str:
    for key in keys:
        if key not in params:
            continue
        raw = params[key]
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    return ""


def _parse_shape_override(raw: str) -> VideoTaskShape | None:
    if not raw:
        return None
    for member in VideoTaskShape:
        if member.value == raw:
            return member
    return None


def classify_happywan(request: GenerationRequest) -> VideoGenSpec:
    """将通用 GenerationRequest 归一化为 HappyWan 适用的 VideoGenSpec。"""
    spec = classify_video_spec(request)
    params: dict[str, object] = dict(request.params) if isinstance(request.params, dict) else {}
    spec.params = params

    images = spec.images()
    n_img = len(images)
    has_av = bool(spec.videos() or spec.audios())

    task_mode = _str_param(params, "task_mode", "reference_task_type") or "auto"
    frame_mode = _str_param(params, "frame_mode") or "auto"
    shape_override = _parse_shape_override(_str_param(params, "shape"))

    has_explicit_first = any(m.role == MediaRole.FIRST_FRAME for m in images)
    has_explicit_last = any(m.role == MediaRole.LAST_FRAME for m in images)
    has_explicit_ref = oc_images_are_explicit_reference(request)

    if shape_override is not None:
        shape = shape_override
    elif task_mode == "edit":
        shape = VideoTaskShape.VIDEO_EDIT
    elif task_mode == "extend":
        shape = VideoTaskShape.VIDEO_EXTEND
    elif task_mode == "reference":
        shape = VideoTaskShape.MULTIMODAL if (n_img or has_av) else VideoTaskShape.TEXT2VIDEO
    elif frame_mode == "reference":
        shape = VideoTaskShape.MULTIMODAL if (n_img or has_av) else VideoTaskShape.TEXT2VIDEO
    elif frame_mode in ("first_frame", "last_frame"):
        shape = VideoTaskShape.IMAGE2VIDEO
    elif frame_mode == "first_last":
        shape = VideoTaskShape.FIRST_LAST_FRAME if n_img >= 2 else VideoTaskShape.IMAGE2VIDEO
    elif has_av:
        shape = VideoTaskShape.MULTIMODAL
    elif has_explicit_first and has_explicit_last:
        shape = VideoTaskShape.FIRST_LAST_FRAME
    elif has_explicit_first or has_explicit_last:
        shape = VideoTaskShape.IMAGE2VIDEO
    elif has_explicit_ref:
        shape = VideoTaskShape.MULTIMODAL
    elif n_img >= 3:
        shape = VideoTaskShape.MULTIMODAL
    elif n_img == 2:
        shape = VideoTaskShape.FIRST_LAST_FRAME
    elif n_img == 1:
        shape = VideoTaskShape.IMAGE2VIDEO
    else:
        shape = VideoTaskShape.TEXT2VIDEO

    spec.shape = shape
    _apply_happywan_roles(spec, frame_mode=frame_mode, had_oc=bool(request.ordered_content))

    if shape == VideoTaskShape.VIDEO_EDIT:
        # 编辑模式输出时长严格跟随源视频,归一化为 -1(忽略调用方缺省 5s)
        spec.duration = -1
        spec.omni_reference_task_type = "edit"
    elif shape == VideoTaskShape.VIDEO_EXTEND:
        spec.omni_reference_task_type = "extend"
    elif shape == VideoTaskShape.MULTIMODAL:
        spec.omni_reference_task_type = "reference" if task_mode == "reference" else "auto"
    else:
        spec.omni_reference_task_type = "auto"

    return spec


def _apply_happywan_roles(spec: VideoGenSpec, *, frame_mode: str, had_oc: bool) -> None:
    images = spec.images()
    if spec.shape == VideoTaskShape.IMAGE2VIDEO:
        if not images:
            return
        if frame_mode == "last_frame":
            images[0].role = MediaRole.LAST_FRAME
        elif frame_mode == "first_frame":
            images[0].role = MediaRole.FIRST_FRAME
        elif not had_oc or not any(m.role in (MediaRole.FIRST_FRAME, MediaRole.LAST_FRAME) for m in images):
            images[0].role = MediaRole.FIRST_FRAME
        for extra in images[1:]:
            extra.role = MediaRole.REFERENCE
        return

    if spec.shape == VideoTaskShape.FIRST_LAST_FRAME:
        has_first = any(m.role == MediaRole.FIRST_FRAME for m in images)
        has_last = any(m.role == MediaRole.LAST_FRAME for m in images)
        if not (had_oc and has_first and has_last):
            if images:
                images[0].role = MediaRole.FIRST_FRAME
            if len(images) >= 2:
                images[1].role = MediaRole.LAST_FRAME
            for extra in images[2:]:
                extra.role = MediaRole.REFERENCE
        return

    for img in images:
        img.role = MediaRole.REFERENCE
    for vid in spec.videos():
        vid.role = MediaRole.REFERENCE
    for aud in spec.audios():
        aud.role = MediaRole.REFERENCE


__all__ = [
    "VALID_FRAME_MODES",
    "VALID_TASK_MODES",
    "VENDOR_MODEL",
    "classify_happywan",
    "rewrite_prompt_for_wan30",
    "to_api_resolution",
]
