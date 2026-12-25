"""火山方舟音频生成 HTTP 客户端 — POST /api/v3/contents/generations。

同步返回音频轨列表、可选配音视频与可选字幕 URL,同时支持 POST /api/v3/files
注册自有音色(purpose=voice)。
"""

from __future__ import annotations

import asyncio
from dataclasses import field, dataclass

import httpx

from gsuid_core.logger import logger

from .config import ARK_AUDIO_UPSTREAM_MODEL, ark_audio_credentials
from ..http_retry import RetryingAsyncClient, download_with_network_retry
from ....core.base.errors import ChannelError
from ....core.channels.failure import Phase, FailureKind, is_content_violation_message
from ....rh_config.comfyui_config import PLUGIN_CONFIG
from ....core.telemetry.wire_capture import set_vendor_raw, set_wire_from_http_body

_CHANNEL_NAME = "ark_audio"
_DEFAULT_READ_TIMEOUT_S = 900.0
_DOWNLOAD_TIMEOUT_S = 180.0

AUDIO_MIME_BY_FORMAT: dict[str, str] = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "pcm": "audio/pcm",
    "ogg_opus": "audio/ogg",
}


@dataclass(frozen=True)
class ArkAudioTrack:
    data: bytes
    url: str
    track_type: str = ""
    description: str = ""


@dataclass(frozen=True)
class ArkSubtitleAsset:
    format: str
    url: str
    data: bytes
    is_source: bool = False


@dataclass(frozen=True)
class ArkAudioResult:
    audio: bytes
    mime_type: str
    output_format: str
    tracks: list[ArkAudioTrack] = field(default_factory=list)
    video: bytes | None = None
    video_url: str = ""
    subtitles: list[ArkSubtitleAsset] = field(default_factory=list)
    usage: dict[str, object] = field(default_factory=dict)
    raw: dict[str, object] = field(default_factory=dict)
    request_id: str = ""
    model: str = ""


def _read_timeout_seconds() -> float:
    raw = PLUGIN_CONFIG.get_config("Dispatch_Timeout").data
    if isinstance(raw, int) and raw > 0:
        return max(_DEFAULT_READ_TIMEOUT_S, float(raw))
    return _DEFAULT_READ_TIMEOUT_S


def _as_str_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, object] = {}
    for key, item in value.items():
        if isinstance(key, str):
            out[key] = item
    return out


def _extract_error_detail(resp: httpx.Response) -> tuple[str, str]:
    """解析错误响应体(标准 error 对象或扁平 code/msg),返回 (code, message)。"""
    try:
        parsed: object = resp.json()
    except ValueError:
        text = resp.text.strip()
        return ("HTTP_ERROR", text[:500] if text else f"HTTP {resp.status_code}")

    root = _as_str_dict(parsed)
    if root is None:
        return ("HTTP_ERROR", f"HTTP {resp.status_code}")
    err = _as_str_dict(root["error"]) if "error" in root else None
    if err is not None:
        raw_code = err["code"] if "code" in err else ""
        raw_msg = err["message"] if "message" in err else ""
        code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else "ARK_ERROR"
        msg = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else f"HTTP {resp.status_code}"
        return (code, msg)

    # 兼容扁平错误体 {code, msg/message}
    raw_msg = root["msg"] if "msg" in root else (root["message"] if "message" in root else "")
    raw_code = root["code"] if "code" in root else ""
    if isinstance(raw_msg, str) and raw_msg.strip():
        if isinstance(raw_code, str) and raw_code.strip():
            code = raw_code.strip()
        elif not isinstance(raw_code, bool) and isinstance(raw_code, int):
            code = str(raw_code)
        else:
            code = "HTTP_ERROR"
        return (code, raw_msg.strip())

    return ("HTTP_ERROR", resp.text.strip()[:500] or f"HTTP {resp.status_code}")


