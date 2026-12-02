"""RH_ComfyUI.rh_agent.pack_tools — 批量 AIGC 媒体打包工具与代理接线测试。"""

from __future__ import annotations

import io
import re
import base64
import asyncio
import zipfile
from pathlib import Path

import pytest
from pydantic_ai import RunContext
from pydantic_ai.usage import RunUsage
from pydantic_ai.models.test import TestModel

from RH_ComfyUI.rh_agent import pack_tools
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import _TOOL_REGISTRY
from gsuid_core.ai_core.agent_node import get_node
from gsuid_core.utils.resource_manager import RM
from gsuid_core.ai_core.planning.models import AIAgentArtifact
from gsuid_core.ai_core.planning.runtime import PlanRunContext, bind_plan_context, reset_plan_context

_FIL_ID_RE = re.compile(r"fil_[0-9a-f]{16}")


def _make_run_ctx() -> RunContext[ToolContext]:
    return RunContext(deps=ToolContext(ev=None, bot=None), model=TestModel(), usage=RunUsage())


def _read_zip_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path, "r") as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _decode_rm_zip(fil_id: str) -> tuple[str, dict[str, bytes]]:
    raw = RM.peek(fil_id)
    assert isinstance(raw, str)
    assert "|" in raw
    filename, payload = raw.split("|", 1)
    assert not payload.startswith("base64://")
    zip_bytes = base64.b64decode(payload)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        return filename, {name: zf.read(name) for name in zf.namelist()}


def test_rh_aigc_agent_registers_pack_tool_without_legacy_file_ops() -> None:
    node = get_node("rh_aigc_agent")
    assert node is not None
    assert "rh_pack_media_zip" in node.tool_names
    for removed in ("pack_to_zip", "move_file", "copy_file"):
        assert removed not in node.tool_names

    tool_entry = _TOOL_REGISTRY["common"]["rh_pack_media_zip"]
    assert tool_entry.hide_from_main is True
    assert tool_entry.code_callable is False


def test_pack_mixed_resources_and_workspace_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"png-body"
    mp3_bytes = b"ID3" + b"mp3-body"
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"jpg-body"
    res_bytes = b"RIFF1234WEBP" + b"webp-body"

    img_id = RM.register(png_bytes)
    aud_id = RM.register_audio(mp3_bytes)
    fil_in_id = RM.register_file(f"nested/photo.jpg|{base64.b64encode(jpg_bytes).decode('ascii')}")
    assert fil_in_id is not None

    src_art_path = tmp_path / "upstream" / "frame.webp"
    src_art_path.parent.mkdir(parents=True, exist_ok=True)
    src_art_path.write_bytes(res_bytes)
    fake_in_art = AIAgentArtifact(
        id="res_test00000001",
        root_task_id="root_test_1",
        task_id="task_test_1",
        mime="image/webp",
        payload_path=str(src_art_path),
    )

    async def _fake_get_by_id(cls: type[AIAgentArtifact], res_id: str) -> AIAgentArtifact | None:
        return fake_in_art if res_id == fake_in_art.id else None

    persisted: list[Path] = []

    async def _fake_put_artifact(
        payload: str = "",
        summary: str = "",
        mime: str = "",
        artifact_kind: str = "output",
        plan_ctx: PlanRunContext | None = None,
        file_path: Path | None = None,
    ) -> AIAgentArtifact | None:
        assert file_path is not None
        assert mime == "application/zip"
        persisted.append(file_path)
        return AIAgentArtifact(
            id=f"res_zip0000000{len(persisted)}",
            root_task_id=plan_ctx.root_task_id if plan_ctx else "root_test_1",
            task_id=plan_ctx.task_id if plan_ctx else "task_test_1",
            mime=mime,
            payload_path=str(file_path),
        )

    monkeypatch.setattr(AIAgentArtifact, "get_by_id", classmethod(_fake_get_by_id))
    monkeypatch.setattr("gsuid_core.ai_core.planning.workspace.put_artifact", _fake_put_artifact)

    ws_dir = tmp_path / "ws"
    token = bind_plan_context(
        PlanRunContext(
            task_id="task_test_1",
            root_task_id="root_test_1",
            artifact_workspace=ws_dir,
            owner_user_id="100000001",
            scope_key="group_1",
        )
    )
    try:
        ctx = _make_run_ctx()
        result = asyncio.run(
            pack_tools.rh_pack_media_zip(
                ctx,
                resource_ids=[img_id, aud_id, fil_in_id, fake_in_art.id],
                archive_name="../../demo|pack.zip",
            )
        )
        assert "✅ 已打包 4 个媒体文件（共 1 卷）" in result
        assert "句柄: res_zip00000001" in result
        assert not _FIL_ID_RE.findall(result)

        assert len(persisted) == 1
        assert persisted[0].name == "demo_pack.zip"
        assert persisted[0].is_file()
        assert _read_zip_members(persisted[0]) == {
            f"01_{img_id}.png": png_bytes,
            f"02_{aud_id}.mp3": mp3_bytes,
            "photo.jpg": jpg_bytes,
            "frame.webp": res_bytes,
        }

        # 同名再次打包不得覆盖已有工作区压缩包
        result_second = asyncio.run(
            pack_tools.rh_pack_media_zip(ctx, resource_ids=f'["{img_id}", "{img_id}"]', archive_name="demo_pack.zip")
        )
        assert "✅ 已打包 1 个媒体文件（共 1 卷）" in result_second
        assert "句柄: res_zip00000002" in result_second
        assert not _FIL_ID_RE.findall(result_second)
        assert len(persisted) == 2
        assert persisted[1].name == "demo_pack_2.zip"
        assert persisted[0].is_file() and persisted[1].is_file()
    finally:
        reset_plan_context(token)


