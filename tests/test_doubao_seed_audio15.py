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


def test_normalize_strips_video_image_mentions_and_parses_flat_dubbing_fields() -> None:
    model = DoubaoSeedAudio15Def()

    # 调用方 @ 视频引用产生的 [@参考视频1] 在 dubbing 模式下应被剥离为空 prompt
    dub_mention = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="[@参考视频1]",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={
            "task_mode": "dubbing",
            "target_language": "en",
            "custom_subtitle_url": "https://example.com/en.srt",
            "speech_rate": 0,
            "loudness_rate": 0,
            "pitch_rate": 0,
        },
    )
    normed = model.normalize(dub_mention)
    assert normed.prompt == ""
    mode, body = asyncio.run(build_seed_audio_payload(normed))
    assert mode == "dubbing"
    assert body["dubbing_config"] == {
        "target_language": "en",
        "custom_subtitle": {"format": "srt", "url": "https://example.com/en.srt"},
    }

    # 多行文本 glossaries 语法与逗号分隔多 voice_id
    dub_gloss = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={
            "task_mode": "dubbing",
            "target_language": "ja",
            "glossaries": "火山方舟=ModelArk\n豆包\n火山引擎 -> Volcengine",
        },
    )
    _, body_g = asyncio.run(build_seed_audio_payload(dub_gloss))
    assert body_g["dubbing_config"] == {
        "target_language": "ja",
        "glossaries": [
            {"source": "火山方舟", "target": "ModelArk"},
            {"source": "豆包"},
            {"source": "火山引擎", "target": "Volcengine"},
        ],
    }

    multi_voice = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="角色A和角色B对话",
        voice_id="zh_female_vv_uranus_bigtts, file-v-12345",
        params={"dialogue_enhancement": "off"},
    )
    mode_v, body_v = asyncio.run(build_seed_audio_payload(multi_voice))
    assert mode_v == "reference"
    v_content = body_v["content"]
    assert isinstance(v_content, list)
    assert v_content[1] == {
        "type": "audio_url",
        "audio_url": {"url": "speaker://zh_female_vv_uranus_bigtts"},
        "role": "reference_audio",
    }
    assert v_content[2] == {
        "type": "audio_url",
        "audio_url": {"url": "file://file-v-12345"},
        "role": "reference_audio",
    }

    # 分轨带默认 0 语速与空字符串翻配字段不误报
    sep_zero = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="分成两轨",
        audio_refs=[audio_ref(url="https://example.com/song.wav")],
        params={
            "task_mode": "separate",
            "speech_rate": 0,
            "target_language": "",
            "dialogue_enhancement": "off",
            "custom_subtitle_url": "",
            "glossaries": "",
        },
    )
    mode_s, body_s = asyncio.run(build_seed_audio_payload(sep_zero))
    assert mode_s == "separate"
    s_content = body_s["content"]
    assert isinstance(s_content, list)
    assert s_content[1]["role"] == "separate_audio"


def test_settle_model_cost_from_stored_params_for_seed_audio_modes() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.billing.settle import settle_model_cost
    from RH_ComfyUI.core.routing.registry import model_registry

    init_backends()
    discover_builtin_models()
    try:
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={"params": {"task_mode": "separate"}},
            )
            == 35
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={"params": {"task_mode": "dubbing", "target_language": "en"}},
            )
            == 400
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "prompt": "给视频配音",
                    "video_refs": [{"url": "https://example.com/v.mp4", "role": "reference"}],
                    "params": {"task_mode": "reference"},
                },
            )
            == 600
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "prompt": "按画面配音",
                    "ordered_content": [{"type": "video", "media": {"url": "https://example.com/v.mp4"}}],
                    "params": {"task_mode": "reference"},
                },
            )
            == 600
        )
    finally:
        model_registry.clear()


