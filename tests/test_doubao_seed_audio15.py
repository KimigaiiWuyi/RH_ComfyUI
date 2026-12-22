"""Doubao-Seed-Audio-1.5:多模态音频生成、音频分轨、视频翻配、精准计费与结算。"""

from __future__ import annotations

import asyncio

import pytest

from RH_ComfyUI.models.bridge import AdapterChannel
from RH_ComfyUI.rh_models.api import estimate_model_points
from RH_ComfyUI.core.media_host import media_host_registry, set_media_publisher
from RH_ComfyUI.core.base.errors import ChannelError, ValidationError
from RH_ComfyUI.core.schema.types import MediaRef, MediaKind, audio_ref, video_ref
from RH_ComfyUI.models.speech.defs import DoubaoSeedAudio15Def
from RH_ComfyUI.core.schema.request import TaskType, GenerationRequest
from RH_ComfyUI.core.channels.failure import FailureKind
from RH_ComfyUI.rh_config.service_config import SERVICE_CONFIG_DEFAULT
from RH_ComfyUI.utils.mappers.seed_audio import (
    seed_audio_mapper,
    build_seed_audio_payload,
    validate_seed_audio_request,
)
from gsuid_core.utils.plugins_config.models import GsListStrConfig
from RH_ComfyUI.utils.backends.ark_audio.api import (
    ArkAudioAPI,
    ArkAudioTrack,
    ArkAudioResult,
    ArkSubtitleAsset,
)
from RH_ComfyUI.utils.backends.ark_audio.config import ARK_AUDIO_MODEL_NAME, ARK_AUDIO_UPSTREAM_MODEL
from RH_ComfyUI.utils.mappers.seed_audio_billing import (
    SEED_AUDIO_TEXT_POINTS_PER_MIN,
    SEED_AUDIO_DUBBING_POINTS_PER_MIN,
    SEED_AUDIO_SEPARATE_POINTS_PER_MIN,
    SEED_AUDIO_REF_VIDEO_POINTS_PER_MIN,
    points_for_duration_ms,
    settle_seed_audio_points,
    estimate_seed_audio_points,
    resolve_seed_audio_task_mode,
)


@pytest.fixture(autouse=True)
def _clean_media_host():
    media_host_registry.clear()
    yield
    media_host_registry.clear()


def test_ark_config_includes_seed_audio_15() -> None:
    item = SERVICE_CONFIG_DEFAULT["Seedance_Enabled_Models"]
    assert isinstance(item, GsListStrConfig)
    assert ARK_AUDIO_MODEL_NAME in item.options
    assert ARK_AUDIO_MODEL_NAME in item.data


def test_model_multimodal_capabilities_and_point_range() -> None:
    model = DoubaoSeedAudio15Def()
    assert model.name == ARK_AUDIO_MODEL_NAME
    assert model.node.backend == "ark_audio"
    assert model.node.backend_model == ARK_AUDIO_UPSTREAM_MODEL
    assert model.supports_voice_clone is True
    assert model.supports_image_ref is True
    assert model.max_image_refs == 1
    assert model.supports_video_ref is True
    assert model.max_video_refs == 1
    assert model.max_audio_refs == 6
    assert model.supports_audio_separation is True
    assert model.supports_video_dubbing is True
    assert model.supports_subtitles is True
    assert model.allow_empty_prompt is True
    assert model.audio_mention_template == "@音频{index}"
    assert model.point_range() == (1, 6 * SEED_AUDIO_REF_VIDEO_POINTS_PER_MIN)
    assert model.point_range() == (1, 3600)


def test_base_normalize_rewrites_audio_mentions_and_preserves_multi_refs() -> None:
    """基类 audio_mention_template 把 [@参考音频N] 改写为 @音频N 且不折叠 audio_refs。"""
    model = DoubaoSeedAudio15Def()
    a1 = audio_ref(data=b"RIFF....WAVEa1", mime_type="audio/wav")
    a2 = audio_ref(data=b"RIFF....WAVEa2", mime_type="audio/wav")
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="旁白绑定 [@参考音频1]，角色乙绑定 [@参考音频2]：你好",
        audio_refs=[a1, a2],
    )
    out = model.normalize(req)
    assert out.prompt == "旁白绑定 @音频1，角色乙绑定 @音频2：你好"
    assert len(out.audio_refs) == 2
    assert out.reference_audio is None
    # 幂等性
    out2 = model.normalize(out)
    assert out2.prompt == out.prompt
    assert len(out2.audio_refs) == 2


