"""Seedance Provider 抽象基类

承载所有供应商差异:
- 端点 + HTTP 方法 + 请求体 schema
- 媒体准备(URL 透传 / base64 / 上传)
- 响应解析(信封 / 裸 JSON / 字段重命名)
- 状态枚举归一化
- 用量归一化(口径统一供上层审计/展示)

子类的实现边界:每个 Provider 必须返回
`(method, url, headers, body)` 与 `NormalizedTask` 两套契约。
"""

from __future__ import annotations

import base64
import asyncio
from abc import ABC, abstractmethod
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Optional
from dataclasses import field, dataclass

if TYPE_CHECKING:
    from ....core.channels.failure import Phase, Stage, FailureKind

import httpx

from gsuid_core.logger import logger

from .spec import VideoGenSpec, VideoTaskShape
from ..http_retry import RetryingAsyncClient
from ...core.types import MediaRef, MediaKind
from ....core.base.errors import DryRunInterrupt, VendorTaskNotDurable


class NormalizedStatus(str, Enum):
    """供应商无关的任务状态"""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


TERMINAL_STATUSES: set[NormalizedStatus] = {
    NormalizedStatus.SUCCEEDED,
    NormalizedStatus.FAILED,
    NormalizedStatus.CANCELLED,
    NormalizedStatus.EXPIRED,
}


@dataclass
class NormalizedTask:
    """供应商无关的任务结果"""

    id: str
    status: NormalizedStatus
    video_url: Optional[str] = None
    last_frame_url: Optional[str] = None
    progress: Optional[int] = None
    usage: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)


class SeedanceProviderError(RuntimeError):
    """Seedance 供应商错误的统一基类

    Attributes:
        code:        业务错误码(如 ``TASK_FAILED`` / ``VID-INPUT_INVALID``)。
        retryable:   是否可重试(供应商标记,非用户层语义)。
        http_status: HTTP 状态码(如适用)。
        provider:    供应商名(``gateway`` / ``ark`` / ``runninghub``)。
        user_message: 面向最终用户的错误文案。当我们能稳定映射到一条
                      *干净的* 供应商原文(如 ``failReason``)时设置;上游
                      ``外部插件的生成入口`` 会优先用其写库 / 广播,
                      避免调用方看到 ``RuntimeError: ...`` 这类堆栈噪音。
        kind/phase:  失败分类事实(见 core.channels.failure);给出后
                      retryable / transient 按统一规则推导,显式仍可覆盖。
    """

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        retryable: Optional[bool] = None,
        http_status: Optional[int] = None,
        provider: Optional[str] = None,
        user_message: Optional[str] = None,
        kind: Optional["FailureKind"] = None,
        phase: Optional["Phase"] = None,
        transient: Optional[bool] = None,
    ) -> None:
        from ....core.channels.failure import Phase as _Phase

        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.provider = provider
        self.kind = kind
        self.phase = phase if phase is not None else _Phase.UNKNOWN
        self._explicit_retryable = retryable
        self._explicit_transient = transient
        # 没显式给 user_message 时,默认用 message 本身(保持向后兼容)。
        self.user_message = user_message if user_message is not None else str(message)
        self._retryable = self._derive_retryable()
        self._transient = self._derive_transient()

    def _derive_retryable(self) -> bool:
        from ....core.channels.failure import Phase as _Phase, FailureKind as _FK

        if self._explicit_retryable is not None:
            return self._explicit_retryable
        if self.kind is None:
            return False
        return self.kind is not _FK.INVALID_REQUEST and (
            self.phase is not _Phase.ACCEPTED or self.kind is _FK.TASK_FAILED
        )

    def _derive_transient(self) -> bool:
        from ....core.channels.failure import FailureKind as _FK

        if self._explicit_transient is not None:
            return self._explicit_transient
        if self.kind is None:
            # 旧式:沿用通道层旧公式的近似(429/503/队列满 415/421/529)
            return self.retryable and (self.http_status in (429, 503, 415, 421, 529) or self._queue_full_mark())
        return self.retryable and (
            self.kind is _FK.RATE_LIMITED or (self.kind is _FK.PROVIDER_FAULT and self.http_status == 503)
        )

    def _queue_full_mark(self) -> bool:
        return (self.code or "").upper() in {"TASK_QUEUE_MAXED", "TASK_INSTANCE_MAXED"}

    @property
    def retryable(self) -> bool:
        return self._retryable

    @retryable.setter
    def retryable(self, value: bool) -> None:
        self._retryable = value
        self._explicit_retryable = value

    @property
    def transient(self) -> bool:
        return self._transient

    @transient.setter
    def transient(self, value: bool) -> None:
        self._transient = value
        self._explicit_transient = value


