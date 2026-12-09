"""Gemini 生图客户端 — 走官方 google-genai SDK 的 generate_content

不再手拼 REST/URL:由 SDK 处理端点与鉴权。
- AI Studio(个人版):``Client(api_key=...)``,只需 API Key;
- VertexAI(组织版):``Client(vertexai=True, project=..., location=...)``,鉴权走
  ADC 或服务账号 JSON(SDK 限制:project 与 api_key 互斥,Vertex 不能用 API Key)。

生图必须走 ``models.generate_content``。``interactions.create`` 会把
生图模型改写成 ``…-agent``,该变体**不接受参考图**
(Image input modality is not enabled)。

AI Studio 与 Vertex 使用同一套模型 ID。``Gemini_Image_Use_Vertex``
只决定 ``_build_client``(api_key,或 project/location/凭证);
``generate_content`` 的 model 与 image_config 不随开关变化。

Nano Banana 3 (``gemini-nano-banana-3``) 新增的 v1beta 字段
(``imageConfig.background`` / ``imageConfig.task`` /
``responseFormat.image.mimeType`` / ``Part.imageMetadata.referenceType``)
经 ``types.HttpOptions(extra_body=...)`` 递归合入 SDK 请求体,
同时兼容 AI Studio、自定义反代与 VertexAI。

进程重启后若统计里还留着旧 interaction id,``resume_interaction`` /
``cancel_interaction`` 仍走 Interactions,仅用于历史任务。
"""

from __future__ import annotations

import base64
import asyncio
from typing import TYPE_CHECKING, Any, Optional
from dataclasses import dataclass
from collections.abc import Sequence

import httpx

from gsuid_core.logger import logger

if TYPE_CHECKING:
    from google.genai.types import ThinkingLevel

from ..http_retry import download_with_network_retry
from ....core.base.errors import VendorTaskNotDurable
from ....core.channels.polling import PollErrorTolerance
from ....rh_config.comfyui_config import SERVICE_CONFIG

# background interaction 终态(官方 Interactions API status 枚举)
_TERMINAL_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "canceled",
        "incomplete",
    }
)

_IMAGE_BG_TO_WIRE: dict[str, str] = {
    "auto": "AUTO",
    "transparent": "TRANSPARENT",
    "opaque": "OPAQUE",
}

_IMAGE_TASK_TO_WIRE: dict[str, str] = {
    "upscale": "UPSCALE",
    "svg_layering": "SVG_LAYERING",
}

_IMAGE_MIME_TO_WIRE: dict[str, str] = {
    "image/png": "IMAGE_PNG",
    "png": "IMAGE_PNG",
    "image/jpeg": "IMAGE_JPEG",
    "image/jpg": "IMAGE_JPEG",
    "jpeg": "IMAGE_JPEG",
    "jpg": "IMAGE_JPEG",
}


@dataclass(frozen=True)
class GeminiInputImage:
    """发给 Gemini 的输入图片(可选标定 BASE_IMAGE / MASK 角色)。"""

    data: bytes
    mime_type: str = ""
    reference_type: str | None = None


@dataclass(frozen=True)
class GeminiGeneratedOutput:
    """Gemini generate_content 单条输出产物(图片或 SVG)。"""

    data: bytes
    mime_type: str


def _inline_image_part(img: bytes) -> dict[str, Any]:
    """调试/单测用:图片块 mime 必须与字节头一致,不能一律标 png。"""
    from ...image_process import image_mime_from_bytes

    return {
        "type": "image",
        "mime_type": image_mime_from_bytes(img),
        "data": base64.b64encode(img).decode(),
    }


def _canonical_image_model(model: str) -> str:
    """Interactions 会给生图模型加 ``-agent`` 后缀;正式 ID 没有这个尾巴。"""
    name = (model or "").strip()
    if name.endswith("-agent"):
        return name[: -len("-agent")]
    return name


def _sdk_thinking_level(level: str) -> ThinkingLevel | None:
    """产品面小写档位 → SDK 的 ThinkingLevel。认不出则不发 thinking_config。"""
    from google.genai import types

    key = level.strip().lower()
    if key == "minimal":
        return types.ThinkingLevel.MINIMAL
    if key == "low":
        return types.ThinkingLevel.LOW
    if key == "medium":
        return types.ThinkingLevel.MEDIUM
    if key == "high":
        return types.ThinkingLevel.HIGH
    return None