def test_task_mode_inference_and_cross_field_validation() -> None:
    model = DoubaoSeedAudio15Def()

    # 1. 文生音频
    t2a = GenerationRequest(task_type=TaskType.SPEECH, prompt="广告旁白：欢迎体验")
    assert resolve_seed_audio_task_mode(t2a) == "text_to_audio"
    model.validate(t2a)

    # 2. 多模态参考(图片不能与音频或视频同传)
    img_only = GenerationRequest(task_type=TaskType.SPEECH, prompt="根据人物声音朗读", images=[b"\x89PNG\r\n\x1a\n123"])
    assert resolve_seed_audio_task_mode(img_only) == "reference"
    model.validate(img_only)

    img_and_audio = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="冲突组合",
        images=[b"\x89PNG\r\n\x1a\n123"],
        audio_refs=[audio_ref(url="https://example.com/a.wav")],
    )
    with pytest.raises(ValidationError, match="不能与参考音频或参考视频同时传入"):
        model.validate(img_and_audio)

    # 3. 超过 6 段参考音频(含 voice_id)
    too_many = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="超限",
        audio_refs=[audio_ref(url=f"https://example.com/{i}.wav") for i in range(6)],
        voice_id="zh_female_vv_uranus_bigtts",
    )
    with pytest.raises(ValidationError, match="最多 6 段"):
        model.validate(too_many)

    # 4. ogg_opus 仅支持 48000 Hz
    bad_ogg = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="测试",
        params={"output_format": "ogg_opus", "sample_rate": 44100},
    )
    with pytest.raises(ValidationError, match="48000"):
        model.validate(bad_ogg)

    # 5. 音频分轨:不允许 prosody 调整与 include
    sep_ok = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="拆分为人声、BGM、音效三轨",
        source_audio=b"RIFF....WAVEdata",
    )
    assert resolve_seed_audio_task_mode(sep_ok) == "separate"
    model.validate(sep_ok)

    sep_bad_speed = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="分轨",
        source_audio=b"RIFF....WAVEdata",
        params={"speech_rate": 20},
    )
    with pytest.raises(ValidationError, match="音频分轨任务不支持调整"):
        model.validate(sep_bad_speed)

    # 6. 视频翻配:禁止 prompt,必填 30 语种,custom_subtitle 与 glossaries 互斥
    dub_ok = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={"target_language": "fr", "dialogue_enhancement": "medium"},
    )
    assert resolve_seed_audio_task_mode(dub_ok) == "dubbing"
    model.validate(dub_ok)

    dub_with_prompt = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="不应填写提示词",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={"task_mode": "dubbing", "target_language": "en"},
    )
    with pytest.raises(ValidationError, match="不支持输入提示词"):
        model.validate(dub_with_prompt)

    dub_conflict = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={
            "target_language": "en",
            "custom_subtitle": {"format": "srt", "url": "https://example.com/t.srt"},
            "glossaries": [{"source": "火山方舟", "target": "ModelArk"}],
        },
    )
    with pytest.raises(ValidationError, match="互斥"):
        model.validate(dub_conflict)

    # 7. 视频参考输出成品视频时不允许调整语速
    tv2a_bad_rate = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="配音",
        video_refs=[video_ref(url="https://example.com/ref.mp4")],
        params={"include": ["video_url"], "speech_rate": 10},
    )
    with pytest.raises(ValidationError, match="video_url"):
        validate_seed_audio_request(tv2a_bad_rate)


