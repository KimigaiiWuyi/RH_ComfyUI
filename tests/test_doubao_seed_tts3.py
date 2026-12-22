"""Doubao-Seed-TTS-3.0:混合情绪风格、多语种方言、JSONL 流式拼接与字符计费。"""

from __future__ import annotations

import json
import base64
import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest

from RH_ComfyUI.models.bridge import AdapterChannel
from RH_ComfyUI.rh_models.api import estimate_model_points
from RH_ComfyUI.core.base.errors import ChannelError, ValidationError
from RH_ComfyUI.core.base.emotion import EmotionStyle
from RH_ComfyUI.models.speech.defs import DoubaoSeedTts3Def
from RH_ComfyUI.core.schema.request import TaskType, GenerationRequest
from RH_ComfyUI.core.channels.failure import FailureKind
from RH_ComfyUI.rh_config.service_config import SERVICE_CONFIG_DEFAULT
from RH_ComfyUI.utils.mappers.doubao_tts3 import (
    doubao_tts3_mapper,
    build_doubao_tts3_payload,
)
from gsuid_core.utils.plugins_config.models import GsListStrConfig
from RH_ComfyUI.utils.backends.doubao_tts.api import DoubaoTts3API, DoubaoTts3Result
from RH_ComfyUI.utils.backends.doubao_tts.config import (
    DOUBAO_TTS3_MODEL_NAME,
    DOUBAO_TTS_MODEL_OPTIONS,
    DoubaoTtsCredentials,
)
from RH_ComfyUI.utils.backends.doubao_tts.voices import DOUBAO_TTS3_DEFAULT_VOICE
from RH_ComfyUI.utils.mappers.doubao_tts3_billing import (
    DOUBAO_TTS3_POINTS_PER_10K_CHARS,
    doubao_tts3_weighted_chars,
    estimate_doubao_tts3_points,
)


def test_doubao_tts_config_defaults() -> None:
    item = SERVICE_CONFIG_DEFAULT["Doubao_TTS_Enabled_Models"]
    assert isinstance(item, GsListStrConfig)
    assert item.options == list(DOUBAO_TTS_MODEL_OPTIONS)
    assert DOUBAO_TTS3_MODEL_NAME in item.data


def test_model_capabilities_and_point_range() -> None:
    model = DoubaoSeedTts3Def()
    assert model.name == DOUBAO_TTS3_MODEL_NAME
    assert model.node.backend == "doubao_tts"
    assert model.emotion_style is EmotionStyle.HYBRID
    assert model.supports_voice_clone is False
    assert model.supports_mood is True
    assert model.supports_ssml is True
    assert model.supports_subtitles is True
    assert model.allow_empty_prompt is True
    assert model.max_text_length == 10000
    assert model.point_range() == (1, 300)


def test_hybrid_emotion_style_expands_markers_and_preserves_mood() -> None:
    """基类 EmotionStyle.HYBRID:行内展开 <<EMO>> 块,同时保留 mood 给 instructions。"""
    model = DoubaoSeedTts3Def()
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="<<EMO: 开心>> 今天真顺利！<<AEFF: 笑声>> 还有[字面括号]保留。",
        mood="温柔自然，语速舒缓",
    )
    out = model.normalize(req)
    assert out.prompt == "[happy] 今天真顺利！[laughs] 还有[字面括号]保留。"
    assert out.mood == "温柔自然，语速舒缓"


def test_validation_rules_for_doubao_tts3() -> None:
    model = DoubaoSeedTts3Def()

    # text 与 ssml 互斥且至少提供一个
    with pytest.raises(ValidationError, match="必须提供"):
        model.validate(GenerationRequest(task_type=TaskType.SPEECH, prompt=""))

    with pytest.raises(ValidationError, match="互斥"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.SPEECH,
                prompt="你好",
                params={"ssml": "<speak>你好</speak>"},
            )
        )

    # 仅传 ssml 允许 prompt 为空
    model.validate(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="",
            params={"ssml": "<speak>你好</speak>"},
        )
    )

    # 参考音频禁止自动克隆(避免误扣 138 元/音色槽位费)
    with pytest.raises(ValidationError, match="不支持参考音频克隆"):
        model.validate(GenerationRequest(task_type=TaskType.SPEECH, prompt="你好", reference_audio=b"RIFF....WAVE"))

    # ogg_opus 采样率固定 48000
    with pytest.raises(ValidationError, match="48000"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.SPEECH,
                prompt="你好",
                params={"output_format": "ogg_opus", "sample_rate": 24000},
            )
        )

    # mp3 @ 8000Hz 仅支持 64000 bps
    with pytest.raises(ValidationError, match="64000"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.SPEECH,
                prompt="你好",
                params={"output_format": "mp3", "sample_rate": 8000, "bit_rate": 160000},
            )
        )

    # pcm 不允许传 bit_rate
    with pytest.raises(ValidationError, match="bit_rate"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.SPEECH,
                prompt="你好",
                params={"output_format": "pcm", "bit_rate": 64000},
            )
        )

    # 音高 / 音量 / 尾静音边界
    with pytest.raises(ValidationError, match="pitch"):
        model.validate(GenerationRequest(task_type=TaskType.SPEECH, prompt="你好", params={"pitch": 20}))
    with pytest.raises(ValidationError, match="volume"):
        model.validate(GenerationRequest(task_type=TaskType.SPEECH, prompt="你好", params={"volume": 3.0}))
    with pytest.raises(ValidationError, match="silence_duration"):
        model.validate(GenerationRequest(task_type=TaskType.SPEECH, prompt="你好", params={"silence_duration": 50000}))