def _normalize_input_images(
    images: list[bytes] | None,
    input_images: list[GeminiInputImage] | None,
) -> list[GeminiInputImage]:
    from ...image_process import image_mime_from_bytes

    if input_images is not None:
        return [
            GeminiInputImage(
                data=item.data,
                mime_type=item.mime_type or image_mime_from_bytes(item.data),
                reference_type=item.reference_type,
            )
            for item in input_images
            if item.data
        ]
    return [GeminiInputImage(data=img, mime_type=image_mime_from_bytes(img)) for img in (images or []) if img]


def _build_wire_contents_with_metadata(
    prompt: str,
    input_images: list[GeminiInputImage],
) -> list[dict[str, object]]:
    """当输入含 imageMetadata(BASE_IMAGE/MASK)时,构造原生 REST JSON contents。"""
    wire_parts: list[dict[str, object]] = []
    for item in input_images:
        part: dict[str, object] = {
            "inlineData": {
                "mimeType": item.mime_type,
                "data": base64.b64encode(item.data).decode("ascii"),
            }
        }
        if item.reference_type:
            part["imageMetadata"] = {"referenceType": item.reference_type}
        wire_parts.append(part)
    if prompt:
        wire_parts.append({"text": prompt})
    return [{"role": "user", "parts": wire_parts}]


# Dispatch_Timeout=0(不限)时没有可发送的对应值,服务端提示回落到上游文档上限级大值
_SERVER_TIMEOUT_FALLBACK_S = 1800


def _server_timeout_headers() -> dict[str, str]:
    """``X-Server-Timeout`` 服务端提示头,取 ``Dispatch_Timeout`` 预算(每次调用实时读,热更新)。

    客户端硬超时统一交给 dispatch 预算(``asyncio.wait_for`` 取消会传播进 httpx),
    此头只用于提示上游服务端不要在默认时限内提前放弃 8K / 批量放大 / 图层拆分等重请求。
    """
    from ....rh_config.comfyui_config import PLUGIN_CONFIG

    raw = PLUGIN_CONFIG.get_config("Dispatch_Timeout").data
    seconds = raw if isinstance(raw, int) and raw > 0 else _SERVER_TIMEOUT_FALLBACK_S
    return {"X-Server-Timeout": str(seconds)}


DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"


