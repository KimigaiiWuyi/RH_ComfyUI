"""Kling 4.5 Preview 样片模式的参数读取、本地校验与正片钉扎。

样片为 480p（无需额外上游开关，返回 outputs[].id 即 draft_id，14 天有效）；
正片只传 draft_id 走 /draft-to-video/kling-4.5-preview，固定 1080p，
不接受提示词、素材、时长、宽高比与 prompt_mode。
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

from ....utils.core.request import GenerationRequest

KLING45_MODEL = "kling-4.5-preview"
KLING45_DRAFT_TTL_DAYS = 14
_DRAFT_ID_MAX = 128

_DRAFT_ROUND_TOKENS = frozenset({"draft", "样片"})
_FINAL_ROUND_TOKENS = frozenset({"final", "成片", "正片"})


def kling_draft_id_from_params(params: object) -> str:
    """读 params.draft_task_id（优先）或 params.draft_id。"""
    if not isinstance(params, dict):
        return ""
    for key in ("draft_task_id", "draft_id"):
        if key not in params:
            continue
        raw = params[key]
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def kling_draft_id_from_request(request: GenerationRequest) -> str:
    """params 优先，否则取 ordered_content 里的 draft_task 项。"""
    found = kling_draft_id_from_params(request.params)
    if found:
        return found
    from ....utils.core.types import ContentItemType

    for item in request.ordered_content:
        if item.type != ContentItemType.DRAFT_TASK:
            continue
        raw = item.draft_task_id
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def is_kling_draft_flag(params: object) -> bool:
    """params.draft 为真：布尔 True，或字符串 true。"""
    if not isinstance(params, dict) or "draft" not in params:
        return False
    raw = params["draft"]
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() == "true"
    return False


def is_valid_kling_draft_id(raw_id: str, *, allow_task_prefix: bool = False) -> bool:
    """校验样片 ID；查库入口允许带 ``v:`` 任务前缀以便按 vendor_task_id 反查。"""
    if not raw_id or len(raw_id) > _DRAFT_ID_MAX:
        return False
    body = raw_id
    if allow_task_prefix and body.startswith("v:"):
        body = body[2:]
        if not body:
            return False
    for ch in body:
        if not (ch.isalnum() or ch in "-_"):
            return False
    return True


def ordered_content_is_kling_draft_only(request: GenerationRequest, draft_id: str) -> bool:
    """正片的 ordered_content 只能是这一条样片引用，不能夹杂素材或文本。"""
    from ....utils.core.types import ContentItemType

    for item in request.ordered_content:
        if item.type == ContentItemType.DRAFT_TASK and (item.draft_task_id or "").strip() == draft_id:
            continue
        return False
    return True


def apply_kling45_round_resolution(request: GenerationRequest) -> None:
    """样片固定 480p，正片固定 1080p。"""
    if not isinstance(request.params, dict):
        return
    draft_id = kling_draft_id_from_request(request)
    if draft_id and not kling_draft_id_from_params(request.params):
        request.params["draft_task_id"] = draft_id
    if draft_id:
        request.resolution = "1080p"
        request.params["resolution"] = "1080p"
        return
    if is_kling_draft_flag(request.params):
        request.resolution = "480p"
        request.params["resolution"] = "480p"


def split_kling45_round(model_name: str | None, prompt: str) -> tuple[str, str]:
    """模型名之后的第一个词决定轮次：draft/样片 或 final/成片/正片。"""
    if (model_name or "").strip() != KLING45_MODEL:
        return "normal", prompt
    parts = prompt.split(maxsplit=1)
    if not parts:
        return "normal", ""
    token = parts[0].strip().lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if token in _DRAFT_ROUND_TOKENS:
        return "draft", rest
    if token in _FINAL_ROUND_TOKENS:
        task_token = rest.split(maxsplit=1)[0] if rest else ""
        if rest and len(rest.split()) == 1 and is_valid_kling_draft_id(task_token, allow_task_prefix=True):
            return "final", rest
        return "normal", prompt
    return "normal", prompt


def kling45_draft_user_text(draft_id: str) -> str:
    """命令回复。样片必须带 draft_id，否则用户无法发起正片。"""
    clean = draft_id.strip()
    if not clean:
        return "✅ 样片已生成。确认效果后可以再说出正片。"
    return f"✅ 样片已生成。确认后发送：生视频 {KLING45_MODEL} final {clean}"


def kling45_ai_success_text(
    *,
    model_used: str,
    params: object,
    draft_id: str,
    vendor_task_id: str,
    channel: str,
    is_draft_output: bool = False,
) -> str:
    """给 AI 的工具返回。样片必须带 draft_id，并要求等用户下一轮确认。"""
    if is_kling_draft_flag(params) or is_draft_output:
        usable_id = draft_id.strip() or vendor_task_id.strip()
        lines = [
            f"样片已生成，使用模型: {model_used}。这是 480p 样片预览，不是 1080p 正片。",
            f"draft_id: {usable_id}",
        ]
        if vendor_task_id.strip():
            lines.append(f"vendor_task_id: {vendor_task_id.strip()}")
        lines.append(f"channel: {channel}")
        lines.append(
            "把样片交给用户看。用户没有在之后的对话里明确同意生成正片之前，"
            "不要再调用生视频。用户同意后，下一轮单独调用，"
            f'text 使用 "{KLING45_MODEL} final {usable_id}"。'
        )
        return "\n".join(lines)
    if kling_draft_id_from_params(params):
        return f"正片已生成，使用模型: {model_used}。这是 1080p 正片，样片流程结束。"
    return f"生成完成，使用模型: {model_used}"


class Kling45FinalCall:
    """正片提交前钉扎好的真实 draft_id、通道与本地计价时长。"""

    def __init__(self, draft_id: str, channel: str, duration: int | None) -> None:
        self.draft_id = draft_id
        self.channel = channel
        self.duration = duration


def _explicit_final_duration(params: object) -> int | None:
    if not isinstance(params, dict) or "duration" not in params:
        return None
    raw = params["duration"]
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


async def resolve_kling45_final(
    draft_task_id: str,
    *,
    channel: str = "",
    duration: int | None = None,
    user_id: str = "",
) -> Kling45FinalCall:
    """校验样片 ID，并从消费记录还原真实 outputs[].id、通道与计价时长。

    支持传样片 outputs[].id（draft_id）或任务号 vendor_task_id（含 v: 前缀）。
    必须命中本插件记录的成功 480p 样片；过期、非 480p、他人任务或通道不符均拒绝。
    """
    from ....core.base.errors import ValidationError

    raw_id = draft_task_id.strip()
    if not raw_id:
        raise ValidationError("正片必须提供样片 ID (draft_task_id)")
    if not is_valid_kling_draft_id(raw_id, allow_task_prefix=True):
        raise ValidationError("样片 ID 无效")

    from ....utils.database.models import RHComfyuiTaskRecord

    origin = await RHComfyuiTaskRecord.find_kling_draft_origin(raw_id)
    if origin is None:
        raise ValidationError("找不到该样片的成功记录,不能生成正片")
    if origin.status != "ok":
        raise ValidationError("样片任务尚未成功,不能生成正片")
    if origin.resolution and origin.resolution.strip().lower() != "480p":
        raise ValidationError("只有 480p 样片才能生成正片")

    now = datetime.now(timezone.utc)
    if origin.draft_expires_at is not None:
        now_ms = int(now.timestamp() * 1000)
        if now_ms > origin.draft_expires_at:
            raise ValidationError("样片已过期,不能再生成正片")
    else:
        created = origin.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if now - created > timedelta(days=KLING45_DRAFT_TTL_DAYS):
            raise ValidationError(f"样片已超过 {KLING45_DRAFT_TTL_DAYS} 天有效期,不能再生成正片")

    owner = origin.user_id.strip()
    caller = user_id.strip()
    if owner and owner != "unknown" and caller != owner:
        raise ValidationError("正片必须由样片所属用户发起")

    pinned = channel.strip()
    if pinned == "auto":
        pinned = ""
    if pinned and origin.channel and pinned != origin.channel:
        raise ValidationError(f"正片通道必须与样片相同,样片通道为 {origin.channel}")
    if not pinned:
        pinned = origin.channel
    if not pinned:
        raise ValidationError("找不到该样片任务的通道,请传入 channel")

    resolved_draft_id = origin.draft_output_id.strip()
    if not resolved_draft_id or not is_valid_kling_draft_id(resolved_draft_id):
        raise ValidationError("该样片记录缺少样片产物 ID (draft_id),不能生成正片")

    resolved_duration = duration
    if resolved_duration is None:
        if isinstance(origin.output_duration, int) and origin.output_duration > 0:
            resolved_duration = origin.output_duration
        elif isinstance(origin.duration_seconds, int) and origin.duration_seconds > 0:
            resolved_duration = origin.duration_seconds
    return Kling45FinalCall(resolved_draft_id, pinned, resolved_duration)


async def prepare_kling45_final_request(request: GenerationRequest, *, user_id: str) -> None:
    """dispatch 入口：正片在校验和预扣之前钉扎真实 draft_id、通道、分辨率与时长。"""
    if (request.model or "").strip() != KLING45_MODEL:
        return
    raw_id = kling_draft_id_from_request(request)
    if not raw_id:
        return
    channel = request.channel if isinstance(request.channel, str) else ""
    planned = await resolve_kling45_final(
        raw_id,
        channel=channel,
        duration=_explicit_final_duration(request.params),
        user_id=user_id,
    )
    request.channel = planned.channel
    request.resolution = "1080p"
    if isinstance(request.params, dict):
        request.params["draft_task_id"] = planned.draft_id
        request.params["resolution"] = "1080p"
        if "draft_id" in request.params:
            request.params["draft_id"] = planned.draft_id
    if request.ordered_content:
        from ....utils.core.types import ContentItem, ContentItemType

        updated: list[ContentItem] = []
        for item in request.ordered_content:
            if item.type == ContentItemType.DRAFT_TASK:
                updated.append(ContentItem(type=ContentItemType.DRAFT_TASK, draft_task_id=planned.draft_id))
            else:
                updated.append(item)
        request.ordered_content = updated
    if planned.duration is not None:
        request.duration = planned.duration


__all__ = [
    "KLING45_DRAFT_TTL_DAYS",
    "KLING45_MODEL",
    "Kling45FinalCall",
    "apply_kling45_round_resolution",
    "is_kling_draft_flag",
    "is_valid_kling_draft_id",
    "kling45_ai_success_text",
    "kling45_draft_user_text",
    "kling_draft_id_from_params",
    "kling_draft_id_from_request",
    "ordered_content_is_kling_draft_only",
    "prepare_kling45_final_request",
    "resolve_kling45_final",
    "split_kling45_round",
]
