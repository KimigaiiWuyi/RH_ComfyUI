"""翻唱（cover）分类与 RH AI翻唱（rh_voice_cover）完整离线回归测试。"""

from __future__ import annotations

import base64
import asyncio

import pytest
from pydantic_ai import RunContext
from pydantic_ai.usage import RunUsage
from pydantic_ai.models.test import TestModel

from RH_ComfyUI.api import _build_request
from gsuid_core.models import Event
from RH_ComfyUI.models import discover_builtin_models
from RH_ComfyUI.rh_models.api import get_models_by_task, build_model_catalog
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import _TOOL_REGISTRY
from RH_ComfyUI.core.base.errors import ValidationError
from RH_ComfyUI.utils.core.types import MediaRef, MediaKind
from RH_ComfyUI.models.cover.defs import ALL_MODELS, RhVoiceCoverDef
from gsuid_core.ai_core.agent_node import get_node, match_capability_node
from RH_ComfyUI.utils.core.request import (
    TASK_MIME_MAP,
    TASK_OUTPUT_MAP,
    TASK_DISPLAY_NAME,
    CATALOG_GROUP_DISPLAY,
    TaskType,
    OutputType,
    GenerationResult,
    GenerationRequest,
)
from RH_ComfyUI.core.routing.registry import model_registry
from gsuid_core.utils.resource_manager import RM
from RH_ComfyUI.utils.backends.rh_app.config import RH_APP_OPTIONS, RH_APP_VOICE_COVER
from RH_ComfyUI.utils.backends.rh_app.executor import RHAppAdapter, _guess_audio_upload_name


class _FakeUploadAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, str]] = []

    async def upload_file(self, file_data: bytes, filename: str = "input.png") -> str:
        self.calls.append((file_data, filename))
        return f"uploaded-{len(self.calls)}-{filename}"


def test_cover_modality_metadata_and_display() -> None:
    assert TaskType.COVER.value == "cover"
    assert TASK_OUTPUT_MAP[TaskType.COVER] == OutputType.AUDIO
    assert TASK_MIME_MAP[TaskType.COVER] == "audio/mpeg"
    assert TASK_DISPLAY_NAME[TaskType.COVER] == "翻唱"
    assert CATALOG_GROUP_DISPLAY["cover"] == "翻唱"


def test_rh_voice_cover_node_def_and_mappings() -> None:
    assert RhVoiceCoverDef in ALL_MODELS
    assert RH_APP_VOICE_COVER in RH_APP_OPTIONS

    node = RhVoiceCoverDef.node_def()
    assert node.name == "rh_voice_cover"
    assert node.display_name == "RH AI翻唱"
    assert node.task_type == TaskType.COVER
    assert node.backend == "rh_app"
    assert node.workflow_file == "2132385327657603074"
    assert node.mode == "declarative"
    assert node.capabilities.mode == "async_poll"
    assert "source_audio" in node.inputs
    assert "reference_audio" in node.inputs
    assert node.inputs["source_audio"].required is True
    assert node.inputs["reference_audio"].required is True

    by_source = {m["source"]: m for m in node.mappings}
    song = by_source["source_audio"]
    voice = by_source["reference_audio"]
    assert song["target"] == "2.audio"
    assert "type" in song and song["type"] == "upload_audio"
    assert "description" in song and song["description"] == "audio"
    assert voice["target"] == "3.audio"
    assert "type" in voice and voice["type"] == "upload_audio"
    assert "description" in voice and voice["description"] == "audio"


def test_rh_voice_cover_rh_app_cancel_flags() -> None:
    model = RhVoiceCoverDef()
    assert model.supports_cancel is False
    assert model.supports_remote_cancel is False
    assert model.point_range() == (model.point_cost, model.point_cost)


def test_rh_voice_cover_builds_node_info_list_with_song_and_dry_vocal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = RHAppAdapter()
    api = _FakeUploadAPI()
    monkeypatch.setattr(adapter, "api", api)
    node = RhVoiceCoverDef.node_def()

    song_bytes = b"ID3fake-original-song-mp3"
    voice_bytes = b"RIFFfake-character-dry-vocal-wav"
    req = GenerationRequest(
        task_type=TaskType.COVER,
        prompt="",
        source_audio=song_bytes,
        reference_audio=voice_bytes,
    )

    info = asyncio.run(adapter._build_node_info_list(req, node))
    assert info == [
        {
            "nodeId": "2",
            "fieldName": "audio",
            "fieldValue": "uploaded-1-input.mp3",
            "description": "audio",
        },
        {
            "nodeId": "3",
            "fieldName": "audio",
            "fieldValue": "uploaded-2-input.wav",
            "description": "audio",
        },
    ]
    assert api.calls == [
        (song_bytes, "input.mp3"),
        (voice_bytes, "input.wav"),
    ]


def test_guess_audio_upload_name_supports_flac() -> None:
    assert _guess_audio_upload_name(b"fLaC....") == "input.flac"