class GeminiImageAPI:
    """Gemini 生图客户端(@property 读配置,改完即时生效)"""

    DEFAULT_BASE_URL: str = DEFAULT_GEMINI_BASE_URL
    # 轮询错误容忍窗(秒):已受理任务遇到 5xx/429/传输错先退避续轮,超时再抛
    poll_error_window_s: float = 600.0
    # active_tasks 登记的通道名;Omni 子类覆写以区分行统计
    vendor_channel_name: str = "gemini"

    @property
    def api_key(self) -> str:
        return str(SERVICE_CONFIG.get_config("Gemini_Image_apikey").data or "")

    @property
    def base_url(self) -> str:
        """AI Studio 的接口地址;留空回退官方端点,缺少协议头时自动补 https://。

        SDK 会在其后拼 ``/v1beta/...``(``api_version`` 不受影响),填到反代端
        的路径前缀为止即可,结尾带不带 ``/`` 都行(SDK 自己会规整)。
        """
        raw = str(SERVICE_CONFIG.get_config("Gemini_Image_BaseURL").data or "").strip()
        if not raw:
            return self.DEFAULT_BASE_URL
        if not raw.startswith(("http://", "https://")):
            return f"https://{raw}"
        return raw

    @property
    def custom_base_url(self) -> str:
        """若用户改成了非官方地址则返回该地址,否则返回空串走 SDK 官方默认。"""
        url = self.base_url
        if url.rstrip("/").lower() == self.DEFAULT_BASE_URL.rstrip("/").lower():
            return ""
        return url

    @property
    def project_id(self) -> str:
        return str(SERVICE_CONFIG.get_config("Gemini_Image_Project_ID").data or "").strip()

    @property
    def location(self) -> str:
        loc = str(SERVICE_CONFIG.get_config("Gemini_Image_Location").data or "").strip()
        return loc or "global"

    @property
    def sa_file(self) -> str:
        """已上传的服务账号 JSON 绝对路径;留空则走 ADC。"""
        return str(SERVICE_CONFIG.get_config("Gemini_Image_SA_File").data or "").strip()

    @property
    def is_vertex(self) -> bool:
        # 显式开关决定模式,不再由 project_id 推断:避免"填了 project 就被迫走
        # Vertex(需 ADC)、api_key 被忽略"的坑。默认关 → 走 AI Studio 用 key。
        return bool(SERVICE_CONFIG.get_config("Gemini_Image_Use_Vertex").data)

    def is_configured(self) -> bool:
        """可用性判定(只读,不发网络):Vertex 看 project,AI Studio 看 key。"""
        return bool(self.project_id) if self.is_vertex else bool(self.api_key)

    def _build_client(self) -> Any:
        from google import genai

        if self.is_vertex:
            credentials = None
            if self.sa_file:
                from google.oauth2 import service_account

                credentials = service_account.Credentials.from_service_account_file(
                    self.sa_file, scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
            return genai.Client(
                vertexai=True,
                project=self.project_id,
                location=self.location,
                credentials=credentials,
            )
        # 反代/中转地址只在 AI Studio 模式生效:Vertex 有自己的端点体系,
        # 把 generativelanguage 的前缀套上去只会把它打歪。
        custom_url = self.custom_base_url
        if custom_url:
            return genai.Client(
                api_key=self.api_key,
                http_options={"base_url": custom_url},  # type: ignore[arg-type]
            )
        return genai.Client(api_key=self.api_key)

    async def generate_outputs(
        self,
        *,
        model: str,
        prompt: str,
        images: Optional[list[bytes]] = None,
        input_images: Optional[list[GeminiInputImage]] = None,
        aspect_ratio: Optional[str] = "1:1",
        image_size: Optional[str] = "2K",
        thinking_level: Optional[str] = None,
        image_background: Optional[str] = None,
        image_task: Optional[str] = None,
        output_mime_type: Optional[str] = None,
        response_modalities: Optional[list[str]] = None,
    ) -> list[GeminiGeneratedOutput]:
        """调用 generate_content 并返回全部输出产物(多图层 / 多图放大 / SVG + 预览)。"""
        from google.genai import types

        from ...mappers.gemini_image import snap_gemini_aspect_ratio

        client = self._build_client()
        model = _canonical_image_model(model)
        normalized_images = _normalize_input_images(images, input_images)
        has_ref_metadata = any(item.reference_type for item in normalized_images)

        task_key = (image_task or "").strip().lower()
        task_wire = _IMAGE_TASK_TO_WIRE[task_key] if task_key in _IMAGE_TASK_TO_WIRE else None
        bg_key = (image_background or "").strip().lower()
        bg_wire = _IMAGE_BG_TO_WIRE[bg_key] if bg_key in _IMAGE_BG_TO_WIRE else None
        mime_key = (output_mime_type or "").strip().lower()
        mime_wire = _IMAGE_MIME_TO_WIRE[mime_key] if mime_key in _IMAGE_MIME_TO_WIRE else None

        # Direct Upsampling 官方要求 image-only 输入且不得传 aspect_ratio
        effective_prompt = "" if task_wire == "UPSCALE" else (prompt or "")
        effective_ratio: str | None = None
        if task_wire != "UPSCALE" and aspect_ratio is not None and aspect_ratio.strip():
            effective_ratio = snap_gemini_aspect_ratio(aspect_ratio)

        if normalized_images:
            parts: list[types.Part] = []
            if effective_prompt and not has_ref_metadata:
                parts.append(types.Part.from_text(text=effective_prompt))
            for item in normalized_images:
                parts.append(types.Part.from_bytes(data=item.data, mime_type=item.mime_type))
            if effective_prompt and has_ref_metadata:
                parts.append(types.Part.from_text(text=effective_prompt))
            contents: list[types.Content] | str = [types.Content(role="user", parts=parts)]
        else:
            contents = effective_prompt

        modalities = list(response_modalities) if response_modalities else ["IMAGE"]
        img_sizes = ", ".join(f"{len(item.data)}B" for item in normalized_images) or "无"
        endpoint = self.custom_base_url if (self.custom_base_url and not self.is_vertex) else "官方"
        logger.info(
            f"[Gemini-Image] generate_content model={model} vertex={self.is_vertex} endpoint={endpoint} "
            f"ratio={effective_ratio or '-'} size={image_size or '-'} thinking={thinking_level or '-'} "
            f"bg={bg_wire or '-'} task={task_wire or '-'} mime={mime_wire or '-'} "
            f"参考图={len(normalized_images)} 张"
        )
        logger.debug(
            f"[Gemini-Image] 请求 prompt={effective_prompt[:120]!r} 参考图=[{img_sizes}] modalities={modalities}"
        )

        image_config = (
            types.ImageConfig(aspect_ratio=effective_ratio, image_size=image_size)
            if (effective_ratio or image_size)
            else None
        )
        thinking_config: types.ThinkingConfig | None = None
        if thinking_level:
            parsed_level = _sdk_thinking_level(thinking_level)
            if parsed_level is None:
                logger.warning(f"[Gemini-Image] 忽略无法识别的 thinking_level={thinking_level!r}")
            else:
                thinking_config = types.ThinkingConfig(thinking_level=parsed_level)

        extra_body: dict[str, object] = {}
        gen_cfg_extra: dict[str, object] = {}
        img_cfg_extra: dict[str, object] = {}
        if bg_wire:
            img_cfg_extra["background"] = bg_wire
        if task_wire:
            img_cfg_extra["task"] = task_wire
        if img_cfg_extra:
            gen_cfg_extra["imageConfig"] = img_cfg_extra
        if mime_wire:
            gen_cfg_extra["responseFormat"] = {"image": {"mimeType": mime_wire}}
        if gen_cfg_extra:
            extra_body["generationConfig"] = gen_cfg_extra
        if has_ref_metadata:
            extra_body["contents"] = _build_wire_contents_with_metadata(effective_prompt, normalized_images)

        http_options = types.HttpOptions(
            extra_body=extra_body or None,
            headers=_server_timeout_headers(),
        )
        config = types.GenerateContentConfig(
            response_modalities=modalities,
            image_config=image_config,
            thinking_config=thinking_config,
            http_options=http_options,
        )

        from ....core.telemetry.wire_capture import set_vendor_raw, set_wire_audit

        audit_images: list[dict[str, object]] = []
        for item in normalized_images:
            entry: dict[str, object] = {"mime_type": item.mime_type, "data": item.data}
            if item.reference_type:
                entry["reference_type"] = item.reference_type
            audit_images.append(entry)
        audit_request: dict[str, object] = {
            "model": model,
            "prompt": effective_prompt,
            "aspect_ratio": effective_ratio,
            "image_size": image_size,
            "thinking_level": thinking_level,
            "num_images": len(audit_images),
            "images": audit_images,
            "response_modalities": modalities,
            "api": "generate_content",
        }
        if bg_wire:
            audit_request["background"] = bg_wire
        if task_wire:
            audit_request["task"] = task_wire
        if mime_wire:
            audit_request["output_mime_type"] = mime_wire
        set_wire_audit(prompt=effective_prompt, request=audit_request)

        response = await client.aio.models.generate_content(
            model=model,
            contents=contents,
            config=config,
        )
        set_vendor_raw(_gemini_vendor_payload(response))
        logger.info(f"[Gemini-Image] 完成 model={model} {_summarize_generate(response)}")
        logger.debug(f"[Gemini-Image] 原始响应: {_safe_dump(response)}")

        outputs = await _extract_generate_outputs(response, include_text_svg=task_wire == "SVG_LAYERING")
        if outputs:
            return outputs
        # 调用方认 finish_reason= / block_reason=，不要只留 parts=(空)。
        raise RuntimeError(f"Gemini 响应未包含图片: {_missing_image_detail(response)}")

    async def generate(
        self,
        *,
        model: str,
        prompt: str,
        images: Optional[list[bytes]] = None,
        aspect_ratio: Optional[str] = "1:1",
        image_size: Optional[str] = "2K",
        thinking_level: Optional[str] = None,
        background: bool = True,
        poll_interval: float = 1.5,
        max_wait: float = 600.0,
    ) -> bytes:
        """生成一张图并返回原始字节;失败抛 RuntimeError(带上游文案)。

        image_size=None 时整个字段不发(一代 gemini-2.5-flash-image 不支持
        image_config.image_size,发了会被上游拒)。thinking_level 由映射层按模型决定。

        ``background`` / ``poll_*`` 仅兼容旧调用方,生图已改为单次
        ``generate_content``,不再创建 interaction。
        """
        _ = (background, poll_interval, max_wait)
        outputs = await self.generate_outputs(
            model=model,
            prompt=prompt,
            images=images,
            aspect_ratio=aspect_ratio,
            image_size=image_size,
            thinking_level=thinking_level,
        )
        return outputs[0].data

    async def cancel_interaction(self, interaction_id: str) -> None:
        """取消 background interaction: ``POST .../interactions/{id}/cancel``。"""
        if not interaction_id:
            return
        client = self._build_client()
        logger.info(f"[Gemini-Image] 上游 cancel interactions.cancel id={interaction_id}")
        await client.aio.interactions.cancel(interaction_id)
        logger.info(f"[Gemini-Image] 上游 cancel 完成 interaction_id={interaction_id}")

    async def resume_interaction(self, interaction_id: str) -> bytes:
        """公开:按 interaction id 继续 get+poll 直至出图(resume_poll 入口)。"""
        if not interaction_id:
            raise RuntimeError("缺少 interaction_id")
        client = self._build_client()
        interaction = await client.aio.interactions.get(interaction_id)
        interaction = await self._poll_until_done(client, interaction, interval=1.5, max_wait=3600.0)
        from ....core.telemetry.wire_capture import set_vendor_raw

        set_vendor_raw(_gemini_vendor_payload(interaction))
        status = str(getattr(interaction, "status", None) or "").lower()
        if status in {"failed", "cancelled", "canceled"}:
            raise RuntimeError(f"Gemini interaction 失败: status={status}")
        data, uri = _find_image(interaction)
        if data is not None:
            return data
        if uri:
            return await _download(uri)
        raise RuntimeError(f"Gemini 响应未包含图片: status={status}")

    async def _bind_active_cancel(self, client: Any, interaction_id: str) -> None:
        try:
            from ....core.dispatch.active_tasks import get_active_task_registry

            # 失败须向上抛:registry 据此记 cancelled_remote=False,本地仍会 cancel
            async def _cancel_remote() -> None:
                await client.aio.interactions.cancel(interaction_id)
                logger.info(f"[Gemini-Image] 上游已 cancel interaction_id={interaction_id}")

            await get_active_task_registry().bind_vendor_task(
                vendor_task_id=interaction_id,
                cancel_remote=_cancel_remote,
                channel_name=self.vendor_channel_name,
            )
        except VendorTaskNotDurable:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Gemini-Image] 绑定 vendor 任务失败(忽略): {exc}")

    async def _best_effort_cancel(self, client: Any, interaction_id: str) -> None:
        try:
            from ....core.dispatch.active_tasks import remote_cancel_already_attempted

            if remote_cancel_already_attempted():
                logger.debug(
                    f"[Gemini-Image] 跳过 CancelledError 兜底 cancel(cancel_generation 已尝试上游): {interaction_id}"
                )
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            await client.aio.interactions.cancel(interaction_id)
            logger.info(f"[Gemini-Image] CancelledError 兜底已 cancel {interaction_id}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Gemini-Image] CancelledError 兜底 cancel 失败: {exc}")

    async def _poll_until_done(
        self,
        client: Any,
        interaction: Any,
        *,
        interval: float,
        max_wait: float,
    ) -> Any:
        """轮询 background interaction 直至终态。

        若 create 已直接返回 completed(少数快速路径),立即返回不再 poll。
        """
        loop = asyncio.get_event_loop()
        start = loop.time()
        iid = str(getattr(interaction, "id", None) or "")
        status = str(getattr(interaction, "status", None) or "").lower()
        if status in _TERMINAL_STATUSES or (not status and _find_image(interaction)[0] is not None):
            if status not in _TERMINAL_STATUSES and _find_image(interaction)[0] is not None:
                return interaction
            if status in _TERMINAL_STATUSES:
                return interaction

        from google.genai import errors as genai_errors

        poll_n = 0
        tolerance = PollErrorTolerance(window_s=self.poll_error_window_s)
        while True:
            status = str(getattr(interaction, "status", None) or "").lower()
            if status in _TERMINAL_STATUSES:
                return interaction
            if _find_image(interaction)[0] is not None or _find_image(interaction)[1]:
                return interaction

            if loop.time() - start > max_wait:
                raise RuntimeError(f"Gemini background interaction 超时({max_wait:.0f}s): id={iid} status={status}")

            await asyncio.sleep(interval)
            poll_n += 1
            if not iid:
                raise RuntimeError("Gemini background interaction 缺少 id,无法轮询")
            try:
                interaction = await client.aio.interactions.get(iid)
            except genai_errors.APIError as exc:
                delay = tolerance.next_delay(http_status=exc.code)
                if delay is None:
                    raise
                await asyncio.sleep(delay)
                continue
            except (httpx.HTTPError, asyncio.TimeoutError, OSError):
                delay = tolerance.next_delay(http_status=None)
                if delay is None:
                    raise
                await asyncio.sleep(delay)
                continue
            tolerance.reset()
            if poll_n % 10 == 0:
                logger.info(
                    f"[Gemini-Image] 轮询 interaction_id={iid} status={getattr(interaction, 'status', None)} n={poll_n}"
                )


