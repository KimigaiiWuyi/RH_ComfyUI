"""Gemini 生图映射函数 — 自适应文生图 / 图生图 / Nano Banana 3 扩展能力"""

from __future__ import annotations

import asyncio
from typing import Optional, Protocol, runtime_checkable

from ..core.types import NodeOutput
from ..core.request import GenerationRequest
from .gemini_image_media import (
    GEMINI_ASPECT_RATIOS,
    build_hard_mask_pair,
    extract_hard_mask_spec,
    inspect_image_dimensions,
    nearest_gemini_aspect_ratio,
    extract_layer_decomposition_assets,
)
from .gemini_image_usage import usage_from_gemini_raw
from .nanobanana3_billing import (
    UPSCALE_SIZES,
    MAX_LAYER_IMAGES,
    MIN_LAYER_IMAGES,
    DEFAULT_LAYER_IMAGES,
    UPSCALE_DEFAULT_SIZE,
)
from ..backends.gemini_image.api import GeminiInputImage, GeminiGeneratedOutput
from ...core.telemetry.wire_capture import get_vendor_raw


class GeminiImageClient(Protocol):
    async def generate(
        self,
        *,
        model: str,
        prompt: str,
        images: list[bytes] | None = ...,
        aspect_ratio: str | None = ...,
        image_size: str | None = ...,
        thinking_level: str | None = ...,
    ) -> bytes: ...


@runtime_checkable
class GeminiImageMultiOutputClient(Protocol):
    async def generate_outputs(
        self,
        *,
        model: str,
        prompt: str,
        images: list[bytes] | None = ...,
        input_images: list[GeminiInputImage] | None = ...,
        aspect_ratio: str | None = ...,
        image_size: str | None = ...,
        thinking_level: str | None = ...,
        image_background: str | None = ...,
        image_task: str | None = ...,
        output_mime_type: str | None = ...,
        response_modalities: list[str] | None = ...,
        timeout_ms: int | None = ...,
    ) -> list[GeminiGeneratedOutput]: ...


# Nano Banana 2.1 / 3 官方思考档。Lite 另有一套,其余生图模型不发 thinking_config。
_NANO_BANANA_21_THINKING: tuple[str, ...] = ("minimal", "medium", "high")
# Flash Lite Image 官方只有 minimal / high,默认 minimal。medium 会发上去被拒。
_NANO_BANANA_2_LITE_THINKING: tuple[str, ...] = ("minimal", "high")
_NANO_BANANA3_BACKGROUNDS: tuple[str, ...] = ("auto", "transparent", "opaque")
_NANO_BANANA3_LONG_TIMEOUT_MS: int = 300_000


def _is_flash_lite_image(model: str) -> bool:
    return "flash-lite-image" in model


def _is_nano_banana3(model: str) -> bool:
    return "nano-banana-3" in model


