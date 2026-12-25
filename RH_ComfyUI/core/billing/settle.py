"""后结算 — 预扣后按供应商用量对齐(只做差额,禁止双重扣费)

``estimate_cost`` 决定 reserve 金额;成功后模型可覆盖 ``settle_cost(request, usage)``
把供应商 ``usage``(如 Seedance ``total_tokens``)换成实扣积分。dispatcher 把该值
交给 ``BillingPolicy.settle(reservation, actual)``:

- ``actual is None`` → 预扣即终扣
- ``actual != prepaid`` → **只补/退差额**,绝不按 actual 再扣一遍
- HTTP / ExternalPrepaid:引擎不碰钱包,只把 ``result.cost_points`` 写成实扣,
  由调用方对已预扣账本做同样的差额对齐
"""

from __future__ import annotations

from enum import Enum
from typing import Protocol, runtime_checkable
from dataclasses import replace
from collections.abc import Mapping

from gsuid_core.logger import logger

from ..schema.types import MediaRef, MediaKind, ContentItem
from ..schema.request import TaskType, GenerationRequest


def _positive_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float, str)):
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return None
        return n if n > 0 else None
    return None


def _as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str)}


@runtime_checkable
class _SettlesCost(Protocol):
    def settle_cost(self, request: object, usage: dict[str, object]) -> object: ...


@runtime_checkable
class _Named(Protocol):
    name: str


def _coerce_int(raw: object, default: int) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float, str)):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default
    return default


