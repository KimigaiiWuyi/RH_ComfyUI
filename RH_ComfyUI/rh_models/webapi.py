"""RH_ComfyUI 模型清单 — Web API 路由模块.

通过复用框架的 FastAPI app([`gsuid_core.app_life.app`](../../../gsuid_core/app_life.py))
对外暴露四个模型查询接口。Bot 启动且 `core_config.ENABLE_HTTP=True`
时,以下路径立即在 `HOST:PORT` 上生效:

- `GET /api/RH_ComfyUI/models`           — 全量模型清单(按任务类型分组,含后端可用性)
- `GET /api/RH_ComfyUI/models/summary`   — 后端可用性摘要(总览面板用)
- `GET /api/RH_ComfyUI/models/estimate`  — 估算某模型在指定参数下的积分消耗
- `GET /api/RH_ComfyUI/models/{task}`    — 按任务类型(image/video/music/speech)过滤

注意:`summary` 和 `estimate` 必须注册在 `{task_type}` 之前 —— Starlette 按注册
顺序匹配,否则这两个字面路径会被当成 task_type 吃掉。

把这些路由从 `__init__.py` 拆出来,避免触发器注册模块掺杂 Web 层代码;
`__init__.py` 仅 `import .webapi` 即可确保路由在启动时挂载到 FastAPI app。
"""

from __future__ import annotations

from typing import Optional

from fastapi import Request, Response
from pydantic import BaseModel, ConfigDict

from gsuid_core.logger import logger
from gsuid_core.app_life import app

from .api import (
    build_backend_summary,
    estimate_model_points,
    get_cached_catalog_http_payload,
    get_cached_latency_http_payload,
)

# ─────────────────────────── OpenAPI 响应模型 ───────────────────────────
# 这三个接口直接返回裸 dict(不套 {status,msg,data} 信封)。模型均开 extra="allow",
# 声明主要字段供 Apifox 展示,未声明字段原样透传(不过滤、不丢字段)。


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow")


class ModelInfo(_Base):
    name: str
    display_name: str = ""
    task_type: str = ""
    backend: str = ""
    available: bool = True
    unavailable_reason: str | None = None
    point_cost: int = 0
    priority: int = 0
    description: str = ""
    input_schema: dict = {}
    output_schema: dict = {}
    # 取消能力(2026-08):本进程 cancel_generation / 上游 DELETE(通道级)
    # 缺省 False:未知/不完整条目 fail-closed
    execution_mode: str = "sync"
    supports_cancel: bool = False
    supports_remote_cancel: bool = False
    # channels:[{name, vendor_model, available, supports_cancel, supports_remote_cancel}]
    channels: list[dict] = []
    # 最近 60 次成功生成耗时/实耗积分、失败率、近期滚动活跃与实时拥堵
    avg_elapsed_ms: int | None = None
    latency_sample_count: int = 0
    avg_point_cost: int | None = None
    median_point_cost: int | None = None
    point_cost_sample_count: int = 0
    avg_unit_point_cost: float | None = None
    median_unit_point_cost: float | None = None
    point_cost_unit: str | None = None
    unit_cost_sample_count: int = 0
    today_users: int = 0
    today_calls: int = 0
    recent_3d_users: int = 0
    recent_3d_calls: int = 0
    recent_failure_rate: float = 0.0
    recent_terminal_count: int = 0
    active_tasks: int = 0
    congestion_level: str = "idle"


class ModelCatalog(_Base):
    """/models 与 /models/{task_type} 的返回。"""

    task_types: list[str] = []
    task_display: dict = {}
    total: int = 0
    available_count: int = 0
    models: list[ModelInfo] = []


class BackendInfo(_Base):
    name: str
    available: bool = True
    model_count: int = 0


class BackendSummary(_Base):
    """/models/summary 的返回。"""

    backends: list[BackendInfo] = []
    totals: dict = {}


class ModelLatencyItem(_Base):
    """单个模型的耗时与拥堵指标条目。"""

    avg_elapsed_ms: int | None = None
    sample_count: int = 0
    avg_point_cost: int | None = None
    median_point_cost: int | None = None
    point_cost_sample_count: int = 0
    avg_unit_point_cost: float | None = None
    median_unit_point_cost: float | None = None
    point_cost_unit: str | None = None
    unit_cost_sample_count: int = 0
    today_users: int = 0
    today_calls: int = 0
    recent_3d_users: int = 0
    recent_3d_calls: int = 0
    recent_failure_rate: float = 0.0
    recent_terminal_count: int = 0
    active_tasks: int = 0
    congestion_level: str = "idle"
    updated_at: int = 0