def _raise_http_error(
    resp: httpx.Response,
    *,
    channel: str = _CHANNEL_NAME,
    log_prefix: str = "[ArkAudio]",
    user_error_prefix: str = "火山方舟音频生成失败",
) -> None:
    code, msg = _extract_error_detail(resp)
    kind: FailureKind | None = FailureKind.INVALID_REQUEST if is_content_violation_message(msg) else None
    raise ChannelError.from_http(
        resp.status_code,
        stage="create",
        channel=channel,
        code=code,
        message=f"{log_prefix} HTTP {resp.status_code} {code}: {msg}",
        user_message=f"{user_error_prefix}({code}): {msg}",
        kind=kind,
    )


class ArkAudioAPI:
    """火山方舟音频生成(Seed-Audio-1.5)同步 HTTP 客户端。"""

    channel_name: str = _CHANNEL_NAME
    log_prefix: str = "[ArkAudio]"
    user_error_prefix: str = "火山方舟音频生成失败"

    def is_configured(self) -> bool:
        creds = ark_audio_credentials()
        return bool(creds.enabled and creds.api_key and creds.base_url)

    def _require_credentials(self) -> tuple[str, str]:
        creds = ark_audio_credentials()
        if not creds.enabled:
            raise ChannelError(
                "未启用火山 ARK 供应商,请在 Web 控制台启用 Seedance_Enable_ark",
                kind=FailureKind.CAPABILITY,
                phase=Phase.BEFORE_SEND,
                channel=self.channel_name,
            )
        if not creds.api_key:
            raise ChannelError(
                "未配置火山 ARK API Key,请在 Web 控制台配置 Seedance_apikey_ark",
                kind=FailureKind.AUTH_OR_QUOTA,
                phase=Phase.BEFORE_SEND,
                channel=self.channel_name,
            )
        return (creds.base_url, creds.api_key)

    def _generate_url(self, base_url: str) -> str:
        return f"{base_url}/contents/generations"

    def _files_url(self, base_url: str) -> str:
        return f"{base_url}/files"

    def _check_root_error(self, root: dict[str, object]) -> None:
        if "error" not in root:
            return
        err = _as_str_dict(root["error"])
        if err is None:
            return
        raw_code = err["code"] if "code" in err else "ARK_ERROR"
        raw_msg = err["message"] if "message" in err else "生成失败"
        code = raw_code if isinstance(raw_code, str) else "ARK_ERROR"
        msg = raw_msg if isinstance(raw_msg, str) else "生成失败"
        kind = FailureKind.INVALID_REQUEST if is_content_violation_message(msg) else FailureKind.TASK_FAILED
        raise ChannelError(
            f"{self.log_prefix} {code}: {msg}",
            kind=kind,
            phase=Phase.ACCEPTED,
            channel=self.channel_name,
            code=code,
            user_message=f"{self.user_error_prefix}({code}): {msg}",
        )

    @staticmethod
    def _headers(api_key: str, *, json_body: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    async def generate(self, body: dict[str, object]) -> ArkAudioResult:
        """调用 POST /contents/generations 并下载产物。"""
        base_url, api_key = self._require_credentials()
        url = self._generate_url(base_url)
        set_wire_from_http_body(body)
        logger.info(f"{self.log_prefix} POST {url} model={body['model'] if 'model' in body else ''}")

        timeout = httpx.Timeout(
            connect=30.0,
            read=_read_timeout_seconds(),
            write=120.0,
            pool=30.0,
        )
        try:
            async with RetryingAsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=self._headers(api_key), json=body)
        except httpx.HTTPError as exc:
            raise ChannelError.from_transport(
                exc,
                stage="create",
                channel=self.channel_name,
                code="ARK_AUDIO_NETWORK_ERROR",
                message=f"{self.log_prefix} 请求失败: {type(exc).__name__}: {exc}",
                user_message="音频服务网络异常，请稍后重试。",
            ) from exc

        if resp.status_code != 200:
            _raise_http_error(
                resp,
                channel=self.channel_name,
                log_prefix=self.log_prefix,
                user_error_prefix=self.user_error_prefix,
            )

        try:
            parsed: object = resp.json()
        except ValueError as exc:
            raise ChannelError(
                f"{self.log_prefix} 响应不是有效 JSON: {exc}",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=self.channel_name,
            ) from exc

        root = _as_str_dict(parsed)
        if root is None:
            raise ChannelError(
                f"{self.log_prefix} 响应根节点不是 JSON 对象",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=self.channel_name,
            )

        set_vendor_raw(root)
        self._check_root_error(root)

        content = _as_str_dict(root["content"]) if "content" in root else None
        if content is None:
            raise ChannelError(
                f"{self.log_prefix} 响应缺少 content 字段",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.ACCEPTED,
                channel=self.channel_name,
            )

        raw_audios = content["audios"] if "audios" in content else None
        if not isinstance(raw_audios, list) or not raw_audios:
            raise ChannelError(
                f"{self.log_prefix} 响应缺少生成的音频列表 content.audios",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.ACCEPTED,
                channel=self.channel_name,
            )

        tracks = await self._download_tracks(raw_audios)
        video_url = ""
        video_bytes: bytes | None = None
        if "video_url" in content and isinstance(content["video_url"], str) and content["video_url"].strip():
            video_url = content["video_url"].strip()
            video_bytes = await self._download_asset(video_url, label=f"{self.channel_name} video")

        subtitles = await self._download_subtitles(content)

        raw_fmt = root["output_format"] if "output_format" in root else None
        if not isinstance(raw_fmt, str) or not raw_fmt.strip():
            body_fmt = body["output_format"] if "output_format" in body else None
            raw_fmt = body_fmt if isinstance(body_fmt, str) else "wav"
        output_format = raw_fmt.strip().lower()
        mime_type = AUDIO_MIME_BY_FORMAT[output_format] if output_format in AUDIO_MIME_BY_FORMAT else "audio/wav"

        usage_raw = _as_str_dict(root["usage"]) if "usage" in root else None
        usage: dict[str, object] = dict(usage_raw) if usage_raw is not None else {}
        req_id = root["id"] if "id" in root and isinstance(root["id"], str) else ""
        model_used = root["model"] if "model" in root and isinstance(root["model"], str) else ""

        return ArkAudioResult(
            audio=tracks[0].data,
            mime_type=mime_type,
            output_format=output_format,
            tracks=tracks,
            video=video_bytes,
            video_url=video_url,
            subtitles=subtitles,
            usage=usage,
            raw=root,
            request_id=req_id,
            model=model_used,
        )

    async def register_voice(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice.wav",
        description: str = "",
        model: str = ARK_AUDIO_UPSTREAM_MODEL,
        expire_at: int = -1,
    ) -> str:
        """通过方舟 Files API 注册自有音色(purpose=voice),返回 file-v-... ID。"""
        base_url, api_key = self._require_credentials()
        url = self._files_url(base_url)
        mime = "audio/wav" if filename.lower().endswith(".wav") else "audio/mpeg"
        form_data: dict[str, str] = {
            "purpose": "voice",
            "model": model,
            "expire_at": str(expire_at),
        }
        if description.strip():
            form_data["description"] = description.strip()

        timeout = httpx.Timeout(connect=30.0, read=120.0, write=120.0, pool=30.0)
        try:
            async with RetryingAsyncClient(timeout=timeout) as client:
                resp = await client.post(
                    url,
                    headers=self._headers(api_key, json_body=False),
                    data=form_data,
                    files={"file": (filename, audio_bytes, mime)},
                )
        except httpx.HTTPError as exc:
            raise ChannelError.from_transport(
                exc,
                stage="create",
                channel=self.channel_name,
                code="ARK_VOICE_REGISTER_NETWORK_ERROR",
            ) from exc

        if resp.status_code not in (200, 201):
            _raise_http_error(
                resp,
                channel=self.channel_name,
                log_prefix=self.log_prefix,
                user_error_prefix=self.user_error_prefix,
            )

        try:
            parsed: object = resp.json()
        except ValueError as exc:
            raise ChannelError(
                f"{self.log_prefix} 音色注册响应不是有效 JSON: {exc}",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=self.channel_name,
            ) from exc
        root = _as_str_dict(parsed)
        if root is None:
            raise ChannelError(
                f"{self.log_prefix} 音色注册响应根节点不是 JSON 对象",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=self.channel_name,
            )
        self._check_root_error(root)
        if "id" not in root or not isinstance(root["id"], str) or not root["id"].strip():
            raise ChannelError(
                f"{self.log_prefix} 音色注册响应缺少 file id",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=self.channel_name,
            )
        return root["id"].strip()

    async def _download_asset(self, url: str, *, label: str) -> bytes:
        try:
            return await download_with_network_retry(url, timeout=_DOWNLOAD_TIMEOUT_S, label=label)
        except Exception as exc:
            raise ChannelError.from_transport(
                exc,
                stage="result",
                channel=self.channel_name,
                code="ARK_AUDIO_DOWNLOAD_ERROR",
                message=f"{self.log_prefix} 下载产物失败({label}): {exc}",
                user_message="音频产物下载失败，请稍后重试。",
            ) from exc

    async def _download_tracks(self, raw_audios: list[object]) -> list[ArkAudioTrack]:
        sem = asyncio.Semaphore(6)

        async def _one(item: object, index: int) -> ArkAudioTrack:
            blob = _as_str_dict(item)
            if blob is None or "url" not in blob or not isinstance(blob["url"], str) or not blob["url"].strip():
                raise ChannelError(
                    f"{self.log_prefix} 第 {index + 1} 条音轨缺少下载地址",
                    kind=FailureKind.PROVIDER_FAULT,
                    phase=Phase.ACCEPTED,
                    channel=self.channel_name,
                )
            audio_url = blob["url"].strip()
            track_type = blob["type"].strip() if "type" in blob and isinstance(blob["type"], str) else ""
            desc = blob["description"].strip() if "description" in blob and isinstance(blob["description"], str) else ""
            async with sem:
                raw_bytes = await self._download_asset(audio_url, label=f"{self.channel_name} track {index}")
            return ArkAudioTrack(data=raw_bytes, url=audio_url, track_type=track_type, description=desc)

        return list(await asyncio.gather(*(_one(item, idx) for idx, item in enumerate(raw_audios))))

    async def _download_subtitles(self, content: dict[str, object]) -> list[ArkSubtitleAsset]:
        specs: list[tuple[str, str, bool]] = []
        for field_name, is_source in (("subtitles", False), ("subtitles_source", True)):
            if field_name not in content:
                continue
            raw_list = content[field_name]
            if not isinstance(raw_list, list):
                continue
            for item in raw_list:
                blob = _as_str_dict(item)
                if blob is None:
                    continue
                fmt = blob["format"].strip().lower() if "format" in blob and isinstance(blob["format"], str) else ""
                sub_url = blob["url"].strip() if "url" in blob and isinstance(blob["url"], str) else ""
                if fmt and sub_url:
                    specs.append((fmt, sub_url, is_source))

        if not specs:
            return []

        sem = asyncio.Semaphore(4)

        async def _one(fmt: str, sub_url: str, is_source: bool) -> ArkSubtitleAsset:
            async with sem:
                raw_bytes = await self._download_asset(sub_url, label=f"{self.channel_name} subtitle {fmt}")
            return ArkSubtitleAsset(format=fmt, url=sub_url, data=raw_bytes, is_source=is_source)

        return list(await asyncio.gather(*(_one(fmt, sub_url, is_src) for fmt, sub_url, is_src in specs)))


__all__ = [
    "AUDIO_MIME_BY_FORMAT",
    "ArkAudioTrack",
    "ArkSubtitleAsset",
    "ArkAudioResult",
    "ArkAudioAPI",
]