def test_pack_without_workspace_falls_back_to_fil() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"plain-png"
    img_id = RM.register(png_bytes)

    result = asyncio.run(
        pack_tools.rh_pack_media_zip(_make_run_ctx(), resource_ids=[img_id], archive_name="fallback.zip")
    )

    assert "✅ 已打包 1 个媒体文件（共 1 卷）" in result
    assert "artifact=" not in result
    matched = list(dict.fromkeys(_FIL_ID_RE.findall(result)))
    assert len(matched) == 1
    filename, members = _decode_rm_zip(matched[0])
    assert filename == "fallback.zip"
    assert members == {f"01_{img_id}.png": png_bytes}


def test_pack_auto_split_volumes_and_limits() -> None:
    entries = [
        pack_tools._MediaEntry("01.png", bytes([1]) * 400),
        pack_tools._MediaEntry("02.png", bytes([2]) * 400),
        pack_tools._MediaEntry("03.png", bytes([3]) * 400),
        pack_tools._MediaEntry("too_big.png", bytes([4]) * 900),
    ]
    volumes, skipped = pack_tools._pack_entries_into_volumes(
        entries,
        "batch",
        max_volume_bytes=750,
        max_volumes=3,
    )
    assert [v.filename for v in volumes] == ["batch_part1.zip", "batch_part2.zip", "batch_part3.zip"]
    assert [v.item_count for v in volumes] == [1, 1, 1]
    assert len(skipped) == 1 and "too_big.png" in skipped[0]

    overflow_entries = [pack_tools._MediaEntry(f"{i:02d}.png", bytes([i]) * 400) for i in range(1, 6)]
    overflow_vols, overflow_skipped = pack_tools._pack_entries_into_volumes(
        overflow_entries,
        "many",
        max_volume_bytes=750,
        max_volumes=3,
    )
    assert len(overflow_vols) == 3
    assert len(overflow_skipped) == 1 and "剩余 2 个文件" in overflow_skipped[0]


def test_pack_rejects_invalid_and_cross_tree_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_run_ctx()
    assert "未提供有效的资源 ID" in asyncio.run(pack_tools.rh_pack_media_zip(ctx, resource_ids="  "))
    assert "仅支持" in asyncio.run(pack_tools.rh_pack_media_zip(ctx, resource_ids=["txt_12345"]))

    secret_file = tmp_path / "secret.png"
    secret_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"other-user")
    foreign_art = AIAgentArtifact(
        id="res_foreign00001",
        root_task_id="root_other_9",
        task_id="task_other_9",
        mime="image/png",
        payload_path=str(secret_file),
    )

    async def _fake_get_by_id(cls: type[AIAgentArtifact], res_id: str) -> AIAgentArtifact | None:
        return foreign_art if res_id == foreign_art.id else None

    async def _deny_access(**kwargs: object) -> bool:
        return False

    monkeypatch.setattr(AIAgentArtifact, "get_by_id", classmethod(_fake_get_by_id))
    monkeypatch.setattr("gsuid_core.ai_core.planning.kanban_tools._artifact_access_allowed", _deny_access)

    denied = asyncio.run(pack_tools.rh_pack_media_zip(ctx, resource_ids=[foreign_art.id]))
    assert "无权读取跨任务树产物" in denied