class ModelLatencyCatalog(_Base):
    """/models/latency 的返回。"""

    window_size: int = 60
    activity_window_hours: int = 72
    today_date: str = ""
    updated_at: int = 0
    models: dict[str, ModelLatencyItem] = {}


class EstimateResult(_Base):
    """/models/estimate 的返回。"""

    model: str
    point_cost: int = 0
    is_dynamic: bool = False
    params: dict = {}


# ═══════════════════════════════════════════════════════════════════════
#  FastAPI 路由 — 直接挂在框架 app 上
# ═══════════════════════════════════════════════════════════════════════


_CATALOG_CACHE_CONTROL = "public, max-age=5, stale-while-revalidate=30"
_LATENCY_CACHE_CONTROL = "public, max-age=15, stale-while-revalidate=60"


def _if_none_match_matches(request: Request, etag: str) -> bool:
    if "if-none-match" not in request.headers:
        return False
    raw = request.headers["if-none-match"].strip()
    if raw == "*":
        return True
    return any(part.strip() == etag for part in raw.split(","))


def _cached_json_response(
    request: Request,
    *,
    body: bytes,
    etag: str,
    cache_control: str,
) -> Response:
    headers = {"ETag": etag, "Cache-Control": cache_control}
    if _if_none_match_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@app.get("/api/RH_ComfyUI/models", summary="列出全部模型", tags=["生成引擎/模型清单"], response_model=ModelCatalog)
async def list_all_models(request: Request) -> Response:
    """全量模型清单 — 按任务类型分组(含预编码短 TTL 缓存与 ETag)"""
    body, etag = await get_cached_catalog_http_payload(None)
    return _cached_json_response(request, body=body, etag=etag, cache_control=_CATALOG_CACHE_CONTROL)


# /models/summary、/models/latency 与 /models/estimate 都必须在 /models/{task_type} 之前注册
# —— Starlette 按注册顺序匹配,否则它们会被当成 task_type 吃掉。
@app.get(
    "/api/RH_ComfyUI/models/latency",
    summary="各模型近期平均生成耗时",
    tags=["生成引擎/模型清单"],
    response_model=ModelLatencyCatalog,
)
async def list_model_latencies(request: Request) -> Response:
    """返回各模型最近 60 次成功生成的截尾平均耗时(纯内存预编码 JSON,零查库)。"""
    body, etag = get_cached_latency_http_payload()
    return _cached_json_response(request, body=body, etag=etag, cache_control=_LATENCY_CACHE_CONTROL)


@app.get(
    "/api/RH_ComfyUI/models/summary",
    summary="模型可用性摘要",
    tags=["生成引擎/模型清单"],
    response_model=BackendSummary,
)
async def backend_summary() -> dict[str, object]:
    """后端可用性摘要 — 总览面板用

    ```
    {
        "backends": [{"name": "gpt-image-2", "available": true, "model_count": 3}, ...],
        "totals": {"backends": 6, "models": 12, "available_models": 9},
    }
    ```
    """
    return await build_backend_summary()


@app.get(
    "/api/RH_ComfyUI/models/estimate",
    summary="估算模型积分消耗(动态)",
    tags=["生成引擎/模型清单"],
    response_model=EstimateResult,
)
async def estimate_model_cost(
    model: str,
    ratio: Optional[str] = None,
    image_size: Optional[str] = None,
    quality: Optional[str] = None,
    resolution: Optional[str] = None,
    duration: Optional[int] = None,
    generate_audio: Optional[bool] = None,
    num_input_images: int = 0,
    num_video_refs: int = 0,
    input_video_duration: Optional[float] = None,
    n: Optional[int] = None,
    layer_decomposition: Optional[bool] = None,
    layer_max_images: Optional[int] = None,
    image_task: Optional[str] = None,
    has_mask: Optional[bool] = None,
    prompt: Optional[str] = None,
    task_mode: Optional[str] = None,
    num_audio_refs: int = 0,
    input_audio_duration: Optional[float] = None,
    track_count: Optional[int] = None,
) -> dict[str, object]:
    """根据用户实时选择的参数,估算某模型消耗的积分。

    调用方在用户切换 ratio / image_size / quality / resolution / duration / 已连输入数量时调用,
    实时预览扣费。

    例(图片模型):
      ``GET /models/estimate?model=gpt-image-2&ratio=1:1&image_size=4K&quality=high&num_input_images=3``
    例(视频模型):
      ``GET /models/estimate?model=seedance2&resolution=1080p&duration=10&num_video_refs=1``
    例(带输入视频真实时长):
      ``GET /models/estimate?model=seedance2.5&resolution=720p&duration=5&num_video_refs=1&input_video_duration=12.5``

    num_input_images / num_video_refs 为已连输入数量(0=文生)。后端用占位 bytes/对象表示,
    estimate_cost 只取 len()/bool 不读内容,不会触发真实媒体下载。
    input_video_duration 为输入参考视频总时长(秒),用于 Seedance token 公式中的
    「输入视频时长」;未传时按每段默认 5 秒 × 段数估算。
    n 为出图张数。未传时不放进 params,按 1 张估算。
    例:``GET /models/estimate?model=qwen-image-2.1-turbo&ratio=1:1&image_size=1K&n=2``
    layer_decomposition / layer_max_images 为 Seedream 5.5 图层拆分开关与最大输出
    图片数(含底图),拖动该滑杆时透传以实时预览拆分预扣。
    例:``GET /models/estimate?model=seedream5_5&image_size=2K&num_input_images=1``
    ``&layer_decomposition=true&layer_max_images=5``

    对未覆盖 ``estimate_cost()`` 的模型,返回其静态 point_cost。
    """
    return await estimate_model_points(
        model_name=model,
        ratio=ratio,
        image_size=image_size,
        quality=quality,
        resolution=resolution,
        duration=duration,
        generate_audio=generate_audio,
        num_input_images=num_input_images,
        num_video_refs=num_video_refs,
        input_video_duration=input_video_duration,
        n=n,
        layer_decomposition=layer_decomposition,
        layer_max_images=layer_max_images,
        image_task=image_task,
        has_mask=has_mask,
        prompt=prompt,
        task_mode=task_mode,
        num_audio_refs=num_audio_refs,
        input_audio_duration=input_audio_duration,
        track_count=track_count,
    )


