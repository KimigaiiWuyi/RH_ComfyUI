"""Nano Banana 3 (gemini-nano-banana-3) 动态积分计价与官方分辨率表

官方 Standard 价格(https://aistudio.google.com/docs/models/gemini-nano-banana-3,
1 美元 ≈ ¥7 = 700 积分,1 积分 = 1 分钱):
  - 输入(text / image / video): $1.50 / 1M tokens → 1_050 积分 / 1M tokens
    单张输入参考图 / 放大输入图按官方 1_120 tokens 估算
  - 文本与思考输出: $7.50 / 1M tokens → 5_250 积分 / 1M tokens
  - 图片输出: $30.00 / 1M tokens → 21_000 积分 / 1M tokens
    - 1K (1024x1024):  1_120 tokens → $0.0336 →  24 积分
    - 2K (2048x2048):  1_680 tokens → $0.0504 →  36 积分
    - 4K (4096x4096):  3_780 tokens → $0.1134 →  80 积分
    - 8K (8192x8192): 11_340 tokens → $0.3402 → 239 积分

特殊模式预扣口径:
  - 图层拆分(layer_decomposition=True):1 张输入图 + layer_max_images(3~6,默认 4)张
    全图输出图;成功后按真实 usage_metadata 差额结算。
  - 直接超分(image_task="upscale"):输入 N 张图输出 N 张图(2K/4K/8K,默认 2K);
    成功后按实际解码档位 usage_metadata 差额结算(如 512px 请求 4K 实出 2K 自动退差)。
  - 分层 SVG(image_task="svg_layering"):官方与标准文本/图片输出同单价,无独立溢价档。
  - 硬遮罩精确编辑:额外计入 1 张二值 PNG 遮罩输入图(1_120 tokens)。
"""

from __future__ import annotations

from .nanobanana_billing import (
    NanoBananaTierSpec,
    resolve_size_tier,
    settle_tier_points,
    calculate_tier_points,
)

# ── 计费常量(1 USD = 700 积分) ──

POINTS_PER_MILLION_TOKENS: int = 21_000  # $30.00 / 1M image output tokens
INPUT_POINTS_PER_MILLION: int = 1_050  # $1.50 / 1M input tokens
TEXT_POINTS_PER_MILLION: int = 5_250  # $7.50 / 1M text & thinking output tokens
INPUT_TOKENS_PER_IMAGE: int = 1_120  # 官方文档:单张输入参考/放大图 1120 tokens

OUTPUT_TOKENS_BY_SIZE: dict[str, int] = {
    "1K": 1120,  # $0.0336 → 24 积分
    "2K": 1680,  # $0.0504 → 36 积分
    "4K": 3780,  # $0.1134 → 80 积分
    "8K": 11340,  # $0.3402 → 239 积分
}

_DEFAULT_SIZE: str = "1K"
DEFAULT_LAYER_IMAGES: int = 4
MIN_LAYER_IMAGES: int = 3
MAX_LAYER_IMAGES: int = 6
UPSCALE_SIZES: tuple[str, ...] = ("2K", "4K", "8K")
UPSCALE_DEFAULT_SIZE: str = "2K"

# 官方 14 宽高比 × 4 档位像素表(https://aistudio.google.com/docs/image-generation)
NANO_BANANA3_RESOLUTIONS: dict[str, dict[str, tuple[int, int]]] = {
    "1:1": {"1K": (1024, 1024), "2K": (2048, 2048), "4K": (4096, 4096), "8K": (8192, 8192)},
    "1:4": {"1K": (512, 2048), "2K": (1024, 4096), "4K": (2048, 8192), "8K": (4096, 16384)},
    "1:8": {"1K": (352, 2816), "2K": (704, 5632), "4K": (1408, 11264), "8K": (2816, 22528)},
    "2:3": {"1K": (832, 1248), "2K": (1664, 2496), "4K": (3328, 4992), "8K": (6656, 9984)},
    "3:2": {"1K": (1248, 832), "2K": (2496, 1664), "4K": (4992, 3328), "8K": (9984, 6656)},
    "3:4": {"1K": (864, 1152), "2K": (1752, 2336), "4K": (3504, 4672), "8K": (7008, 9344)},
    "4:1": {"1K": (2048, 512), "2K": (4096, 1024), "4K": (8192, 2048), "8K": (16384, 4096)},
    "4:3": {"1K": (1152, 864), "2K": (2336, 1752), "4K": (4672, 3504), "8K": (9344, 7008)},
    "4:5": {"1K": (895, 1120), "2K": (1817, 2272), "4K": (3634, 4544), "8K": (7268, 9088)},
    "5:4": {"1K": (1120, 895), "2K": (2272, 1817), "4K": (4544, 3634), "8K": (9088, 7268)},
    "8:1": {"1K": (2816, 352), "2K": (5632, 704), "4K": (11264, 1408), "8K": (22528, 2816)},
    "9:16": {"1K": (756, 1344), "2K": (1530, 2720), "4K": (3060, 5440), "8K": (6120, 10880)},
    "16:9": {"1K": (1344, 756), "2K": (2720, 1530), "4K": (5440, 3060), "8K": (10880, 6120)},
    "21:9": {"1K": (1493, 640), "2K": (3061, 1312), "4K": (6122, 2624), "8K": (12244, 5248)},
}

