"""Gemini 生图媒体处理辅助(EXIF 归正、比例匹配、硬遮罩 PNG 生成、图层紧致裁切)

所有涉及 Pillow 解码/编码的函数均为纯同步函数,调用方在异步上下文里通过
``asyncio.to_thread`` 执行(避免阻塞事件循环)。校验阶段仅读图片头信息。
"""

from __future__ import annotations

import io
import re
import math
import base64
from dataclasses import dataclass
from collections.abc import Mapping, Sequence

from PIL import Image, ImageOps, ImageDraw

# 与 gemini_image.GEMINI_ASPECT_RATIOS 保持同源,避免循环导入
GEMINI_ASPECT_RATIOS: tuple[str, ...] = (
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
)

# 官方透明度提示:空区域可能有 1~5 的微量 alpha,计算紧致 bbox 时按 alpha < 16 判空
ALPHA_EMPTY_THRESHOLD: int = 16
# Pillow .point() 查找表:比逐像素 lambda 更快且满足静态类型检查
_BINARY_MASK_LUT: list[int] = [255 if i > 127 else 0 for i in range(256)]
_ALPHA_MASK_LUT: list[int] = [255 if i >= ALPHA_EMPTY_THRESHOLD else 0 for i in range(256)]
# 硬遮罩底图与直接放大约束(取自 Nano Banana 3 官方文档)
UPSCALE_MIN_EDGE: int = 16
UPSCALE_MAX_EDGE: int = 16_384
UPSCALE_MAX_PIXELS: int = 8_192 * 8_192
UPSCALE_MIN_RATIO: float = 1.0 / 8.0
UPSCALE_MAX_RATIO: float = 8.0
UPSCALE_8K_MIN_PATCHES: int = 2_048
UPSCALE_8K_MIN_LONG_EDGE: int = 4_096
HARD_MASK_MIN_EDGE: int = 512
# 2K patch budget ≈ 2048x2048 (4096 个 32x32 patches);略留余量覆盖 2K 全画幅
HARD_MASK_MAX_PATCHES: int = 4_096
HARD_MASK_MAX_RATIO: float = 8.0
_PATCH_SIZE: int = 32

_SVG_BLOCK_RE = re.compile(r"<svg\b[^>]*>[\s\S]*?</svg>", re.IGNORECASE)


