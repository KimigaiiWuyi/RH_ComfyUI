"""Seedance 系列视频生成动态积分计价

计价规则(取自火山方舟《模型价格》):
  token 用量估算公式:
    (输入视频时长 + 输出视频时长) × 输出视频宽 × 输出视频高 × 输出视频帧率 / 1024

  「输入视频时长」= 所有参考视频时长之和(秒);无参考视频时为 0。
  因此 4s 参考 + 4s 成片 = 按 8s token 计费,这是官方公式,不是把输出算成 8s。

  Seedance 2.0 / 2.5 有输入视频时存在最低 token 用量:
    输入 2~4 秒按 4 秒计(价表「最低价对应输入 2~4 秒」)。

  金额先按官方价表四舍五入到分,再 ×100 成分(1 元 = 100 积分)。

  doubao-seedance-2.0:
    480p/720p: 无输入视频 46 元/M tokens,有输入视频 28 元/M tokens
    1080p:     无输入视频 51 元/M tokens,有输入视频 31 元/M tokens
    4K:        无输入视频 26 元/M tokens,有输入视频 16 元/M tokens

  doubao-seedance-2.0-fast (仅 480p/720p):
    无输入视频 37 元/M tokens,有输入视频 22 元/M tokens

  doubao-seedance-2.0-mini (仅 480p/720p):
    无输入视频 23 元/M tokens,有输入视频 14 元/M tokens

  doubao-seedance-1.5-pro:
    有声视频 16 元/M tokens,无声视频 8 元/M tokens

  doubao-seedance-1.0-pro:
    15 元/M tokens

  doubao-seedance-2.5 (480p/720p/1080p,时长 4~30s 或 -1):
    480p/720p: 无输入 70 元/M,有输入 42 元/M
    1080p:     无输入 77 元/M,有输入 46 元/M
    例:720p 16:9 5s 无输入 → 108000 tokens × 70 元/M = 7.56 元 = 756 积分
    例:720p 16:9 5s 输出 + 2~4s 输入 → 8.16 元 = 816 积分
    duration=-1(自动)时:输出时长优先取输入视频总时长,否则 15s。

  doubao-seedance-2.5-flash (仅 480p/720p,时长 4~30s 或 -1):
    480p/720p: 无输入 46 元/M,有输入 28 元/M
    例:720p 16:9 5s 无输入 → 108000 tokens × 46 元/M = 4.97 元 = 497 积分
    与 2.5 同一 token 公式,费率更低;不支持 1080p 与样片/成片。

  doubao-seedance-2.6 (720p/1080p/4K,无 480p,时长 4~30s 或 -1):
    720p:  无输入 70 元/M,有输入 42 元/M
    1080p: 无输入 77 元/M,有输入 46 元/M
    4K:    无输入 31 元/M,有输入 19 元/M
    例:720p 5s 无输入=756, 1080p=1871, 4K=3013;
       +2~4s 输入:720p=816, 1080p=2012, 4K=3324;
       +30s 输入:720p=3175, 1080p=7825, 4K=12928。

  doubao-seedance-2.6-flash (仅 720p/1080p,无 480p/4K,时长 4~30s 或 -1):
    720p:  无输入 28 元/M,有输入 17 元/M
    1080p: 无输入 25 元/M,有输入 15 元/M
    例:720p 5s 无输入=302, 1080p=608;
       +2~4s 输入:720p=330, 1080p=656;
       +30s 输入:720p=1285, 1080p=2552。

point_cost 仅作兜底。
"""

from __future__ import annotations

from typing import Any, Optional
from collections.abc import Sequence

# ── 计费常量 ──

# 元 → 积分换算:1 元 = 100 积分
_YUAN_TO_POINTS: int = 100

# ── 分辨率 → 像素尺寸 + 帧率 ──