class UnsupportedProviderShapeError(SeedanceProviderError):
    """形态/参数不被该供应商支持(能力矩阵拦截)"""


# ── 用量归一化 ──

_VENDOR_UNIT: dict[str, str] = {
    "ark": "tokens",
    "gateway": "tokens",
    "runninghub": "coins",
}


def _pick_str(d: dict[str, Any], key: str) -> Optional[str]:
    v = d.get(key)
    if v is None:
        return None
    return str(v)


def _pick_int(d: dict[str, Any], key: str) -> Optional[int]:
    v = d.get(key)
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def http_status_retryable(status: int) -> bool:
    """HTTP 状态码 → 换通道是否可能解决(薄封装,委托统一分类器)。

    5xx / 429(限流)/ 408(超时)是上游侧瞬时问题;401/402/403 换一家供应商
    (不同 key/余额)可能就通;其余 4xx 属参数类错误,换通道也解决不了。
    402 自统一收口起归入 AUTH_OR_QUOTA(旧表为 False,属有意的口径调整)。
    """
    from ....core.channels.failure import http_status_retryable as _h

    return _h(status)


_RH_QUEUE_FULL_CODES = frozenset({415, 421})
_RH_QUEUE_FULL_MARKERS = frozenset(
    {
        "TASK_QUEUE_MAXED",
        "TASK_INSTANCE_MAXED",
        "APIKEY_TASK_IS_RUNNING",
    }
)


def _is_rh_queue_full_response(resp: dict[str, Any]) -> bool:
    """识别 RunningHub 并发/队列已满(常 HTTP 200 + body.code=421,无 taskId)。"""
    raw_code = resp.get("code")
    try:
        code = int(raw_code) if raw_code is not None else None
    except (TypeError, ValueError):
        code = None
    if code in _RH_QUEUE_FULL_CODES:
        return True
    blob = " ".join(str(resp.get(k) or "") for k in ("msg", "errorMessage", "message", "error")).upper()
    return any(token in blob for token in _RH_QUEUE_FULL_MARKERS)


def normalize_usage(vendor: str, raw: dict[str, Any]) -> dict[str, Any]:
    """把各家异构的 usage 字段归一化为统一二级 Key。"""
    raw = raw or {}
    unit = _VENDOR_UNIT.get(vendor, "")
    cost: Optional[int] = None
    cost_ms: Optional[int] = None

    if vendor in ("ark", "gateway"):
        for key in ("completion_tokens", "total_tokens", "totalTokens", "completionTokens"):
            cost = _pick_int(raw, key)
            if cost is not None:
                break
        if vendor == "gateway":
            cost_ms = _pick_int(raw, "durationMs") or _pick_int(raw, "duration_ms")
    elif vendor == "runninghub":
        cost_str = _pick_str(raw, "consumeCoins")
        if cost_str is not None:
            try:
                cost = int(float(cost_str))
            except (TypeError, ValueError):
                cost = None
        t_str = _pick_str(raw, "taskCostTime")
        if t_str is not None:
            try:
                cost_ms = int(float(t_str) * 1000)
            except (TypeError, ValueError):
                cost_ms = None

    return {
        "vendor": vendor,
        "vendor_unit": unit,
        "vendor_cost": cost,
        "cost_time_ms": cost_ms,
        "raw_usage": raw,
    }


# ═════════════════════════════════════════════════════════════════════
#  SeedanceProvider
# ═════════════════════════════════════════════════════════════════════