def test_separate_rejects_multiple_ordered_audios_and_long_glossary_term() -> None:
    from RH_ComfyUI.utils.core.types import ContentItem, ContentItemType

    req_multi_sep = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="分离人声",
        ordered_content=[
            ContentItem(type=ContentItemType.AUDIO, media=audio_ref(url="https://example.com/a1.wav")),
            ContentItem(type=ContentItemType.AUDIO, media=audio_ref(url="https://example.com/a2.wav")),
        ],
        params={"task_mode": "separate"},
    )
    with pytest.raises(ValidationError, match="1 段待分轨音频"):
        validate_seed_audio_request(req_multi_sep)

    req_long_gloss = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/v.mp4")],
        params={"task_mode": "dubbing", "target_language": "en", "glossaries": "a" * 51},
    )
    with pytest.raises(ValidationError, match="50"):
        validate_seed_audio_request(req_long_gloss)


def test_media_publish_error_uses_caller_channel_and_register_voice_checks_root_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from RH_ComfyUI.core.media_host import MediaPublishError
    from RH_ComfyUI.utils.backends.ark_audio.config import ArkAudioCredentials

    async def _fail_materialize(_data: bytes, _mime: str) -> str:
        raise MediaPublishError("upload failed")

    monkeypatch.setattr("RH_ComfyUI.utils.mappers.seed_audio.materialize", _fail_materialize)
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="给视频配音",
        video_refs=[video_ref(data=b"mp4-bytes")],
        params={"task_mode": "reference"},
    )
    with pytest.raises(ChannelError) as exc_pub:
        asyncio.run(build_seed_audio_payload(req, channel="custom_audio_channel", log_prefix="[CustomAudio]"))
    assert exc_pub.value.channel == "custom_audio_channel"

    class _ErrClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _ErrClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def post(self, *args: object, **kwargs: object) -> httpx.Response:
            return httpx.Response(200, json={"error": {"code": "InvalidAudio", "message": "音频时长过短"}})

    monkeypatch.setattr("RH_ComfyUI.utils.backends.ark_audio.api.RetryingAsyncClient", _ErrClient)
    monkeypatch.setattr(
        "RH_ComfyUI.utils.backends.ark_audio.api.ark_audio_credentials",
        lambda: ArkAudioCredentials(enabled=True, api_key="k", base_url="https://ark.example/api/v3"),
    )
    api = ArkAudioAPI()
    with pytest.raises(ChannelError) as exc_reg:
        asyncio.run(api.register_voice(b"RIFF_SHORT"))
    assert exc_reg.value.code == "InvalidAudio"
    assert "音频时长过短" in (exc_reg.value.user_message or "")


def test_glossary_preserves_colon_and_leading_bracket_hotwords() -> None:
    req = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={
            "task_mode": "dubbing",
            "target_language": "en",
            "glossaries": '[注] 术语\n"引号"=译法\n{var}=变量\nRe:Zero\n10:30\n火山方舟 => ModelArk',
        },
    )
    _, body = asyncio.run(build_seed_audio_payload(req))
    assert body["dubbing_config"] == {
        "target_language": "en",
        "glossaries": [
            {"source": "[注] 术语"},
            {"source": '"引号"', "target": "译法"},
            {"source": "{var}", "target": "变量"},
            {"source": "Re:Zero"},
            {"source": "10:30"},
            {"source": "火山方舟", "target": "ModelArk"},
        ],
    }

    # 分隔符右侧为空应显式报错,不静默降级为热词
    req_empty_tgt = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={"task_mode": "dubbing", "target_language": "en", "glossaries": "火山方舟="},
    )
    with pytest.raises(ValidationError, match="缺少目标词"):
        validate_seed_audio_request(req_empty_tgt)

    # 畸形 JSON 数组仍报错
    req_bad_json = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/in.mp4")],
        params={"task_mode": "dubbing", "target_language": "en", "glossaries": '[{"source":'},
    )
    with pytest.raises(ValidationError, match="JSON"):
        validate_seed_audio_request(req_bad_json)


