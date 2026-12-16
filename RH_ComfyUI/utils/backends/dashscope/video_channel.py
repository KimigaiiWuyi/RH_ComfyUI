"""DashScope 异步视频通道共享基类。

HappyHorse / 万相 3.0 / HappyWan 与外部插件扩展通道共用同一套:
  凭证热更、熔断分组、进度上报、错误翻译、产物下载与 NodeOutput 组装。
各子类只覆盖模型分类、model_id 解析、启用校验与扩展产物钩子。
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse
from collections.abc import Callable

import httpx

from gsuid_core.logger import logger

from .config import ProviderCredentials, dashscope_credentials, dashscope_disabled_reason, is_dashscope_model_enabled
from ...audit_key import mask_api_key
from ..http_retry import download_with_network_retry
from ...core.types import NodeOutput, ProgressEvent, ProgressCallback
from ...core.request import GenerationRequest
from ..seedance.spec import VideoGenSpec
from ..seedance.provider import NormalizedTask, DryRunInterrupt
from ....core.base.errors import ChannelError
from ..happyhorse.provider import HappyHorseProvider, HappyHorseProviderError
from ....core.channels.channel import ProviderChannel
from ....core.channels.failure import Phase, FailureKind

ConfigResolver = Callable[[], ProviderCredentials]
DryRunResolver = Callable[[], bool]


def default_dry_run_enabled() -> bool:
    from ....rh_config.comfyui_config import plugin_dry_run

    return plugin_dry_run()


def progress_event(stage: str, percent: float, message: str) -> ProgressEvent:
    return ProgressEvent(stage=stage, percent=percent, message=message)


async def safe_emit(cb: ProgressCallback | None, event: ProgressEvent) -> None:
    if cb is None:
        return
    try:
        result = cb(event)
        if asyncio.iscoroutine(result):
            await result
    except Exception:  # noqa: BLE001
        pass


async def download_video_result(
    url: str,
    *,
    timeout: float = 300.0,
    max_retries: int = 5,
    initial_backoff: float = 5.0,
    label: str = "DashScope",
) -> bytes:
    return await download_with_network_retry(
        url,
        timeout=timeout,
        attempts=max_retries,
        wait_s=initial_backoff,
        label=label,
    )


def make_dashscope_progress_cb(
    on_progress: ProgressCallback | None,
    *,
    display_name: str,
    provider_name: str | None = None,
    fallback_tag: str = "ds",
) -> Callable[[NormalizedTask], object]:
    tag = provider_name or fallback_tag

    async def _on_progress(task: NormalizedTask) -> None:
        if on_progress is None:
            return
        status = task.status.value
        if status == "queued":
            await safe_emit(on_progress, progress_event("queued", 25, f"排队中({tag})"))
        elif status == "running":
            await safe_emit(on_progress, progress_event("running", 55, f"{display_name} 生成中({tag})"))

    return _on_progress


class DashScopeVideoChannel(ProviderChannel):
    """DashScope 异步视频协议共享通道基类。"""

    name: str = "dashscope"
    weight: int = 1
    accepts_model_field: bool = True

    dashscope_model: str = ""
    display_name: str = "DashScope"
    log_tag: str = "DashScope"
    progress_tag: str = "ds"

    def __init__(
        self,
        provider_cls: type[HappyHorseProvider] = HappyHorseProvider,
        *,
        weight: int = 1,
        credentials_resolver: ConfigResolver | None = None,
        name: str | None = None,
        dry_run_resolver: DryRunResolver | None = None,
    ) -> None:
        if not provider_cls.name:
            raise ValueError(f"供应商类 {provider_cls.__qualname__} 缺少 name 属性")
        self._provider_cls = provider_cls
        self.name = name or provider_cls.name
        self.weight = weight
        self._has_custom_creds = credentials_resolver is not None
        self._resolve_creds: ConfigResolver = credentials_resolver or self._default_credentials
        self._resolve_dry_run: DryRunResolver = dry_run_resolver or default_dry_run_enabled
        self._cached: HappyHorseProvider | None = None

    @staticmethod
    def _default_credentials() -> ProviderCredentials:
        return dashscope_credentials()

    def supports_remote_cancel(self) -> bool:
        return False

    def credentials(self) -> ProviderCredentials:
        return self._resolve_creds()

    def health_group(self) -> str:
        """同一上游端点的通道共享熔断组(生效 base_url 的 host,热读零网络)。"""
        creds = self._resolve_creds()
        raw = (creds.base_url or self._provider_cls.DEFAULT_BASE_URL or "").rstrip("/")
        host = urlparse(raw).hostname if raw else None
        return host or self.name

    def get_provider_for_resume(self) -> HappyHorseProvider | None:
        return self._get_provider()

    def _get_provider(self) -> HappyHorseProvider | None:
        creds = self._resolve_creds()
        dry_run = bool(self._resolve_dry_run())
        default_base = self._provider_cls.DEFAULT_BASE_URL or ""
        base_url = (creds.base_url or default_base or "").rstrip("/") or default_base
        cached = self._cached
        if cached is not None:
            if cached.api_key != creds.api_key or cached.base_url != base_url or cached.dry_run != dry_run:
                cached.update_credentials(
                    api_key=creds.api_key,
                    base_url=base_url or None,
                    dry_run=dry_run,
                )
                logger.info(f"[{self.log_tag}] 供应商 {self.name} 凭证已热更新")
            return cached

        provider = self._provider_cls(
            api_key=creds.api_key,
            base_url=base_url or None,
            dry_run=dry_run,
        )
        if not creds.api_key:
            logger.warning(f"[{self.log_tag}] 供应商 {self.name} API Key 为空")
        self._cached = provider
        return provider

    def _disabled_reason(self) -> str | None:
        if not self.dashscope_model:
            return None
        return dashscope_disabled_reason(self.dashscope_model, self.display_name)

    def _is_model_enabled(self) -> bool:
        if not self.dashscope_model:
            return True
        return is_dashscope_model_enabled(self.dashscope_model)

    async def check_available(self) -> bool:
        creds = self._resolve_creds()
        return bool(creds.enabled and creds.api_key and creds.base_url and self._is_model_enabled())

    async def unavailable_reason(self) -> str:
        disabled = self._disabled_reason()
        if disabled is not None:
            return disabled
        return f"供应商 {self.name} 未配置(需要启用开关 + API Key + Base URL)"

    def audit_key_prefix(self) -> str:
        return mask_api_key(self._resolve_creds().api_key or "")

    def _classify(self, request: GenerationRequest) -> VideoGenSpec:
        raise NotImplementedError

    def _resolve_model_id(self, spec: VideoGenSpec, vendor_model: str | None) -> str:
        raise NotImplementedError

    def supports_request(self, request: GenerationRequest) -> bool:
        try:
            provider = self._get_provider()
            if provider is None:
                return True
            spec = self._classify(request)
            return provider.can_handle_spec(spec)
        except Exception:  # noqa: BLE001
            return True

    async def _execute_provider(
        self,
        provider: HappyHorseProvider,
        spec: VideoGenSpec,
        *,
        model_id: str,
        on_progress: ProgressCallback | None,
    ) -> NormalizedTask:
        if on_progress is not None:
            await safe_emit(
                on_progress,
                progress_event("submitting", 5, f"提交 {self.display_name}({self.name}/{model_id})"),
            )
        return await provider.run(
            spec,
            model=model_id,
            on_progress=make_dashscope_progress_cb(
                on_progress,
                display_name=self.display_name,
                provider_name=self.name,
                fallback_tag=self.progress_tag,
            ),
        )

    async def _download_primary(self, url: str) -> bytes:
        return await download_video_result(url, label=self.log_tag)

    async def _download_extra_outputs(self, final: NormalizedTask) -> dict[str, bytes]:
        return {}

    def _resolve_mime_type(self, spec: VideoGenSpec, final: NormalizedTask) -> str:
        _ = (spec, final)
        return "video/mp4"

    async def invoke(
        self,
        *,
        request: GenerationRequest,
        on_progress: ProgressCallback | None = None,
        vendor_model: str | None = None,
        **_: object,
    ) -> NodeOutput:

        disabled = self._disabled_reason()
        if disabled is not None:
            raise ChannelError(
                disabled,
                kind=FailureKind.CAPABILITY,
                phase=Phase.BEFORE_SEND,
                retryable=True,
                channel=self.name,
                user_message=disabled,
            )

        provider = self._get_provider()
        if provider is None or not provider.api_key:
            raise ChannelError(
                f"供应商 {self.name} 缺少 API Key",
                kind=FailureKind.AUTH_OR_QUOTA,
                phase=Phase.BEFORE_SEND,
                retryable=True,
                channel=self.name,
                user_message="该供应商未配置 API Key。",
            )

        spec = self._classify(request)
        model_id = self._resolve_model_id(spec, vendor_model)

        try:
            final = await self._execute_provider(
                provider,
                spec,
                model_id=model_id,
                on_progress=on_progress,
            )
        except DryRunInterrupt:
            raise
        except HappyHorseProviderError as exc:
            raise ChannelError(
                str(exc),
                kind=exc.kind,
                phase=exc.phase,
                http_status=exc.http_status,
                retryable=exc.retryable,
                transient=exc.transient,
                channel=self.name,
                code=exc.code or "",
                user_message=exc.user_message,
            ) from exc
        except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
            raise ChannelError.from_transport(
                exc,
                stage="other",
                channel=self.name,
                message=f"{self.name} 网络错误({type(exc).__name__}: {exc})",
                user_message="上游服务暂时不可用,请稍后重试。",
            ) from exc

        if not final.video_url:
            raise ChannelError(
                f"{self.name} 任务成功但未返回 video_url: {final.raw}",
                kind=FailureKind.TASK_FAILED,
                phase=Phase.ACCEPTED,
                channel=self.name,
                user_message="上游未返回视频结果,请稍后重试。",
            )

        if on_progress is not None:
            await safe_emit(on_progress, progress_event("downloading", 90, "下载视频"))
        try:
            video = await self._download_primary(final.video_url)
        except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
            raise ChannelError(
                f"{self.name} 下载生成结果失败({type(exc).__name__}: {exc})",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.ACCEPTED,
                retryable=False,
                channel=self.name,
                code="RESULT_DOWNLOAD_FAILED",
                user_message="视频已生成但下载失败,请稍后重试。",
            ) from exc

        outputs = await self._download_extra_outputs(final)
        usage: dict[str, object] = dict(final.usage or {})
        usage["task_id"] = final.id
        usage["provider"] = self.name
        usage["model"] = model_id

        if on_progress is not None:
            await safe_emit(on_progress, progress_event("done", 100, f"{self.display_name} 完成"))

        return NodeOutput(
            status="ok",
            output_type="video",
            data=video,
            outputs=outputs,
            mime_type=self._resolve_mime_type(spec, final),
            usage=usage,
            raw=final.raw,
            metadata={
                "task_id": final.id,
                "provider": self.name,
                "model": model_id,
                "shape": spec.shape.value,
            },
        )


__all__ = [
    "ConfigResolver",
    "DashScopeVideoChannel",
    "DryRunResolver",
    "default_dry_run_enabled",
    "download_video_result",
    "make_dashscope_progress_cb",
    "progress_event",
    "safe_emit",
]