def test_cover_validation_and_normalization_from_direct_and_audio_refs() -> None:
    model = RhVoiceCoverDef()
    song = b"ID3song"
    voice = b"RIFFvoice"

    # 缺少任一路音频均拒绝
    with pytest.raises(ValidationError, match="原曲音频"):
        model.validate(GenerationRequest(task_type=TaskType.COVER, reference_audio=voice))
    with pytest.raises(ValidationError, match="角色干声"):
        model.validate(GenerationRequest(task_type=TaskType.COVER, source_audio=song))

    # 顺序 audio_refs 兼容：[原曲, 干声]，且 validate 无副作用
    req_pos = GenerationRequest(
        task_type=TaskType.COVER,
        audio_refs=[
            MediaRef(kind=MediaKind.AUDIO, data=song),
            MediaRef(kind=MediaKind.AUDIO, data=voice),
        ],
    )
    model.validate(req_pos)
    assert req_pos.source_audio is None
    assert req_pos.reference_audio is None
    normalized = model.normalize(req_pos)
    assert normalized.source_audio == song
    assert normalized.reference_audio == voice

    # 带 role 标记且顺序反转时按 role 正确配对
    req_role = GenerationRequest(
        task_type=TaskType.COVER,
        audio_refs=[
            MediaRef(kind=MediaKind.AUDIO, data=voice, role="reference_audio"),
            MediaRef(kind=MediaKind.AUDIO, data=song, role="source_audio"),
        ],
    )
    model.validate(req_role)
    normalized_role = model.normalize(req_role)
    assert normalized_role.source_audio == song
    assert normalized_role.reference_audio == voice


def test_api_build_request_decodes_source_audio_and_reference_audio() -> None:
    song_raw = b"ID3original"
    voice_raw = b"RIFFvocal"
    req = asyncio.run(
        _build_request(
            task_type="cover",
            prompt="",
            kwargs={
                "source_audio": {"data_base64": base64.b64encode(song_raw).decode("ascii")},
                "reference_audio": {"data_base64": base64.b64encode(voice_raw).decode("ascii")},
            },
        )
    )
    assert req.task_type == TaskType.COVER
    assert req.source_audio == song_raw
    assert req.reference_audio == voice_raw


def test_catalog_exposes_cover_group_and_chinese_aliases() -> None:
    from RH_ComfyUI.utils.backends import init_backends

    init_backends()
    discover_builtin_models()
    try:
        full = asyncio.run(build_model_catalog(include_unavailable=True))
        assert "cover" in full["task_types"]
        assert full["task_display"]["cover"] == "翻唱"

        for query in ("cover", "翻唱", "AI翻唱", "音色翻唱", "音乐翻唱", "唱歌"):
            filtered = asyncio.run(get_models_by_task(query, include_unavailable=True))
            names = [m["name"] for m in filtered["models"]]
            assert names == ["rh_voice_cover"], f"query={query} -> {names}"
            assert filtered["models"][0]["catalog_group"] == "cover"
            assert filtered["models"][0]["task_type"] == "cover"
            assert filtered["models"][0]["supports_cancel"] is False
            assert filtered["models"][0]["supports_remote_cancel"] is False
    finally:
        model_registry.clear()


def test_aigc_agent_wires_generate_cover_and_disambiguates_from_indextts25() -> None:
    from RH_ComfyUI.rh_agent import (
        RH_AIGC_AGENT_PROMPT,
        register_rh_aigc_agent,
        build_rh_aigc_agent_prompt,
    )

    discover_builtin_models()
    try:
        register_rh_aigc_agent()
        node = get_node("rh_aigc_agent")
        assert node is not None
        assert "generate_cover" in node.tool_names
        for kw in ("翻唱", "AI翻唱", "音乐翻唱", "音色翻唱", "AI唱歌", "唱歌"):
            assert kw in node.match_keywords, f"missing keyword: {kw}"

        matched = match_capability_node("帮我用这个干声做一首AI翻唱，让角色唱歌")
        assert matched == "rh_aigc_agent"

        tool_entry = _TOOL_REGISTRY["common"]["generate_cover"]
        assert tool_entry.hide_from_main is True
        assert tool_entry.code_callable is False

        full_prompt = build_rh_aigc_agent_prompt()
        assert "generate_cover" in RH_AIGC_AGENT_PROMPT
        assert "rh_voice_cover" in full_prompt
        assert "IndexTTS2.5" in full_prompt
        assert "AI 翻唱" in full_prompt
    finally:
        model_registry.clear()


def test_generate_cover_tool_dispatches_cover_task_not_speech(monkeypatch: pytest.MonkeyPatch) -> None:
    import RH_ComfyUI.rh_agent.cover_tools as cover_tools

    song_bytes = b"ID3song-payload"
    voice_bytes = b"RIFFvoice-payload"
    out_bytes = b"ID3covered-output"

    song_id = RM.register_audio(song_bytes)
    voice_id = RM.register_audio(voice_bytes)

    captured: list[GenerationRequest] = []

    async def _fake_dispatch(req: GenerationRequest, ctx: object) -> GenerationResult:
        captured.append(req)
        return GenerationResult(
            output_type=OutputType.AUDIO,
            data=out_bytes,
            mime_type="audio/mpeg",
            model_used="RH AI翻唱",
            pipeline_used="rh_voice_cover",
            cost_points=10,
        )

    monkeypatch.setattr(cover_tools, "dispatch", _fake_dispatch)

    ev = Event(bot_id="qq", bot_self_id="bot1", msg_id="m1", user_type="group", user_id="u1", group_id="g1")
    ctx = RunContext(deps=ToolContext(ev=ev, bot=None), model=TestModel(), usage=RunUsage())

    reply = asyncio.run(
        cover_tools.generate_cover(
            ctx,
            song_audio_id=song_id,
            voice_audio_id=voice_id,
        )
    )

    assert len(captured) == 1
    req = captured[0]
    assert req.task_type == TaskType.COVER
    assert req.source_audio == song_bytes
    assert req.reference_audio == voice_bytes
    assert "AI 翻唱完成" in reply
    assert "aud_" in reply