def _get(obj: Any, key: str) -> Any:
    """兼容取值:steps 是未声明的 extra 字段(原始 dict),outputs 是 pydantic 对象。"""
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _block_image(block: Any) -> tuple[Optional[bytes], Optional[str]]:
    if _get(block, "type") != "image":
        return None, None
    raw = _get(block, "data")
    if raw:
        return (raw if isinstance(raw, bytes) else base64.b64decode(raw)), None
    uri = _get(block, "uri")
    return (None, str(uri)) if uri else (None, None)


def _iter_generate_parts(response: Any) -> list[Any]:
    parts = getattr(response, "parts", None)
    if parts:
        return list(parts)
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return []
    content = getattr(candidates[0], "content", None)
    return list(getattr(content, "parts", None) or []) if content is not None else []


def _sniff_output_mime(data: bytes, declared: str | None) -> str:
    if declared and declared.strip():
        return declared.strip()
    if data.lstrip()[:4].lower() == b"<svg" or b"<svg" in data[:256].lower():
        return "image/svg+xml"
    from ...image_process import image_mime_from_bytes

    return image_mime_from_bytes(data)


async def _collect_parts_outputs(parts: Sequence[object], *, include_text_svg: bool) -> list[GeminiGeneratedOutput]:
    from ...mappers.gemini_image_media import extract_svg_from_text

    outputs: list[GeminiGeneratedOutput] = []
    has_svg = False

    def _append_blob(blob: bytes, declared_mime: str | None) -> None:
        nonlocal has_svg
        mime = _sniff_output_mime(blob, declared_mime)
        if "svg" in mime.lower():
            has_svg = True
        outputs.append(GeminiGeneratedOutput(data=blob, mime_type=mime))

    for part in parts:
        inline = getattr(part, "inline_data", None)
        if inline is not None:
            raw = getattr(inline, "data", None)
            declared = getattr(inline, "mime_type", None)
            declared_str = str(declared) if declared else None
            if raw:
                blob = raw if isinstance(raw, bytes) else base64.b64decode(raw)
                _append_blob(blob, declared_str)
                continue
            uri = getattr(inline, "uri", None)
            if uri:
                logger.info(f"[Gemini-Image] 图片为外链,下载: {uri}")
                _append_blob(await _download(str(uri)), declared_str)
                continue
        file_data = getattr(part, "file_data", None)
        if file_data is not None:
            uri = getattr(file_data, "file_uri", None) or getattr(file_data, "uri", None)
            declared = getattr(file_data, "mime_type", None)
            declared_str = str(declared) if declared else None
            if uri:
                logger.info(f"[Gemini-Image] 图片为外链,下载: {uri}")
                _append_blob(await _download(str(uri)), declared_str)
                continue

    if include_text_svg and not has_svg:
        for part in parts:
            text = getattr(part, "text", None)
            if isinstance(text, str) and "<svg" in text.lower():
                svg_bytes = extract_svg_from_text(text)
                if svg_bytes is not None:
                    outputs.append(GeminiGeneratedOutput(data=svg_bytes, mime_type="image/svg+xml"))
                    break
    return outputs