def test_payload_builders_for_all_four_modes() -> None:
    # 1. TAV2A + speaker:// + file:// + media_publisher 外链化视频
    async def _fake_publish(data: bytes, mime: str) -> str:
        return f"https://cdn.example.com/published.{mime.split('/')[-1]}"

    set_media_publisher(_fake_publish)

    tav2a = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="旁白绑定 @音频1",
        video_refs=[MediaRef(kind=MediaKind.VIDEO, data=b"\x00\x00\x00\x18ftypmp42")],
        audio_refs=[audio_ref(url="https://example.com/ref.wav")],
        voice_id="zh_female_vv_uranus_bigtts",
        params={
            "speaker_ids": ["file-v-20260825114827-6zgrb"],
            "include": ["video_url", "subtitles.srt"],
            "loudness_rate": 10,
            "pitch_rate": -2,
        },
        watermark=True,
    )
    mode, body = asyncio.run(build_seed_audio_payload(tav2a))
    assert mode == "reference"
    assert body["model"] == ARK_AUDIO_UPSTREAM_MODEL
    assert body["watermark"] is True
    assert body["include"] == ["video_url", "subtitles.srt"]
    content = body["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "旁白绑定 @音频1"}
    assert content[1] == {
        "type": "video_url",
        "video_url": {"url": "https://cdn.example.com/published.mp4"},
        "role": "reference_video",
    }
    assert content[2] == {
        "type": "audio_url",
        "audio_url": {"url": "https://example.com/ref.wav"},
        "role": "reference_audio",
    }
    assert content[3] == {
        "type": "audio_url",
        "audio_url": {"url": "speaker://zh_female_vv_uranus_bigtts"},
        "role": "reference_audio",
    }
    assert content[4] == {
        "type": "audio_url",
        "audio_url": {"url": "file://file-v-20260825114827-6zgrb"},
        "role": "reference_audio",
    }
    audio_cfg = body["audio_config"]
    assert isinstance(audio_cfg, dict)
    assert "speech_rate" not in audio_cfg
    assert audio_cfg["loudness_rate"] == 10
    assert audio_cfg["pitch_rate"] == -2

    # 2. 音频分轨:audio_config 仅保留 sample_rate
    sep = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="分成三轨",
        source_audio=b"RIFF\x00\x00\x00\x00WAVEfmt ",
    )
    mode_sep, body_sep = asyncio.run(build_seed_audio_payload(sep))
    assert mode_sep == "separate"
    assert body_sep["audio_config"] == {"sample_rate": 44100}
    sep_content = body_sep["content"]
    assert isinstance(sep_content, list)
    assert sep_content[1]["role"] == "separate_audio"

    # 3. 视频翻配:无文本项,含 dubbing_config
    dub = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="tos://my-bucket/video.mp4")],
        params={
            "target_language": "ja",
            "dialogue_enhancement": "high",
            "glossaries": [{"source": "火山方舟", "target": "ModelArk"}, {"source": "豆包"}],
            "include": ["video_url", "subtitles.srt", "subtitles_source.srt"],
        },
    )
    mode_dub, body_dub = asyncio.run(build_seed_audio_payload(dub))
    assert mode_dub == "dubbing"
    assert body_dub["audio_config"] == {"sample_rate": 44100}
    assert body_dub["content"] == [
        {"type": "video_url", "video_url": {"url": "tos://my-bucket/video.mp4"}, "role": "dubbing_video"}
    ]
    assert body_dub["dubbing_config"] == {
        "target_language": "ja",
        "dialogue_enhancement": "high",
        "glossaries": [{"source": "火山方舟", "target": "ModelArk"}, {"source": "豆包"}],
    }


def test_video_bytes_without_publisher_raises_clear_error() -> None:
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[MediaRef(kind=MediaKind.VIDEO, data=b"\x00\x00\x00\x18ftypmp42")],
        params={"target_language": "en"},
    )
    with pytest.raises(ValidationError, match="不支持 Base64"):
        asyncio.run(build_seed_audio_payload(req))


