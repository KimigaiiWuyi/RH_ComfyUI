"""Nano Banana 家族共享计费核心

将 Nano Banana 1 / 2 / 2.1 / 2 Lite / 3 共用的「按分辨率档位 token 折算积分」
与「按厂商 usage_metadata 分项后结算」公式收口到此模块,避免各代计费文件
复制粘贴同一套取整与结算逻辑。各模型价格常量仍保留在各自模块中声明。
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from .gemini_image_usage import settle_gemini_image_points


@dataclass(frozen=True)
class NanoBananaTierSpec:
    """单代 Nano Banana 模型的标准档计价参数(单位:积分 / 1M tokens)。"""

    points_per_million_tokens: int
    output_tokens_by_size: Mapping[str, int]
    default_size: str
    input_points_per_million: int = 0
    text_points_per_million: int = 0
    input_tokens_per_image: int = 0


def ceil_million_points(weighted_tokens: int) -> int:
    """将加权 token 值(tokens × 积分/1M)向上取整为积分,最低 1 积分。"""
    if weighted_tokens <= 0:
        return 1
    return max((weighted_tokens + 999_999) // 1_000_000, 1)


def resolve_size_tier(
    image_size: str | None,
    output_tokens_by_size: Mapping[str, int],
    default_size: str,
) -> str:
    """归一化 image_size 到合法档位;缺失或未命中时回落 default_size。"""
    if isinstance(image_size, str):
        raw = image_size.strip()
        if raw in output_tokens_by_size:
            return raw
        upper = raw.upper()
        if upper in output_tokens_by_size:
            return upper
    return default_size


def calculate_tier_points(
    spec: NanoBananaTierSpec,
    image_size: str | None,
    *,
    output_count: int = 1,
    input_images: int = 0,
) -> int:
    """按输出分辨率档位 + 输出张数 + 可选输入图张数估算积分(统一向上取整一次)。"""
    size = resolve_size_tier(image_size, spec.output_tokens_by_size, spec.default_size)
    out_n = max(output_count, 1)
    in_n = max(input_images, 0)
    weighted = out_n * spec.output_tokens_by_size[size] * spec.points_per_million_tokens
    if in_n > 0 and spec.input_tokens_per_image > 0 and spec.input_points_per_million > 0:
        weighted += in_n * spec.input_tokens_per_image * spec.input_points_per_million
    return ceil_million_points(weighted)


def settle_tier_points(spec: NanoBananaTierSpec, usage: object) -> int | None:
    """按厂商回传的 usage_metadata / rawUsage 分项实扣;解析不到返回 None。"""
    return settle_gemini_image_points(
        usage,
        input_points_per_million=spec.input_points_per_million,
        text_points_per_million=spec.text_points_per_million,
        image_points_per_million=spec.points_per_million_tokens,
    )


__all__ = [
    "NanoBananaTierSpec",
    "calculate_tier_points",
    "ceil_million_points",
    "resolve_size_tier",
    "settle_tier_points",
]