def test_voice_uri_not_corrupted_and_empty_dubbing_defaults_consistent() -> None:
    # data: URI 与带逗号的 HTTP URL 不应被 _split_voice_tokens 拆坏
    req_data = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="按参考音色朗读",
        voice_id="data:audio/wav;base64,UklGRkQ=",
        params={"speaker_ids": ["https://cdn.example/v.wav?a=1,2;b=3"]},
    )
    mode, body = asyncio.run(build_seed_audio_payload(req_data))
    assert mode == "reference"
    content = body["content"]
    assert isinstance(content, list)
    audio_urls = [
        c["audio_url"]["url"] for c in content if isinstance(c, dict) and "type" in c and c["type"] == "audio_url"
    ]
    assert audio_urls == [
        "data:audio/wav;base64,UklGRkQ=",
        "https://cdn.example/v.wav?a=1,2;b=3",
    ]

    # glossaries="[]" 与 dubbing_config={"dialogue_enhancement": "off"} 在校验与计费侧均不触发翻配误判
    req_auto = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="海浪声",
        params={"glossaries": "[]", "dubbing_config": {"dialogue_enhancement": "off"}},
    )
    assert resolve_seed_audio_task_mode(req_auto) == "text_to_audio"
    assert validate_seed_audio_request(req_auto) == "text_to_audio"

    req_sep = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="分离人声",
        audio_refs=[audio_ref(url="https://example.com/mix.wav")],
        params={"task_mode": "separate", "glossaries": "[]", "dubbing_config": {"dialogue_enhancement": "off"}},
    )
    assert validate_seed_audio_request(req_sep) == "separate"


def test_mention_normalize_sentence_grammar_and_estimate_consistency() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.rh_models.api import estimate_model_points
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.routing.registry import model_registry

    model = DoubaoSeedAudio15Def()
    # 句中提及转自然指代,首尾附着剥离,纯提及清空
    r_mid = model.normalize(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="给 [@参考视频1] 配上海浪声",
            video_refs=[video_ref(url="https://example.com/v.mp4")],
        )
    )
    assert r_mid.prompt == "给 该视频 配上海浪声"

    r_lead = model.normalize(
        GenerationRequest(
            task_type=TaskType.SPEECH,
            prompt="[@参考视频1] 按画面配音",
            video_refs=[video_ref(url="https://example.com/v.mp4")],
        )
    )
    assert r_lead.prompt == "按画面配音"

    # estimate 与 dispatch 对纯 "[@参考视频1]" + auto 模式判定一致(均为 dubbing 400/min)
    init_backends()
    discover_builtin_models()
    try:
        est = asyncio.run(
            estimate_model_points(
                ARK_AUDIO_MODEL_NAME,
                prompt="[@参考视频1]",
                num_video_refs=1,
                input_video_duration=60.0,
                task_mode="auto",
            )
        )
        assert est["point_cost"] == 400
    finally:
        model_registry.clear()


def test_settle_payload_preserves_seedance_video_refs_and_handles_raw_seed_audio_refs() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.billing.settle import settle_model_cost, request_from_settle_payload
    from RH_ComfyUI.core.routing.registry import model_registry
    from RH_ComfyUI.utils.mappers.seedance_billing import resolve_input_video_duration

    init_backends()
    discover_builtin_models()
    try:
        # 1. Seedance: data_base64 无 url 不崩溃且在 duration=-1 时按有输入视频费率(720p: 42 元/M vs 无输入 70 元/M)
        pts_b64 = settle_model_cost(
            "seedance2.5",
            {"total_tokens": 100_000},
            params={"resolution": "720p", "duration": -1, "video_refs": [{"data_base64": "AAAA"}]},
        )
        assert pts_b64 == 420

        # 2. Seedance: 纯 URL 字符串列表不被丢弃,仍按有输入视频费率结算
        pts_str = settle_model_cost(
            "seedance2.5",
            {"total_tokens": 100_000},
            params={"resolution": "720p", "duration": -1, "video_refs": ["https://example.com/v.mp4"]},
        )
        assert pts_str == 420

        # 3. Seedance: dict["duration"] 保留,不退回默认 5s
        req_dur = request_from_settle_payload(
            {"resolution": "720p", "video_refs": [{"url": "https://example.com/v.mp4", "duration": 12}]},
            model="seedance2.5",
        )
        assert resolve_input_video_duration(req_dur.video_refs) == 12.0

        # 4. Seed-Audio: 原始 dict(无 url 含 role)与纯 URL 字符串以及 video_url ordered_content 均正确计费
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={"video_refs": [{"data_base64": "AAAA", "role": "dubbing_video"}]},
            )
            == 400
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={"prompt": "给视频配音", "video_refs": ["https://example.com/v.mp4"]},
            )
            == 600
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "prompt": "按画面配音",
                    "ordered_content": [{"type": "video_url", "media": {"url": "https://example.com/v.mp4"}}],
                },
            )
            == 600
        )
        # 5. audio_refs 非空时,ordered_content 中的视频仍按模态提取(不漏计 600/min),且支持 ContentItemType 枚举
        from RH_ComfyUI.utils.core.types import ContentItemType

        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "prompt": "按画面与参考音色配音",
                    "audio_refs": [{"url": "https://example.com/a.wav"}],
                    "ordered_content": [{"type": ContentItemType.VIDEO, "media": {"url": "https://example.com/v.mp4"}}],
                },
            )
            == 600
        )
        # 6. audio_payload 提交的分轨请求按 35/min 结算;Ark wire content[] 视频项按 600/min 结算
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={"prompt": "分轨", "audio_payload": b"RIFF"},
            )
            == 35
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "prompt": "按画面配音",
                    "content": [
                        {
                            "type": "video_url",
                            "video_url": {"url": "https://example.com/v.mp4"},
                            "role": "reference_video",
                        }
                    ],
                },
            )
            == 600
        )
    finally:
        model_registry.clear()