_RESOLUTION_SPECS: dict[str, tuple[int, int, int]] = {
    # resolution: (width, height, fps)
    # 480p 16:9 用 854×480(480×16/9≈853.3)。官方 2.5 刊例 3.36 元与此差 1 分。
    "480p": (854, 480, 24),
    "720p": (1280, 720, 24),
    "1080p": (1920, 1080, 24),
    "4k": (3840, 2160, 24),
    "4K": (3840, 2160, 24),
}

# ── Seedance 2.0 费率(元/M tokens) ──

_SEEDANCE2_RATES = {
    # resolution: (无输入视频费率, 有输入视频费率)
    "480p": (46.00, 28.00),
    "720p": (46.00, 28.00),
    "1080p": (51.00, 31.00),
    "4k": (26.00, 16.00),
    "4K": (26.00, 16.00),
}

# ── Seedance 2.0 Fast 费率(元/M tokens,仅 480p/720p) ──

_SEEDANCE2_FAST_RATES = {
    "480p": (37.00, 22.00),
    "720p": (37.00, 22.00),
}

# ── Seedance 2.0 Mini 费率(元/M tokens,仅 480p/720p) ──

_SEEDANCE2_MINI_RATES = {
    "480p": (23.00, 14.00),
    "720p": (23.00, 14.00),
}

# ── Seedance 2.5 费率(元/M tokens) ──

_SEEDANCE25_RATES = {
    # resolution: (无输入视频费率, 有输入视频费率)
    "480p": (70.00, 42.00),
    "720p": (70.00, 42.00),
    "1080p": (77.00, 46.00),
}

# ── Seedance 2.5 Flash 费率(元/M tokens,仅 480p/720p) ──

_SEEDANCE25_FLASH_RATES = {
    "480p": (46.00, 28.00),
    "720p": (46.00, 28.00),
}

# ── Seedance 2.6 费率(元/M tokens,720p / 1080p / 4K;无 480p) ──

_SEEDANCE26_RATES: dict[str, tuple[float, float]] = {
    "720p": (70.00, 42.00),
    "1080p": (77.00, 46.00),
    "4k": (31.00, 19.00),
    "4K": (31.00, 19.00),
}

# ── Seedance 2.6 Flash 费率(元/M tokens,仅 720p / 1080p;无 480p / 4K) ──

_SEEDANCE26_FLASH_RATES: dict[str, tuple[float, float]] = {
    "720p": (28.00, 17.00),
    "1080p": (25.00, 15.00),
}

# 官方 2.6/2.5 像素表(宽, 高),24fps;未传具体比例或 adaptive 时走 16:9
_SEEDANCE26_RATIO_PIXELS: dict[str, dict[str, tuple[int, int]]] = {
    "720p": {
        "16:9": (1280, 720),
        "4:3": (1112, 834),
        "1:1": (960, 960),
        "3:4": (834, 1112),
        "9:16": (720, 1280),
        "21:9": (1470, 630),
    },
    "1080p": {
        "16:9": (1920, 1080),
        "4:3": (1664, 1248),
        "1:1": (1440, 1440),
        "3:4": (1248, 1664),
        "9:16": (1080, 1920),
        "21:9": (2206, 946),
    },
    "4k": {
        "16:9": (3840, 2160),
        "4:3": (3326, 2494),
        "1:1": (2880, 2880),
        "3:4": (2494, 3326),
        "9:16": (2160, 3840),
        "21:9": (4398, 1886),
    },
}

# duration=-1 且无法解析输入时长时的代理输出秒数
_SEEDANCE25_AUTO_DURATION: float = 15.0

# ── Seedance 1.5 Pro 费率(元/M tokens) ──

_SEEDANCE15_PRO_WITH_AUDIO: float = 16.00
_SEEDANCE15_PRO_WITHOUT_AUDIO: float = 8.00

# ── Seedance 1.0 Pro 费率(元/M tokens) ──

_SEEDANCE10_PRO_RATE: float = 15.00

# ── 单段参考视频时长未知时的默认秒数(× 段数) ──