async def _extract_generate_outputs(
    response: object,
    *,
    include_text_svg: bool = False,
) -> list[GeminiGeneratedOutput]:
    """提取正式输出产物,优先过滤掉 thinking 思考草图(part.thought=True)。"""
    all_parts = _iter_generate_parts(response)
    final_parts = [p for p in all_parts if not bool(getattr(p, "thought", False))]
    outputs = await _collect_parts_outputs(final_parts, include_text_svg=include_text_svg)
    if outputs:
        return outputs
    # 极端兜底:若所有媒体 part 都被上游标成 thought,则不过滤
    if len(final_parts) != len(all_parts):
        return await _collect_parts_outputs(all_parts, include_text_svg=include_text_svg)
    return []


def _find_generate_image(response: Any) -> tuple[Optional[bytes], Optional[str]]:
    """从 generate_content 响应里取第一张图(inline_data 或 file_data.uri)。"""
    all_parts = _iter_generate_parts(response)
    ordered = [p for p in all_parts if not bool(getattr(p, "thought", False))] or all_parts
    for part in ordered:
        inline = getattr(part, "inline_data", None)
        if inline is not None:
            raw = getattr(inline, "data", None)
            if raw:
                return (raw if isinstance(raw, bytes) else base64.b64decode(raw)), None
            uri = getattr(inline, "uri", None)
            if uri:
                return None, str(uri)
        file_data = getattr(part, "file_data", None)
        if file_data is not None:
            uri = getattr(file_data, "file_uri", None) or getattr(file_data, "uri", None)
            if uri:
                return None, str(uri)
    return None, None