def test_settle_real_wire_body_and_content_item_roles_preserve_mediaref_contract() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.utils.core.types import MediaRef, ContentItem, ContentItemType
    from RH_ComfyUI.core.billing.settle import settle_model_cost, request_from_settle_payload
    from RH_ComfyUI.core.routing.registry import model_registry

    init_backends()
    discover_builtin_models()
    try:
        # 真实 Ark wire 体无顶层 prompt / task_mode,靠 content[].text 与 reference_video 命中 600/min
        _, wire_tv2a = asyncio.run(
            build_seed_audio_payload(
                GenerationRequest(
                    task_type=TaskType.SPEECH,
                    prompt="按画面配音",
                    video_refs=[video_ref(url="https://example.com/v.mp4")],
                )
            )
        )
        assert "prompt" not in wire_tv2a
        assert settle_model_cost(ARK_AUDIO_MODEL_NAME, {"duration_ms": 60_000}, params=wire_tv2a) == 600

        # 仅含 reference_video role(即使无文本项)也判定为 reference 600/min,不误降为 dubbing 400/min
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "content": [
                        {
                            "type": "video_url",
                            "video_url": {"url": "https://example.com/v.mp4"},
                            "role": "reference_video",
                        }
                    ]
                },
            )
            == 600
        )

        # 真实分轨与翻配 wire 体均准确命中单价
        _, wire_sep = asyncio.run(
            build_seed_audio_payload(
                GenerationRequest(
                    task_type=TaskType.SPEECH,
                    prompt="分离人声",
                    source_audio=b"RIFF\x00\x00\x00\x00WAVE",
                    params={"task_mode": "separate"},
                )
            )
        )
        assert settle_model_cost(ARK_AUDIO_MODEL_NAME, {"duration_ms": 60_000}, params=wire_sep) == 35

        _, wire_dub = asyncio.run(
            build_seed_audio_payload(
                GenerationRequest(
                    task_type=TaskType.SPEECH,
                    prompt="",
                    video_refs=[video_ref(url="https://example.com/v.mp4")],
                    params={"task_mode": "dubbing", "target_language": "en"},
                )
            )
        )
        assert settle_model_cost(ARK_AUDIO_MODEL_NAME, {"duration_ms": 60_000}, params=wire_dub) == 400

        # ContentItem 实例必须被正确提取且保留 ContentItem.role,同时输出强类型 MediaRef
        req_ci_dub = request_from_settle_payload(
            {
                "ordered_content": [
                    ContentItem(
                        type=ContentItemType.VIDEO,
                        media=video_ref(url="https://example.com/v.mp4"),
                        role="dubbing_video",
                    )
                ]
            },
            model=ARK_AUDIO_MODEL_NAME,
        )
        assert len(req_ci_dub.video_refs) == 1
        assert isinstance(req_ci_dub.video_refs[0], MediaRef)
        assert req_ci_dub.video_refs[0].role == "dubbing_video"
        assert settle_model_cost(ARK_AUDIO_MODEL_NAME, {"duration_ms": 60_000}, request=req_ci_dub) == 400

        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "ordered_content": [
                        ContentItem(
                            type=ContentItemType.AUDIO,
                            media=audio_ref(url="https://example.com/s.wav"),
                            role="separate_audio",
                        )
                    ]
                },
            )
            == 35
        )
        assert (
            settle_model_cost(
                ARK_AUDIO_MODEL_NAME,
                {"duration_ms": 60_000},
                params={
                    "ordered_content": [
                        ContentItem(type=ContentItemType.TEXT, text="给画面配乐"),
                        ContentItem(
                            type=ContentItemType.VIDEO,
                            media=video_ref(url="https://example.com/v.mp4"),
                            role="reference_video",
                        ),
                    ]
                },
            )
            == 600
        )

        # dict video_refs 还原为强类型 MediaRef 并保留 duration_seconds
        req_dur = request_from_settle_payload(
            {"video_refs": [{"url": "https://example.com/v.mp4", "duration": 12}]},
            model="seedance2.5",
        )
        assert len(req_dur.video_refs) == 1
        assert isinstance(req_dur.video_refs[0], MediaRef)
        assert req_dur.video_refs[0].duration_seconds == 12.0
    finally:
        model_registry.clear()