_DEFAULT_INPUT_VIDEO_DURATION: float = 5.0

# 有输入视频时官方最低 token 对应输入 4s(2~4s 同价)
_MIN_BILLED_INPUT_DURATION: float = 4.0


def _calculate_tokens(
    input_duration: float,
    output_duration: float,
    width: int,
    height: int,
    fps: int,
) -> float:
    """计算 token 用量。

    公式:(输入视频时长 + 输出视频时长) × 输出视频宽 × 输出视频高 × 输出视频帧率 / 1024
    """
    return (max(input_duration, 0.0) + max(output_duration, 0.0)) * width * height * fps / 1024


def _tokens_to_points(tokens: float, rate_yuan_per_million: float) -> int:
    """token → 积分。先按官方价表四舍五入到分,再 ×100;最小 1 积分。

    rate_yuan_per_million:每百万 token 的费率(元)
    """
    yuan = tokens * rate_yuan_per_million / 1_000_000
    # +1e-12 避免 2.484999… 被当成 2.48 的二进制抖动
    yuan = round(yuan + 1e-12, 2)
    return max(int(round(yuan * _YUAN_TO_POINTS)), 1)


def _token_input_duration(in_dur: float, has_input: bool) -> float:
    """写入 token 公式的输入秒数。

    2.0 / 2.5 有参考视频时,估算 token < 最低用量则抬到最低用量;
    价表写明最低价对应输入 2~4 秒,即按 4 秒计。
    """
    if not has_input:
        return 0.0
    return max(float(in_dur), _MIN_BILLED_INPUT_DURATION)


def _get_resolution_spec(resolution: str) -> tuple[int, int, int]:
    """获取分辨率对应的(宽, 高, 帧率)。

    未匹配时默认 720p。
    """
    return _RESOLUTION_SPECS.get(resolution, _RESOLUTION_SPECS["720p"])


def _has_input_video(video_refs: Optional[Sequence[object]]) -> bool:
    """判断是否包含输入视频。"""
    return bool(video_refs) and len(video_refs) > 0


def _clip_duration_seconds(ref: Any) -> Optional[float]:
    """从单条参考媒体尽量读出时长(秒);读不到返回 None。

    支持:
    - 数值本身(测试/占位可直接塞 float 秒)
    - MediaRef.duration / .duration_seconds
    - dict["duration"] / dict["duration_seconds"]
    - 对象 metadata 上的 duration 字段
    """
    if ref is None:
        return None
    if isinstance(ref, (int, float)) and not isinstance(ref, bool):
        val = float(ref)
        return val if val > 0 else None
    if isinstance(ref, dict):
        for key in ("duration", "duration_seconds", "duration_s"):
            raw = ref.get(key)
            if raw is not None:
                try:
                    val = float(raw)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
        return None
    for key in ("duration", "duration_seconds", "duration_s"):
        raw = getattr(ref, key, None)
        if raw is not None:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
    meta = getattr(ref, "metadata", None)
    if isinstance(meta, dict):
        for key in ("duration", "duration_seconds", "duration_s"):
            raw = meta.get(key)
            if raw is not None:
                try:
                    val = float(raw)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
    return None