def _truthy(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return isinstance(raw, int) and raw != 0


def _opt_int(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _default_image_size(model: str) -> Optional[str]:
    """尺寸档默认值。一代不支持 image_size,整个字段不发。
    2.1 / 2 Lite / 3 官方默认 1K;其余 3.x(banana_pro / banana2)保持 2K。"""
    if "2.5" in model:
        return None
    if "nano-banana-2.1" in model or _is_flash_lite_image(model) or _is_nano_banana3(model):
        return "1K"
    return "2K"


def _thinking_level(model: str, request: GenerationRequest, *, layer_mode: bool = False) -> Optional[str]:
    """2.1 / 3 默认 medium(3 图层拆分缺省 high);2 Lite 只发 minimal/high。"""
    if _is_flash_lite_image(model):
        if "thinking_level" not in request.params:
            return "minimal"
        raw = request.params["thinking_level"]
        text = str(raw).strip().lower() if raw else "minimal"
        if text not in _NANO_BANANA_2_LITE_THINKING:
            return "minimal"
        return text
    if "nano-banana-2.1" not in model and not _is_nano_banana3(model):
        return None
    raw = request.params["thinking_level"] if "thinking_level" in request.params else None
    default_level = "high" if (layer_mode and _is_nano_banana3(model)) else "medium"
    text = str(raw).strip().lower() if raw else default_level
    if text not in _NANO_BANANA_21_THINKING:
        return default_level
    return text


def _ratio_value(label: str) -> float | None:
    parts = label.split(":")
    if len(parts) != 2:
        return None
    try:
        w = float(parts[0])
        h = float(parts[1])
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return w / h


def snap_gemini_aspect_ratio(ratio: str) -> str:
    """把任意 ratio 折到 Gemini 白名单;已合法则原样返回。"""
    text = (ratio or "").strip()
    if not text or text.lower() == "auto":
        return "1:1"
    if text in GEMINI_ASPECT_RATIOS:
        return text
    target = _ratio_value(text)
    if target is None:
        return "1:1"
    best = "1:1"
    best_dist = abs((_ratio_value(best) or 1.0) - target)
    for cand in GEMINI_ASPECT_RATIOS:
        val = _ratio_value(cand)
        if val is None:
            continue
        dist = abs(val - target)
        if dist < best_dist:
            best = cand
            best_dist = dist
    return best


def _gemini_ratio(request: GenerationRequest) -> str:
    """Gemini 只认白名单宽高比;8:5 等调用方比例就近折过去。"""
    return snap_gemini_aspect_ratio(request.ratio or "")


def _build_layer_decomposition_prompt(user_prompt: str, layer_count: int) -> str:
    """构造 Nano Banana 3 官方推荐的全图对齐图层拆分指令。"""
    base = (
        f"Decompose this image into {layer_count} separate full-frame registered PNG layers in bottom-to-top "
        "z-order, keeping every element at its EXACT original pixel coordinates and scale "
        "(do not re-center, enlarge, shift, or crop any layer). "
        "Layer 1 must be the clean, fully inpainted opaque background with all foreground subjects, props, "
        "and overlay text removed. "
        f"The remaining {layer_count - 1} layers must each isolate a distinct foreground subject, prop, "
        "or typography group at its exact original position and size on a transparent background."
    )
    cleaned = user_prompt.strip()
    if not cleaned:
        return base
    return f"{base}\nUser layer specification: {cleaned}"


def _output_mime_from_params(request: GenerationRequest, *, background: str | None) -> str:
    raw_fmt = request.params["output_format"] if "output_format" in request.params else None
    fmt = raw_fmt.strip().lower() if isinstance(raw_fmt, str) else ""
    if background == "transparent":
        return "image/png"
    if fmt in ("jpeg", "jpg"):
        return "image/jpeg"
    return "image/png"


async def _run_nano_banana3(
    request: GenerationRequest,
    api: GeminiImageMultiOutputClient,
    model: str,
) -> NodeOutput:
    """Nano Banana 3 完整执行链(常规/透明/8K/图层拆分/高清放大/分层 SVG/硬遮罩编辑)。"""
    params = request.params
    layer_mode = _truthy(params["layer_decomposition"] if "layer_decomposition" in params else None)
    raw_task = params["image_task"] if "image_task" in params else None
    task = raw_task.strip().lower() if isinstance(raw_task, str) and raw_task.strip() else "generate"
    hard_mask = extract_hard_mask_spec(params)

    raw_size = params["image_size"] if "image_size" in params else None
    image_size = str(raw_size).strip().upper() if raw_size else _default_image_size(model)
    if task == "upscale" and image_size not in UPSCALE_SIZES:
        image_size = UPSCALE_DEFAULT_SIZE

    raw_bg = params["background"] if "background" in params else None
    image_background: str | None = None
    if isinstance(raw_bg, str) and raw_bg.strip().lower() in _NANO_BANANA3_BACKGROUNDS:
        bg_norm = raw_bg.strip().lower()
        if bg_norm != "auto" and not layer_mode and task == "generate":
            image_background = bg_norm

    output_mime = _output_mime_from_params(request, background=image_background)
    thinking_level = None if task == "upscale" else _thinking_level(model, request, layer_mode=layer_mode)

    raw_ratio = (request.ratio or "").strip()
    ratio: str | None = None
    prompt = request.prompt or ""
    input_images: list[GeminiInputImage] | None = None
    images_for_call: list[bytes] | None = request.images or None
    response_modalities: list[str] = ["IMAGE"]
    api_task: str | None = None

    if layer_mode:
        layer_max = _opt_int(params["layer_max_images"] if "layer_max_images" in params else None)
        layer_count = (
            max(MIN_LAYER_IMAGES, min(MAX_LAYER_IMAGES, layer_max))
            if layer_max is not None and layer_max > 0
            else DEFAULT_LAYER_IMAGES
        )
        prompt = _build_layer_decomposition_prompt(prompt, layer_count)
        output_mime = "image/png"
        image_background = None
        if raw_ratio and raw_ratio.lower() != "auto":
            ratio = snap_gemini_aspect_ratio(raw_ratio)
        elif request.images:
            dims = await asyncio.to_thread(inspect_image_dimensions, request.images[0])
            ratio = nearest_gemini_aspect_ratio(dims[0], dims[1]) if dims else "1:1"
        else:
            ratio = "1:1"
    elif task == "upscale":
        api_task = "upscale"
        prompt = ""
        ratio = None
    elif task == "svg_layering":
        api_task = "svg_layering"
        response_modalities = ["TEXT", "IMAGE"]
        if raw_ratio and raw_ratio.lower() != "auto":
            ratio = snap_gemini_aspect_ratio(raw_ratio)
        elif not request.images:
            ratio = "1:1"
    elif hard_mask is not None and request.images:
        base_idx = hard_mask.base_image_index
        if base_idx >= len(request.images):
            base_idx = 0
        base_png, mask_png = await asyncio.to_thread(
            build_hard_mask_pair,
            request.images[base_idx],
            regions=hard_mask.regions or None,
            mask_bytes=hard_mask.mask_bytes,
        )
        built: list[GeminiInputImage] = [
            GeminiInputImage(data=base_png, mime_type="image/png", reference_type="BASE_IMAGE"),
            GeminiInputImage(data=mask_png, mime_type="image/png", reference_type="MASK"),
        ]
        for idx, img in enumerate(request.images):
            if idx != base_idx:
                built.append(GeminiInputImage(data=img))
        input_images = built
        images_for_call = None
        response_modalities = ["TEXT", "IMAGE"]
        ratio = None
    else:
        if raw_ratio and raw_ratio.lower() != "auto":
            snapped = snap_gemini_aspect_ratio(raw_ratio)
            if snapped != raw_ratio:
                from gsuid_core.logger import logger

                logger.info(f"[Gemini-Image] aspect_ratio {raw_ratio} 不在上游白名单,改发 {snapped}")
            ratio = snapped
        elif not request.images:
            ratio = "1:1"

    needs_long_timeout = (
        layer_mode
        or task in ("upscale", "svg_layering")
        or hard_mask is not None
        or image_size in ("4K", "8K")
        or thinking_level == "high"
    )
    generated = await api.generate_outputs(
        model=model,
        prompt=prompt,
        images=images_for_call,
        input_images=input_images,
        aspect_ratio=ratio,
        image_size=image_size,
        thinking_level=thinking_level,
        image_background=image_background,
        image_task=api_task,
        output_mime_type=output_mime,
        response_modalities=response_modalities,
        timeout_ms=_NANO_BANANA3_LONG_TIMEOUT_MS if needs_long_timeout else None,
    )
    raw = get_vendor_raw()
    usage = usage_from_gemini_raw(raw)

    if layer_mode and len(generated) >= 2:
        layer_blobs = [item.data for item in generated]
        base_data, outputs, layers_meta = await asyncio.to_thread(extract_layer_decomposition_assets, layer_blobs)
        usage["generated_images"] = len(layer_blobs)
        usage["layers"] = layers_meta
        return NodeOutput(
            status="ok",
            output_type="image",
            data=base_data,
            mime_type="image/png",
            outputs=outputs,
            usage=usage,
            raw=raw,
        )

    if task == "svg_layering":
        svg_item: GeminiGeneratedOutput | None = None
        preview_item: GeminiGeneratedOutput | None = None
        for item in generated:
            if "svg" in item.mime_type.lower() and svg_item is None:
                svg_item = item
            elif preview_item is None:
                preview_item = item
        primary = preview_item or svg_item or generated[0]
        outputs_map: dict[str, bytes] = {"image": primary.data}
        if svg_item is not None:
            outputs_map["svg"] = svg_item.data
            usage["has_svg"] = True
        usage["generated_images"] = 1
        return NodeOutput(
            status="ok",
            output_type="image",
            data=primary.data,
            mime_type=primary.mime_type,
            outputs=outputs_map,
            usage=usage,
            raw=raw,
        )

    outputs_map = {"image": generated[0].data}
    for i, item in enumerate(generated[1:], start=2):
        outputs_map[f"image_{i:02d}"] = item.data
    usage["generated_images"] = len(generated)
    return NodeOutput(
        status="ok",
        output_type="image",
        data=generated[0].data,
        mime_type=generated[0].mime_type or "image/png",
        outputs=outputs_map,
        usage=usage,
        raw=raw,
    )


async def gemini_flash_image_mapper(
    request: GenerationRequest,
    api: GeminiImageClient,
) -> NodeOutput:
    """有图走图生图(编辑),无图走文生图。Nano Banana 3 自动走多产物与扩展协议。"""
    raw_model = request.params["model"] if "model" in request.params else None
    model = str(raw_model) if raw_model else "gemini-3.1-flash-image"

    if _is_nano_banana3(model):
        if not isinstance(api, GeminiImageMultiOutputClient):
            raise TypeError("Nano Banana 3 需要实现 generate_outputs() 的 GeminiImageMultiOutputClient")
        return await _run_nano_banana3(request, api, model)

    raw_ratio = (request.ratio or "").strip() or "auto"
    ratio = _gemini_ratio(request)
    if ratio != raw_ratio and raw_ratio.lower() != "auto":
        from gsuid_core.logger import logger

        logger.info(f"[Gemini-Image] aspect_ratio {raw_ratio} 不在上游白名单,改发 {ratio}")
    # Lite 官方只接受 1K。2K/4K 会被上游拒绝,不按请求原样转发。
    if _is_flash_lite_image(model):
        image_size: str | None = "1K"
    else:
        raw_size = request.params["image_size"] if "image_size" in request.params else None
        image_size = str(raw_size) if raw_size else _default_image_size(model)
    thinking_level = _thinking_level(model, request)

    data = await api.generate(
        model=model,
        prompt=request.prompt,
        images=request.images or None,
        aspect_ratio=ratio,
        image_size=image_size,
        thinking_level=thinking_level,
    )
    raw = get_vendor_raw()
    return NodeOutput(
        status="ok",
        output_type="image",
        data=data,
        mime_type="image/png",
        outputs={"image": data},
        usage=usage_from_gemini_raw(raw),
        raw=raw,
    )