def _coerce_duration_seconds(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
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


def _extract_duration_from_dicts(*sources: dict[str, object]) -> float | None:
    for src in sources:
        for dur_key in ("duration", "duration_seconds", "duration_s"):
            if dur_key in src:
                dur = _coerce_duration_seconds(src[dur_key])
                if dur is not None:
                    return dur
    return None


def _coerce_media_ref(
    raw: object,
    kind: MediaKind,
    *,
    role_override: str | None = None,
    duration_override: float | None = None,
) -> MediaRef | None:
    """把原始 dict / URL 字符串 / MediaRef 统一还原为强类型 MediaRef。"""
    if isinstance(raw, MediaRef):
        new_role = role_override if (role_override and not raw.role) else raw.role
        new_dur = (
            duration_override
            if (duration_override is not None and raw.duration_seconds is None)
            else raw.duration_seconds
        )
        if new_role == raw.role and new_dur == raw.duration_seconds:
            return raw
        return replace(raw, role=new_role, duration_seconds=new_dur)
    if isinstance(raw, str):
        url = raw.strip()
        if not url:
            return None
        return MediaRef(kind=kind, url=url, role=role_override, duration_seconds=duration_override)
    if isinstance(raw, Mapping):
        blob = _as_dict(raw)
        raw_url = blob["url"] if "url" in blob else None
        url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
        raw_role = blob["role"] if "role" in blob else None
        role = role_override or (raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else None)
        dur = duration_override if duration_override is not None else _extract_duration_from_dicts(blob)
        raw_data = blob["data"] if "data" in blob else None
        data: bytes | None = raw_data if isinstance(raw_data, bytes) else (b"" if url is None else None)
        return MediaRef(kind=kind, data=data, url=url, role=role, duration_seconds=dur)
    dur = _coerce_duration_seconds(raw)
    if dur is not None:
        return MediaRef(kind=kind, data=b"", role=role_override, duration_seconds=dur)
    return None


def _coerce_media_list(raw: object, kind: MediaKind) -> list[MediaRef]:
    if not isinstance(raw, list):
        return []
    out: list[MediaRef] = []
    for item in raw:
        ref = _coerce_media_ref(item, kind)
        if ref is not None:
            out.append(ref)
    return out


def invoke_settle_cost(
    model: object,
    request: object,
    usage: Mapping[str, object] | None,
) -> int | None:
    """调用模型 ``settle_cost``;失败/空值 → None(维持预扣)。"""
    if not isinstance(model, _SettlesCost):
        return None
    try:
        raw = model.settle_cost(request, _as_dict(usage))
    except Exception as e:  # noqa: BLE001 — 后结算失败不得打翻已成功的生成
        name = model.name if isinstance(model, _Named) and model.name else type(model).__name__
        logger.warning(f"[Billing] {name} settle_cost 失败,维持预扣: {e}")
        return None
    return _positive_int(raw)


def _extract_ordered_content(raw: object) -> tuple[list[MediaRef], list[MediaRef], list[bytes], str]:
    """按模态提取 ordered_content / wire content 中的媒体引用与文本,保留 role 与时长。"""
    oc_videos: list[MediaRef] = []
    oc_audios: list[MediaRef] = []
    oc_images: list[bytes] = []
    oc_texts: list[str] = []
    if not isinstance(raw, list):
        return (oc_videos, oc_audios, oc_images, "")
    for item in raw:
        if isinstance(item, ContentItem):
            item_type = item.type.value.strip().lower()
            if item_type == "text":
                if isinstance(item.text, str) and item.text.strip():
                    oc_texts.append(item.text.strip())
                continue
            if item.media is None:
                continue
            item_role = item.role.strip() if isinstance(item.role, str) and item.role.strip() else None
            if item_type in ("video", "video_url"):
                ref = _coerce_media_ref(item.media, MediaKind.VIDEO, role_override=item_role)
                if ref is not None:
                    oc_videos.append(ref)
            elif item_type in ("audio", "audio_url"):
                ref = _coerce_media_ref(item.media, MediaKind.AUDIO, role_override=item_role)
                if ref is not None:
                    oc_audios.append(ref)
            elif item_type in ("image", "image_url"):
                oc_images.append(b"1")
            continue
        if not isinstance(item, Mapping):
            continue
        item_dict = _as_dict(item)
        raw_type = item_dict["type"] if "type" in item_dict else ""
        # ContentItemType 继承自 (str, Enum),Python 3.11+ 下 str() 为 "ContentItemType.VIDEO"
        type_str = raw_type.value if isinstance(raw_type, Enum) else raw_type
        item_type = str(type_str or "").strip().lower()
        if item_type == "text":
            raw_text = item_dict["text"] if "text" in item_dict else None
            if isinstance(raw_text, str) and raw_text.strip():
                oc_texts.append(raw_text.strip())
            continue
        raw_role = item_dict["role"] if "role" in item_dict else None
        role = raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else None
        if "media" in item_dict and isinstance(item_dict["media"], Mapping):
            media = _as_dict(item_dict["media"])
        elif item_type in item_dict and isinstance(item_dict[item_type], Mapping):
            # 兼容上游 wire 形态 {"type": "video_url", "video_url": {"url": "..."}}
            media = _as_dict(item_dict[item_type])
        else:
            media = item_dict
        dur = _extract_duration_from_dicts(media, item_dict)
        if item_type in ("video", "video_url"):
            ref = _coerce_media_ref(media, MediaKind.VIDEO, role_override=role, duration_override=dur)
            if ref is not None:
                oc_videos.append(ref)
        elif item_type in ("audio", "audio_url"):
            ref = _coerce_media_ref(media, MediaKind.AUDIO, role_override=role, duration_override=dur)
            if ref is not None:
                oc_audios.append(ref)
        elif item_type in ("image", "image_url"):
            oc_images.append(b"1")
    return (oc_videos, oc_audios, oc_images, "\n".join(oc_texts))


def request_from_settle_payload(
    params: Mapping[str, object] | None,
    *,
    model: str = "",
) -> GenerationRequest:
    """从调用方 params / 请求 dump 构造最小 GenerationRequest(仅供 settle_cost)。"""
    p = _as_dict(params)
    nested = _as_dict(p["params"] if "params" in p else None)
    merged: dict[str, object] = dict(nested)
    for key in (
        "resolution",
        "duration",
        "generate_audio",
        "input_video_duration",
        "ratio",
        "task_mode",
        "target_language",
        "dialogue_enhancement",
        "dubbing_config",
        "custom_subtitle",
        "custom_subtitle_url",
        "glossaries",
    ):
        if key in p and p[key] is not None:
            merged.setdefault(key, p[key])

    raw_vrefs: object = p["video_refs"] if "video_refs" in p else None
    if not raw_vrefs:
        raw_vrefs = nested["video_refs"] if "video_refs" in nested else []
    video_refs = _coerce_media_list(raw_vrefs, MediaKind.VIDEO)

    raw_arefs: object = p["audio_refs"] if "audio_refs" in p else None
    if not raw_arefs:
        raw_arefs = nested["audio_refs"] if "audio_refs" in nested else []
    audio_refs = _coerce_media_list(raw_arefs, MediaKind.AUDIO)

    raw_source_audio: object = p["source_audio"] if "source_audio" in p else None
    if not raw_source_audio:
        raw_source_audio = nested["source_audio"] if "source_audio" in nested else None
    source_audio: bytes | None = b"1" if bool(raw_source_audio) else None

    raw_audio_payload: object = p["audio_payload"] if "audio_payload" in p else None
    if not raw_audio_payload:
        raw_audio_payload = nested["audio_payload"] if "audio_payload" in nested else None
    audio_payload: bytes | None = b"1" if bool(raw_audio_payload) else None

    raw_images: object = p["images"] if "images" in p else None
    if not raw_images:
        raw_images = nested["images"] if "images" in nested else []
    images: list[bytes] = [b"1" for _ in raw_images] if isinstance(raw_images, list) else []

    raw_ordered: object = p["ordered_content"] if "ordered_content" in p else None
    if not raw_ordered:
        raw_ordered = nested["ordered_content"] if "ordered_content" in nested else None
    if not raw_ordered:
        raw_ordered = p["content"] if "content" in p else None
    if not raw_ordered:
        raw_ordered = nested["content"] if "content" in nested else None
    oc_prompt = ""
    if raw_ordered:
        # 按模态分别以 ordered_content / wire content 优先,与 mapper 收集口径一致
        oc_videos, oc_audios, oc_images, oc_prompt = _extract_ordered_content(raw_ordered)
        if oc_videos:
            video_refs = oc_videos
        if oc_audios:
            audio_refs = oc_audios
        if oc_images:
            images = oc_images

    duration = p["duration"] if "duration" in p else None
    if duration is None:
        duration = merged["duration"] if "duration" in merged else 5
    resolution = p["resolution"] if "resolution" in p else None
    if not resolution:
        resolution = merged["resolution"] if "resolution" in merged else None
    ga = p["generate_audio"] if "generate_audio" in p else None
    if ga is None:
        ga = merged["generate_audio"] if "generate_audio" in merged else True
    raw_prompt = p["prompt"] if "prompt" in p else None
    if not raw_prompt:
        raw_prompt = nested["prompt"] if "prompt" in nested else None
    prompt_text = str(raw_prompt or "") or oc_prompt
    raw_voice_id = p["voice_id"] if "voice_id" in p else None
    if not raw_voice_id:
        raw_voice_id = nested["voice_id"] if "voice_id" in nested else None
    voice_id = raw_voice_id.strip() if isinstance(raw_voice_id, str) and raw_voice_id.strip() else None
    raw_model = p["model"] if "model" in p else None
    return GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt=prompt_text,
        resolution=str(resolution) if resolution else None,
        duration=_coerce_int(duration, 5),
        images=images,
        video_refs=video_refs,
        audio_refs=audio_refs,
        source_audio=source_audio,
        audio_payload=audio_payload,
        voice_id=voice_id,
        params=merged,
        model=model or str(raw_model or "") or None,
        generate_audio=bool(ga),
    )


def settle_model_cost(
    model_name: str,
    usage: Mapping[str, object] | None = None,
    *,
    request: object = None,
    params: Mapping[str, object] | None = None,
) -> int | None:
    """按模型 + 供应商 usage 计算实扣积分。模型未覆盖 settle_cost 时返回 None。"""
    from ..routing.registry import model_registry

    m = model_registry.get(model_name)
    if m is None:
        return None
    req = request
    if req is None:
        req = request_from_settle_payload(params, model=model_name)
    return invoke_settle_cost(m, req, usage)


__all__ = [
    "invoke_settle_cost",
    "request_from_settle_payload",
    "settle_model_cost",
]