def _gemini_vendor_payload(response: object) -> dict[str, object]:
    """SDK 对象转可落库的 dict;没有 model_dump 时只留结构摘要。"""
    dump = getattr(response, "model_dump", None)
    payload: object = None
    if callable(dump):
        try:
            payload = dump(mode="json", exclude_none=True)
        except TypeError:
            try:
                payload = dump()
            except Exception:  # noqa: BLE001 — SDK 对象不可序列化时退回摘要
                payload = None
        except Exception:  # noqa: BLE001
            payload = None
    if isinstance(payload, dict):
        copied: dict[str, object] = {}
        for raw_key, item in payload.items():
            if isinstance(raw_key, str) and raw_key != "sdk_http_response":
                copied[raw_key] = item
        return copied
    return {"summary": _summarize_generate(response)}


_IGNORED_STOP_REASONS = frozenset(
    {
        "",
        "NONE",
        "NULL",
        "UNSPECIFIED",
        "FINISH_REASON_UNSPECIFIED",
        "BLOCK_REASON_UNSPECIFIED",
    }
)


def _enum_token(value: object) -> str:
    """SDK 枚举收成 PROHIBITED_CONTENT 这种稳定记号。"""
    named = getattr(value, "name", None)
    if isinstance(named, str) and named.strip():
        token = named.strip()
    else:
        text = str(value).strip()
        if text.startswith("<") and ":" in text:
            text = text.split(":", 1)[0]
        if "." in text:
            text = text.rsplit(".", 1)[-1]
        token = text.strip(" <>'\"")
    if token.upper() in _IGNORED_STOP_REASONS:
        return ""
    if not token.replace("_", "").isalnum():
        return ""
    return token.upper()