def input_video_duration_from_params(params: Optional[dict[str, Any]]) -> Optional[float]:
    """从 request.params 读显式输入视频总时长(秒)。"""
    if not params:
        return None
    raw = params.get("input_video_duration")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def resolve_input_video_duration(
    video_refs: Optional[Sequence[object]] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> float:
    """解析「输入视频总时长」(秒),供 token 公式使用。

    优先级:
    1. 显式 ``input_video_duration``(estimate API / request.params,调用方可传总秒数)
    2. 累加 ``video_refs`` 每段可解析时长
    3. 有参考视频但全无时长: ``默认 5s × 段数``
    4. 无参考视频: ``0``
    """
    if input_video_duration is not None:
        try:
            val = float(input_video_duration)
            if val >= 0:
                return val
        except (TypeError, ValueError):
            pass

    refs = list(video_refs or [])
    if not refs:
        return 0.0

    known = 0.0
    unknown = 0
    for ref in refs:
        d = _clip_duration_seconds(ref)
        if d is not None:
            known += d
        else:
            unknown += 1

    if unknown == 0:
        return known
    # 部分已知 + 部分未知:已知累加 + 未知用默认秒
    return known + unknown * _DEFAULT_INPUT_VIDEO_DURATION


def estimate_seedance2_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 2.0 估算积分。

    Args:
        resolution: 输出分辨率(480p/720p/1080p/4k)
        output_duration: 输出视频时长(秒)
        video_refs: 输入视频参考列表(用于有/无输入档 + 累加时长)
        input_video_duration: 显式输入视频总时长(秒);优先于从 video_refs 推断
    """
    width, height, fps = _get_resolution_spec(resolution)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), float(output_duration), width, height, fps)
    rate = _SEEDANCE2_RATES.get(resolution, _SEEDANCE2_RATES["720p"])
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance2_fast_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 2.0 Fast 估算积分(仅支持 480p/720p)。"""
    width, height, fps = _get_resolution_spec(resolution)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), float(output_duration), width, height, fps)
    rate = _SEEDANCE2_FAST_RATES.get(resolution, _SEEDANCE2_FAST_RATES["720p"])
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance2_mini_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 2.0 Mini 估算积分(仅支持 480p/720p)。"""
    width, height, fps = _get_resolution_spec(resolution)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), float(output_duration), width, height, fps)
    rate = _SEEDANCE2_MINI_RATES.get(resolution, _SEEDANCE2_MINI_RATES["720p"])
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance25_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 2.5 估算积分(480p/720p/1080p;时长 4~30 或 -1)。

    duration=-1(自动)时:输出时长 = 输入视频总时长(若 >0),否则 15s。
    """
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    dur = float(output_duration)
    if dur < 0:
        dur = in_dur if in_dur > 0 else _SEEDANCE25_AUTO_DURATION

    width, height, fps = _get_resolution_spec(resolution)
    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), dur, width, height, fps)
    rate = _SEEDANCE25_RATES.get(resolution, _SEEDANCE25_RATES["720p"])
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance25_flash_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 2.5 Flash 估算积分(仅 480p/720p;时长 4~30 或 -1)。

    duration=-1(自动)时:输出时长 = 输入视频总时长(若 >0),否则 15s。
    """
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    dur = float(output_duration)
    if dur < 0:
        dur = in_dur if in_dur > 0 else _SEEDANCE25_AUTO_DURATION

    width, height, fps = _get_resolution_spec(resolution)
    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), dur, width, height, fps)
    rate = _SEEDANCE25_FLASH_RATES.get(resolution, _SEEDANCE25_FLASH_RATES["720p"])
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def _norm_seedance26_resolution(resolution: str, *, allow_4k: bool) -> str:
    """将 2.6 / 2.6 Flash 分辨率归一到合法档位;非法值(如 480p)回落 720p。"""
    norm = resolution.strip().lower() if isinstance(resolution, str) else ""
    if norm == "1080p":
        return "1080p"
    if allow_4k and norm == "4k":
        return "4k"
    return "720p"


def _seedance26_resolution_spec(resolution: str, ratio: str | None = None) -> tuple[int, int, int]:
    """按官方 2.6 分辨率 × 宽高比表返回 (宽, 高, 24fps)。"""
    res_map = _SEEDANCE26_RATIO_PIXELS[resolution] if resolution in _SEEDANCE26_RATIO_PIXELS else None
    if res_map is not None and isinstance(ratio, str):
        r = ratio.strip().lower()
        if r in res_map:
            w, h = res_map[r]
            return (w, h, 24)
    return _get_resolution_spec(resolution)


def estimate_seedance26_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[Sequence[object]] = None,
    *,
    input_video_duration: Optional[float] = None,
    ratio: Optional[str] = None,
) -> int:
    """Seedance 2.6 估算积分(720p/1080p/4K,无 480p;时长 4~30 或 -1)。"""
    norm_res = _norm_seedance26_resolution(resolution, allow_4k=True)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    dur = float(output_duration)
    if dur < 0:
        dur = in_dur if in_dur > 0 else _SEEDANCE25_AUTO_DURATION

    width, height, fps = _seedance26_resolution_spec(norm_res, ratio)
    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), dur, width, height, fps)
    rate = _SEEDANCE26_RATES[norm_res]
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance26_flash_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[Sequence[object]] = None,
    *,
    input_video_duration: Optional[float] = None,
    ratio: Optional[str] = None,
) -> int:
    """Seedance 2.6 Flash 估算积分(仅 720p/1080p;时长 4~30 或 -1)。"""
    norm_res = _norm_seedance26_resolution(resolution, allow_4k=False)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    has_input = in_dur > 0 or _has_input_video(video_refs)

    dur = float(output_duration)
    if dur < 0:
        dur = in_dur if in_dur > 0 else _SEEDANCE25_AUTO_DURATION

    width, height, fps = _seedance26_resolution_spec(norm_res, ratio)
    tokens = _calculate_tokens(_token_input_duration(in_dur, has_input), dur, width, height, fps)
    rate = _SEEDANCE26_FLASH_RATES[norm_res]
    rate_yuan = rate[1] if has_input else rate[0]

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance15_pro_points(
    resolution: str,
    output_duration: float,
    generate_audio: bool = True,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 1.5 Pro 估算积分。

    有声视频 16 元/M,无声视频 8 元/M。
    """
    width, height, fps = _get_resolution_spec(resolution)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)

    tokens = _calculate_tokens(in_dur, float(output_duration), width, height, fps)
    rate_yuan = _SEEDANCE15_PRO_WITH_AUDIO if generate_audio else _SEEDANCE15_PRO_WITHOUT_AUDIO

    return _tokens_to_points(tokens, rate_yuan)


