"""RH_ComfyUI AIGC AI 翻唱（音乐 / 音色翻唱）专用工具。

提供带显式双音频入参的 ``generate_cover`` 工具：
- ``song_audio_id``：需要模仿的原曲音频资源 ID（节点 2）
- ``voice_audio_id``：用于参考音色的角色干声音频资源 ID（节点 3）

相比命令桥接的单一 ``audio_id``，显式双参数能避免原曲与干声混淆，并确保
AIGC Agent 在 AI 翻唱 / 音乐唱歌场景稳定命中翻唱模型（``rh_voice_cover``），
而不是误调 ``generate_speech``（IndexTTS2.5 等 TTS 模型）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.control.lines import format_rm_resource_hint
from gsuid_core.utils.resource_manager import RM
from gsuid_core.utils.image.image_tools import change_ev_image_to_bytes

from ..core.base.errors import GenerationError
from ..core.billing.policy import BillingContext
from ..core.schema.request import TaskType, GenerationRequest
from ..core.dispatch.context import DispatchContext
from ..core.dispatch.dispatcher import dispatch
from ..core.billing.points_policy import PointsBillingPolicy

_POINTS_POLICY = PointsBillingPolicy()
_MAX_COVER_AUDIO_BYTES = 50 * 1024 * 1024


def _clean_resource_id(raw: str) -> str:
    return raw.strip().strip("`'\"()[]")


async def _load_audio_bytes(
    raw_id: str,
    *,
    label: str,
    group_id: str,
    ctx: RunContext[ToolContext],
) -> tuple[bytes | None, str]:
    """按资源句柄读取音频字节，支持 aud_ / fil_ / res_ 及 get_self_persona_info 返回的 RM 句柄。"""
    rid = _clean_resource_id(raw_id)
    if not rid:
        return None, f"缺少{label}资源 ID"

    if rid.startswith("fil_"):
        try:
            raw = await RM.apeek(rid)
        except ValueError:
            return None, f"{label} {rid} 不存在或已过期"
        if not isinstance(raw, str) or "|" not in raw:
            return None, f"{label} {rid} 格式不支持读取"
        _name, payload = raw.split("|", 1)
        try:
            data = await change_ev_image_to_bytes(payload)
        except ValueError as exc:
            return None, f"{label} {rid} 解码失败: {exc}"
        if not data:
            return None, f"{label} {rid} 内容为空"
        return data, ""

    if rid.startswith("res_"):
        from gsuid_core.ai_core.planning.models import AIAgentArtifact
        from gsuid_core.ai_core.planning.runtime import get_plan_context
        from gsuid_core.ai_core.planning.kanban_tools import _artifact_access_allowed

        art = await AIAgentArtifact.get_by_id(rid)
        if art is None:
            return None, f"{label} {rid} 产物不存在或已过期"
        if not await _artifact_access_allowed(art=art, plan_ctx=get_plan_context(), ctx=ctx):
            return None, f"{label} {rid} 无权读取跨任务树产物"
        if not art.payload_path:
            return None, f"{label} {rid} 不是音频文件产物"
        path = Path(art.payload_path)
        if not await asyncio.to_thread(path.is_file):
            return None, f"{label} {rid} 落盘文件不存在"
        try:
            size = (await asyncio.to_thread(path.stat)).st_size
            if size > _MAX_COVER_AUDIO_BYTES:
                return None, f"{label} {rid} 超过 {_MAX_COVER_AUDIO_BYTES // (1024 * 1024)}MB 上限"
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            return None, f"{label} {rid} 读取失败: {exc}"
        if not data:
            return None, f"{label} {rid} 内容为空"
        return data, ""

    try:
        data = await RM.get(rid, group_id=group_id)
    except ValueError as exc:
        return None, f"{label} {rid} 读取失败: {exc}"
    if not data:
        return None, f"{label} {rid} 内容为空"
    return data, ""


def _resolve_billing_user_id(ctx: RunContext[ToolContext]) -> str:
    ev = ctx.deps.ev
    assert ev is not None
    extra = ctx.deps.extra
    if isinstance(extra, dict) and "act_as_user_id" in extra:
        act_raw = extra["act_as_user_id"]
        if isinstance(act_raw, str):
            act_as = act_raw.strip()
            if act_as and ev.user_pm == 0:
                return act_as
    return str(ev.user_id)


@ai_tools(
    category="common",
    hide_from_main=True,
    capability_domain="AIGC翻唱",
    covers=[
        "AI翻唱",
        "音乐翻唱",
        "音色翻唱",
        "AI唱歌",
        "音乐唱歌",
        "让角色唱歌",
        "替换歌曲人声音色",
    ],
    aliases=["AI翻唱", "音乐翻唱", "音色翻唱", "AI唱歌"],
    code_callable=False,
)
async def generate_cover(
    ctx: RunContext[ToolContext],
    song_audio_id: str,
    voice_audio_id: str = "",
    model: str = "",
) -> str:
    """AI 翻唱（音乐 / 音色翻唱）：保留原曲旋律与唱法，将人声替换为目标角色的干声音色。

    当用户要求「AI 翻唱」「音乐翻唱」「音色翻唱」「让某角色唱这首歌」「AI 唱歌」「给歌曲换音色」时，
    **必须调用本工具**（路由到翻唱分类模型 ``rh_voice_cover``），**严禁**调用 ``generate_speech``
    （IndexTTS2 / IndexTTS2.5 / Fish / MiniMax 等 TTS 模型只能朗读文本，不能翻唱歌曲）或
    ``generate_music``（纯文本原创作曲，不能做音色翻唱）。

    若用户想用当前角色/自己的声音翻唱且未单独提供干声，请先调用
    ``get_self_persona_info(info_type="audio", persona_name=<当前Persona名>)``
    获取角色音频资源 ID，再传入 ``voice_audio_id``。

    Args:
        ctx: 工具执行上下文
        song_audio_id: 必填，需要模仿翻唱的原曲音频资源 ID（aud_/fil_/res_，对应原曲输入）
        voice_audio_id: 必填，用于参考音色的角色干声音频资源 ID（aud_/fil_/res_ 或 get_self_persona_info 返回的句柄）
        model: 可选，指定翻唱模型名（留空自动路由到可用翻唱模型，当前默认 rh_voice_cover）

    Returns:
        翻唱完成摘要及生成的音频资源 ID（aud_xxxxxxxx）
    """
    ev = ctx.deps.ev
    if ev is None:
        return "错误：缺少事件上下文，无法执行 AI 翻唱。"

    group_id = str(ev.group_id) if ev.group_id else ""

    song_bytes, song_err = await _load_audio_bytes(song_audio_id, label="原曲音频", group_id=group_id, ctx=ctx)
    if song_bytes is None:
        return (
            f"错误：{song_err}。请提供需要模仿翻唱的原曲音频资源 ID（song_audio_id），"
            "不要回退调用 generate_speech / IndexTTS2.5 替代翻唱。"
        )

    voice_bytes, voice_err = await _load_audio_bytes(voice_audio_id, label="角色干声", group_id=group_id, ctx=ctx)
    if voice_bytes is None:
        return (
            f"错误：{voice_err}。请提供角色干声音频资源 ID（voice_audio_id）；"
            "若使用当前角色自身音色，请先调用 get_self_persona_info(info_type='audio', ...) 获取后再重试，"
            "不要回退调用 generate_speech / IndexTTS2.5。"
        )

    request = GenerationRequest(
        task_type=TaskType.COVER,
        prompt="",
        source_audio=song_bytes,
        reference_audio=voice_bytes,
        model=model.strip() or None,
    )

    billing_user_id = _resolve_billing_user_id(ctx)
    dispatch_ctx = DispatchContext(
        billing=BillingContext(user_id=billing_user_id, bot_id=str(ev.bot_id), entry_point="agent"),
        policy=_POINTS_POLICY,
        group_id=group_id,
    )

    try:
        result = await dispatch(request, dispatch_ctx)
    except GenerationError as exc:
        return (
            f"错误：{exc.user_message}。不要切换到 generate_speech（IndexTTS2 / IndexTTS2.5 等 TTS 模型）替代 AI 翻唱。"
        )
    except Exception as exc:  # noqa: BLE001 — 工具层向 Agent 返回可读失败说明
        logger.exception(f"[RHComfyUI] AI 翻唱失败: {exc}")
        return (
            f"错误：AI 翻唱生成失败 - {exc}。"
            "不要切换到 generate_speech（IndexTTS2 / IndexTTS2.5 等 TTS 模型）替代翻唱。"
        )

    aud_id = await RM.aregister_audio(result.data)
    hint = format_rm_resource_hint("audio", [aud_id])
    return f"✅ AI 翻唱完成！使用模型: {result.model_used}，消耗 {result.cost_points} 积分。\n{hint}"


__all__ = ["generate_cover"]