class CancelTaskBody(_Base):
    """取消进行中任务请求体。"""

    trace_id: Optional[str] = None
    record_id: Optional[int] = None
    reason: str = "user_cancel"


class CancelTaskResult(_Base):
    """取消任务结果。"""

    ok: bool = False
    found: bool = False
    cancelled_local: bool = False
    cancelled_remote: bool = False
    model: str = ""
    vendor_task_id: str = ""
    message: str = ""


@app.post(
    "/api/RH_ComfyUI/tasks/cancel",
    summary="取消进行中的生成任务",
    tags=["生成引擎/任务"],
    response_model=CancelTaskResult,
)
async def cancel_running_task(body: CancelTaskBody) -> dict[str, object]:
    """取消本进程内尚未发往上游的排队中生成任务。

    请求一旦发往上游即不允许取消(返回 ``ok=false`` 且不中断轮询),
    仅排队等待并发槽位等尚未发单的阶段可取消并退款。

    用 ``trace_id``(推荐,与提交时相同)或 ``record_id``(统计表主键)定位。

    例::

        POST / api / RH_ComfyUI / tasks / cancel
        {"trace_id": "job-or-trace-abc-123"}
    """
    from ..core.dispatch.active_tasks import cancel_generation

    if not body.trace_id and body.record_id is None:
        return {
            "ok": False,
            "found": False,
            "cancelled_local": False,
            "cancelled_remote": False,
            "model": "",
            "vendor_task_id": "",
            "message": "必须提供 trace_id 或 record_id",
        }
    result = await cancel_generation(
        trace_id=body.trace_id,
        record_id=body.record_id,
        reason=body.reason or "user_cancel",
    )
    logger.info(
        f"[webapi] cancel task: trace_id={body.trace_id}, record_id={body.record_id}, "
        f"ok={result.get('ok')}, message={result.get('message')}"
    )
    return result


@app.get(
    "/api/RH_ComfyUI/models/{task_type}",
    summary="按任务类型列出模型",
    tags=["生成引擎/模型清单"],
    response_model=ModelCatalog,
)
async def list_models_by_task(task_type: str, request: Request) -> Response:
    """按任务类型过滤

    `task_type` ∈ `image` / `video` / `music` / `speech`,亦接受中文别名
    (如 `图片` / `视频` / `音乐` / `语音` / `tts`)。
    """
    body, etag = await get_cached_catalog_http_payload(task_type)
    return _cached_json_response(request, body=body, etag=etag, cache_control=_CATALOG_CACHE_CONTROL)


logger.info(
    "[rh_models] FastAPI 路由已注册: /api/RH_ComfyUI/models, "
    "/api/RH_ComfyUI/models/latency, /api/RH_ComfyUI/models/summary, "
    "/api/RH_ComfyUI/models/{task_type}, /api/RH_ComfyUI/models/estimate"
)


__all__ = [
    "list_all_models",
    "list_model_latencies",
    "list_models_by_task",
    "backend_summary",
    "estimate_model_cost",
]