def test_pricing_alignment_and_settlement_with_official_rates() -> None:
    """严格对齐火山方舟官方刊例价(1 元 = 100 积分,按 usage.duration_ms 精确折算)。"""
    # 文生音频: 1.00 元/分钟 = 100 积分/分钟;90s = 150 积分(不做整分钟取整)
    assert points_for_duration_ms(90_000, SEED_AUDIO_TEXT_POINTS_PER_MIN) == 150
    assert points_for_duration_ms(25_080, SEED_AUDIO_TEXT_POINTS_PER_MIN) == 42

    # 含视频多模态参考(TAV2A): 6.00 元/分钟 = 600 积分/分钟;18s = 180 积分
    assert points_for_duration_ms(18_000, SEED_AUDIO_REF_VIDEO_POINTS_PER_MIN) == 180

    # 视频翻配: 4.00 元/分钟 = 400 积分/分钟;18.08s = ceil(120.533) = 121 积分
    assert points_for_duration_ms(18_080, SEED_AUDIO_DUBBING_POINTS_PER_MIN) == 121

    # 音频分轨: 0.35 元/分钟 = 35 积分/分钟;3 轨累计 90.12s = ceil(52.57) = 53 积分
    assert points_for_duration_ms(90_120, SEED_AUDIO_SEPARATE_POINTS_PER_MIN) == 53

    # settle 只认 duration_ms,忽略 final_duration_ms(倍速不影响计费时长)
    t2a = GenerationRequest(task_type=TaskType.SPEECH, prompt="测试倍速计费", params={"speech_rate": 100})
    assert settle_seed_audio_points(t2a, {"duration_ms": 60_000, "final_duration_ms": 30_000}) == 100
    assert settle_seed_audio_points(t2a, {}) is None

    tav2a = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="配音",
        video_refs=[video_ref(url="https://example.com/v.mp4")],
    )
    assert settle_seed_audio_points(tav2a, {"usage": {"duration_ms": 18_000}}) == 180

    dub = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/v.mp4")],
        params={"target_language": "fr"},
    )
    assert settle_seed_audio_points(dub, {"duration_ms": 18_080}) == 121

    sep = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="分轨",
        source_audio=b"RIFF....WAVE",
    )
    assert settle_seed_audio_points(sep, {"duration_ms": 90_120}) == 53

    # 预扣估算:不同任务单价与时长正确拉开差距
    est_t2a = estimate_seed_audio_points(
        GenerationRequest(task_type=TaskType.SPEECH, prompt="测试", params={"duration": 60})
    )
    est_tav = estimate_seed_audio_points(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="配音",
            video_refs=[video_ref(url="https://example.com/v.mp4")],
            params={"input_video_duration": 60.0},
        )
    )
    est_dub = estimate_seed_audio_points(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="",
            video_refs=[video_ref(url="https://example.com/v.mp4")],
            params={"target_language": "fr", "input_video_duration": 60.0},
        )
    )
    est_sep = estimate_seed_audio_points(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="分轨",
            source_audio=b"RIFF....WAVE",
            params={"input_audio_duration": 60.0, "track_count": 3},
        )
    )
    assert est_t2a == 100
    assert est_tav == 600
    assert est_dub == 400
    assert est_sep == 105  # 3 tracks × 60s × 35 pts/min


