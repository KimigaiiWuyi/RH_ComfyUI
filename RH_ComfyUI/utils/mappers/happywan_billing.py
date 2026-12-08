"""HappyWan 动态积分计价与结算。

阿里云百炼官方按量价表(人民币,1 积分 = 1 分钱 = CNY × 100,向上取整):
  费用 = 输入视频时长 × 输入单价 + 输出视频时长 × 输出单价
  单价由输出视频分辨率与业务空间区域决定;开关音频同价;任务失败不计费。

  北京 / 全球(其它非新加坡区域):
    - 480P: 0.30 元/s (30 积分/s)
    - 720P: 0.60 元/s (60 积分/s)
    - 1080P: 1.20 元/s (120 积分/s)

  新加坡国际站(主机名含 ap-southeast 或 dashscope-intl):
    - 480P: 0.37471 元/s
    - 720P: 0.74942 元/s
    - 1080P: 1.49884 元/s

point_cost 仅作静态兜底(1080p × 5s = 600)。
"""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal
from urllib.parse import urlsplit
from collections.abc import Mapping, Sequence

from .seedance_billing import resolve_input_video_duration
from ..backends.dashscope.config import dashscope_workspace_credentials

_YUAN_TO_POINTS = Decimal("100")

# resolution -> 元/秒(输入与输出同价)
_CN_RATES: dict[str, Decimal] = {
    "480p": Decimal("0.30"),
    "720p": Decimal("0.60"),
    "1080p": Decimal("1.20"),
}
_INTL_RATES: dict[str, Decimal] = {
    "480p": Decimal("0.37471"),
    "720p": Decimal("0.74942"),
    "1080p": Decimal("1.49884"),
}

_DEFAULT_RESOLUTION = "1080p"
_DEFAULT_DURATION = 5.0
_MIN_DURATION = 2.0
_MAX_DURATION = 45.0
_MAX_INPUT_VIDEO_DURATION = 45.0
# duration=-1 且无参考视频时的代理预留秒数(与万相 3.0 / Seedance 2.5 一致)
_AUTO_DURATION_ESTIMATE = 15.0


def happywan_region(base_url: str) -> str:
    """根据业务空间域名判定计费区域:新加坡国际站走 intl,其余走 cn。"""
    raw = base_url.strip()
    if not raw:
        return "cn"
    candidate = raw if "://" in raw else f"https://{raw}"
    host = (urlsplit(candidate).hostname or "").lower()
    if "dashscope-intl" in host or "ap-southeast" in host:
        return "intl"
    return "cn"


def _resolved_base(base_url: str | None) -> str:
    if base_url is not None and base_url.strip():
        return base_url.strip()
    creds = dashscope_workspace_credentials()
    return creds.base_url or ""


def _rate_for(resolution: str, *, base_url: str | None = None) -> Decimal:
    table = _INTL_RATES if happywan_region(_resolved_base(base_url)) == "intl" else _CN_RATES
    return table[resolution]


def _norm_resolution(resolution: str | int | None) -> str:
    if isinstance(resolution, int) and not isinstance(resolution, bool):
        key = f"{resolution}p"
        if key in _CN_RATES:
            return key
        return _DEFAULT_RESOLUTION
    if not isinstance(resolution, str) or not resolution.strip():
        return _DEFAULT_RESOLUTION
    raw = resolution.strip().lower()
    if raw.isdigit():
        raw = f"{raw}p"
    if raw in _CN_RATES:
        return raw
    return _DEFAULT_RESOLUTION


