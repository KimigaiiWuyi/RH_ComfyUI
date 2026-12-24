"""豆包语音合成 3.0 HTTP 客户端 — 单向流式 JSONL 与声音复刻注册。

接口:
- 合成: POST {base_url}/api/v3/text-to-speech/{voice_id}/streaming
- 复刻: POST {base_url}/api/v3/tts/voice_clone
鉴权: X-Api-Key
"""

from __future__ import annotations

import json
import uuid
import base64
from dataclasses import field, dataclass
from urllib.parse import quote

import httpx

from gsuid_core.logger import logger

from .config import doubao_tts_credentials
from ..http_retry import RetryingAsyncClient
from ....core.base.errors import ChannelError
from ....core.channels.failure import Phase, FailureKind
from ....core.telemetry.wire_capture import set_vendor_raw, set_wire_from_http_body

_CHANNEL_NAME = "doubao_tts"
_READ_TIMEOUT_S = 180.0

DOUBAO_TTS3_MIME_BY_FORMAT: dict[str, str] = {
    "mp3": "audio/mpeg",
    "pcm": "audio/pcm",
    "ogg_opus": "audio/ogg",
}

_ERROR_TYPE_TO_STATUS: dict[str, int] = {
    "validation_error": 400,
    "invalid_request": 400,
    "authentication_error": 401,
    "payment_required": 402,
    "authorization_error": 403,
    "not_found": 404,
    "rate_limit_error": 429,
    "internal_error": 500,
}


@dataclass(frozen=True)
class DoubaoTts3Result:
    audio: bytes
    mime_type: str
    output_format: str
    session_id: str = ""
    alignments: list[dict[str, object]] = field(default_factory=list)
    usage: dict[str, object] = field(default_factory=dict)
    raw: dict[str, object] = field(default_factory=dict)


def _as_str_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, object] = {}
    for key, item in value.items():
        if isinstance(key, str):
            out[key] = item
    return out


def _parse_error_payload(raw_text: str, status_code: int) -> tuple[int, str, str]:
    """解析豆包语音 3.0 错误事件/JSON,返回 (status, code, message)。"""
    try:
        parsed: object = json.loads(raw_text)
    except ValueError:
        snippet = raw_text.strip()[:500]
        return (status_code, "HTTP_ERROR", snippet or f"HTTP {status_code}")

    root = _as_str_dict(parsed)
    if root is None:
        return (status_code, "HTTP_ERROR", f"HTTP {status_code}")

    err = _as_str_dict(root["error"]) if "error" in root else root
    if err is None:
        return (status_code, "HTTP_ERROR", f"HTTP {status_code}")

    err_type = err["type"].strip() if "type" in err and isinstance(err["type"], str) else ""
    raw_code = err["code"] if "code" in err else ""
    code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else "TTS_ERROR"
    raw_msg = err["message"] if "message" in err else ""
    msg = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else ""
    effective_status = status_code
    if status_code == 200 and err_type in _ERROR_TYPE_TO_STATUS:
        effective_status = _ERROR_TYPE_TO_STATUS[err_type]
    return (effective_status, code, msg or f"HTTP {effective_status}")


def _raise_tts_http_error(status_code: int, raw_text: str) -> None:
    effective_status, code, msg = _parse_error_payload(raw_text, status_code)
    raise ChannelError.from_http(
        effective_status,
        stage="create",
        channel=_CHANNEL_NAME,
        code=code,
        message=f"[DoubaoTTS3] HTTP {effective_status} {code}: {msg}",
        user_message=f"豆包语音合成 3.0 失败({code}): {msg}",
    )


def _extract_prompt_for_wire(body: dict[str, object]) -> str | None:
    if "text" in body and isinstance(body["text"], str) and body["text"]:
        return body["text"]
    if "ssml" in body and isinstance(body["ssml"], str) and body["ssml"]:
        return body["ssml"]
    return None


