"""RH_ComfyUI AIGC 批量媒体打包工具。

将生成产出的 RM 资源 ID（img_/aud_/vid_/fil_）或 Kanban 产物（res_）打包为 zip，
超 10MB 自动分卷。真实 Kanban 任务内以工作区产物（res_）为主交付句柄，
无法登记 artifact 时降级为 RM 文件句柄（fil_）。
"""

from __future__ import annotations

import io
import re
import zlib
import base64
import asyncio
import zipfile
from typing import NamedTuple
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.utils.resource_manager import RM, MAX_FILE_BYTES
from gsuid_core.utils.image.image_tools import change_ev_image_to_bytes

# 预留 zip 目录头开销，保证每卷严格低于 RM 的 MAX_FILE_BYTES（10MB）
_ZIP_VOLUME_OVERHEAD_BYTES = 64 * 1024
_MAX_VOLUME_BYTES = MAX_FILE_BYTES - _ZIP_VOLUME_OVERHEAD_BYTES
_MAX_ITEMS_PER_CALL = 50
# 对齐 send_message_by_ai(file_ids=...) 单次最多 3 个文件的上限
_MAX_VOLUMES = 3
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+")


class _MediaEntry(NamedTuple):
    filename: str
    data: bytes


class _ZipVolume(NamedTuple):
    filename: str
    data: bytes
    item_count: int


class _PersistedVolume(NamedTuple):
    artifact_id: str
    filename: str
    preferred_for_delivery: bool


