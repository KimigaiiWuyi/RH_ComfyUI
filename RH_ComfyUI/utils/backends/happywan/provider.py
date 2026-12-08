"""阿里云百炼 HappyWan Provider。

复用 HappyHorseProvider 的异步创建 / 轮询 / cancel / wire 机制;
覆盖形态校验、media 渲染、参数组装与 usage / last_frame_url 解析。
HappyWan 仅支持业务空间专属域名({WorkspaceId}.{region}.maas.aliyuncs.com)。
"""

from __future__ import annotations

from typing import Any, Optional

from .classify import (
    VENDOR_MODEL,
    to_api_resolution,
    rewrite_prompt_for_wan30,
)
from ..seedance.spec import MediaRole, VideoGenSpec, VideoTaskShape
from ..seedance.provider import NormalizedTask, NormalizedStatus
from ..happyhorse.provider import HappyHorseProvider, HappyHorseProviderError

_VALID_OUTPUT_FORMATS: frozenset[str] = frozenset({"mp4", "mov"})
_VALID_REF_TASK_TYPES: frozenset[str] = frozenset({"auto", "reference", "edit", "extend"})


class HappyWanProviderError(HappyHorseProviderError):
    """HappyWan 供应商错误。"""


class HappyWanProvider(HappyHorseProvider):
    """阿里云百炼 HappyWan(业务空间专属域名异步协议)。"""

    name = "dashscope"
    # 业务空间专属域名因账号而异,禁止静默回落通用 dashscope.aliyuncs.com。
    DEFAULT_BASE_URL = ""
    VENDOR_MODEL = VENDOR_MODEL

    supported_shapes = {
        VideoTaskShape.TEXT2VIDEO,
        VideoTaskShape.IMAGE2VIDEO,
        VideoTaskShape.FIRST_LAST_FRAME,
        VideoTaskShape.MULTIMODAL,
        VideoTaskShape.VIDEO_EDIT,
        VideoTaskShape.VIDEO_EXTEND,
    }
    supported_resolutions = {"480p", "720p", "1080p"}
    supported_ratios = {"adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"}
    min_duration = 2
    max_duration = 45
    max_images = 50
    max_videos = 10
    max_audios = 10
    max_reference_total = 70
    max_prompt_chars = 25000
    poll_interval = 15.0

    def can_handle_spec(self, spec: VideoGenSpec) -> bool:
        if self.supported_shapes and spec.shape not in self.supported_shapes:
            return False
        res = (spec.resolution or "").lower()
        if self.supported_resolutions and res and res not in self.supported_resolutions:
            return False
        if self.supported_ratios and spec.ratio is not None and spec.ratio not in self.supported_ratios:
            return False
        if spec.duration == -1:
            return True
        if self.min_duration and spec.duration and spec.duration < self.min_duration:
            return False
        if self.max_duration and spec.duration and spec.duration > self.max_duration:
            return False
        return True

    def validate_spec(self, spec: VideoGenSpec) -> None:
        if self.supported_shapes and spec.shape not in self.supported_shapes:
            raise HappyWanProviderError(
                f"HappyWan 不支持任务形态 {spec.shape.value}",
                code="UNSUPPORTED_SHAPE",
                provider=self.name,
            )

        n_img = len(spec.images())
        n_vid = len(spec.videos())
        n_aud = len(spec.audios())
        if n_img > self.max_images:
            raise HappyWanProviderError(
                f"HappyWan 最多 {self.max_images} 张参考图,当前 {n_img}",
                code="MEDIA_OVERFLOW",
                provider=self.name,
            )
        if n_vid > self.max_videos:
            raise HappyWanProviderError(
                f"HappyWan 最多 {self.max_videos} 段参考视频,当前 {n_vid}",
                code="MEDIA_OVERFLOW",
                provider=self.name,
            )
        if n_aud > self.max_audios:
            raise HappyWanProviderError(
                f"HappyWan 最多 {self.max_audios} 段参考音频,当前 {n_aud}",
                code="MEDIA_OVERFLOW",
                provider=self.name,
            )
        total_media = n_img + n_vid + n_aud
        if total_media > self.max_reference_total:
            raise HappyWanProviderError(
                f"HappyWan 参考素材合计最多 {self.max_reference_total} 个,当前 {total_media}",
                code="MEDIA_OVERFLOW",
                provider=self.name,
            )

        prompt = (spec.prompt or "").strip()
        if len(prompt) > self.max_prompt_chars:
            raise HappyWanProviderError(
                f"HappyWan 提示词最长 {self.max_prompt_chars} 字符,当前 {len(prompt)}",
                code="PROMPT_TOO_LONG",
                provider=self.name,
            )

        if spec.output_format and spec.output_format not in _VALID_OUTPUT_FORMATS:
            raise HappyWanProviderError(
                f"HappyWan 不支持输出格式 {spec.output_format},可选 mp4 / mov",
                code="UNSUPPORTED_FORMAT",
                provider=self.name,
            )

        frame_like = spec.shape in (VideoTaskShape.IMAGE2VIDEO, VideoTaskShape.FIRST_LAST_FRAME)
        if frame_like and (n_vid or n_aud):
            raise HappyWanProviderError(
                "首帧/尾帧/首尾帧不能与参考视频或音频混用",
                code="MODE_CONFLICT",
                provider=self.name,
                user_message="HappyWan 的首尾帧不能与参考视频或音频混用,请改用多参考模式或移除音视频。",
            )
        if spec.shape == VideoTaskShape.IMAGE2VIDEO and n_img > 1:
            raise HappyWanProviderError(
                f"图生单帧模式仅支持 1 张图片,当前 {n_img}",
                code="MEDIA_OVERFLOW",
                provider=self.name,
            )
        if spec.shape == VideoTaskShape.FIRST_LAST_FRAME and n_img > 2:
            raise HappyWanProviderError(
                f"首尾帧模式最多 2 张图片,当前 {n_img}",
                code="MEDIA_OVERFLOW",
                provider=self.name,
            )

        if spec.shape == VideoTaskShape.VIDEO_EDIT:
            if n_vid < 1:
                raise HappyWanProviderError(
                    "视频编辑需要至少 1 段参考视频",
                    code="MISSING_VIDEO",
                    provider=self.name,
                    user_message="视频编辑模式需要上传至少 1 段待编辑视频。",
                )
            if spec.ratio and spec.ratio != "adaptive":
                raise HappyWanProviderError(
                    f"视频编辑模式 ratio 必须为 adaptive,当前 {spec.ratio}",
                    code="INVALID_RATIO",
                    provider=self.name,
                    user_message="视频编辑模式宽高比必须为 adaptive。",
                )
        elif spec.shape == VideoTaskShape.VIDEO_EXTEND:
            if n_vid < 1:
                raise HappyWanProviderError(
                    "视频续写需要至少 1 段参考视频",
                    code="MISSING_VIDEO",
                    provider=self.name,
                    user_message="视频续写模式需要上传至少 1 段参考视频。",
                )
            if n_img > 0 or n_aud > 0:
                raise HappyWanProviderError(
                    "视频续写仅支持参考视频,不可同时传入参考图片或音频",
                    code="MODE_CONFLICT",
                    provider=self.name,
                    user_message="HappyWan 视频续写仅接受参考视频,请移除参考图片和音频。",
                )
            if spec.ratio and spec.ratio != "adaptive":
                raise HappyWanProviderError(
                    f"视频续写模式 ratio 必须为 adaptive,当前 {spec.ratio}",
                    code="INVALID_RATIO",
                    provider=self.name,
                    user_message="视频续写模式宽高比必须为 adaptive。",
                )

        if spec.duration != -1:
            if spec.duration < self.min_duration or spec.duration > self.max_duration:
                raise HappyWanProviderError(
                    f"时长须为 {self.min_duration}~{self.max_duration} 秒或 -1,当前 {spec.duration}",
                    code="INVALID_DURATION",
                    provider=self.name,
                )

        has_media = total_media > 0
        if spec.shape == VideoTaskShape.TEXT2VIDEO and not prompt:
            raise HappyWanProviderError(
                "文生视频必须提供提示词",
                code="MISSING_PROMPT",
                provider=self.name,
                user_message="文生视频需要填写提示词。",
            )
        if spec.shape == VideoTaskShape.IMAGE2VIDEO and n_img < 1:
            raise HappyWanProviderError(
                "图生视频需要 1 张首帧或尾帧图片",
                code="MISSING_IMAGE",
                provider=self.name,
                user_message="图生视频需要上传 1 张首帧或尾帧图片。",
            )
        if spec.shape == VideoTaskShape.FIRST_LAST_FRAME and n_img < 1:
            raise HappyWanProviderError(
                "首尾帧需要至少 1 张图片",
                code="MISSING_IMAGE",
                provider=self.name,
                user_message="首尾帧模式至少需要 1 张图片。",
            )
        if spec.shape == VideoTaskShape.MULTIMODAL and not has_media:
            raise HappyWanProviderError(
                "全能参考需要至少 1 个图片/视频/音频素材",
                code="MISSING_MEDIA",
                provider=self.name,
                user_message="全能参考模式需要至少 1 个参考素材。",
            )
        if not prompt and not has_media:
            raise HappyWanProviderError(
                "需要提示词或至少 1 个参考素材",
                code="MISSING_INPUT",
                provider=self.name,
                user_message="请填写提示词,或上传图片/视频/音频素材。",
            )

    def _reference_task_type(self, spec: VideoGenSpec) -> str:
        if spec.shape in (
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
        ):
            return "auto"
        if spec.shape == VideoTaskShape.VIDEO_EDIT:
            return "edit"
        if spec.shape == VideoTaskShape.VIDEO_EXTEND:
            return "extend"
        hint = (spec.omni_reference_task_type or "").strip().lower()
        return hint if hint in _VALID_REF_TASK_TYPES else "auto"

    async def render_create(
        self,
        spec: VideoGenSpec,
        *,
        model: Optional[str],
    ) -> tuple[str, str, dict[str, str], dict[str, Any]]:
        model_id = (model or "").strip() or self.VENDOR_MODEL
        media_items = await self._build_media(spec)
        prompt = rewrite_prompt_for_wan30((spec.prompt or "").strip())

        input_body: dict[str, Any] = {}
        if prompt:
            input_body["prompt"] = prompt
        if media_items:
            input_body["media"] = media_items

        ref_task_type = self._reference_task_type(spec)
        api_res = to_api_resolution(spec.resolution) or "1080P"
        ratio = (
            "adaptive"
            if spec.shape in (VideoTaskShape.VIDEO_EDIT, VideoTaskShape.VIDEO_EXTEND)
            else (spec.ratio or "adaptive")
        )
        duration = -1 if spec.shape == VideoTaskShape.VIDEO_EDIT or spec.duration == -1 else int(spec.duration)
        output_format = spec.output_format if spec.output_format in _VALID_OUTPUT_FORMATS else "mp4"

        parameters: dict[str, Any] = {
            "reference_task_type": ref_task_type,
            "resolution": api_res,
            "ratio": ratio,
            "duration": duration,
            "audio": bool(spec.generate_audio),
            "return_last_frame": bool(spec.return_last_frame),
            "output_format": output_format,
            "watermark": bool(spec.watermark),
        }

        body: dict[str, Any] = {
            "model": model_id,
            "input": input_body,
            "parameters": parameters,
        }
        url = f"{self.base_url}{self.CREATE_PATH}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        }
        return "POST", url, headers, body

    async def _build_media(self, spec: VideoGenSpec) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if spec.shape == VideoTaskShape.TEXT2VIDEO:
            return items

        if spec.shape == VideoTaskShape.IMAGE2VIDEO:
            images = spec.images()
            first = next((m for m in images if m.role == MediaRole.FIRST_FRAME), None)
            last = next((m for m in images if m.role == MediaRole.LAST_FRAME), None)
            if last is not None and first is None:
                url = await self.materialize_media(last.ref)
                if url:
                    items.append({"type": "last_frame", "url": url})
                return items
            target = first or (images[0] if images else None)
            if target is not None:
                url = await self.materialize_media(target.ref)
                if url:
                    items.append({"type": "first_frame", "url": url})
            return items

        if spec.shape == VideoTaskShape.FIRST_LAST_FRAME:
            images = spec.images()
            first = next((m for m in images if m.role == MediaRole.FIRST_FRAME), None)
            last = next((m for m in images if m.role == MediaRole.LAST_FRAME), None)
            if first is None and images:
                first = images[0]
            if last is None and len(images) >= 2:
                last = images[1]
            if first is not None:
                url = await self.materialize_media(first.ref)
                if url:
                    items.append({"type": "first_frame", "url": url})
            if last is not None:
                url = await self.materialize_media(last.ref)
                if url:
                    items.append({"type": "last_frame", "url": url})
            return items

        if spec.shape == VideoTaskShape.VIDEO_EXTEND:
            for v in spec.videos()[: self.max_videos]:
                url = await self.materialize_media(v.ref)
                if url:
                    items.append({"type": "reference_video", "url": url})
            return items

        # MULTIMODAL / VIDEO_EDIT: reference_image + reference_video + reference_audio
        img_urls = await self.materialize_all([m.ref for m in spec.images()[: self.max_images]])
        for url in img_urls:
            if url:
                items.append({"type": "reference_image", "url": url})
        for v in spec.videos()[: self.max_videos]:
            url = await self.materialize_media(v.ref)
            if url:
                items.append({"type": "reference_video", "url": url})
        for a in spec.audios()[: self.max_audios]:
            url = await self.materialize_media(a.ref)
            if url:
                items.append({"type": "reference_audio", "url": url})
        return items

    def _parse_task(self, resp_json: dict[str, Any]) -> NormalizedTask:
        raw_output = resp_json["output"] if "output" in resp_json else None
        output: dict[str, Any] = raw_output if isinstance(raw_output, dict) else {}
        raw_usage = resp_json["usage"] if "usage" in resp_json else None
        usage_raw: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}

        raw_status = str(output["task_status"] if "task_status" in output else "").lower()
        status = self.STATUS_MAP.get(raw_status, NormalizedStatus.RUNNING)

        raw_video_url = output["video_url"] if "video_url" in output else None
        video_url = str(raw_video_url) if isinstance(raw_video_url, str) and raw_video_url.strip() else None
        raw_last_frame = output["last_frame_url"] if "last_frame_url" in output else None
        last_frame_url = str(raw_last_frame) if isinstance(raw_last_frame, str) and raw_last_frame.strip() else None

        error: str | None = None
        if status == NormalizedStatus.FAILED:
            code = str(output["code"] if "code" in output else "")
            msg = str(output["message"] if "message" in output else "任务失败")
            error = f"{code}: {msg}" if code else msg

        usage: dict[str, Any] = {
            "vendor": self.name,
            "vendor_unit": "seconds",
            "vendor_cost": usage_raw["duration"]
            if "duration" in usage_raw
            else (usage_raw["output_video_duration"] if "output_video_duration" in usage_raw else None),
            "raw_usage": usage_raw,
        }
        for key in ("input_video_duration", "output_video_duration", "duration", "SR", "ratio"):
            if key in usage_raw:
                usage[key] = usage_raw[key]

        raw_task_id = output["task_id"] if "task_id" in output else ""
        return NormalizedTask(
            id=str(raw_task_id or ""),
            status=status,
            video_url=video_url,
            last_frame_url=last_frame_url,
            usage=usage,
            error=error,
            raw=resp_json if isinstance(resp_json, dict) else {},
        )


__all__ = [
    "HappyWanProvider",
    "HappyWanProviderError",
]
