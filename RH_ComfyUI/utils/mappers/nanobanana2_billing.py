"""Nano Banana 2 动态积分计价

计价规则:60 美元/1M tokens,1 美元 ≈ ¥7 = 700 积分 → 60 * 700 = 42_000 积分 / 1M tokens。
按输出图片分辨率分档计费,token 消耗取自官方文档:

  - 0.5K (512px) :  747 tokens → $0.045 →  32 积分
  - 1K (1024px)   : 1120 tokens → $0.067 →  48 积分
  - 2K (2048px)   : 1680 tokens → $0.101 →  71 积分
  - 4K (4096px)   : 2520 tokens → $0.151 → 106 积分

与 Nano Banana 2.1 不是同一条曲线。point_cost 仅作 image_size 缺失时的兜底(按 2K 档)。
"""

from __future__ import annotations

from .nanobanana_billing import (
    NanoBananaTierSpec,
    settle_tier_points,
    calculate_tier_points,
)

# 60 美元 / 1M tokens,1 美元 ≈ ¥7 = 700 积分 → 60 * 700 = 42_000 积分 / 1M tokens
POINTS_PER_MILLION_TOKENS: int = 42_000
# 标准档:输入(文本/图片)$0.50/1M;文本与思考输出 $3/1M。图片输出沿用上面的 42_000。
INPUT_POINTS_PER_MILLION: int = 350
TEXT_POINTS_PER_MILLION: int = 2_100

OUTPUT_TOKENS_BY_SIZE: dict[str, int] = {
    "512": 747,  # 0.5K (512px)
    "1K": 1120,  # 1K (1024x1024px)
    "2K": 1680,  # 2K (2048x2048px)
    "4K": 2520,  # 4K (4096x4096px)
}

_DEFAULT_SIZE: str = "2K"
_SPEC = NanoBananaTierSpec(
    points_per_million_tokens=POINTS_PER_MILLION_TOKENS,
    output_tokens_by_size=OUTPUT_TOKENS_BY_SIZE,
    default_size=_DEFAULT_SIZE,
    input_points_per_million=INPUT_POINTS_PER_MILLION,
    text_points_per_million=TEXT_POINTS_PER_MILLION,
)


def calculate_output_points(image_size: str | None) -> int:
    """按输出分辨率计算积分(分),向上取整。未匹配档位回落 2K。"""
    return calculate_tier_points(_SPEC, image_size)


def estimate_nanobanana2_points(image_size: str | None) -> int:
    """从请求参数直接估算积分(供 estimate_cost 调用)。"""
    return calculate_output_points(image_size)


def settle_nanobanana2_points(usage: object) -> int | None:
    """厂商 usage_metadata 实扣。解析不到时 None,维持预扣。"""
    return settle_tier_points(_SPEC, usage)


__all__ = [
    "POINTS_PER_MILLION_TOKENS",
    "INPUT_POINTS_PER_MILLION",
    "TEXT_POINTS_PER_MILLION",
    "OUTPUT_TOKENS_BY_SIZE",
    "calculate_output_points",
    "estimate_nanobanana2_points",
    "settle_nanobanana2_points",
]