def estimate_seedance10_pro_points(
    resolution: str,
    output_duration: float,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> int:
    """Seedance 1.0 Pro 估算积分(固定 15 元/M tokens)。"""
    width, height, fps = _get_resolution_spec(resolution)
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)

    tokens = _calculate_tokens(in_dur, float(output_duration), width, height, fps)
    return _tokens_to_points(tokens, _SEEDANCE10_PRO_RATE)


# ── 后结算:供应商 usage.tokens → 积分 ──

_TOKEN_USAGE_KEYS: tuple[str, ...] = (
    "completion_tokens",
    "total_tokens",
    "totalTokens",
    "completionTokens",
)


def extract_usage_tokens(usage: Optional[dict[str, Any]]) -> Optional[int]:
    """从归一化/原始 usage 取出计费 token。非 token 单位(coins/seconds)返回 None。"""
    if not usage or not isinstance(usage, dict):
        return None
    unit = str(usage.get("vendor_unit") or "").strip().lower()
    if unit and unit not in ("tokens", "token"):
        return None

    def _positive_int(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        try:
            n = int(val)
        except (TypeError, ValueError):
            return None
        return n if n > 0 else None

    n = _positive_int(usage.get("vendor_cost"))
    if n is not None:
        return n
    raw = usage.get("raw_usage")
    blobs: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        blobs.append(raw)
    blobs.append(usage)
    for blob in blobs:
        for key in _TOKEN_USAGE_KEYS:
            n = _positive_int(blob.get(key))
            if n is not None:
                return n
    return None


def _has_input_bits(
    video_refs: Optional[Sequence[object]],
    input_video_duration: Optional[float],
) -> bool:
    in_dur = resolve_input_video_duration(video_refs, input_video_duration=input_video_duration)
    return in_dur > 0 or _has_input_video(video_refs)


def _pair_rate(table: dict, resolution: str, has_input: bool, default_key: str = "720p") -> float:
    pair = table.get(resolution, table[default_key])
    return pair[1] if has_input else pair[0]


def _settle_tokens_at_rate(usage: Optional[dict[str, Any]], rate_yuan: float) -> Optional[int]:
    tokens = extract_usage_tokens(usage)
    if tokens is None:
        return None
    return _tokens_to_points(float(tokens), rate_yuan)


# 供应商 token 相对「纯输出」超过该比例 → 按有输入视频档计费。
# 4s 输入 + 30s 输出 = 1.133;纯输出噪声约 1.01。取 1.08。
_HAS_INPUT_TOKEN_RATIO = 1.08


def output_duration_from_usage(usage: Optional[dict[str, Any]]) -> Optional[float]:
    """从后结算 usage / 厂商任务报文读实际输出秒数(>0)。"""
    if not usage or not isinstance(usage, dict):
        return None
    blobs: list[dict[str, Any]] = [usage]
    for key in ("raw_task", "raw", "raw_usage"):
        blob = usage.get(key)
        if isinstance(blob, dict):
            blobs.append(blob)
    for blob in blobs:
        raw = blob.get("duration")
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val
    return None


def resolution_from_usage(usage: Optional[dict[str, Any]]) -> Optional[str]:
    if not usage or not isinstance(usage, dict):
        return None
    blobs: list[dict[str, Any]] = [usage]
    for key in ("raw_task", "raw", "raw_usage"):
        blob = usage.get(key)
        if isinstance(blob, dict):
            blobs.append(blob)
    for blob in blobs:
        res = blob.get("resolution")
        if res:
            return str(res).strip()
    return None


def has_input_from_vendor_tokens(tokens: int, resolution: str, output_duration: float) -> Optional[bool]:
    """用 token 量对比纯输出公式,判断厂商是否按「有输入视频」计费。

    None = 输出时长未知,无法判断。
    """
    if tokens <= 0 or output_duration <= 0:
        return None
    width, height, fps = _get_resolution_spec(resolution)
    out_tokens = _calculate_tokens(0.0, output_duration, width, height, fps)
    if out_tokens <= 0:
        return None
    return tokens > out_tokens * _HAS_INPUT_TOKEN_RATIO


def _settle_family_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    rates: dict,
    video_refs: Optional[Sequence[object]],
    input_video_duration: Optional[float],
    output_duration: Optional[float],
    *,
    default_key: str = "720p",
) -> Optional[int]:
    tokens = extract_usage_tokens(usage)
    if tokens is None:
        return None
    dur = output_duration if output_duration is not None else output_duration_from_usage(usage)
    inferred = has_input_from_vendor_tokens(int(tokens), resolution, float(dur or 0))
    if inferred is None:
        has_input = _has_input_bits(video_refs, input_video_duration)
    else:
        has_input = inferred
    return _tokens_to_points(float(tokens), _pair_rate(rates, resolution, has_input, default_key=default_key))


