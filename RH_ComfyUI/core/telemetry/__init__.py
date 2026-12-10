"""core.telemetry — 统计、运行指标窗口与产物落盘(调度器侧封装)"""

from .latency import (
    LATENCY_WINDOW_SIZE,
    CostUnit,
    CongestionLevel,
    ModelLatencySummary,
    ModelLatencyTracker,
    compute_median_int,
    compute_failure_rate,
    compute_median_float,
    record_model_latency,
    record_model_outcome,
    model_latency_tracker,
    collect_live_congestion,
    compute_trimmed_mean_ms,
    compute_congestion_level,
    get_model_latency_summary,
    compute_trimmed_mean_float,
)
from .recorder import record_dispatch

__all__ = [
    "LATENCY_WINDOW_SIZE",
    "CongestionLevel",
    "CostUnit",
    "ModelLatencySummary",
    "ModelLatencyTracker",
    "collect_live_congestion",
    "compute_congestion_level",
    "compute_failure_rate",
    "compute_median_float",
    "compute_median_int",
    "compute_trimmed_mean_float",
    "compute_trimmed_mean_ms",
    "get_model_latency_summary",
    "model_latency_tracker",
    "record_dispatch",
    "record_model_latency",
    "record_model_outcome",
]