def _to_float(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _clamp_input_seconds(seconds: float) -> float:
    return max(0.0, min(_MAX_INPUT_VIDEO_DURATION, seconds))


def _resolve_output_seconds(duration: float | None, *, input_seconds: float, task_mode: str = "") -> float:
    mode = task_mode.strip().lower()
    if mode == "edit":
        if input_seconds > 0:
            return max(_MIN_DURATION, min(_MAX_DURATION, input_seconds))
        return _AUTO_DURATION_ESTIMATE
    dur = _DEFAULT_DURATION if duration is None else duration
    if dur < 0:
        if input_seconds > 0:
            return max(_MIN_DURATION, min(_MAX_DURATION, input_seconds))
        return _AUTO_DURATION_ESTIMATE
    return max(_MIN_DURATION, min(_MAX_DURATION, dur))


def _yuan_to_points(yuan: Decimal) -> int:
    pts = (yuan * _YUAN_TO_POINTS).to_integral_value(rounding=ROUND_CEILING)
    return max(int(pts), 1)


def calculate_happywan_points(
    resolution: str | int | None = None,
    duration: float | None = None,
    *,
    input_video_duration: float = 0.0,
    task_mode: str = "",
    base_url: str | None = None,
) -> int:
    """纯函数:输入/输出时长 × 输出分辨率单价 → 积分(向上取整,最小 1)。"""
    res = _norm_resolution(resolution)
    rate = _rate_for(res, base_url=base_url)
    in_s = _clamp_input_seconds(max(0.0, float(input_video_duration)))
    out_s = _resolve_output_seconds(duration, input_seconds=in_s, task_mode=task_mode)
    yuan = (Decimal(str(in_s)) + Decimal(str(out_s))) * rate
    return _yuan_to_points(yuan)


def estimate_happywan_points(
    resolution: str | int | None = None,
    duration: float | None = None,
    *,
    video_refs: Sequence[object] | None = None,
    input_video_duration: float | None = None,
    task_mode: str = "",
    base_url: str | None = None,
) -> int:
    """供 model.estimate_cost 与 /models/estimate 调用。"""
    in_s = resolve_input_video_duration(
        list(video_refs) if video_refs else None,
        input_video_duration=input_video_duration,
    )
    return calculate_happywan_points(
        resolution=resolution,
        duration=duration,
        input_video_duration=in_s,
        task_mode=task_mode,
        base_url=base_url,
    )


def _dict_of(raw: object) -> Mapping[str, object]:
    return raw if isinstance(raw, Mapping) else {}


def _resolution_from_usage(usage: Mapping[str, object], raw_usage: Mapping[str, object], fallback: str) -> str:
    for blob in (raw_usage, usage):
        for key in ("SR", "sr", "resolution"):
            if key not in blob:
                continue
            val = blob[key]
            if isinstance(val, int) and not isinstance(val, bool) and val in (480, 720, 1080):
                return f"{val}p"
            if isinstance(val, str) and val.strip():
                norm = _norm_resolution(val)
                if val.strip().lower().rstrip("p") in ("480", "720", "1080"):
                    return norm
    return _norm_resolution(fallback)


def settle_happywan_points(
    usage: Mapping[str, object] | None,
    fallback_resolution: str = _DEFAULT_RESOLUTION,
    *,
    video_refs: Sequence[object] | None = None,
    input_video_duration: float | None = None,
    base_url: str | None = None,
) -> int | None:
    """按上游实际 usage 结算积分;无有效视频时长时返回 None 维持预扣。

    - DashScope raw_usage: 含 ``input_video_duration`` + ``output_video_duration``
      (及合计 ``duration``)与 ``SR``。
    - fal usage: 顶层 ``duration`` 为输出视频秒数,输入时长沿用已知参考视频时长。
    """
    if not isinstance(usage, Mapping):
        return None
    raw_usage = _dict_of(usage["raw_usage"] if "raw_usage" in usage else None)
    if not raw_usage:
        raw_usage = _dict_of(usage["vendor_usage"] if "vendor_usage" in usage else None)

    res = _resolution_from_usage(usage, raw_usage, fallback_resolution)
    rate = _rate_for(res, base_url=base_url)

    out_s = _to_float(raw_usage["output_video_duration"] if "output_video_duration" in raw_usage else None)
    if out_s is None:
        out_s = _to_float(usage["output_video_duration"] if "output_video_duration" in usage else None)
    in_s = _to_float(raw_usage["input_video_duration"] if "input_video_duration" in raw_usage else None)
    if in_s is None:
        in_s = _to_float(usage["input_video_duration"] if "input_video_duration" in usage else None)

    if out_s is not None and out_s > 0:
        resolved_in = (
            max(0.0, in_s)
            if in_s is not None and in_s >= 0
            else resolve_input_video_duration(
                list(video_refs) if video_refs else None,
                input_video_duration=input_video_duration,
            )
        )
        yuan = (Decimal(str(resolved_in)) + Decimal(str(out_s))) * rate
        return _yuan_to_points(yuan)

    # DashScope raw_usage 仅带合计 duration(含输入+输出)时直接按总秒结算
    raw_total = _to_float(raw_usage["duration"] if "duration" in raw_usage else None)
    if raw_total is not None and raw_total > 0:
        yuan = Decimal(str(raw_total)) * rate
        return _yuan_to_points(yuan)

    # fal / 通用渠道仅报顶层输出 duration 时叠加已知输入视频时长
    top_out = _to_float(usage["duration"] if "duration" in usage else None)
    if top_out is not None and top_out > 0:
        resolved_in = resolve_input_video_duration(
            list(video_refs) if video_refs else None,
            input_video_duration=input_video_duration,
        )
        yuan = (Decimal(str(resolved_in)) + Decimal(str(top_out))) * rate
        return _yuan_to_points(yuan)

    return None


__all__ = [
    "calculate_happywan_points",
    "estimate_happywan_points",
    "happywan_region",
    "settle_happywan_points",
]