def test_mention_edges_voice_multi_uri_and_dubbing_consistency() -> None:
    model = DoubaoSeedAudio15Def()

    # 紧贴实词保留指代避免残句;首尾独立附着(含多提及/首部顿逗)干净剥离
    cases = [
        ("配乐参考[@参考视频1]", "配乐参考该视频"),
        ("[@参考视频1]的配乐", "该视频的配乐"),
        ("[@参考视频1] [@参考图片1] 按画面配音", "按画面配音"),
        ("按画面配音 [@参考视频1] [@参考图片1]", "按画面配音"),
        ("[@参考视频1]，按画面配音", "按画面配音"),
    ]
    for raw_prompt, expected in cases:
        req = model.normalize(GenerationRequest(task_type=TaskType.SPEECH, prompt=raw_prompt))
        assert req.prompt == expected

    # 单行多 HTTP URL 与混合 speaker:// + data: URI 均准确拆分不损坏
    req_multi_uri = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="多人对话",
        voice_id=(
            "https://a.example/1.wav?x=1,2, https://b.example/2.wav\nspeaker://spk_a, data:audio/wav;base64,UklGRkQ="
        ),
    )
    _, body_uri = asyncio.run(build_seed_audio_payload(req_multi_uri))
    content = body_uri["content"]
    assert isinstance(content, list)
    urls = [c["audio_url"]["url"] for c in content if isinstance(c, dict) and "type" in c and c["type"] == "audio_url"]
    assert urls == [
        "https://a.example/1.wav?x=1,2",
        "https://b.example/2.wav",
        "speaker://spk_a",
        "data:audio/wav;base64,UklGRkQ=",
    ]

    # glossaries="[ ]" 视为空;顶层 dialogue_enhancement="high" 与嵌套口径一致;大小写归一化
    req_spaced_empty = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="海浪声",
        params={"glossaries": "[ ]"},
    )
    assert resolve_seed_audio_task_mode(req_spaced_empty) == "text_to_audio"
    assert validate_seed_audio_request(req_spaced_empty) == "text_to_audio"

    req_flat_enh = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="",
        video_refs=[video_ref(url="https://example.com/v.mp4")],
        params={"target_language": "en", "dialogue_enhancement": "HIGH"},
    )
    assert resolve_seed_audio_task_mode(req_flat_enh) == "dubbing"
    _, body_enh = asyncio.run(build_seed_audio_payload(req_flat_enh))
    assert body_enh["dubbing_config"] == {"target_language": "en", "dialogue_enhancement": "high"}

    req_top_enh_only = GenerationRequest(
        task_type=TaskType.SPEECH,
        prompt="海浪声",
        params={"dialogue_enhancement": "high"},
    )
    assert resolve_seed_audio_task_mode(req_top_enh_only) == "dubbing"