class DoubaoTts3API:
    """豆包语音合成大模型 3.0 HTTP 客户端。"""

    channel_name: str = _CHANNEL_NAME

    def is_configured(self) -> bool:
        creds = doubao_tts_credentials()
        return bool(creds.enabled and creds.api_key and creds.base_url)

    def _require_credentials(self) -> tuple[str, str]:
        creds = doubao_tts_credentials()
        if not creds.enabled:
            raise ChannelError(
                "未启用豆包语音合成 3.0,请在 Web 控制台启用 Doubao_TTS_Enable",
                kind=FailureKind.CAPABILITY,
                phase=Phase.BEFORE_SEND,
                channel=_CHANNEL_NAME,
            )
        if not creds.api_key:
            raise ChannelError(
                "未配置豆包语音合成 3.0 API Key,请在 Web 控制台配置 Doubao_TTS_apikey",
                kind=FailureKind.AUTH_OR_QUOTA,
                phase=Phase.BEFORE_SEND,
                channel=_CHANNEL_NAME,
            )
        return (creds.base_url, creds.api_key)

    async def synthesize(self, voice_id: str, body: dict[str, object]) -> DoubaoTts3Result:
        """调用单向流式 HTTP 接口并拼合 JSONL 事件流中的音频与字幕对齐。"""
        base_url, api_key = self._require_credentials()
        encoded_voice = quote(voice_id.strip(), safe="")
        url = f"{base_url}/api/v3/text-to-speech/{encoded_voice}/streaming"
        request_id = str(uuid.uuid4())
        headers = {
            "X-Api-Key": api_key,
            "Content-Type": "application/json",
            "X-Request-Id": request_id,
        }

        wire_snapshot: dict[str, object] = {"voice_id": voice_id, **body}
        set_wire_from_http_body(wire_snapshot, prompt=_extract_prompt_for_wire(body))
        logger.info(f"[DoubaoTTS3] POST {url} model={body['model_id'] if 'model_id' in body else ''}")

        chunks: list[bytes] = []
        alignments: list[dict[str, object]] = []
        session_id = ""
        final_reason = ""

        timeout = httpx.Timeout(connect=30.0, read=_READ_TIMEOUT_S, write=60.0, pool=30.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", url, headers=headers, json=body) as resp:
                    if resp.status_code != 200:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        _raise_tts_http_error(resp.status_code, err_body)

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            parsed: object = json.loads(line)
                        except ValueError as exc:
                            raise ChannelError(
                                f"[DoubaoTTS3] JSONL 事件解析失败: {exc}",
                                kind=FailureKind.PROVIDER_FAULT,
                                phase=Phase.ACCEPTED,
                                channel=_CHANNEL_NAME,
                            ) from exc
                        event_obj = _as_str_dict(parsed)
                        if event_obj is None:
                            continue
                        raw_event = event_obj["event"] if "event" in event_obj else ""
                        event_name = raw_event if isinstance(raw_event, str) else ""
                        if event_name == "ready":
                            if "session_id" in event_obj and isinstance(event_obj["session_id"], str):
                                session_id = event_obj["session_id"]
                        elif event_name == "audio":
                            raw_b64 = event_obj["audio"] if "audio" in event_obj else None
                            if isinstance(raw_b64, str) and raw_b64:
                                try:
                                    chunks.append(base64.b64decode(raw_b64))
                                except ValueError as exc:
                                    raise ChannelError(
                                        f"[DoubaoTTS3] Base64 音频解码失败: {exc}",
                                        kind=FailureKind.PROVIDER_FAULT,
                                        phase=Phase.ACCEPTED,
                                        channel=_CHANNEL_NAME,
                                    ) from exc
                        elif event_name == "alignment":
                            entry: dict[str, object] = {}
                            for key in ("text", "words", "phonemes"):
                                if key in event_obj:
                                    entry[key] = event_obj[key]
                            alignments.append(entry)
                        elif event_name == "final":
                            if "reason" in event_obj and isinstance(event_obj["reason"], str):
                                final_reason = event_obj["reason"]
                        elif event_name == "error":
                            _raise_tts_http_error(200, line)
        except ChannelError:
            raise
        except httpx.HTTPError as exc:
            raise ChannelError.from_transport(
                exc,
                stage="create",
                channel=_CHANNEL_NAME,
                code="DOUBAO_TTS3_NETWORK_ERROR",
                message=f"[DoubaoTTS3] 请求失败: {type(exc).__name__}: {exc}",
                user_message="豆包语音合成 3.0 网络异常，请稍后重试。",
            ) from exc

        audio = b"".join(chunks)
        if not audio:
            raise ChannelError(
                "[DoubaoTTS3] 服务端未返回任何音频片段",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.ACCEPTED,
                channel=_CHANNEL_NAME,
            )

        out_fmt = "mp3"
        if "output_format" in body:
            fmt_obj = _as_str_dict(body["output_format"])
            if fmt_obj is not None and "format" in fmt_obj and isinstance(fmt_obj["format"], str):
                out_fmt = fmt_obj["format"].strip().lower() or "mp3"
        mime_type = DOUBAO_TTS3_MIME_BY_FORMAT[out_fmt] if out_fmt in DOUBAO_TTS3_MIME_BY_FORMAT else "audio/mpeg"

        raw_summary: dict[str, object] = {
            "request_id": request_id,
            "voice_id": voice_id,
            "session_id": session_id,
            "final_reason": final_reason,
            "output_format": out_fmt,
            "audio_bytes": len(audio),
            "chunk_count": len(chunks),
            "alignment_count": len(alignments),
        }
        set_vendor_raw(raw_summary)

        return DoubaoTts3Result(
            audio=audio,
            mime_type=mime_type,
            output_format=out_fmt,
            session_id=session_id,
            alignments=alignments,
            usage={"audio_bytes": len(audio), "chunk_count": len(chunks)},
            raw=raw_summary,
        )

    async def register_voice_clone(
        self,
        *,
        speaker_id: str,
        audio_bytes: bytes,
        audio_format: str = "wav",
        language: int = 0,
        custom_speaker_id: str | None = None,
        extra_params: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """调用 POST /api/v3/tts/voice_clone 注册/训练复刻音色(供显式管理流程使用)。"""
        base_url, api_key = self._require_credentials()
        url = f"{base_url}/api/v3/tts/voice_clone"
        headers = {
            "Content-Type": "application/json",
            "X-Api-Key": api_key,
            "X-Api-Request-Id": str(uuid.uuid4()),
        }
        payload: dict[str, object] = {
            "speaker_id": speaker_id,
            "audio": {
                "data": base64.b64encode(audio_bytes).decode("ascii"),
                "format": audio_format,
            },
            "language": language,
        }
        if custom_speaker_id:
            payload["custom_speaker_id"] = custom_speaker_id
        if extra_params:
            payload["extra_params"] = dict(extra_params)

        timeout = httpx.Timeout(connect=30.0, read=120.0, write=120.0, pool=30.0)
        try:
            async with RetryingAsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ChannelError.from_transport(
                exc,
                stage="create",
                channel=_CHANNEL_NAME,
                code="DOUBAO_VOICE_CLONE_NETWORK_ERROR",
            ) from exc

        if resp.status_code != 200:
            _raise_tts_http_error(resp.status_code, resp.text)

        try:
            parsed: object = resp.json()
        except ValueError as exc:
            raise ChannelError(
                f"[DoubaoTTS3] 音色注册响应不是有效 JSON: {exc}",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=_CHANNEL_NAME,
            ) from exc
        root = _as_str_dict(parsed)
        if root is None:
            raise ChannelError(
                "[DoubaoTTS3] 音色注册响应格式异常",
                kind=FailureKind.PROVIDER_FAULT,
                phase=Phase.AMBIGUOUS,
                channel=_CHANNEL_NAME,
            )
        return root


__all__ = [
    "DOUBAO_TTS3_MIME_BY_FORMAT",
    "DoubaoTts3Result",
    "DoubaoTts3API",
]