def _missing_image_detail(response: object) -> str:
    """无图时优先给出供应商结束原因，供调用方原样提交。"""
    feedback = getattr(response, "prompt_feedback", None)
    if feedback is not None:
        block = getattr(feedback, "block_reason", None)
        if block is not None:
            token = _enum_token(block)
            if token:
                return f"block_reason={token}"
    candidates = getattr(response, "candidates", None)
    if isinstance(candidates, list) and candidates:
        reason = getattr(candidates[0], "finish_reason", None)
        if reason is not None:
            token = _enum_token(reason)
            if token:
                return f"finish_reason={token}"
    return _summarize_generate(response)


def _summarize_generate(response: Any) -> str:
    kinds: list[str] = []
    for part in _iter_generate_parts(response):
        prefix = "thought:" if bool(getattr(part, "thought", False)) else ""
        if getattr(part, "inline_data", None) is not None:
            kinds.append(f"{prefix}inline_image")
        elif getattr(part, "file_data", None) is not None:
            kinds.append(f"{prefix}file_image")
        elif getattr(part, "text", None):
            kinds.append(f"{prefix}text")
        else:
            kinds.append(f"{prefix}?")
    return "parts=[" + ", ".join(kinds) + "]" if kinds else "parts=(空)"


def _find_image(interaction: Any) -> tuple[Optional[bytes], Optional[str]]:
    """找第一张图:先 outputs(顶层 Content),再 steps[*].content[*](含 model_output 步)。"""
    for block in _get(interaction, "outputs") or []:
        d, u = _block_image(block)
        if d or u:
            return d, u
    for step in _steps(interaction):
        for block in _get(step, "content") or []:
            d, u = _block_image(block)
            if d or u:
                return d, u
    return None, None