def count_32px_patches(width: int, height: int) -> int:
    """按 32x32 patch 网格计算输入图占用的 patch 数量(官方 8K 放大与硬遮罩口径)。"""
    if width <= 0 or height <= 0:
        return 0
    return ((width + _PATCH_SIZE - 1) // _PATCH_SIZE) * ((height + _PATCH_SIZE - 1) // _PATCH_SIZE)


def inspect_image_dimensions(raw: bytes) -> tuple[int, int] | None:
    """读取图片经 EXIF 方向归正后的 (width, height);无法解码时返回 None。"""
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
            exif = img.getexif()
            orientation = exif.get(274) if exif else None
            if orientation in (5, 6, 7, 8):
                return (h, w)
            return (w, h)
    except Exception:  # noqa: BLE001 — 不可信外部媒体头解析失败时安全返回 None
        return None


def _gray_max_pixel(gray: Image.Image) -> int:
    """读取单通道灰度图的最大像素值(避免不同 Pillow 版本的 extrema 联合类型分歧)。"""
    extrema = gray.getextrema()
    if isinstance(extrema, tuple) and len(extrema) == 2:
        hi = extrema[1]
        if isinstance(hi, (int, float)):
            return int(hi)
    return 0


def inspect_png_mask(raw: bytes) -> tuple[tuple[int, int], bool, bool] | None:
    """校验显式遮罩 bytes:返回 ((width, height), is_png, has_white_pixel)。"""
    if not raw:
        return None
    is_png = raw.startswith(b"\x89PNG\r\n\x1a\n")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            gray = ImageOps.exif_transpose(img).convert("L")
            return gray.size, is_png, _gray_max_pixel(gray) > 127
    except Exception:  # noqa: BLE001 — 不可信外部遮罩字节解码失败
        return None


def nearest_gemini_aspect_ratio(width: int, height: int) -> str:
    """按对数宽高比距离选出最接近的官方 Gemini 宽高比。"""
    if width <= 0 or height <= 0:
        return "1:1"
    target = math.log(width / height)
    best = "1:1"
    best_dist = float("inf")
    for label in GEMINI_ASPECT_RATIOS:
        parts = label.split(":")
        cand = math.log(float(parts[0]) / float(parts[1]))
        dist = abs(cand - target)
        if dist < best_dist:
            best = label
            best_dist = dist
    return best


def decode_mask_bytes(raw: object) -> bytes | None:
    """把 bytes / base64 / data URI 形态的 mask_image 参数解为原始 bytes。"""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower().startswith("data:"):
        _, _, payload = text.partition(",")
        text = payload.strip()
    if not text:
        return None
    pad = (-len(text)) % 4
    try:
        return base64.b64decode(text + ("=" * pad))
    except Exception:  # noqa: BLE001 — 不可信外部 base64 输入
        return None


def parse_normalized_regions(raw: object) -> list[tuple[int, int, int, int]]:
    """解析 0~999 归一化矩形列表([[x1, y1, x2, y2], ...] 或 {x1,y1,x2,y2} 列表)。"""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[tuple[int, int, int, int]] = []
    for item in raw:
        coords: tuple[int, int, int, int] | None = None
        if isinstance(item, (list, tuple)) and len(item) == 4:
            vals = [_to_num(v) for v in item]
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = (int(round(v)) for v in vals if v is not None)
                coords = (x1, y1, x2, y2)
        elif isinstance(item, dict):
            x1_n = _to_num(item["x1"] if "x1" in item else None)
            y1_n = _to_num(item["y1"] if "y1" in item else None)
            x2_n = _to_num(item["x2"] if "x2" in item else None)
            y2_n = _to_num(item["y2"] if "y2" in item else None)
            if x1_n is not None and y1_n is not None and x2_n is not None and y2_n is not None:
                coords = (int(round(x1_n)), int(round(y1_n)), int(round(x2_n)), int(round(y2_n)))
        if coords is None:
            continue
        lo_x, hi_x = sorted((max(0, min(999, coords[0])), max(0, min(999, coords[2]))))
        lo_y, hi_y = sorted((max(0, min(999, coords[1])), max(0, min(999, coords[3]))))
        if hi_x > lo_x and hi_y > lo_y:
            out.append((lo_x, lo_y, hi_x, hi_y))
    return out


def _to_num(val: object) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            num = float(text)
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_hard_mask_pair(
    base_bytes: bytes,
    *,
    regions: Sequence[tuple[int, int, int, int]] | None = None,
    mask_bytes: bytes | None = None,
) -> tuple[bytes, bytes]:
    """构造 EXIF 归正且像素尺寸 100% 一致的 (base_png_bytes, binary_mask_png_bytes)。

    - regions: 0~999 归一化矩形列表(支持同图多框合成一张二值 PNG 遮罩)
    - mask_bytes: 调用方显式传入的二值遮罩,自动二值化并校验与 base 同宽高
    """
    with Image.open(io.BytesIO(base_bytes)) as src:
        oriented = ImageOps.exif_transpose(src)
        if oriented.mode not in ("RGB", "RGBA"):
            oriented = oriented.convert("RGBA" if "A" in oriented.getbands() else "RGB")
        base_w, base_h = oriented.size
        base_png = _encode_png(oriented)

    if mask_bytes is not None:
        with Image.open(io.BytesIO(mask_bytes)) as raw_mask:
            gray = ImageOps.exif_transpose(raw_mask).convert("L")
            if gray.size != (base_w, base_h):
                raise ValueError(f"遮罩尺寸 {gray.size[0]}x{gray.size[1]} 与底图 {base_w}x{base_h} 不一致")
            binary = gray.point(_BINARY_MASK_LUT)
            if _gray_max_pixel(binary) <= 127:
                raise ValueError("遮罩图不含可编辑区域(至少需要 1 个白色像素 > 127)")
            return base_png, _encode_png(binary)

    if not regions:
        raise ValueError("硬遮罩编辑缺少有效选区(regions)或遮罩图(mask_image)")

    mask = Image.new("L", (base_w, base_h), 0)
    draw = ImageDraw.Draw(mask)
    for x1, y1, x2, y2 in regions:
        px1 = max(0, min(base_w - 1, int(round(x1 / 1000.0 * base_w))))
        py1 = max(0, min(base_h - 1, int(round(y1 / 1000.0 * base_h))))
        px2 = max(px1 + 1, min(base_w, int(round(x2 / 1000.0 * base_w))))
        py2 = max(py1 + 1, min(base_h, int(round(y2 / 1000.0 * base_h))))
        # Pillow rectangle 的右下角包含端点,减 1 对齐精确闭区间像素
        draw.rectangle([px1, py1, max(px1, px2 - 1), max(py1, py2 - 1)], fill=255)
    return base_png, _encode_png(mask)


def extract_layer_decomposition_assets(
    images: Sequence[bytes],
    *,
    layer_names: Sequence[str] | None = None,
) -> tuple[bytes, dict[str, bytes], list[dict[str, object]]]:
    """把 Nano Banana 3 返回的全图图层列表打包为与 Seedream 5.5 同构的多图层产物。

    - Layer 0(索引 0):底图,作主产物 data 与 outputs["image"],z_index=0
    - Layers 1..N:前景透明 RGBA PNG,按 alpha >= 16 计算紧致 bbox 并裁切,
      坐标映射到底图坐标系写入 bounding_box.absolute,供编辑器精准归位与独立拖动。
    """
    if not images:
        raise ValueError("图层拆分未返回任何图片")

    outputs: dict[str, bytes] = {}
    layers_meta: list[dict[str, object]] = []

    with Image.open(io.BytesIO(images[0])) as base_img:
        base_oriented = ImageOps.exif_transpose(base_img)
        base_w, base_h = base_oriented.size
        if base_oriented.mode not in ("RGB", "RGBA"):
            base_oriented = base_oriented.convert("RGBA" if "A" in base_oriented.getbands() else "RGB")
        base_bytes = _encode_png(base_oriented)

    outputs["image"] = base_bytes
    base_name = layer_names[0] if layer_names and len(layer_names) > 0 and layer_names[0] else "底图"
    layers_meta.append(
        {
            "z_index": 0,
            "name": base_name,
            "size": f"{base_w}x{base_h}",
            "output_format": "png",
        }
    )

    for z, raw in enumerate(images[1:], start=1):
        name = layer_names[z] if layer_names and z < len(layer_names) and layer_names[z] else f"图层 {z}"
        with Image.open(io.BytesIO(raw)) as layer_img:
            rgba = ImageOps.exif_transpose(layer_img).convert("RGBA")
            lw, lh = rgba.size
            alpha = rgba.getchannel("A")
            # 官方建议:空区域可能含 1~5 微量 alpha,按 alpha >= 16 判有效像素
            mask = alpha.point(_ALPHA_MASK_LUT)
            bbox = mask.getbbox()
            if bbox is not None and bbox != (0, 0, lw, lh):
                x1, y1, x2, y2 = bbox
                cropped = rgba.crop((x1, y1, x2, y2))
                out_bytes = _encode_png(cropped)
                cw, ch = cropped.size
                scale_x = base_w / lw if lw > 0 else 1.0
                scale_y = base_h / lh if lh > 0 else 1.0
                abs_box = [
                    int(round(x1 * scale_x)),
                    int(round(y1 * scale_y)),
                    int(round(x2 * scale_x)),
                    int(round(y2 * scale_y)),
                ]
            else:
                out_bytes = _encode_png(rgba)
                cw, ch = lw, lh
                abs_box = [0, 0, base_w, base_h]

        outputs[f"layer_{z:02d}"] = out_bytes
        layers_meta.append(
            {
                "z_index": z,
                "name": name,
                "size": f"{cw}x{ch}",
                "output_format": "png",
                "bounding_box": {"absolute": abs_box},
            }
        )

    return base_bytes, outputs, layers_meta


def extract_svg_from_text(text: str) -> bytes | None:
    """从文本 part 中提取 `<svg ...>...</svg>`(兼容上游把 SVG 放在文本块返回)。"""
    if not text:
        return None
    matched = _SVG_BLOCK_RE.search(text)
    if matched is None:
        return None
    return matched.group(0).encode("utf-8")


@dataclass(frozen=True)
class HardMaskSpec:
    """Nano Banana 3 硬遮罩编辑参数解析结果。"""

    base_image_index: int
    regions: tuple[tuple[int, int, int, int], ...]
    mask_bytes: bytes | None


def has_hard_mask_intent(params: Mapping[str, object]) -> bool:
    """判断请求是否显式声明了硬遮罩编辑(即便内容无效,供 validate 精准报错)。"""
    if "edit_mask" in params and params["edit_mask"] is not None:
        return True
    if "mask_image" in params:
        raw = params["mask_image"]
        if isinstance(raw, (bytes, bytearray)):
            return len(raw) > 0
        if isinstance(raw, str):
            return bool(raw.strip())
        return raw is not None
    return False


def _opt_nonneg_int(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def extract_hard_mask_spec(params: Mapping[str, object]) -> HardMaskSpec | None:
    """从 params 提取硬遮罩规范(base_image_index / regions / mask_bytes)。"""
    mask_raw = params["mask_image"] if "mask_image" in params else None
    mask_bytes = decode_mask_bytes(mask_raw)
    edit_mask = params["edit_mask"] if "edit_mask" in params else None

    base_idx = 0
    regions: list[tuple[int, int, int, int]] = []
    if isinstance(edit_mask, Mapping):
        idx_raw = edit_mask["base_image_index"] if "base_image_index" in edit_mask else None
        parsed_idx = _opt_nonneg_int(idx_raw)
        if parsed_idx is not None:
            base_idx = parsed_idx
        reg_raw = edit_mask["regions"] if "regions" in edit_mask else None
        regions = parse_normalized_regions(reg_raw)
        if mask_bytes is None and "mask_image" in edit_mask:
            mask_bytes = decode_mask_bytes(edit_mask["mask_image"])

    if mask_bytes is None and not regions:
        return None
    return HardMaskSpec(base_image_index=base_idx, regions=tuple(regions), mask_bytes=mask_bytes)


__all__ = [
    "ALPHA_EMPTY_THRESHOLD",
    "GEMINI_ASPECT_RATIOS",
    "HARD_MASK_MAX_PATCHES",
    "HARD_MASK_MAX_RATIO",
    "HARD_MASK_MIN_EDGE",
    "HardMaskSpec",
    "UPSCALE_8K_MIN_LONG_EDGE",
    "UPSCALE_8K_MIN_PATCHES",
    "UPSCALE_MAX_EDGE",
    "UPSCALE_MAX_PIXELS",
    "UPSCALE_MAX_RATIO",
    "UPSCALE_MIN_EDGE",
    "UPSCALE_MIN_RATIO",
    "build_hard_mask_pair",
    "count_32px_patches",
    "decode_mask_bytes",
    "extract_hard_mask_spec",
    "extract_layer_decomposition_assets",
    "extract_svg_from_text",
    "has_hard_mask_intent",
    "inspect_image_dimensions",
    "inspect_png_mask",
    "nearest_gemini_aspect_ratio",
    "parse_normalized_regions",
]
