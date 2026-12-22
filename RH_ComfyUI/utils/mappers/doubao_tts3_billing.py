"""Doubao-Seed-TTS-3.0 动态积分计价。

官方后付费单价(1 元 = 100 积分,向上取整,最少 1 积分):
  - 豆包语音合成模型 3.0: 1.5 元 / 万字符 = 150 积分 / 万字符
  - 字符折算规则(官方文档明确):
    * 1 个汉字算 2 个字符
    * 英文字母、数字、标点符号、特殊符号、空格、回车等算 1 个字符
    * SSML 中的标签按照正常字符进行计费
"""

from __future__ import annotations

DOUBAO_TTS3_POINTS_PER_10K_CHARS: int = 150
_CHARS_PER_UNIT: int = 10_000


def doubao_tts3_weighted_chars(text: str) -> int:
    """按豆包 TTS 3.0 官方规则统计计费字符数:汉字(含扩展区与兼容汉字)计 2,其余计 1。"""
    total = 0
    for ch in text:
        code = ord(ch)
        if (
            0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0x20000 <= code <= 0x2FA1F
        ):
            total += 2
        else:
            total += 1
    return total


def estimate_doubao_tts3_points(text: str | None, *, ssml: str | None = None) -> int:
    """按输入文本或 SSML 计算豆包 TTS 3.0 积分(150 积分 / 万字符,向上取整,最少 1)。"""
    raw = ssml if isinstance(ssml, str) and ssml.strip() else (text or "")
    chars = doubao_tts3_weighted_chars(raw)
    if chars <= 0:
        return 1
    return max(1, (chars * DOUBAO_TTS3_POINTS_PER_10K_CHARS + _CHARS_PER_UNIT - 1) // _CHARS_PER_UNIT)


__all__ = [
    "DOUBAO_TTS3_POINTS_PER_10K_CHARS",
    "doubao_tts3_weighted_chars",
    "estimate_doubao_tts3_points",
]