def test_payload_builder_supports_all_unique_tts3_features() -> None:
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="[happy] 巴适得板！[laughs]",
        voice_id="CustomVoice_01",  # 允许账号已有自定义复刻音色 ID
        mood="四川话风格，语气俏皮",
        speed=1.2,
        watermark=True,
        params={
            "language_code": "zh-CN-x-sichuan",
            "volume": 1.5,
            "pitch": 2,
            "instructions": ["节奏轻快"],
            "fidelity_boost": False,
            "similarity_boost": True,
            "dialect_boost": True,
            "output_format": "mp3",
            "sample_rate": 44100,
            "bit_rate": 160000,
            "enable_subtitle": True,
            "pronunciation_dictionary": {"tone": ["北京/(bei3)(jing1)", "omg/oh my god"]},
            "session_id": "sess-uuid-1",
            "text_normalization": True,
            "enable_markdown_filter": True,
            "enable_inline_tag": True,
            "max_length_to_filter_parenthesis": 20,
            "silence_duration": 500,
        },
    )
    voice_id, body = build_doubao_tts3_payload(req)
    assert voice_id == "CustomVoice_01"
    assert body["model_id"] == DOUBAO_TTS3_MODEL_NAME
    assert body["text"] == "[happy] 巴适得板！[laughs]"
    assert body["language_code"] == "zh-CN-x-sichuan"
    assert body["output_format"] == {"format": "mp3", "sample_rate": 44100, "bit_rate": 160000}
    assert body["voice_settings"] == {
        "speed": 1.2,
        "volume": 1.5,
        "pitch": 2,
        "instructions": ["四川话风格，语气俏皮", "节奏轻快"],
        "fidelity_boost": False,
        "similarity_boost": True,
        "dialect_boost": True,
    }
    assert body["enable_subtitle"] is True
    assert body["pronunciation_dictionary"] == {"tone": ["北京/(bei3)(jing1)", "omg/oh my god"]}
    assert body["session_id"] == "sess-uuid-1"
    assert body["watermark"] == {"aigc_watermark": True}
    assert body["enable_markdown_filter"] is True
    assert body["max_length_to_filter_parenthesis"] == 20
    assert body["silence_duration"] == 500

    # 省略 voice_id 回落官方默认 3.0 音色
    default_voice, pcm_body = build_doubao_tts3_payload(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="默认音色",
            params={"output_format": "pcm"},
        )
    )
    assert default_voice == DOUBAO_TTS3_DEFAULT_VOICE
    assert pcm_body["output_format"] == {"format": "pcm", "sample_rate": 24000}


def test_pricing_alignment_with_official_hanzi_rule() -> None:
    """官方后付费 1.5 元/万字符 = 150 积分/万字符;1 汉字算 2 字符,SSML 标签计费。"""
    assert DOUBAO_TTS3_POINTS_PER_10K_CHARS == 150
    assert doubao_tts3_weighted_chars("你好") == 4
    assert doubao_tts3_weighted_chars("中A文123") == 8
    assert doubao_tts3_weighted_chars("[happy]你好") == 11  # 7 ASCII + 2*2 Hanzi

    assert estimate_doubao_tts3_points("") == 1
    assert estimate_doubao_tts3_points("你" * 500) == 15  # 1000 chars → 15 pts (¥0.15)
    assert estimate_doubao_tts3_points("你" * 5000) == 150  # 10000 chars → 150 pts (¥1.50)
    assert estimate_doubao_tts3_points("你" * 10000) == 300  # 20000 chars → 300 pts (¥3.00)
    assert estimate_doubao_tts3_points("a" * 10000) == 150  # 10000 ASCII → 150 pts (¥1.50)

    # SSML 标签按正常字符计费
    ssml = "<speak>" + ("你" * 5000) + "</speak>"
    assert estimate_doubao_tts3_points("", ssml=ssml) == 151  # 10015 chars → ceil(150.225) = 151