_SPEC = NanoBananaTierSpec(
    points_per_million_tokens=POINTS_PER_MILLION_TOKENS,
    output_tokens_by_size=OUTPUT_TOKENS_BY_SIZE,
    default_size=_DEFAULT_SIZE,
    input_points_per_million=INPUT_POINTS_PER_MILLION,
    text_points_per_million=TEXT_POINTS_PER_MILLION,
    input_tokens_per_image=INPUT_TOKENS_PER_IMAGE,
)


def calculate_output_points(image_size: str | None) -> int:
    """按单张输出分辨率档位计算基础出图积分(不含输入图),向上取整。"""
    return calculate_tier_points(_SPEC, image_size, output_count=1, input_images=0)


def _clamp_layer_count(layer_max_images: int | None) -> int:
    if layer_max_images is None or layer_max_images <= 0:
        return DEFAULT_LAYER_IMAGES
    return max(MIN_LAYER_IMAGES, min(MAX_LAYER_IMAGES, layer_max_images))


def estimate_nanobanana3_points(
    image_size: str | None = None,
    *,
    num_input_images: int = 0,
    layer_decomposition: bool = False,
    layer_max_images: int | None = None,
    image_task: str | None = None,
    has_mask: bool = False,
) -> int:
    """按请求参数估算 Nano Banana 3 预扣积分。

    - 图层拆分: 1 输入图 + layer_max_images(3~6) 张输出图层
    - 直接超分(upscale): N 输入图 + N 张输出图(档位 2K/4K/8K,默认 2K)
    - 常规/SVG/硬遮罩编辑: 输入图(+1 遮罩图) + 1 张输出图
    """
    n_in = max(num_input_images, 0)
    task = (image_task or "generate").strip().lower()

    if layer_decomposition:
        eff_in = max(n_in, 1)
        eff_out = _clamp_layer_count(layer_max_images)
        return calculate_tier_points(_SPEC, image_size, output_count=eff_out, input_images=eff_in)

    if task == "upscale":
        eff_in = max(n_in, 1)
        tier = resolve_size_tier(image_size, OUTPUT_TOKENS_BY_SIZE, UPSCALE_DEFAULT_SIZE)
        if tier not in UPSCALE_SIZES:
            tier = UPSCALE_DEFAULT_SIZE
        return calculate_tier_points(_SPEC, tier, output_count=eff_in, input_images=eff_in)

    eff_in = n_in + (1 if has_mask else 0)
    return calculate_tier_points(_SPEC, image_size, output_count=1, input_images=eff_in)


def settle_nanobanana3_points(usage: object) -> int | None:
    """厂商 usage_metadata / rawUsage 实扣;解析不到返回 None 维持预扣。"""
    return settle_tier_points(_SPEC, usage)


__all__ = [
    "DEFAULT_LAYER_IMAGES",
    "INPUT_POINTS_PER_MILLION",
    "INPUT_TOKENS_PER_IMAGE",
    "MAX_LAYER_IMAGES",
    "MIN_LAYER_IMAGES",
    "NANO_BANANA3_RESOLUTIONS",
    "OUTPUT_TOKENS_BY_SIZE",
    "POINTS_PER_MILLION_TOKENS",
    "TEXT_POINTS_PER_MILLION",
    "UPSCALE_DEFAULT_SIZE",
    "UPSCALE_SIZES",
    "calculate_output_points",
    "estimate_nanobanana3_points",
    "settle_nanobanana3_points",
]