def test_mapper_unpacks_tracks_video_and_subtitles() -> None:
    class _StubArkAudioAPI(ArkAudioAPI):
        def __init__(self) -> None:
            self.last_body: dict[str, object] = {}

        async def generate(self, body: dict[str, object]) -> ArkAudioResult:
            self.last_body = body
            return ArkAudioResult(
                audio=b"WAV-SPEAKER",
                mime_type="audio/wav",
                output_format="wav",
                tracks=[
                    ArkAudioTrack(
                        data=b"WAV-SPEAKER", url="https://cdn/s.wav", track_type="speaker", description="人声"
                    ),
                    ArkAudioTrack(data=b"WAV-BGM", url="https://cdn/b.wav", track_type="bgm", description="背景音乐"),
                ],
                video=b"MP4-DUBBED",
                video_url="https://cdn/out.mp4",
                subtitles=[
                    ArkSubtitleAsset(
                        format="srt", url="https://cdn/t.srt", data=b"1\n00:00:00,000 --> 00:00:02,000\nHi\n"
                    ),
                    ArkSubtitleAsset(
                        format="srt",
                        url="https://cdn/s.srt",
                        data="1\n00:00:00,000 --> 00:00:02,000\n你好\n".encode("utf-8"),
                        is_source=True,
                    ),
                ],
                usage={"duration_ms": 18_000, "final_duration_ms": 18_000},
                raw={"id": "cg-123"},
                request_id="cg-123",
                model=ARK_AUDIO_UPSTREAM_MODEL,
            )

    api = _StubArkAudioAPI()
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={"target_language": "en", "include": ["video_url", "subtitles.srt", "subtitles_source.srt"]},
    )
    out = asyncio.run(seed_audio_mapper(req, api))
    assert out.data == b"WAV-SPEAKER"
    assert out.mime_type == "audio/wav"
    assert out.outputs["track_0_speaker"] == b"WAV-SPEAKER"
    assert out.outputs["track_1_bgm"] == b"WAV-BGM"
    assert out.outputs["video"] == b"MP4-DUBBED"
    assert out.outputs["subtitles_srt"].startswith(b"1\n")
    assert out.outputs["subtitles_source_srt"].startswith(b"1\n")
    assert out.usage["duration_ms"] == 18_000
    assert out.metadata["duration_seconds"] == 18.0
    assert out.metadata["task_mode"] == "dubbing"


def test_estimate_endpoint_supports_seed_audio_15_modes() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.routing.registry import model_registry

    init_backends()
    discover_builtin_models()
    try:
        r_t2a = asyncio.run(estimate_model_points(ARK_AUDIO_MODEL_NAME, task_mode="text_to_audio", duration=60))
        r_dub = asyncio.run(
            estimate_model_points(
                ARK_AUDIO_MODEL_NAME, task_mode="dubbing", num_video_refs=1, input_video_duration=60.0
            )
        )
        r_tav = asyncio.run(
            estimate_model_points(
                ARK_AUDIO_MODEL_NAME, task_mode="reference", num_video_refs=1, input_video_duration=60.0
            )
        )
        r_sep = asyncio.run(
            estimate_model_points(
                ARK_AUDIO_MODEL_NAME,
                task_mode="separate",
                num_audio_refs=1,
                input_audio_duration=60.0,
                track_count=3,
            )
        )
        assert r_t2a["point_cost"] == 100
        assert r_dub["point_cost"] == 400
        assert r_tav["point_cost"] == 600
        assert r_sep["point_cost"] == 105
    finally:
        model_registry.clear()


def test_adapter_channel_enable_gate_for_ark_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = AdapterChannel("ark_audio", model_name=ARK_AUDIO_MODEL_NAME)
    monkeypatch.setattr("RH_ComfyUI.utils.backends.enabled_list.is_vendor_enabled", lambda key: True)
    monkeypatch.setattr("RH_ComfyUI.utils.backends.enabled_list.is_model_enabled", lambda key, name: True)
    assert ch._enable_gate() is None

    monkeypatch.setattr("RH_ComfyUI.utils.backends.enabled_list.is_vendor_enabled", lambda key: False)
    reason = ch._enable_gate()
    assert reason is not None and "未启用" in reason


def test_http_error_classification_on_ark_audio() -> None:
    import httpx

    from RH_ComfyUI.utils.backends.ark_audio.api import _raise_http_error

    resp_429 = httpx.Response(429, json={"error": {"code": "RateLimitExceeded", "message": "too many requests"}})
    with pytest.raises(ChannelError) as exc_info:
        _raise_http_error(resp_429)
    assert exc_info.value.kind is FailureKind.RATE_LIMITED

    resp_safety = httpx.Response(
        400,
        json={"error": {"code": "SensitiveContentDetected", "message": "may contain sensitive information"}},
    )
    with pytest.raises(ChannelError) as exc_info2:
        _raise_http_error(resp_safety)
    assert exc_info2.value.kind is FailureKind.INVALID_REQUEST