def test_jsonl_streaming_synthesis_and_error_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "RH_ComfyUI.utils.backends.doubao_tts.api.doubao_tts_credentials",
        lambda: DoubaoTtsCredentials(enabled=True, api_key="test-key", base_url="https://voice.example.com"),
    )

    lines = [
        json.dumps({"event": "ready", "session_id": "sess-99"}),
        json.dumps({"event": "audio", "audio": base64.b64encode(b"PART1-").decode("ascii")}),
        json.dumps(
            {
                "event": "alignment",
                "text": "你好",
                "words": [{"word": "你", "startTime": 0.0, "endTime": 0.2}],
                "phonemes": [],
            }
        ),
        json.dumps({"event": "audio", "audio": base64.b64encode(b"PART2").decode("ascii")}),
        json.dumps({"event": "final", "is_final": True, "reason": "TTS_STREAM_FINAL_REASON_CLOSED"}),
    ]
    stream_body = ("\n".join(lines) + "\n").encode("utf-8")

    class _FakeStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield stream_body[:40]
            yield stream_body[40:]

    captured_url: list[str] = []
    captured_headers: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_url.append(str(request.url))
        captured_headers.append(dict(request.headers))
        return httpx.Response(200, stream=_FakeStream(), headers={"content-type": "text/plain; charset=utf-8"})

    real_client = httpx.AsyncClient

    def _patched_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr("RH_ComfyUI.utils.backends.doubao_tts.api.httpx.AsyncClient", _patched_client)

    api = DoubaoTts3API()
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="你好",
        params={"enable_subtitle": True},
    )
    out = asyncio.run(doubao_tts3_mapper(req, api))
    assert out.data == b"PART1-PART2"
    assert out.mime_type == "audio/mpeg"
    assert out.metadata["session_id"] == "sess-99"
    assert "subtitles_json" in out.outputs
    assert json.loads(out.outputs["subtitles_json"].decode("utf-8"))[0]["text"] == "你好"
    assert captured_url[0].endswith(f"/api/v3/text-to-speech/{DOUBAO_TTS3_DEFAULT_VOICE}/streaming")
    assert captured_headers[0]["x-api-key"] == "test-key"

    # 测试 JSONL error 事件归类(rate_limit_error → RATE_LIMITED)
    err_line = json.dumps(
        {
            "event": "error",
            "error": {
                "type": "rate_limit_error",
                "code": "rate_limit_exceeded",
                "message": "too fast",
                "param": None,
                "request_id": "req-1",
            },
        }
    ).encode("utf-8")

    def _err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, content=err_line)

    monkeypatch.setattr(
        "RH_ComfyUI.utils.backends.doubao_tts.api.httpx.AsyncClient",
        lambda *a, **kw: real_client(transport=httpx.MockTransport(_err_handler)),
    )
    with pytest.raises(ChannelError) as exc_info:
        asyncio.run(doubao_tts3_mapper(req, api))
    assert exc_info.value.kind is FailureKind.RATE_LIMITED


def test_estimate_endpoint_supports_doubao_tts3_prompt() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.routing.registry import model_registry

    init_backends()
    discover_builtin_models()
    try:
        r_short = asyncio.run(estimate_model_points(DOUBAO_TTS3_MODEL_NAME, prompt="你好"))
        r_long = asyncio.run(estimate_model_points(DOUBAO_TTS3_MODEL_NAME, prompt="你" * 5000))
        assert r_short["point_cost"] == 1
        assert r_long["point_cost"] == 150
        assert r_long["point_range"] == {"min": 1, "max": 300}
    finally:
        model_registry.clear()


def test_adapter_channel_enable_gate_for_doubao_tts(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = AdapterChannel("doubao_tts", model_name=DOUBAO_TTS3_MODEL_NAME)
    monkeypatch.setattr("RH_ComfyUI.utils.backends.enabled_list.is_vendor_enabled", lambda key: True)
    monkeypatch.setattr("RH_ComfyUI.utils.backends.enabled_list.is_model_enabled", lambda key, name: True)
    assert ch._enable_gate() is None

    monkeypatch.setattr("RH_ComfyUI.utils.backends.enabled_list.is_model_enabled", lambda key, name: False)
    reason = ch._enable_gate()
    assert reason is not None and "未启用" in reason


def test_mapper_with_stub_api() -> None:
    class _StubApi(DoubaoTts3API):
        async def synthesize(self, voice_id: str, body: dict[str, object]) -> DoubaoTts3Result:
            return DoubaoTts3Result(
                audio=b"OGG-DATA",
                mime_type="audio/ogg",
                output_format="ogg_opus",
                session_id="s-1",
                usage={"audio_bytes": 8},
                raw={"voice_id": voice_id},
            )

    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="测试 ogg",
        params={"output_format": "ogg_opus", "sample_rate": 48000},
    )
    out = asyncio.run(doubao_tts3_mapper(req, _StubApi()))
    assert out.data == b"OGG-DATA"
    assert out.mime_type == "audio/ogg"