def _steps(interaction: Any) -> list:
    """steps 是 SDK 未声明的 extra 字段;getattr 拿不到时回落 model_extra。"""
    steps = getattr(interaction, "steps", None)
    if steps is None:
        extra = getattr(interaction, "model_extra", None) or {}
        steps = extra.get("steps")
    return steps or []


def _summarize(interaction: Any) -> str:
    """概括 outputs 与 steps 的结构便于排查(不打印大 base64)。"""

    def _blocks(items: Any) -> str:
        out: list[str] = []
        for it in items or []:
            t = _get(it, "type") or "?"
            fields = [f for f in ("data", "uri", "text", "content") if _get(it, f)]
            out.append(f"{t}({','.join(fields) or 'empty'})")
        return "[" + ", ".join(out) + "]" if out else "(空)"

    return f"outputs={_blocks(_get(interaction, 'outputs'))} steps={_blocks(_steps(interaction))}"


def _compact_dump_value(value: Any, *, depth: int = 0) -> Any:
    """有界裁剪嵌套值，避免对大 base64/bytes 调用 str() 卡住事件循环。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if isinstance(value, str):
        if len(value) > 256:
            return f"{value[:120]}...<len={len(value)}>"
        return value
    if depth >= 5:
        return f"<{type(value).__name__}>"
    if isinstance(value, dict):
        items = list(value.items())
        out = {str(k): _compact_dump_value(v, depth=depth + 1) for k, v in items[:24]}
        if len(items) > 24:
            out["..."] = f"+{len(items) - 24} keys"
        return out
    if isinstance(value, (list, tuple)):
        out_list = [_compact_dump_value(item, depth=depth + 1) for item in value[:16]]
        if len(value) > 16:
            out_list.append(f"...+{len(value) - 16} items")
        return out_list
    return repr(value)[:256]


def _safe_dump(interaction: Any) -> str:
    """脱敏概览:先按字段裁剪大 bytes/base64 再字符串化，避免 MB 级 repr 卡死主循环。"""
    dump = getattr(interaction, "model_dump", None)
    try:
        raw = dump() if callable(dump) else interaction
        text = str(_compact_dump_value(raw))
    except Exception:  # noqa: BLE001
        text = f"<{type(interaction).__name__}>"
    return text[:1500]


async def _download(url: str) -> bytes:
    return await download_with_network_retry(url, timeout=120.0, label="GeminiImage")


gemini_image_api = GeminiImageAPI()

__all__ = [
    "GeminiGeneratedOutput",
    "GeminiImageAPI",
    "GeminiInputImage",
    "gemini_image_api",
]