def settle_seedance2_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    """Seedance 2.0 后结算:供应商 token × 档位费率。无法解析 token 时返回 None。"""
    return _settle_family_points(
        usage,
        resolution,
        _SEEDANCE2_RATES,
        video_refs,
        input_video_duration,
        output_duration,
    )


def settle_seedance2_fast_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    return _settle_family_points(
        usage,
        resolution,
        _SEEDANCE2_FAST_RATES,
        video_refs,
        input_video_duration,
        output_duration,
        default_key="720p",
    )


def settle_seedance2_mini_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    return _settle_family_points(
        usage,
        resolution,
        _SEEDANCE2_MINI_RATES,
        video_refs,
        input_video_duration,
        output_duration,
        default_key="720p",
    )


def settle_seedance25_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    return _settle_family_points(
        usage,
        resolution,
        _SEEDANCE25_RATES,
        video_refs,
        input_video_duration,
        output_duration,
    )


def settle_seedance25_flash_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    """Seedance 2.5 Flash 后结算:供应商 token × 480p/720p 档费率。"""
    return _settle_family_points(
        usage,
        resolution,
        _SEEDANCE25_FLASH_RATES,
        video_refs,
        input_video_duration,
        output_duration,
    )


def settle_seedance26_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[Sequence[object]] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    """Seedance 2.6 后结算:供应商 token × 720p/1080p/4K 档费率。"""
    norm_res = _norm_seedance26_resolution(resolution, allow_4k=True)
    return _settle_family_points(
        usage,
        norm_res,
        _SEEDANCE26_RATES,
        video_refs,
        input_video_duration,
        output_duration,
        default_key="720p",
    )