def _detect_extension(data: bytes, rid: str) -> str:
    """按文件头魔数推断扩展名，未命中时按资源前缀回退。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith(b"fLaC"):
        return ".flac"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ".mp3"
    if rid.startswith("img_"):
        return ".png"
    if rid.startswith("aud_"):
        return ".mp3"
    if rid.startswith("vid_"):
        return ".mp4"
    return ".bin"


def _sanitize_archive_stem(raw_name: str) -> str:
    """清洗压缩包基础名，杜绝路径穿越与适配器 `|` 分隔符冲突。"""
    base = Path((raw_name or "").replace("\\", "/")).name
    if base.lower().endswith(".zip"):
        base = base[:-4]
    cleaned = _SAFE_STEM_RE.sub("_", base).strip("._-")
    return (cleaned or "aigc_outputs")[:64]


def _sanitize_member_name(raw_name: str, fallback: str) -> str:
    base = Path((raw_name or "").replace("\\", "/")).name.replace("|", "_").strip()
    if not base or base in (".", ".."):
        return fallback
    return base[:96]


def _normalize_resource_ids(raw: list[str] | str) -> list[str]:
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        for part in re.split(r"[\s,，;；]+", item.strip()):
            rid = part.strip("`'\"()[]")
            if rid and rid not in seen:
                seen.add(rid)
                out.append(rid)
    return out


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


async def _load_rm_file_entry(rid: str, index: int) -> tuple[_MediaEntry | None, str]:
    try:
        raw = await RM.apeek(rid)
    except ValueError:
        return None, f"{rid}: 文件资源不存在或已过期"
    if not isinstance(raw, str) or "|" not in raw:
        return None, f"{rid}: 文件资源格式不支持打包"
    raw_name, payload = raw.split("|", 1)
    try:
        data = await change_ev_image_to_bytes(payload)
    except ValueError as exc:
        return None, f"{rid}: 解码失败 ({exc})"
    if not data:
        return None, f"{rid}: 文件内容为空"
    fallback = f"{index:02d}_{rid}{_detect_extension(data, rid)}"
    return _MediaEntry(_sanitize_member_name(raw_name, fallback), data), ""


async def _load_artifact_entry(
    rid: str,
    index: int,
    *,
    ctx: RunContext[ToolContext],
) -> tuple[_MediaEntry | None, str]:
    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.ai_core.planning.runtime import get_plan_context
    from gsuid_core.ai_core.planning.kanban_tools import _artifact_access_allowed

    art = await AIAgentArtifact.get_by_id(rid)
    if art is None:
        return None, f"{rid}: 产物不存在或已过期"
    if not await _artifact_access_allowed(art=art, plan_ctx=get_plan_context(), ctx=ctx):
        return None, f"{rid}: 无权读取跨任务树产物"
    if art.payload_path:
        path = Path(art.payload_path)
        if not await asyncio.to_thread(path.is_file):
            return None, f"{rid}: 产物落盘文件不存在"
        try:
            file_size = (await asyncio.to_thread(path.stat)).st_size
            if file_size > _MAX_VOLUME_BYTES:
                return None, f"{rid}: 单文件 {_format_size(file_size)} 超过单卷上限"
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            return None, f"{rid}: 读取落盘产物失败 ({exc})"
        fallback = f"{index:02d}_{rid}{_detect_extension(data, rid)}"
        return _MediaEntry(_sanitize_member_name(path.name, fallback), data), ""
    if art.payload_inline:
        data = art.payload_inline.encode("utf-8")
        ext = ".md" if "markdown" in (art.mime or "").lower() else ".txt"
        return _MediaEntry(f"{index:02d}_{rid}{ext}", data), ""
    return None, f"{rid}: 产物没有可用内容"


async def _load_media_entry(
    rid: str,
    index: int,
    *,
    group_id: str,
    ctx: RunContext[ToolContext],
) -> tuple[_MediaEntry | None, str]:
    if rid.startswith("fil_"):
        return await _load_rm_file_entry(rid, index)
    if rid.startswith("res_"):
        return await _load_artifact_entry(rid, index, ctx=ctx)
    if rid.startswith(("img_", "aud_", "vid_")):
        try:
            data = await RM.get(rid, group_id=group_id)
        except ValueError as exc:
            return None, f"{rid}: 读取失败 ({exc})"
        if not data:
            return None, f"{rid}: 媒体内容为空"
        ext = _detect_extension(data, rid)
        return _MediaEntry(f"{index:02d}_{rid}{ext}", data), ""
    return None, f"{rid}: 仅支持 img_/aud_/vid_/fil_/res_ 资源句柄"


def _member_uses_deflate(filename: str) -> bool:
    return filename.lower().endswith((".txt", ".md", ".json", ".csv"))


def _dedupe_member_name(filename: str, used_names: set[str]) -> str:
    if filename not in used_names:
        return filename
    p = Path(filename)
    seq = 2
    while f"{p.stem}_{seq}{p.suffix}" in used_names:
        seq += 1
    return f"{p.stem}_{seq}{p.suffix}"


def _estimated_entry_zip_bytes(entry: _MediaEntry) -> int:
    # zip 本地头与中央目录各携带一次文件名；文本按真实 raw-deflate 长度预算。
    payload_size = len(entry.data)
    if _member_uses_deflate(entry.filename):
        compressor = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -15)
        payload_size = len(compressor.compress(entry.data) + compressor.flush())
    return payload_size + 76 + 2 * len(entry.filename.encode("utf-8"))


def _build_single_zip(entries: list[_MediaEntry]) -> bytes:
    buf = io.BytesIO()
    used_names: set[str] = set()
    # 图片/音视频多为已压缩格式，优先 STORED 避免无意义二次压缩耗时，纯文本走 DEFLATED
    with zipfile.ZipFile(buf, "w") as zf:
        for entry in entries:
            name = _dedupe_member_name(entry.filename, used_names)
            used_names.add(name)
            compress = zipfile.ZIP_DEFLATED if _member_uses_deflate(name) else zipfile.ZIP_STORED
            zf.writestr(name, entry.data, compress_type=compress)
    return buf.getvalue()


def _pack_entries_into_volumes(
    entries: list[_MediaEntry],
    stem: str,
    *,
    max_volume_bytes: int = _MAX_VOLUME_BYTES,
    max_volumes: int = _MAX_VOLUMES,
) -> tuple[list[_ZipVolume], list[str]]:
    """按单卷体积上限打包为 1..max_volumes 个 zip 卷，返回 (卷列表, 跳过原因列表)。"""
    end_record_bytes = 22
    batches: list[list[_MediaEntry]] = []
    skipped: list[str] = []
    current: list[_MediaEntry] = []
    current_names: set[str] = set()
    current_size = end_record_bytes
    overflow_count = 0

    for entry in entries:
        if len(batches) >= max_volumes:
            overflow_count += 1
            continue
        single_size = end_record_bytes + _estimated_entry_zip_bytes(entry)
        if single_size > max_volume_bytes:
            skipped.append(
                f"{entry.filename}: 单文件 {_format_size(len(entry.data))} "
                f"超过单卷上限（{_format_size(max_volume_bytes)}）"
            )
            continue
        if not current:
            current = [entry]
            current_names = {entry.filename}
            current_size = single_size
            continue

        trial_name = _dedupe_member_name(entry.filename, current_names)
        trial_entry = entry._replace(filename=trial_name)
        trial_entry_size = _estimated_entry_zip_bytes(trial_entry)
        if current_size + trial_entry_size > max_volume_bytes:
            batches.append(current)
            current = []
            current_names = set()
            current_size = end_record_bytes
            if len(batches) >= max_volumes:
                overflow_count += 1
                continue
            current = [entry]
            current_names = {entry.filename}
            current_size = single_size
        else:
            current.append(trial_entry)
            current_names.add(trial_name)
            current_size += trial_entry_size

    if current:
        if len(batches) < max_volumes:
            batches.append(current)
        else:
            overflow_count += len(current)
    if overflow_count:
        skipped.append(f"剩余 {overflow_count} 个文件超出单次最多 {max_volumes} 卷限制，请分批打包")

    total = len(batches)
    volumes: list[_ZipVolume] = []
    for idx, batch in enumerate(batches, 1):
        vol_name = f"{stem}.zip" if total == 1 else f"{stem}_part{idx}.zip"
        volumes.append(_ZipVolume(vol_name, _build_single_zip(batch), len(batch)))
    return volumes, skipped


def _b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _write_workspace_zip(workspace: Path, filename: str, data: bytes) -> Path:
    workspace.mkdir(parents=True, exist_ok=True)
    source = Path(filename)
    for seq in range(1, 1000):
        candidate = filename if seq == 1 else f"{source.stem}_{seq}{source.suffix}"
        target = (workspace / candidate).resolve()
        try:
            with target.open("xb") as fp:
                fp.write(data)
            return target
        except FileExistsError:
            continue
    raise FileExistsError(f"无法为 {filename} 分配唯一工作区文件名")


async def _persist_volume_artifact(vol: _ZipVolume) -> _PersistedVolume | None:
    """处于任务工作区上下文时落盘并登记 Kanban artifact，返回句柄与实际文件名。"""
    from gsuid_core.ai_core.planning.runtime import get_plan_context
    from gsuid_core.ai_core.planning.workspace import put_artifact

    plan_ctx = get_plan_context()
    if plan_ctx is None or plan_ctx.artifact_workspace is None:
        return None
    try:
        target = await asyncio.to_thread(_write_workspace_zip, plan_ctx.artifact_workspace, vol.filename, vol.data)
    except OSError as exc:
        logger.warning(f"[RHComfyUI] 写入工作区压缩包失败: {exc}")
        return None
    art = await put_artifact(
        summary=(
            f"AIGC 批量产物压缩包 {target.name}（{vol.item_count} 个文件，"
            f"{_format_size(len(vol.data))}；主人格用 file_ids 发送）"
        ),
        mime="application/zip",
        plan_ctx=plan_ctx,
        file_path=target,
    )
    if art is None:
        return None
    is_adhoc = (
        plan_ctx.root_task_id == "adhoc"
        or plan_ctx.root_task_id.startswith("adhoc_")
        or plan_ctx.task_id.startswith("adhoc_")
    )
    return _PersistedVolume(art.id, target.name, not is_adhoc)


@ai_tools(
    category="common",
    hide_from_main=True,
    capability_domain="AIGC打包",
    covers=["批量生图打包", "AIGC媒体打包zip", "图片压缩包打包"],
    aliases=["AIGC·批量打包zip"],
    code_callable=False,
)
async def rh_pack_media_zip(
    ctx: RunContext[ToolContext],
    resource_ids: list[str] | str,
    archive_name: str = "aigc_outputs.zip",
) -> str:
    """将批量生成的媒体资源 ID 打包为可发送的 zip 压缩包文件句柄。

    适用于批量生成多张图片、音频或视频后合并打包发送，避免群聊刷屏。
    单卷超过 10MB 时自动分卷（最多 3 卷）。真实 Kanban 任务内优先登记为
    res_ 工作区文件产物；artifact 不可用时降级为临时 fil_ 文件句柄。
    上游主人格通过 send_message_by_ai(file_ids=[...]) 发送给用户。

    Args:
        ctx: 工具执行上下文
        resource_ids: 要打包的资源句柄列表或逗号分隔字符串（支持 img_/aud_/vid_/fil_/res_）
        archive_name: 输出压缩包文件名，默认 "aigc_outputs.zip"

    Returns:
        打包结果摘要，包含可交付上游发送的 res_ / fil_ 文件句柄列表
    """
    ids = _normalize_resource_ids(resource_ids)
    if not ids:
        return "错误：未提供有效的资源 ID（需要 img_/aud_/vid_/fil_/res_ 句柄）。"
    if len(ids) > _MAX_ITEMS_PER_CALL:
        return f"错误：单次最多打包 {_MAX_ITEMS_PER_CALL} 个资源，当前收到 {len(ids)} 个，请分批打包。"

    ev = ctx.deps.ev
    group_id = str(ev.group_id) if ev is not None and ev.group_id else ""

    entries: list[_MediaEntry] = []
    errors: list[str] = []
    for idx, rid in enumerate(ids, 1):
        entry, err = await _load_media_entry(rid, idx, group_id=group_id, ctx=ctx)
        if entry is None:
            errors.append(err)
        else:
            entries.append(entry)

    if not entries:
        detail = "；".join(errors[:5])
        return f"错误：没有任何资源可供打包（{detail}）。"

    stem = _sanitize_archive_stem(archive_name)
    volumes, skipped = await asyncio.to_thread(_pack_entries_into_volumes, entries, stem)
    if not volumes:
        detail = "；".join(skipped[:5])
        return f"错误：未能生成有效压缩包（{detail}）。"

    lines: list[str] = [f"✅ 已打包 {sum(v.item_count for v in volumes)} 个媒体文件（共 {len(volumes)} 卷）："]
    delivery_handles: list[str] = []
    for vol in volumes:
        persisted = await _persist_volume_artifact(vol)
        display_name = persisted.filename if persisted is not None else vol.filename
        artifact_note = ""
        if persisted is not None and persisted.preferred_for_delivery:
            handle = persisted.artifact_id
        else:
            b64 = await asyncio.to_thread(_b64_encode, vol.data)
            fil_id = await RM.aregister_file(f"{display_name}|{b64}")
            if fil_id is None:
                errors.append(f"{display_name}: 注册文件资源失败（超过 10MB 上限）")
                continue
            handle = fil_id
            if persisted is not None:
                artifact_note = f" / artifact={persisted.artifact_id}"
        delivery_handles.append(handle)
        size_text = _format_size(len(vol.data))
        lines.append(f"- {display_name} | {vol.item_count} 个文件 | {size_text} | 句柄: {handle}{artifact_note}")

    if not delivery_handles:
        return f"错误：压缩包注册失败（{'；'.join(errors)}）。"

    if errors or skipped:
        notes = [*errors, *skipped]
        lines.append("⚠️ 未纳入打包的条目：" + "；".join(notes[:6]))
    lines.append(
        f"交付指引：请在最终交付摘要中保留发送句柄（{', '.join(delivery_handles)}）。"
        "res_ 是 Kanban 文件产物主句柄，fil_ 仅是 artifact 不可用时的临时备用；"
        "由上游通过 send_message_by_ai(file_ids=...) 发送。"
    )
    logger.info(f"[RHComfyUI] 批量打包完成: volumes={len(delivery_handles)} files={sum(v.item_count for v in volumes)}")
    return "\n".join(lines)