class SeedanceProvider(ABC):
    """Seedance 供应商抽象基类

    每个子类需要实现:`render_create`、`parse_create`、`get`,
    以及声明 `STATUS_MAP` / `supported_shapes` / `DEFAULT_BASE_URL` / `name`。
    """

    name: str = ""
    DEFAULT_BASE_URL: str = ""

    # 该家全部状态词(小写)→ 归一化状态
    STATUS_MAP: dict[str, NormalizedStatus] = {}

    # ── 能力矩阵(空集 = 不校验) ──
    supported_shapes: set[VideoTaskShape] = set()
    supported_resolutions: set[str] = set()
    supported_ratios: set[str] = set()
    # 时长上下限(秒):0 = 不限制。Provider 子类按上游 API 文档声明,
    # 未声明时与 supported_ratios 一样对 can_handle_spec/validate_spec 是 no-op。
    min_duration: int = 0
    max_duration: int = 0

    max_images: int = 9
    max_videos: int = 3
    max_audios: int = 3
    media_prep_concurrency: int = 5
    # 轮询错误容忍窗(秒):已受理任务遇到 5xx/429/传输错先退避续轮,超时再抛
    poll_error_window_s: float = 600.0

    def __init__(
        self,
        api_key: str = "",
        base_url: Optional[str] = None,
        *,
        dry_run: bool = False,
    ) -> None:
        self.api_key = api_key
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        # Dry-Run 开关(由 SeedanceProviderChannel 在构造/热更新时注入): 开启后拦截出站请求并打印内容
        self.dry_run = dry_run
        self._client: Optional[httpx.AsyncClient] = None

    # ── 能力校验 ──

    def can_handle_spec(self, spec: VideoGenSpec) -> bool:
        """判断 spec 是否落在能力矩阵内(无异常抛出版本)。

        与 ``validate_spec`` 的差别:
        - 不抛 ``UnsupportedProviderShapeError``,仅返回 True/False;
          用于路由前的"通道能力预过滤",避免 LB 把任务投到注定失败的通道。
        - **故意不检查媒体数** —— 即便上游对图片/视频/音频数量有限制,
          也允许把请求路由过来;真实兜底仍由 ``validate_spec`` 在 invoke
          阶段抛错。这样设计的理由:媒体数是动态内容,即便超出某家上限
          也常能在另一家供应商落地,不应让 LB 早早把整条线砍掉。

        字段为空(=未声明)时,该维度不参与判定。
        """
        if self.supported_shapes and spec.shape not in self.supported_shapes:
            return False
        if (
            self.supported_resolutions
            and spec.resolution is not None
            and spec.resolution not in self.supported_resolutions
        ):
            return False
        if self.supported_ratios and spec.ratio is not None and spec.ratio not in self.supported_ratios:
            return False
        # duration=-1 表示「自动时长」(Seedance 2.5 全模式),跳过上下限
        if spec.duration != -1:
            if self.min_duration and spec.duration and spec.duration < self.min_duration:
                return False
            if self.max_duration and spec.duration and spec.duration > self.max_duration:
                return False
        return True

    def validate_spec(self, spec: VideoGenSpec) -> None:
        """classify 之后、render 之前调用;不支持的形态/参数直接抛错。

        检查维度(均与 ``can_handle_spec`` 对齐,前者抛错后者返回 False):
        - ``supported_shapes``:任务形态
        - ``supported_resolutions``:分辨率
        - ``supported_ratios``:宽高比(原字段空集时不启用,本次新增)
        - ``min/max_duration``:时长上下限(0 = 不启用,本次新增)
        - ``max_images/videos/audios``:媒体数(``can_handle_spec`` 故意不检,
          由本方法在 invoke 阶段兜底)
        """
        if self.supported_shapes and spec.shape not in self.supported_shapes:
            raise UnsupportedProviderShapeError(
                f"供应商 {self.name or self.__class__.__name__} 不支持任务形态 {spec.shape.value}",
                code="UNSUPPORTED_SHAPE",
            )
        if (
            self.supported_resolutions
            and spec.resolution is not None
            and spec.resolution not in self.supported_resolutions
        ):
            raise UnsupportedProviderShapeError(
                f"供应商 {self.name or self.__class__.__name__} 不支持分辨率 {spec.resolution}",
                code="UNSUPPORTED_RESOLUTION",
            )
        if self.supported_ratios and spec.ratio is not None and spec.ratio not in self.supported_ratios:
            raise UnsupportedProviderShapeError(
                f"供应商 {self.name or self.__class__.__name__} 不支持宽高比 {spec.ratio}",
                code="UNSUPPORTED_RATIO",
            )
        # duration=-1 是官方「自适应输入时长」语义,不走 min/max 校验
        if spec.duration != -1:
            if self.min_duration and spec.duration and spec.duration < self.min_duration:
                raise UnsupportedProviderShapeError(
                    f"供应商 {self.name or self.__class__.__name__} 不支持时长 {spec.duration}s"
                    f"(下限 {self.min_duration}s)",
                    code="UNSUPPORTED_DURATION",
                )
            if self.max_duration and spec.duration and spec.duration > self.max_duration:
                raise UnsupportedProviderShapeError(
                    f"供应商 {self.name or self.__class__.__name__} 不支持时长 {spec.duration}s"
                    f"(上限 {self.max_duration}s)",
                    code="UNSUPPORTED_DURATION",
                )
        n_img = len(spec.images())
        n_vid = len(spec.videos())
        n_aud = len(spec.audios())
        if n_img > self.max_images or n_vid > self.max_videos or n_aud > self.max_audios:
            raise UnsupportedProviderShapeError(
                f"供应商 {self.name} 媒体数量超限(图≤{self.max_images}/视频≤{self.max_videos}/音频≤{self.max_audios})",
                code="MEDIA_OVERFLOW",
            )

    # ── 媒体准备 ──

    async def _publish_video_bytes(self, data: bytes, mime: str) -> Optional[str]:
        """参考视频 bytes → 对象存储外链;未注册 publisher 时返回 None(调用方回落)。"""
        from ....core.media_host import MediaPublishError, materialize

        try:
            published = await materialize(data, mime)
        except MediaPublishError as exc:
            from ....core.channels.failure import Phase, FailureKind

            raise SeedanceProviderError(
                f"参考视频外链化失败: {exc}",
                code="MEDIA_PUBLISH_FAILED",
                kind=FailureKind.CAPABILITY,
                phase=Phase.BEFORE_SEND,
                retryable=True,
                provider=self.name,
                user_message="参考视频上传失败,请稍后重试。",
            ) from exc
        return published or None

    async def materialize_media(self, ref: MediaRef) -> Optional[str]:
        """默认实现:URL 透传;参考图 bytes → data URL;参考视频 bytes 优先外链。

        参考图先做短边放大 + 宽高比裁切;参考视频在 run() 绑了钳位规格时
        按时长/像素预处理。避免 http URL 把超限原片交给上游。
        """
        if ref.kind == MediaKind.IMAGE:
            from ...image_process import prepare_seedance_image_ref

            ref = await prepare_seedance_image_ref(ref)
        elif ref.kind == MediaKind.VIDEO:
            from ...video_process import prepare_ref_video_if_clamping

            ref = await prepare_ref_video_if_clamping(ref)
        if ref.url:
            return ref.url
        if ref.data is None:
            return None
        mime = ref.mime_type or "application/octet-stream"
        if ref.kind == MediaKind.VIDEO:
            hosted = await self._publish_video_bytes(ref.data, mime)
            if hosted:
                return hosted
        data = ref.data
        if len(data) >= 256 * 1024:
            return await asyncio.to_thread(self.bytes_to_data_url, data, mime)
        return self.bytes_to_data_url(data, mime)

    async def materialize_all(self, refs: list[MediaRef]) -> list[Optional[str]]:
        """并行准备多个媒体,结果顺序与输入一致(受 Semaphore 限流)。"""
        if not refs:
            return []
        sem = asyncio.Semaphore(max(1, self.media_prep_concurrency))

        async def _one(r: MediaRef) -> Optional[str]:
            async with sem:
                return await self.materialize_media(r)

        return await asyncio.gather(*(_one(r) for r in refs))

    # ── 子类必须实现 ──

    @abstractmethod
    async def render_create(
        self,
        spec: VideoGenSpec,
        *,
        model: Optional[str],
    ) -> tuple[str, str, dict[str, str], dict[str, Any]]:
        """把 `VideoGenSpec` 渲染为具体的 HTTP 请求四元组。

        Returns:
            (http_method, url, headers, json_body)
        """

    @abstractmethod
    def parse_create(self, resp_json: dict[str, Any]) -> str:
        """从创建响应里抽取任务 ID。"""

    @abstractmethod
    async def get(self, task_id: str) -> NormalizedTask:
        """查询任务状态(各家方法/路径自由),并归一化为 `NormalizedTask`。"""

    # ── 可选钩子 ──

    async def delete(self, task_id: str) -> None:  # noqa: D401
        """取消/删除任务;默认 no-op。

        支持上游取消的供应商(如火山方舟 Ark)覆盖本方法,调用
        ``DELETE .../tasks/{id}``。cancel_generation 与 CancelledError 兜底都会走到这里。
        """
        return None

    def supports_remote_cancel(self) -> bool:
        """是否实现了非 no-op 的 delete。子类覆盖 delete 后通常返回 True。"""
        # 默认:只有 override 了 delete 的类才算支持(用 identity 比较方法对象)
        return type(self).delete is not SeedanceProvider.delete

    def transform_prompt(self, prompt: str) -> str:
        """子类可覆盖:提示词引用语法适配(如「图片1」→「@Image 1」)。"""
        return prompt

    async def _bind_active_cancel(self, task_id: str) -> None:
        """落库 vendor_task_id;仅真正支持 delete 的 provider 才挂 remote cancel。"""
        if not task_id:
            return
        try:
            from ....core.dispatch.active_tasks import get_active_task_registry

            provider = self
            cancel_remote = None
            if self.supports_remote_cancel():

                async def _cancel_remote() -> None:
                    await provider.delete(task_id)

                cancel_remote = _cancel_remote

            await get_active_task_registry().bind_vendor_task(
                vendor_task_id=task_id,
                cancel_remote=cancel_remote,
                channel_name=self.name,
            )
        except VendorTaskNotDurable:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Seedance:{self.name}] 绑定 vendor 任务失败(忽略): {exc}")

    async def _best_effort_delete(self, task_id: str) -> None:
        if not task_id or not self.supports_remote_cancel():
            return
        try:
            from ....core.dispatch.active_tasks import remote_cancel_already_attempted

            if remote_cancel_already_attempted():
                logger.debug(
                    f"[Seedance:{self.name}] 跳过 CancelledError 兜底 DELETE(cancel_generation 已尝试上游): {task_id}"
                )
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            await self.delete(task_id)
            logger.info(f"[Seedance:{self.name}] CancelledError 兜底已 DELETE 上游任务 {task_id}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Seedance:{self.name}] CancelledError 兜底 DELETE 失败: {exc}")

    # ── 通用基础设施 ──

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def map_status(self, raw_status: str) -> NormalizedStatus:
        return self.STATUS_MAP.get((raw_status or "").lower(), NormalizedStatus.RUNNING)

    def update_credentials(
        self,
        api_key: str,
        base_url: Optional[str] = None,
        *,
        dry_run: Optional[bool] = None,
    ) -> None:
        self.api_key = api_key
        if base_url:
            self.base_url = base_url.rstrip("/")
        if dry_run is not None:
            self.dry_run = dry_run
        self._client = None

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = RetryingAsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
        return self._client

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        json: Optional[dict[str, Any]] = None,
        stage: "Stage" = "other",
    ) -> dict[str, Any]:
        # ── Dry-Run 拦截: 不真正发送请求,同时 INFO 级打印完整四元组 ──
        from ....rh_config.comfyui_config import plugin_dry_run

        if self.dry_run or plugin_dry_run():
            from ._debug import dump_body, mask_body, mask_headers

            logger.info(
                f"[Seedance:{self.name}] Dry-Run 拦截(未发送) {method} {url}\n"
                f"  headers: {mask_headers(headers)}\n"
                f"  body:\n{dump_body(mask_body(json))}"
            )
            raise DryRunInterrupt(f"[Seedance:{self.name}] Dry-Run 已启用,请求未发送: {method} {url}")

        # ── 请求日志(脱敏) ──
        # 轮询 GET 用 debug(并发会刷屏);DELETE/cancel 与失败必须 INFO 可见。
        from ._debug import dump_body, mask_body, mask_headers

        method_u = (method or "").upper()
        is_cancel_req = method_u in ("DELETE", "PUT") or (method_u == "POST" and "/cancel" in (url or "").lower())
        req_emit = logger.info if is_cancel_req else logger.debug
        req_emit(
            f"[Seedance:{self.name}] 请求 {method_u} {url}\n"
            f"  headers: {mask_headers(headers)}\n"
            f"  body:\n{dump_body(mask_body(json))}"
        )

        # ── 实际发送 ──
        client = self._get_client()
        resp = await client.request(method, url, headers=headers, json=json)

        # ── 响应日志 ──
        try:
            resp_json = resp.json()
            # 响应同样要脱敏:供应商可能把产物直接以 base64 回带(而不是给 URL),
            # 那样一条响应日志就是几 MB,还会顶掉 logger 4096 字符窗口里的其它字段。
            resp_text = dump_body(mask_body(resp_json))
        except Exception:
            resp_text = resp.text[:2000]
        # 失败 warning;cancel 路径 INFO;其它 debug
        if resp.status_code >= 400:
            resp_emit = logger.warning
        elif is_cancel_req:
            resp_emit = logger.info
        else:
            resp_emit = logger.debug
        resp_emit(f"[Seedance:{self.name}] 响应 {resp.status_code} ({len(resp.content)} bytes)\n  body: {resp_text}")

        if resp.status_code >= 400:
            raise self._build_http_error(resp, stage=stage)
        # DELETE 取消/删除任务常返回 200/204 且无 body
        if method.upper() == "DELETE" and not (resp.content or b"").strip():
            return {}
        try:
            return resp.json()
        except Exception as exc:
            if method.upper() == "DELETE":
                return {}
            from ....core.channels.failure import FailureKind, classify_http_status

            _, bad_phase = classify_http_status(resp.status_code or 500, stage=stage)
            raise SeedanceProviderError(
                f"{self.name} 返回非 JSON: {exc}; raw={resp.text[:500]}",
                code="BAD_RESPONSE",
                kind=FailureKind.PROVIDER_FAULT,
                phase=bad_phase,
                provider=self.name,
                http_status=resp.status_code,
                user_message="上游返回格式异常,请稍后重试。",
            ) from exc

    def _build_http_error(self, resp: httpx.Response, *, stage: "Stage" = "other") -> SeedanceProviderError:
        # 尝试从响应体抽出干净的供应商 message,透传给调用方。
        try:
            err_body: Any = resp.json()
        except Exception:
            err_body = {"raw": resp.text}
        vendor_msg: Optional[str] = None
        if isinstance(err_body, dict):
            err_field = err_body.get("error")
            if isinstance(err_field, dict):
                vendor_msg = err_field.get("message") or err_field.get("code")
            if not vendor_msg:
                vendor_msg = err_body.get("message") or err_body.get("msg")
        from ....core.channels.failure import classify_http_status

        kind, phase = classify_http_status(resp.status_code, stage=stage)
        return SeedanceProviderError(
            f"{self.name} API 错误 {resp.status_code}: {err_body}",
            code="HTTP_ERROR",
            kind=kind,
            phase=phase,
            provider=self.name,
            http_status=resp.status_code,
            user_message=str(vendor_msg) if vendor_msg else "上游服务异常,请稍后重试。",
        )

    # ── 共享执行主干 ──

    async def run(
        self,
        spec: VideoGenSpec,
        *,
        model: Optional[str] = None,
        on_progress: Optional[Callable[[NormalizedTask], Any]] = None,
    ) -> NormalizedTask:
        """校验 → 创建 → 轮询,作为 Adapter 调用的统一入口。"""
        from ._debug import dump_body, mask_body

        self.validate_spec(spec)
        from ...video_process import use_ref_video_clamp, seedance_ref_video_clamp_for_vendor

        with use_ref_video_clamp(seedance_ref_video_clamp_for_vendor(model)):
            method, url, headers, body = await self.render_create(spec, model=model)
        # 请求原文:每单一次(逐个请求的日志压在 debug,轮询会把它放大)。
        # base64 已由 mask_body 换成占位符。
        masked = mask_body(body)
        logger.info(f"[Seedance:{self.name}] 创建任务: model={model}, endpoint={url}\n  request:\n{dump_body(masked)}")
        # 统计落库:记录「最终发往上游」的 body / 改写后 prompt
        from ....core.telemetry.wire_capture import set_wire_from_http_body

        set_wire_from_http_body(masked)
        resp = await self._request(method, url, headers=headers, json=body, stage="create")
        task_id = self.parse_create(resp)
        if not task_id:
            # RunningHub 等共享 API 并发满时常 HTTP 200 + code=421 且无 taskId。
            # 标 RATE_LIMITED(=旧 transient):run() 层先在原通道退避;主路径仍靠共享并发闸排队。
            queue_full = _is_rh_queue_full_response(resp) if isinstance(resp, dict) else False
            from ....core.channels.failure import Phase, FailureKind

            raise SeedanceProviderError(
                f"{self.name} 未返回 task id: {resp}",
                code="TASK_QUEUE_MAXED" if queue_full else "NO_TASK_ID",
                kind=FailureKind.RATE_LIMITED if queue_full else FailureKind.PROVIDER_FAULT,
                phase=Phase.REJECTED,
                provider=self.name,
                http_status=421 if queue_full else None,
                user_message=("RunningHub 并发已满,请稍后重试。" if queue_full else "上游未返回任务 ID,请稍后重试。"),
            )
        logger.info(f"[Seedance:{self.name}] 任务已创建: task_id={task_id}")
        # 挂上远程取消:用户 cancel 时先 DELETE 上游任务,再 cancel 本地 Task
        await self._bind_active_cancel(task_id)
        try:
            return await self.poll_until_done(task_id, on_progress=on_progress)
        except asyncio.CancelledError:
            # 本地取消时若尚未走 cancel_generation 的远程路径,兜底再 DELETE 一次
            await self._best_effort_delete(task_id)
            raise

    async def poll_until_done(
        self,
        task_id: str,
        *,
        interval: float = 8.0,
        max_wait: float = 3600.0,
        # 15 × 8s ≈ 2 分钟一条心跳(原来 5 ≈ 40s:× 并发就是每分钟上百行)。
        # 心跳只为"长任务没卡死"提供证据;状态真变了另有 INFO 行。
        heartbeat_every: int = 15,
        on_progress: Optional[Callable[[NormalizedTask], Any]] = None,
    ) -> NormalizedTask:
        """基于 `NormalizedTask.status` 轮询,直至进入终态。

        心跳日志: 每 ``heartbeat_every`` 次轮询打一行 INFO,避免长任务时
        日志完全静默导致误判卡死。状态变化或进度变化时立即补打一行。
        """

        loop = asyncio.get_event_loop()
        start = loop.time()
        last_status: Optional[NormalizedStatus] = None
        last_progress: Any = None
        poll_count = 0
        from ....core.channels.failure import Phase, FailureKind, is_content_violation_message
        from ....core.channels.polling import PollErrorTolerance

        tolerance = PollErrorTolerance(window_s=self.poll_error_window_s)
        while True:
            poll_count += 1
            try:
                task = await self.get(task_id)
            except SeedanceProviderError as poll_err:
                # 上游已建单:5xx/429/408 在容忍窗内退避续轮询;4xx 立即抛
                status = poll_err.http_status
                # 无 http_status 的语义错误(业务拒答/参数类)不可重试的立即抛,
                # 否则会被当成传输错误白等整个容忍窗
                if status is None and not poll_err.retryable:
                    raise
                delay = tolerance.next_delay(http_status=status)
                if delay is None:
                    raise
                logger.warning(f"[Seedance:{self.name}] 任务 {task_id} 轮询错误(HTTP {status}),{delay:.1f}s 后重试")
                await asyncio.sleep(delay)
                continue
            except (httpx.HTTPError, asyncio.TimeoutError, OSError) as poll_exc:
                # Transport retry (5× / 5s) already happened in RetryingAsyncClient.
                # Reaching here means five consecutive network failures on this GET.
                delay = tolerance.next_delay(http_status=None)
                if delay is not None:
                    logger.warning(
                        f"[Seedance:{self.name}] 任务 {task_id} 轮询网络错误"
                        f"({type(poll_exc).__name__}),{delay:.1f}s 后重试"
                    )
                    await asyncio.sleep(delay)
                    continue
                elapsed = loop.time() - start
                raise SeedanceProviderError(
                    f"{self.name} 轮询失败({type(poll_exc).__name__}: {poll_exc}); "
                    f"上次状态={last_status}, 进度={last_progress}, "
                    f"已等待={elapsed:.1f}s, 轮询次数={poll_count}",
                    code="POLL_NETWORK_ERROR",
                    kind=FailureKind.PROVIDER_FAULT,
                    phase=Phase.ACCEPTED,
                    # 任务可能已在上游成功,换通道会整单重跑(重复烧钱)——
                    # 与 RESULT_DOWNLOAD_FAILED 同理,不做通道切换
                    provider=self.name,
                    user_message="轮询阶段网络异常,请稍后重试。",
                ) from poll_exc
            tolerance.reset()

            # 状态变更 → 立即打日志,并重置心跳计数
            if task.status != last_status:
                logger.info(
                    f"[Seedance:{self.name}] 任务 {task_id} 状态变更: "
                    f"{last_status} → {task.status}, 进度={task.progress}"
                )
                last_status = task.status
                last_progress = task.progress
                poll_count = 0
            elif task.progress != last_progress:
                # 状态没变但进度有变 → 顺手更新 last_progress,避免心跳日志刷陈旧值
                last_progress = task.progress

            # 长轮询心跳(状态变化已重置过 poll_count,这里只在无变化时累计到阈值)
            if poll_count > 0 and poll_count % heartbeat_every == 0:
                elapsed = loop.time() - start
                logger.info(
                    f"[Seedance:{self.name}] 任务 {task_id} 轮询中: "
                    f"status={task.status}, 进度={task.progress}, "
                    f"已等待={elapsed:.1f}s, 轮询次数={poll_count}"
                )

            if on_progress is not None:
                try:
                    res = on_progress(task)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[Seedance:{self.name}] 进度回调异常: {exc}")

            if task.status in TERMINAL_STATUSES:
                # 终态 payload:每单一次,成功失败都打。与 run() 里那条 request:
                # 配成一对 —— 一单看两条就够排障。
                from ._debug import dump_body, mask_body

                raw_dump = dump_body(mask_body(task.raw))

                if task.status == NormalizedStatus.FAILED:
                    # 任务失败:优先把供应商原始 failReason 透传到上层,
                    # 不要再包一层 "gateway 任务失败: ..." 的前缀 ——
                    # 调用方最终展示的就是这条原始文案(Request id 等供应商
                    # 自带的排查信息一并保留)。
                    vendor_msg = task.error or str(task.raw)
                    logger.warning(f"[Seedance:{self.name}] 任务 {task_id} 失败: {vendor_msg}\n  result:\n{raw_dump}")
                    # 审核/版权拦截按 INVALID_REQUEST:换源必再败,且不该熔断健康通道
                    violation = is_content_violation_message(vendor_msg)
                    kind = FailureKind.INVALID_REQUEST if violation else FailureKind.TASK_FAILED
                    raise SeedanceProviderError(
                        vendor_msg,
                        code="TASK_FAILED",
                        kind=kind,
                        phase=Phase.ACCEPTED,
                        provider=self.name,
                        user_message=vendor_msg,
                    )
                if task.status == NormalizedStatus.EXPIRED:
                    logger.warning(f"[Seedance:{self.name}] 任务 {task_id} 已过期\n  result:\n{raw_dump}")
                    # 过期文案本身命中审核拦截时才翻 INVALID_REQUEST(正常不会命中)
                    violation = is_content_violation_message(task.error or "")
                    kind = FailureKind.INVALID_REQUEST if violation else FailureKind.TASK_FAILED
                    raise SeedanceProviderError(
                        f"任务已过期:{task_id}",
                        code="TASK_EXPIRED",
                        kind=kind,
                        phase=Phase.ACCEPTED,
                        provider=self.name,
                        user_message="生成任务已过期,请重试。",
                    )
                logger.info(f"[Seedance:{self.name}] 任务 {task_id} 完成({task.status.value})\n  result:\n{raw_dump}")
                return task

            elapsed = loop.time() - start
            if elapsed > max_wait:
                raise SeedanceProviderError(
                    f"{self.name} 任务等待超时 ({max_wait}s): {task_id} (最后状态={last_status}, 进度={last_progress})",
                    code="TASK_WAIT_TIMEOUT",
                    kind=FailureKind.PROVIDER_FAULT,
                    phase=Phase.ACCEPTED,
                    provider=self.name,
                    user_message="生成任务等待超时,请稍后重试。",
                )

            await asyncio.sleep(interval)

    @staticmethod
    def bytes_to_data_url(data: bytes, mime: str = "application/octet-stream") -> str:
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{encoded}"


__all__ = [
    "NormalizedStatus",
    "TERMINAL_STATUSES",
    "NormalizedTask",
    "SeedanceProviderError",
    "UnsupportedProviderShapeError",
    "DryRunInterrupt",
    "SeedanceProvider",
    "normalize_usage",
    "http_status_retryable",
]