def settle_seedance26_flash_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[Sequence[object]] = None,
    *,
    input_video_duration: Optional[float] = None,
    output_duration: Optional[float] = None,
) -> Optional[int]:
    """Seedance 2.6 Flash 后结算:供应商 token × 720p/1080p 档费率。"""
    norm_res = _norm_seedance26_resolution(resolution, allow_4k=False)
    return _settle_family_points(
        usage,
        norm_res,
        _SEEDANCE26_FLASH_RATES,
        video_refs,
        input_video_duration,
        output_duration,
        default_key="720p",
    )


def settle_seedance15_pro_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    generate_audio: bool = True,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> Optional[int]:
    del resolution, video_refs, input_video_duration
    rate = _SEEDANCE15_PRO_WITH_AUDIO if generate_audio else _SEEDANCE15_PRO_WITHOUT_AUDIO
    return _settle_tokens_at_rate(usage, rate)


def settle_seedance10_pro_points(
    usage: Optional[dict[str, Any]],
    resolution: str,
    video_refs: Optional[list] = None,
    *,
    input_video_duration: Optional[float] = None,
) -> Optional[int]:
    del resolution, video_refs, input_video_duration
    return _settle_tokens_at_rate(usage, _SEEDANCE10_PRO_RATE)


__all__ = [
    "estimate_seedance2_points",
    "estimate_seedance2_fast_points",
    "estimate_seedance2_mini_points",
    "estimate_seedance25_points",
    "estimate_seedance25_flash_points",
    "estimate_seedance26_points",
    "estimate_seedance26_flash_points",
    "estimate_seedance15_pro_points",
    "estimate_seedance10_pro_points",
    "extract_usage_tokens",
    "output_duration_from_usage",
    "resolution_from_usage",
    "has_input_from_vendor_tokens",
    "settle_seedance2_points",
    "settle_seedance2_fast_points",
    "settle_seedance2_mini_points",
    "settle_seedance25_points",
    "settle_seedance25_flash_points",
    "settle_seedance26_points",
    "settle_seedance26_flash_points",
    "settle_seedance15_pro_points",
    "settle_seedance10_pro_points",
    "resolve_input_video_duration",
    "input_video_duration_from_params",
    "_calculate_tokens",
    "_tokens_to_points",
    "_token_input_duration",
    "_get_resolution_spec",
    "_DEFAULT_INPUT_VIDEO_DURATION",
    "_MIN_BILLED_INPUT_DURATION",
    "_SEEDANCE2_RATES",
    "_SEEDANCE2_FAST_RATES",
    "_SEEDANCE2_MINI_RATES",
    "_SEEDANCE25_RATES",
    "_SEEDANCE25_FLASH_RATES",
    "_SEEDANCE26_RATES",
    "_SEEDANCE26_FLASH_RATES",
    "_SEEDANCE25_AUTO_DURATION",
    "_SEEDANCE15_PRO_WITH_AUDIO",
    "_SEEDANCE15_PRO_WITHOUT_AUDIO",
    "_SEEDANCE10_PRO_RATE",
]
