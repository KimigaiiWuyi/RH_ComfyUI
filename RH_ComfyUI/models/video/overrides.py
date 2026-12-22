"""视频模态的编程式模型类 — Seedance 2.x / Wan 2.2 / HappyHorse(蓝图 §5.2 范本)

参数面严重不一致的模型在同一 ABC 下共存:
- Seedance 2.0:多参考(≤12 素材)/首尾帧/单图/纯文本;480p~4k;有声开关
- Seedance 2.5:多参考(≤50=图30+视频10+音频10)/编辑/延长/首尾帧;480p~1080p;
  时长 4~30s 或 -1;output_format mp4/mov;复用火山方舟 Key
- Wan 3.0:对齐 Seedance 2.0 + PDF/网页参考文件;480p~1080p;2~30s 或 -1;复用 DashScope Key
- Wan 2.2:仅首尾帧/首帧/纯文本;≤720p(像素积约束);任意宽高比;无有声

执行链仍复用桥接层(NodeDef + Adapter),差异全部体现在能力声明与
validate() 的跨字段约束里 —— 这正是"参数处理回到代码"的落点。
"""

from __future__ import annotations

from typing import Optional
from dataclasses import dataclass

from ..bridge import VideoPipelineModel
from ...core.base.video import VideoTaskShape
from ...core.base.errors import ValidationError
from ...core.schema.card import ModelCard
from ...core.schema.types import NodeOutput, ProgressCallback
from ...core.schema.request import GenerationRequest
from ...utils.core.pipeline import NodeDef
from ...core.channels.family import lock_bindings_to_provider_family
from ...core.channels.channel import ChannelBinding
from ...core.channels.registry import channel_registry
from ...utils.backends.wan30.channel import builtin_wan30_channels
from ...utils.backends.seedance.draft import (
    is_draft_flag,
    is_valid_draft_task_id,
    draft_task_id_from_request,
    ordered_content_is_draft_only,
    apply_seedance25_round_resolution,
)
from ...utils.backends.seedance.config import is_seedance_model_enabled_on
from ...utils.backends.happywan.channel import builtin_happywan_channels
from ...utils.backends.seedance.channel import builtin_seedance_channels
from ...utils.backends.happyhorse.channel import builtin_happyhorse_channels
from ...utils.backends.minimax.h3_channel import builtin_minimax_h3_channels


@dataclass(frozen=True)
class RefMediaPrep:
    """Seedance / H3 / Wan 共用的参考音视频预处理参数。"""

    video_min_s: float
    video_max_s: float
    video_loop_target_s: float
    video_trim_target_s: float
    video_min_pixels: int
    audio_max_s: float
    audio_trim_target_s: float
    audio_min_s: float = 0.0
    audio_loop_target_s: float = 0.0
    h3_audio: bool = False
    total_max_s: float = 0.0
    total_target_s: float = 0.0
    # Seedance r2v:多段参考音频合计上限(2.0≤15.2s / 2.5≤30.2s),与视频总预算分开
    audio_total_max_s: float = 0.0
    audio_total_target_s: float = 0.0
    reject_unprobeable_audio: bool = False
    image_log: str = "seedance"


async def prepare_ref_media_request(request: GenerationRequest, cfg: RefMediaPrep) -> GenerationRequest:
    """单段钳位(Seedance ffmpeg) + 可选总时长预算再裁,写回 video_refs / OC。

    超总预算不拒请求,按 target 再裁(H3 官方合计 ≤15s,安全裁到 ~14.5s)。
    """
    import asyncio

    from gsuid_core.logger import logger

    from ...core.base.errors import ValidationError
    from ...core.schema.types import MediaRef, MediaKind, ContentItem, ContentItemType, media_ref_cache_key
    from ...utils.audio_process import clamp_seedance_ref_audio, clamp_minimax_h3_ref_audio
    from ...utils.image_process import prepare_seedance_image_ref, prepare_seedance_image_bytes_async
    from ...utils.video_process import (
        ensure_media_bytes,
        prepare_seedance_ref_video,
    )

    video_tasks: dict[str, asyncio.Task] = {}
    audio_tasks: dict[str, asyncio.Task] = {}
    video_out: dict[str, MediaRef] = {}
    audio_out: dict[str, MediaRef] = {}
    video_durs: dict[str, float] = {}
    audio_durs: dict[str, float] = {}

    def _cache_key(ref: MediaRef) -> str:
        return media_ref_cache_key(ref)

    def _replaced(ref: MediaRef, *, kind: MediaKind, data: bytes, mime: str) -> MediaRef:
        return MediaRef(
            kind=kind,
            data=data,
            url=None,
            role=ref.role,
            mime_type=mime,
            filename=ref.filename,
            asset_uris=dict(getattr(ref, "asset_uris", None) or {}),
        )

    async def _do_video(ref: MediaRef) -> MediaRef:
        key = _cache_key(ref)
        raw = await ensure_media_bytes(ref)
        if not raw:
            video_out[key] = ref
            return ref
        new_data, dur, action = await prepare_seedance_ref_video(
            raw,
            min_s=cfg.video_min_s,
            max_s=cfg.video_max_s,
            loop_target_s=cfg.video_loop_target_s,
            trim_target_s=cfg.video_trim_target_s,
            min_pixels=cfg.video_min_pixels,
        )
        video_durs[key] = float(dur or 0.0)
        if action is None and new_data is raw:
            out = (
                _replaced(ref, kind=MediaKind.VIDEO, data=new_data, mime=ref.mime_type or "video/mp4")
                if ref.data is None and new_data
                else ref
            )
            video_out[key] = out
            return out
        out = _replaced(ref, kind=MediaKind.VIDEO, data=new_data, mime="video/mp4")
        video_out[key] = out
        return out

    async def _do_audio(ref: MediaRef) -> MediaRef:
        key = _cache_key(ref)
        raw = await ensure_media_bytes(ref)
        if not raw:
            audio_durs[key] = 0.0
            audio_out[key] = ref
            return ref
        if cfg.h3_audio:
            new_data, dur, action, mime = await clamp_minimax_h3_ref_audio(
                raw,
                min_s=cfg.audio_min_s,
                max_s=cfg.audio_max_s,
                loop_target_s=cfg.audio_loop_target_s,
                trim_target_s=cfg.audio_trim_target_s,
                mime_type=ref.mime_type or "",
            )
        else:
            new_data, dur, action, mime = await clamp_seedance_ref_audio(
                raw,
                max_s=cfg.audio_max_s,
                trim_target_s=cfg.audio_trim_target_s,
                mime_type=ref.mime_type or "",
            )
        audio_durs[key] = float(dur or 0.0)
        if action is None and new_data is raw:
            out = (
                _replaced(ref, kind=MediaKind.AUDIO, data=new_data, mime=mime) if ref.data is None and new_data else ref
            )
            audio_out[key] = out
            return out
        out = _replaced(ref, kind=MediaKind.AUDIO, data=new_data, mime=mime)
        audio_out[key] = out
        return out

    def _schedule_video(ref: MediaRef) -> asyncio.Task:
        key = _cache_key(ref)
        task = video_tasks.get(key)
        if task is None:
            task = asyncio.create_task(_do_video(ref))
            video_tasks[key] = task
        return task

    def _schedule_audio(ref: MediaRef) -> asyncio.Task:
        key = _cache_key(ref)
        task = audio_tasks.get(key)
        if task is None:
            task = asyncio.create_task(_do_audio(ref))
            audio_tasks[key] = task
        return task

    scheduled: list[asyncio.Task] = []
    if request.video_refs:
        scheduled.extend(_schedule_video(v) for v in request.video_refs)
    if request.audio_refs:
        scheduled.extend(_schedule_audio(a) for a in request.audio_refs)
    if request.ordered_content:
        for item in request.ordered_content:
            if item.media is None:
                continue
            if item.type == ContentItemType.VIDEO and item.media.kind == MediaKind.VIDEO:
                scheduled.append(_schedule_video(item.media))
            elif item.type == ContentItemType.AUDIO and item.media.kind == MediaKind.AUDIO:
                scheduled.append(_schedule_audio(item.media))
    if scheduled:
        await asyncio.gather(*scheduled)

    if cfg.total_max_s > 0:
        await _fit_total_duration_budget(
            video_out,
            video_durs,
            budget_s=cfg.total_max_s,
            target_s=cfg.total_target_s or cfg.video_trim_target_s,
            min_s=cfg.video_min_s,
            video_min_pixels=cfg.video_min_pixels,
        )
        await _fit_total_audio_budget(
            audio_out,
            audio_durs,
            budget_s=cfg.total_max_s,
            target_s=cfg.total_target_s or cfg.audio_trim_target_s,
            min_s=cfg.audio_min_s or 0.0,
            h3_audio=cfg.h3_audio,
            audio_loop_target_s=cfg.audio_loop_target_s,
            audio_trim_target_s=cfg.audio_trim_target_s,
        )
    elif cfg.audio_total_max_s > 0:
        # Seedance r2v:只压音频合计,视频仍按单段 [2,15]/[2,30],不能共用 H3 的 AV 总预算
        await _fit_total_audio_budget(
            audio_out,
            audio_durs,
            budget_s=cfg.audio_total_max_s,
            target_s=cfg.audio_total_target_s or cfg.audio_trim_target_s,
            min_s=cfg.audio_min_s or 0.0,
            h3_audio=cfg.h3_audio,
            audio_loop_target_s=cfg.audio_loop_target_s,
            audio_trim_target_s=cfg.audio_trim_target_s,
        )

    def _final_video(ref: MediaRef) -> MediaRef:
        return video_out.get(_cache_key(ref), ref)

    def _final_audio(ref: MediaRef) -> MediaRef:
        return audio_out.get(_cache_key(ref), ref)

    if request.video_refs:
        request.video_refs = [_final_video(v) for v in request.video_refs]
    if request.audio_refs:
        request.audio_refs = [_final_audio(a) for a in request.audio_refs]

    if request.images:
        prepared = await asyncio.gather(*[prepare_seedance_image_bytes_async(raw) for raw in request.images])
        new_images: list[bytes] = []
        for out, info in prepared:
            if info:
                logger.info(f"[{cfg.image_log}] 参考图预处理: {info}")
            new_images.append(out)
        request.images = new_images

    if request.ordered_content:
        new_oc: list[ContentItem] = []
        for item in request.ordered_content:
            if item.media is None:
                new_oc.append(item)
                continue
            new_media = item.media
            if item.type == ContentItemType.VIDEO and item.media.kind == MediaKind.VIDEO:
                new_media = _final_video(item.media)
            elif item.type == ContentItemType.AUDIO and item.media.kind == MediaKind.AUDIO:
                new_media = _final_audio(item.media)
            elif item.type == ContentItemType.IMAGE and item.media.kind == MediaKind.IMAGE:
                new_media = await prepare_seedance_image_ref(item.media)
            new_oc.append(
                ContentItem(
                    type=item.type,
                    media=new_media,
                    role=item.role,
                    text=item.text,
                )
            )
        request.ordered_content = new_oc

    if cfg.reject_unprobeable_audio:
        for dur in audio_durs.values():
            if dur <= 0:
                raise ValidationError(
                    f"无法探测参考音频时长,请换一段 {cfg.audio_min_s:.0f}~{cfg.audio_max_s:.0f} 秒的音频"
                )
            if cfg.audio_min_s > 0 and dur < cfg.audio_min_s:
                raise ValidationError(f"单段参考音频须 ≥ {cfg.audio_min_s:.0f} 秒,当前约 {dur:.1f} 秒")

    return request


async def _fit_total_duration_budget(
    video_out: dict,
    video_durs: dict[str, float],
    *,
    budget_s: float,
    target_s: float,
    min_s: float,
    video_min_pixels: int,
) -> None:
    from ...core.schema.types import MediaRef, MediaKind
    from ...utils.video_process import prepare_seedance_ref_video, plan_clip_durations_for_budget

    keys = [k for k, d in video_durs.items() if d > 0]
    if not keys:
        return
    old = [video_durs[k] for k in keys]
    planned = plan_clip_durations_for_budget(old, budget_s=budget_s, min_s=min_s, target_s=target_s)
    for key, before, want in zip(keys, old, planned):
        if want >= before - 0.05:
            continue
        ref = video_out.get(key)
        if not isinstance(ref, MediaRef) or not ref.data:
            continue
        new_data, dur, action = await prepare_seedance_ref_video(
            ref.data,
            min_s=0.0,
            max_s=want,
            trim_target_s=want,
            min_pixels=video_min_pixels,
        )
        if action is None and new_data is ref.data:
            video_durs[key] = want
            continue
        video_out[key] = MediaRef(
            kind=MediaKind.VIDEO,
            data=new_data,
            url=None,
            role=ref.role,
            mime_type="video/mp4",
            filename=ref.filename,
            asset_uris=dict(getattr(ref, "asset_uris", None) or {}),
        )
        video_durs[key] = float(dur or want)


async def _fit_total_audio_budget(
    audio_out: dict,
    audio_durs: dict[str, float],
    *,
    budget_s: float,
    target_s: float,
    min_s: float,
    h3_audio: bool,
    audio_loop_target_s: float,
    audio_trim_target_s: float,
) -> None:
    from ...core.schema.types import MediaRef, MediaKind
    from ...utils.audio_process import clamp_seedance_ref_audio, clamp_minimax_h3_ref_audio
    from ...utils.video_process import plan_clip_durations_for_budget

    keys = [k for k, d in audio_durs.items() if d > 0]
    if not keys:
        return
    old = [audio_durs[k] for k in keys]
    planned = plan_clip_durations_for_budget(old, budget_s=budget_s, min_s=min_s, target_s=target_s)
    for key, before, want in zip(keys, old, planned):
        if want >= before - 0.05:
            continue
        ref = audio_out.get(key)
        if not isinstance(ref, MediaRef) or not ref.data:
            continue
        if h3_audio:
            new_data, dur, action, mime = await clamp_minimax_h3_ref_audio(
                ref.data,
                min_s=0.0,
                max_s=want,
                loop_target_s=audio_loop_target_s,
                trim_target_s=want,
                mime_type=ref.mime_type or "",
            )
        else:
            new_data, dur, action, mime = await clamp_seedance_ref_audio(
                ref.data,
                max_s=want,
                trim_target_s=want,
                mime_type=ref.mime_type or "",
            )
        if action is None and new_data is ref.data:
            audio_durs[key] = want
            continue
        audio_out[key] = MediaRef(
            kind=MediaKind.AUDIO,
            data=new_data,
            url=None,
            role=ref.role,
            mime_type=mime,
            filename=ref.filename,
            asset_uris=dict(getattr(ref, "asset_uris", None) or {}),
        )
        audio_durs[key] = float(dur or want)


class SeedanceVideoModel(VideoPipelineModel):
    """Seedance 2.0:多参考(图+视频+音频 合计≤12)/首尾帧/单图/纯文本。"""

    # 参考视频时长:2.0 官方 2~15s;2.5 覆盖为 2~30s
    ref_video_min_s = 2.0
    ref_video_max_s = 15.0
    ref_video_loop_target_s = 2.5
    ref_video_trim_target_s = 14.5
    # 2.5 r2v 硬限 407696;2.0 同样放大无害
    ref_video_min_pixels = 407696
    # 2.0 r2v 硬限 15.2s;2.5 在子类放宽到 30s
    ref_audio_max_s = 15.2
    ref_audio_trim_target_s = 15.0

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
            VideoTaskShape.MULTIMODAL,
        }
        self.supports_generate_audio = True
        self.max_reference_total = 12
        self.card = ModelCard(
            description=node.description or "字节跳动 Seedance 2.0 统一视频生成,按输入自动切换全部形态",
            strengths=["中文语义理解强", "动作流畅", "多模态参考(图/视频/音频)", "可生成有声视频"],
            categories=["短视频", "写实", "多素材合成", "音画同步"],
            weaknesses=["高分辨率(4K)耗时较长且积分消耗高"],
            sample_prompts=["图片1为主角,音频1为背景音乐,他在草原上奔跑"],
            languages=["zh", "en"],
            speed_hint="slow",
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        if len(request.video_refs) > 3:
            raise ValidationError(f"{self.display_name} 最多接受 3 段参考视频,当前 {len(request.video_refs)} 段")
        if len(request.audio_refs) > 3:
            raise ValidationError(f"{self.display_name} 最多接受 3 段参考音频,当前 {len(request.audio_refs)} 段")
        # catalog 未声明则拒绝:2.x 官方不支持;1.5 Pro 仍暴露该端口
        if request.camera_fixed and "camera_fixed" not in self.node.inputs:
            raise ValidationError(
                f"{self.display_name} 不支持 camera_fixed(固定镜头);该参数仅 Seedance 1.0 / 1.5 可用,请关闭后重试"
            )

    async def prepare_request(self, request: GenerationRequest) -> GenerationRequest:
        """提交前预处理:参考视频时长/像素 + 参考音频时长 + 参考图短边/宽高比。

        视频:时长钳到 [min, max];像素 < 407696 时等比放大。两步合并进一趟 ffmpeg。
        音频:单段超过 15.2s(2.5 为 30.2s)裁到 15.0s(2.5 为 30.0s);
        多段合计仍超上限再按预算裁切(r2v 硬限是 audio *total* duration);
        2.x 只收 wav/mp3,其余格式转 mp3。
        图片:宽或高 < 300px 时等比放大;宽高比超出 0.40~2.50 时居中裁到 0.41 或 2.49。
        多段参考并发处理,ffmpeg 由全局闸限并发。探测/编解码失败放行原片。
        """
        return await prepare_ref_media_request(
            request,
            RefMediaPrep(
                video_min_s=self.ref_video_min_s,
                video_max_s=self.ref_video_max_s,
                video_loop_target_s=self.ref_video_loop_target_s,
                video_trim_target_s=self.ref_video_trim_target_s,
                video_min_pixels=self.ref_video_min_pixels,
                audio_max_s=self.ref_audio_max_s,
                audio_trim_target_s=self.ref_audio_trim_target_s,
                audio_total_max_s=self.ref_audio_max_s,
                audio_total_target_s=self.ref_audio_trim_target_s,
                image_log="seedance",
            ),
        )

    # ── 多供应商通道(交给通用 LoadBalancer 排序 / 熔断 / 故障切换) ──

    def _vendor_model_for(self, provider_name: str) -> Optional[str]:
        """该供应商应使用的 vendor model ID(ark 兜底 backend_model;端点即模型的供应商返回 None)。"""
        node = self.node
        vm = (node.backend_models or {}).get(provider_name) or None
        if not vm and provider_name == "ark":
            vm = node.backend_model
        return vm

    def _serves(self, provider_name: str, channel) -> bool:
        """内置供应商是否参与本节点的分发。

        - 需要 model 字段的供应商(ark):必须解析出非空 vendor model id;
        - 端点即模型的供应商(runninghub):必须在 node.backend_models 中挂名
          (值可为空串),避免"仅网关可用"的模型被错误分发到它头上。
        """
        if channel.accepts_model_field:
            return bool(self._vendor_model_for(provider_name))
        return provider_name in (self.node.backend_models or {})

    def channel_bindings(self) -> list[ChannelBinding]:
        node = self.node
        builtins = builtin_seedance_channels()
        external = channel_registry.bindings_for(node.name)

        # 节点锁死供应商家族:内置 key 命中只留该条,否则按家族收外部实例
        if node.provider:
            if not is_seedance_model_enabled_on(node.name, node.provider):
                return []
            return lock_bindings_to_provider_family(
                node.provider,
                builtins,
                external,
                builtin_vendor_model=self._vendor_model_for(node.provider),
            )

        bindings: list[ChannelBinding] = []
        for name, ch in builtins.items():
            if not is_seedance_model_enabled_on(node.name, name):
                continue
            if self._serves(name, ch):
                bindings.append(ChannelBinding(ch, vendor_model=self._vendor_model_for(name)))
        bindings.extend(external)
        return bindings

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> NodeOutput:
        return await binding.channel.invoke(
            request=request,
            node=self.node,
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )

    async def unavailable_reason(self) -> str:
        return (
            f"{self.display_name} 无可用供应商:请在 Web 控制台启用 ARK/RunningHub,"
            f"在对应「启用的模型」列表中添加 {self.name},"
            "并配置 Seedance_apikey_ark / _runninghub"
        )


def _seedance_resolution(request: GenerationRequest) -> str:
    params = request.params
    if isinstance(params, dict) and "resolution" in params:
        raw = params["resolution"]
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    if isinstance(request.resolution, str) and request.resolution.strip():
        return request.resolution.strip().lower()
    return ""


def _has_user_prompt(request: GenerationRequest) -> bool:
    if (request.prompt or "").strip():
        return True
    from ...core.schema.types import ContentItemType

    for item in request.ordered_content:
        if item.type == ContentItemType.TEXT and (item.text or "").strip():
            return True
    return False


class Seedance25VideoModel(SeedanceVideoModel):
    """Seedance 2.5:30s 连贯直出 / 50 多模态参考 / 视频编辑 / 延长 / mov 输出

    与 2.0 类型分开(独立模型名 seedance2.5 + 独立 vendor model id),
    凭证复用火山方舟 Seedance_apikey_ark。任务形态可通过 task_mode 显式指定:
      - auto: 按输入自动(文生/图生/首尾帧/多模态)
      - edit: 视频编辑(建议 ratio=adaptive, duration=-1)
      - extend: 视频延长(建议 ratio=adaptive)
    """

    MAX_IMAGES = 30
    MAX_VIDEOS = 10
    MAX_AUDIOS = 10
    MAX_REFERENCE_TOTAL = 50
    # 2.5 参考视频单段可至 30s;像素下限与 2.0 相同
    ref_video_max_s = 30.0
    ref_video_trim_target_s = 29.5
    # 2.5 官方:参考音频单段 [2,30]s、多段合计 ≤30s;留 0.2s 探测余量
    ref_audio_max_s = 30.2
    ref_audio_trim_target_s = 30.0

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
            VideoTaskShape.MULTIMODAL,
            VideoTaskShape.VIDEO_EDIT,
            VideoTaskShape.VIDEO_EXTEND,
        }
        self.supported_resolutions = ["480p", "720p", "1080p"]
        self.supports_generate_audio = True
        self.max_reference_total = self.MAX_REFERENCE_TOTAL
        self.card = ModelCard(
            description=node.description
            or "字节跳动 Seedance 2.5 统一视频生成:最长 30 秒、最多 50 多模态参考、支持编辑/延长",
            strengths=[
                "最长 30 秒连贯直出",
                "最多 50 个多模态参考(图 30 + 视频 10 + 音频 10)",
                "视频编辑 / 视频延长",
                "输出 mp4 或 mov",
                "中文语义与动作流畅",
            ],
            categories=["短视频", "长镜头", "多素材合成", "视频编辑", "视频延长"],
            weaknesses=[
                "分辨率 480p / 720p / 1080p(无 4K)",
                "不支持 camera_fixed(固定镜头;官方仅 Seedance 1.x)",
                "编辑/延长/首尾帧须 ratio=adaptive,自定义比例会异步报错",
            ],
            sample_prompts=[
                "图片1为主角,在草原上奔跑 30 秒长镜头",
                "编辑视频1:把背景换成海边日落",
                "延长视频1,接上视频2 的运镜与动作",
            ],
            languages=["zh", "en"],
            speed_hint="slow",
        )

    def validate(self, request: GenerationRequest) -> None:
        apply_seedance25_round_resolution(request)
        params = request.params if isinstance(request.params, dict) else {}
        draft_id = draft_task_id_from_request(request)
        drafting = is_draft_flag(params)
        if draft_id and not is_valid_draft_task_id(draft_id):
            raise ValidationError(f"{self.display_name} 的样片任务号无效")
        if draft_id and drafting:
            raise ValidationError(f"{self.display_name} 不能同时提交样片和成片")
        if draft_id:
            self._validate_draft_final(request)
            return
        if drafting and _seedance_resolution(request) != "480p":
            raise ValidationError(f"{self.display_name} 样片仅支持 480p")
        if not _has_user_prompt(request):
            raise ValidationError(f"{self.display_name} 缺少提示词")

        from ...utils.backends.seedance.classify import (
            request_has_av,
            count_request_images,
            request_forces_multiref,
            resolve_request_task_mode,
            resolve_request_frame_mode,
        )

        n_img = count_request_images(request)
        # 先做 2.5 专属数量上限(父类 SeedanceVideoModel 只限制视频/音频 ≤3)
        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")
        if len(request.video_refs) > self.MAX_VIDEOS:
            raise ValidationError(
                f"{self.display_name} 最多 {self.MAX_VIDEOS} 段参考视频,当前 {len(request.video_refs)} 段"
            )
        if len(request.audio_refs) > self.MAX_AUDIOS:
            raise ValidationError(
                f"{self.display_name} 最多 {self.MAX_AUDIOS} 段参考音频,当前 {len(request.audio_refs)} 段"
            )

        # 跳过 SeedanceVideoModel.validate 的 3 段音视频上限,直接走通用基类 + 本类约束
        from ...core.base.video import VideoGenerationBase

        VideoGenerationBase.validate(self, request)

        # 官方仅 1.x 支持 camera_fixed;2.5 强校验会 400 InvalidParameter
        if request.camera_fixed:
            raise ValidationError(
                f"{self.display_name} 不支持 camera_fixed(固定镜头);该参数仅 Seedance 1.0 / 1.5 可用,请关闭后重试"
            )

        task_mode = resolve_request_task_mode(request)
        frame_mode = resolve_request_frame_mode(request)
        duration = request.duration
        ratio = (request.ratio or "").strip().lower()
        has_av = request_has_av(request)

        # duration=-1 = 自动时长,文生 / 多参考 / 首尾帧 / 编辑 / 延长均合法
        if duration is not None and duration != 0 and duration != -1 and not (4 <= int(duration) <= 30):
            raise ValidationError(f"{self.display_name} 时长须为 4~30 秒或 -1(自动),当前 {duration}")

        # 官方约束:视频编辑 / 延长 / 首帧·首尾帧 必须 ratio=adaptive,自定义比例会异步报错
        # 多模态参考(带视频/音频 / frame_mode=reference / omni=reference / ≥3 张图)与纯文生可用自定义比例
        is_edit_or_extend = task_mode in ("edit", "extend")
        is_frame_driven = frame_mode == "first_last" or (
            not has_av and not request_forces_multiref(request, n_img=n_img) and 1 <= n_img <= 2 and task_mode == "auto"
        )
        if (is_edit_or_extend or is_frame_driven) and ratio and ratio != "adaptive":
            raise ValidationError(
                f"{self.display_name} 在视频编辑/延长/首帧·首尾帧任务下须使用 ratio=adaptive,"
                f"当前 {request.ratio}(自定义比例会触发上游异步报错)"
            )

        if is_edit_or_extend and not request.video_refs:
            from ...core.schema.types import MediaKind, ContentItemType

            oc_has_video = any(
                item.type == ContentItemType.VIDEO or (item.media is not None and item.media.kind == MediaKind.VIDEO)
                for item in (request.ordered_content or [])
            )
            if not oc_has_video:
                raise ValidationError(f"{self.display_name} 的 {task_mode} 任务至少需要 1 段参考视频")

    def _validate_draft_final(self, request: GenerationRequest) -> None:
        """成片只接收任务号和可重设字段;复用字段在本地拒绝。"""
        if _has_user_prompt(request):
            raise ValidationError(f"{self.display_name} 成片不能再传提示词,上游会复用样片")
        draft_id = draft_task_id_from_request(request)
        has_media = bool(request.images or request.video_refs or request.audio_refs)
        if has_media or not ordered_content_is_draft_only(request, draft_id):
            raise ValidationError(f"{self.display_name} 成片不能再传参考素材,上游会复用样片")
        if request.ratio:
            raise ValidationError(f"{self.display_name} 成片不能再传宽高比,上游会复用样片")
        if request.seed is not None:
            raise ValidationError(f"{self.display_name} 成片不能再传随机种子,上游会复用样片")
        if request.omni_reference_task_type:
            raise ValidationError(f"{self.display_name} 成片不能再传任务类型,上游会复用样片")
        params = request.params if isinstance(request.params, dict) else {}
        for key in ("task_mode", "frame_mode", "omni_reference_task_type"):
            if key not in params:
                continue
            raw = params[key]
            if isinstance(raw, str) and raw.strip():
                raise ValidationError(f"{self.display_name} 成片不能再传 {key},上游会复用样片")
        if request.camera_fixed:
            raise ValidationError(
                f"{self.display_name} 不支持 camera_fixed(固定镜头);该参数仅 Seedance 1.0 / 1.5 可用,请关闭后重试"
            )
        if _seedance_resolution(request) != "1080p":
            raise ValidationError(f"{self.display_name} 基于样片的成片仅支持 1080p")
        pinned = (request.channel or "").strip()
        if not pinned or pinned == "auto":
            raise ValidationError(f"{self.display_name} 成片必须指定样片所在通道")
        duration = request.duration
        if duration is not None and duration != 0 and duration != -1 and not (4 <= int(duration) <= 30):
            raise ValidationError(f"{self.display_name} 时长须为 4~30 秒或 -1(自动),当前 {duration}")
        from ...core.base.video import VideoGenerationBase

        VideoGenerationBase.validate(self, request)

    async def unavailable_reason(self) -> str:
        return (
            f"{self.display_name} 无可用供应商:请在 Web 控制台配置 "
            "Seedance_Enable_ark + Seedance_apikey_ark(复用火山方舟 Key)"
        )


class Seedance25FlashVideoModel(Seedance25VideoModel):
    """Seedance 2.5 Flash:更快更便宜的 2.5 档位(官方 doubao-seedance-2-5-flash-261115)

    与 seedance2.5 的差异:
      - 分辨率只有 480p / 720p(无 1080p)
      - 多模态参考上限 20(图 10 + 视频 5 + 音频 5)
      - 不支持样片 / 成片(draft / draft_task_id 直接拒绝)
    """

    MAX_IMAGES = 10
    MAX_VIDEOS = 5
    MAX_AUDIOS = 5
    MAX_REFERENCE_TOTAL = 20

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_resolutions = ["480p", "720p"]
        self.card = ModelCard(
            description=node.description or "字节跳动 Seedance 2.5 Flash:更快更便宜的 2.5 档位",
            strengths=[
                "生成速度约为 Seedance 2.5 的两倍,价格更低",
                "最长 30 秒连贯直出",
                "最多 20 个多模态参考(图 10 + 视频 5 + 音频 5)",
                "视频编辑 / 视频延长",
                "输出 mp4 或 mov",
            ],
            categories=["短视频", "长镜头", "多素材合成", "视频编辑", "视频延长"],
            weaknesses=[
                "分辨率只有 480p / 720p",
                "不支持样片 / 成片(draft)",
                "不支持 camera_fixed(固定镜头;官方仅 Seedance 1.x)",
                "编辑/延长/首尾帧须 ratio=adaptive,自定义比例会异步报错",
            ],
            sample_prompts=[
                "图片1为主角,在草原上奔跑 15 秒镜头",
                "编辑视频1:把背景换成海边日落",
            ],
            languages=["zh", "en"],
            speed_hint="fast",
        )

    def validate(self, request: GenerationRequest) -> None:
        # Flash 无样片/成片;先拦下,再走 2.5 通用校验
        params = request.params if isinstance(request.params, dict) else {}
        if is_draft_flag(params) or draft_task_id_from_request(request):
            raise ValidationError(f"{self.display_name} 不支持样片或成片,请改用 Seedance 2.5")
        super().validate(request)


class Seedance26VideoModel(Seedance25VideoModel):
    """Seedance 2.6:高动态表现、画面美感与指令遵循全面增强(doubao-seedance-2-6-261215)

    相对 2.5 的协议差异:
      - 分辨率 720p(8bit) / 1080p(10bit) / 4k(10bit),不支持 480p
      - 不支持样片 / 成片(draft / draft_task_id 仅 2.5)
      - 视频编辑任务须 ratio=adaptive 且 duration=-1
      - 支持联网搜索(web_search)与 priority(0~9) / safety_identifier
    """

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_resolutions = ["720p", "1080p", "4k"]
        self.card = ModelCard(
            description=node.description
            or "字节跳动 Seedance 2.6:高动态表现、画面美感与指令遵循全面增强,支持 720p/1080p/4K 与 30 秒直出",
            strengths=[
                "高动态表现、画面美感与指令遵循全面增强",
                "720p(8bit) / 1080p(10bit) / 4K(10bit) 输出",
                "最长 30 秒连贯直出",
                "最多 50 个多模态参考(图 30 + 视频 10 + 音频 10,支持仅音频)",
                "视频编辑 / 视频延长 / mp4 与 mov 输出 / 联网搜索",
            ],
            categories=["短视频", "长镜头", "多素材合成", "视频编辑", "视频延长"],
            weaknesses=[
                "不支持 480p 分辨率",
                "不支持样片 / 成片(draft 仅 Seedance 2.5)",
                "不支持 camera_fixed(固定镜头;官方仅 Seedance 1.x)",
                "编辑须 ratio=adaptive 且 duration=-1;延长/首帧·首尾帧须 ratio=adaptive",
                "4K 并发限流严格(最大并发 1)且积分消耗高",
            ],
            sample_prompts=[
                "一镜到底,主角穿黑色大衣依次穿过六个不同色调的房间,30 秒长镜头",
                "编辑视频1:把背景换成海边日落",
                "向后延长视频1,接上镜头运动与画面氛围",
            ],
            languages=["zh", "en", "es", "id", "ms", "th", "ar", "pt", "vi", "ja", "ko"],
            speed_hint="slow",
        )

    def validate(self, request: GenerationRequest) -> None:
        params = request.params if isinstance(request.params, dict) else {}
        if is_draft_flag(params) or draft_task_id_from_request(request):
            raise ValidationError(f"{self.display_name} 不支持样片或成片(draft 仅 Seedance 2.5 可用)")

        if isinstance(request.resolution, str) and request.resolution.strip():
            request.resolution = request.resolution.strip().lower()
        if "resolution" in params:
            raw_res = params["resolution"]
            if isinstance(raw_res, str) and raw_res.strip():
                params["resolution"] = raw_res.strip().lower()

        res = _seedance_resolution(request)
        if res and res not in self.supported_resolutions:
            allowed = ", ".join(self.supported_resolutions)
            raise ValidationError(f"{self.display_name} 不支持分辨率 {res},可选: {allowed}")

        super().validate(request)

        from ...utils.backends.seedance.classify import resolve_request_omni_hint, resolve_request_task_mode

        task_mode = resolve_request_task_mode(request)
        omni_hint = resolve_request_omni_hint(request)
        if (task_mode == "edit" or omni_hint == "edit") and request.duration is not None and request.duration != -1:
            raise ValidationError(
                f"{self.display_name} 在视频编辑任务下须使用 duration=-1(自动匹配待编辑视频时长),"
                f"当前 {request.duration}"
            )

        if "priority" in params and params["priority"] is not None:
            raw_pri = params["priority"]
            if isinstance(raw_pri, bool) or not isinstance(raw_pri, int) or not (0 <= raw_pri <= 9):
                raise ValidationError(f"{self.display_name} 的 priority 须为 0~9 整数,当前 {raw_pri!r}")

        if "safety_identifier" in params and params["safety_identifier"] is not None:
            raw_sid = params["safety_identifier"]
            if not isinstance(raw_sid, str) or len(raw_sid.strip()) > 64:
                raise ValidationError(f"{self.display_name} 的 safety_identifier 须为不超过 64 字符的字符串")


class Seedance26FlashVideoModel(Seedance26VideoModel):
    """Seedance 2.6 Flash:支持 720p 与 1080p 的高速低价档(doubao-seedance-2-6-flash-261215)

    与 seedance2.6 的差异:
      - 分辨率仅 720p / 1080p(无 480p、无 4K)
      - 速度更快、价格更低(720p 28/17 元/M, 1080p 25/15 元/M)
      - 多模态参考上限对齐 Flash 档 20(图 10 + 视频 5 + 音频 5)
    """

    MAX_IMAGES = 10
    MAX_VIDEOS = 5
    MAX_AUDIOS = 5
    MAX_REFERENCE_TOTAL = 20

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_resolutions = ["720p", "1080p"]
        self.card = ModelCard(
            description=node.description or "字节跳动 Seedance 2.6 Flash:支持 720p 和 1080p,又快又省",
            strengths=[
                "支持 720p 与 1080p 两档分辨率,速度更快、价格更低",
                "最长 30 秒连贯直出",
                "最多 20 个多模态参考(图 10 + 视频 5 + 音频 5,支持仅音频)",
                "视频编辑 / 视频延长 / mp4 与 mov 输出",
            ],
            categories=["短视频", "长镜头", "多素材合成", "视频编辑", "视频延长"],
            weaknesses=[
                "不支持 480p 与 4K 分辨率",
                "不支持样片 / 成片(draft 仅 Seedance 2.5)",
                "不支持 camera_fixed(固定镜头;官方仅 Seedance 1.x)",
                "编辑须 ratio=adaptive 且 duration=-1;延长/首帧·首尾帧须 ratio=adaptive",
            ],
            sample_prompts=[
                "图片1为主角,在草原上奔跑 15 秒镜头",
                "编辑视频1:把背景换成海边日落",
            ],
            languages=["zh", "en", "es", "id", "ms", "th", "ar", "pt", "vi", "ja", "ko"],
            speed_hint="fast",
        )


class Wan22VideoModel(VideoPipelineModel):
    """Wan 2.2:仅支持 首帧 + 尾帧 两类图,无音视频参考,无有声,≤720p(像素积)

    2026-07 收紧:Wan 2.2 仅消费首/尾帧,不再假装支持 0~9 张参考图。
    输入图片上限 = 2(首帧 + 尾帧);超过 2 张请改走 Seedance 2.0 系列。
    """

    MAX_PIXELS = 1280 * 720
    MAX_IMAGES = 2  # 首帧 + 尾帧(尾帧可缺省)

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
        }
        self.supported_ratios = []  # 空 = 任意(靠 width/height 自由指定)
        self.supports_generate_audio = False
        # Wan 2.2 至多消费首帧+尾帧两张图;多参考留给 Seedance 2.0 系列
        self.max_reference_total = self.MAX_IMAGES
        self.card = ModelCard(
            description=node.description or "Wan 2.2 本地 ComfyUI 视频生成,支持文生/图生/首尾帧",
            strengths=["本地部署零 API 费用", "中文支持良好", "宽高比可任意指定"],
            categories=["短视频", "动画", "创意视频"],
            weaknesses=[
                "仅支持首尾帧(≤2 张图),不支持多素材参考",
                "最高 720p",
                "无有声视频",
            ],
            speed_hint="normal",
        )

    def validate(self, request: GenerationRequest) -> None:
        # 音视频参考直接拒绝并给出替代建议(而非静默忽略)
        if request.video_refs or request.audio_refs:
            raise ValidationError("Wan 2.2 不支持视频/音频参考,请改用 Seedance 2.0(模型名 seedance2)")
        # 图片数量硬上限:超过 2 张明确拒绝并指向 Seedance(避免 schema 静默丢弃多余图)
        n_imgs = len(request.images)
        if n_imgs > self.MAX_IMAGES:
            raise ValidationError(
                f"Wan 2.2 仅支持首帧 + 尾帧(最多 {self.MAX_IMAGES} 张),"
                f"当前传入 {n_imgs} 张;≥3 张请改用 Seedance 2.0 / Seedance 2.0 Fast"
            )
        super().validate(request)
        if (request.resolution or "").lower() in ("1080p", "4k"):
            raise ValidationError(f"Wan 2.2 最高支持 720p,不支持 {request.resolution}")
        if request.width * request.height > self.MAX_PIXELS:
            raise ValidationError(f"Wan 2.2 最高支持 720p(约 92 万像素),当前 {request.width}x{request.height} 超限")


class HappyHorseVideoModel(VideoPipelineModel):
    """HappyHorse 1.1:文生 / 图生(首帧) / 多图参考 / 视频编辑 统一入口

    对外模型名固定 ``happyhorse1.1``;内部按输入自动映射:
    - 0 图 → happyhorse-1.1-t2v
    - 1 图 → happyhorse-1.1-i2v(首帧)
    - 2~9 图 / frame_mode=reference / 视频作参考 → happyhorse-1.1-r2v
    - 显式 task_mode=edit → happyhorse-1.1-video-edit
    """

    MAX_IMAGES = 9
    MAX_VIDEOS = 1

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.MULTIMODAL,
            VideoTaskShape.FIRST_LAST_FRAME,  # 降级为 r2v
            VideoTaskShape.VIDEO_EDIT,
        }
        self.supported_resolutions = ["480p", "720p", "1080p"]
        self.supported_ratios = [
            "16:9",
            "9:16",
            "1:1",
            "4:3",
            "3:4",
            "4:5",
            "5:4",
            "9:21",
            "21:9",
        ]
        # 原生输出有声视频且无 generate_audio 开关;标 True 避免
        # GenerationRequest.generate_audio 默认 True 触发「不支持有声」误拒。
        self.supports_generate_audio = True
        self.max_reference_total = self.MAX_IMAGES + self.MAX_VIDEOS
        self.card = ModelCard(
            description=node.description or "阿里云 HappyHorse 1.1 统一视频生成,按输入自动切换文生/图生/参考/编辑",
            strengths=[
                "文生/图生/多参考一体",
                "物理真实运动流畅",
                "最高 1080P、最长 15 秒",
                "参考图可用 [Image N] 在 prompt 中引用",
            ],
            categories=["短视频", "电商广告", "角色一致性", "视频编辑"],
            weaknesses=["无首尾帧专用端点(多图走参考生)", "不支持参考音频", "视频编辑须显式选择编辑模式"],
            sample_prompts=[
                "一只猫在草地上奔跑",
                "[Image 1]中的女性优雅转身,展开[Image 2]中的折扇",
            ],
            languages=["zh", "en"],
            speed_hint="slow",
        )

    def validate(self, request: GenerationRequest) -> None:
        if request.audio_refs:
            raise ValidationError(f"{self.display_name} 不支持参考音频,请移除音频素材")
        if len(request.video_refs) > self.MAX_VIDEOS:
            raise ValidationError(f"{self.display_name} 最多 1 段输入视频,当前 {len(request.video_refs)} 段")
        if len(request.images) > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {len(request.images)} 张")
        task_mode = str((request.params or {}).get("task_mode") or "auto").strip().lower()
        frame_mode = str((request.params or {}).get("frame_mode") or "auto").strip().lower()
        is_edit = task_mode == "edit" or frame_mode == "edit"
        from ...core.schema.types import MediaKind, ContentItemType

        oc_has_video = any(
            item.type == ContentItemType.VIDEO or (item.media is not None and item.media.kind == MediaKind.VIDEO)
            for item in (request.ordered_content or [])
        )
        if not is_edit and (request.video_refs or oc_has_video):
            raise ValidationError(
                f"{self.display_name} 仅在「视频编辑」模式下接受输入视频;多参考 / 首尾帧请移除视频,或切换到视频编辑"
            )
        if is_edit:
            if not request.video_refs and not oc_has_video:
                raise ValidationError(f"{self.display_name} 的视频编辑模式需要 1 段输入视频")
            res = request.resolution or request.params.get("resolution") or "1080p"
            if str(res).lower() in ("480p", "4k"):
                raise ValidationError(f"{self.display_name} 视频编辑仅支持 720p / 1080p,当前 {res}")
        super().validate(request)

    def channel_bindings(self) -> list[ChannelBinding]:
        node = self.node
        builtins = builtin_happyhorse_channels()
        external = channel_registry.bindings_for(node.name)

        if node.provider:
            return lock_bindings_to_provider_family(
                node.provider,
                builtins,
                external,
                builtin_vendor_model=None,
            )

        bindings: list[ChannelBinding] = []
        for _name, ch in builtins.items():
            # vendor_model 留空:通道内按形态自动解析 t2v/i2v/r2v/edit
            bindings.append(ChannelBinding(ch, vendor_model=None))
        bindings.extend(external)
        return bindings

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> NodeOutput:
        return await binding.channel.invoke(
            request=request,
            node=self.node,
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )

    async def unavailable_reason(self) -> str:
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            return await binding.channel.unavailable_reason()
        return f"{self.display_name} 无可用供应商"


class MiniMaxH3VideoModel(VideoPipelineModel):
    """MiniMax H3:官方四种模式(文生 / 图生首帧或尾帧 / 首尾帧 / 全能参考)

    与 Seedance 2.0/2.5 同构:task_mode 显式选模式,frame_mode 细化图片角色。
    任务 id 走 vendor_task_id 支持 resume_poll;发往上游后不支持取消。
    """

    MAX_IMAGES = 9
    MAX_VIDEOS = 3
    MAX_AUDIOS = 3
    MAX_REFERENCE_TOTAL = 12
    MAX_PROMPT_CHARS = 7000
    ref_video_min_s = 2.0
    ref_video_max_s = 15.0
    ref_video_loop_target_s = 2.5
    ref_video_trim_target_s = 14.5
    ref_audio_min_s = 2.0
    ref_audio_max_s = 15.0
    ref_audio_loop_target_s = 2.5
    ref_audio_trim_target_s = 14.5
    ref_av_total_max_s = 15.0

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
            VideoTaskShape.MULTIMODAL,
        }
        self.supported_resolutions = ["768p", "2k"]
        self.supported_ratios = [
            "21:9",
            "16:9",
            "4:3",
            "1:1",
            "3:4",
            "9:16",
        ]
        # 原生有声,无 generate_audio 开关;标 True 避免默认 True 被基类误拒
        self.supports_generate_audio = True
        self.max_reference_total = self.MAX_REFERENCE_TOTAL
        self.card = ModelCard(
            description=node.description
            or "MiniMax H3 四种模式:文生 / 图生(首帧或尾帧) / 首尾帧 / 全能参考,768P 或 2K 直出",
            strengths=[
                "2K 直出",
                "文生 / 图生 / 首尾帧 / 全能参考四种模式",
                "原生立体声音轨",
                "复用 MiniMax API Key",
            ],
            categories=["短视频", "多素材合成", "院线预告", "音画同步"],
            weaknesses=[
                "需按量开通 H3",
                "时长仅 4~15 秒",
                "运行中任务无法远程取消(仅排队中可取消)",
            ],
            sample_prompts=[
                "一只橘猫在阳光下的窗台上伸懒腰,镜头缓慢推进",
                "图片1为主角,音频1为配乐,他在海边迎风奔跑",
            ],
            languages=["zh", "en"],
            speed_hint="slow",
        )

    def validate(self, request: GenerationRequest) -> None:
        from ...utils.backends.minimax.h3_classify import (
            TASK_MODE_I2V,
            TASK_MODE_T2V,
            TASK_MODE_REFERENCE,
            TASK_MODE_FIRST_LAST,
            snap_h3_ratio,
            classify_minimax_h3,
        )

        # 目录与上游都不吃 adaptive/auto;残留值钳到 16:9,避免旧节点直接 400。
        request.ratio = snap_h3_ratio(request.ratio)
        super().validate(request)
        prompt = (request.prompt or "").strip()
        if not prompt:
            raise ValidationError(f"{self.display_name} 必须填写提示词")
        if len(prompt) > self.MAX_PROMPT_CHARS:
            raise ValidationError(f"{self.display_name} 提示词最长 {self.MAX_PROMPT_CHARS} 字符,当前 {len(prompt)}")

        duration = request.duration
        if duration is not None and duration != 0 and not (4 <= int(duration) <= 15):
            raise ValidationError(f"{self.display_name} 时长须为 4~15 秒,当前 {duration}")

        spec = classify_minimax_h3(request)
        n_img = len(spec.images())
        n_vid = len(spec.videos())
        n_aud = len(spec.audios())
        task_raw = spec.params["task_mode"] if "task_mode" in spec.params else "auto"
        task_mode = task_raw if isinstance(task_raw, str) else "auto"

        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")
        if n_vid > self.MAX_VIDEOS:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_VIDEOS} 段参考视频,当前 {n_vid} 段")
        if n_aud > self.MAX_AUDIOS:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_AUDIOS} 段参考音频,当前 {n_aud} 段")
        if n_img + n_vid + n_aud > self.MAX_REFERENCE_TOTAL:
            raise ValidationError(
                f"{self.display_name} 参考素材合计最多 {self.MAX_REFERENCE_TOTAL} 个,当前 {n_img + n_vid + n_aud} 个"
            )

        has_av = n_vid > 0 or n_aud > 0
        if spec.shape in (VideoTaskShape.IMAGE2VIDEO, VideoTaskShape.FIRST_LAST_FRAME) and has_av:
            raise ValidationError(
                f"{self.display_name} 的图生/首尾帧模式不能同时传参考视频或音频;请改用「全能参考」模式,或移除音视频素材"
            )
        if spec.shape == VideoTaskShape.IMAGE2VIDEO and n_img > 1:
            raise ValidationError(f"{self.display_name} 的图生模式只接受 1 张图,当前 {n_img} 张")
        if spec.shape == VideoTaskShape.FIRST_LAST_FRAME and n_img > 2:
            raise ValidationError(f"{self.display_name} 的首尾帧模式最多 2 张图,当前 {n_img} 张")

        if task_mode == TASK_MODE_T2V and (n_img or has_av):
            raise ValidationError(f"{self.display_name} 的文生模式不能传图片/视频/音频,请改用对应模式")
        if task_mode == TASK_MODE_I2V and n_img < 1:
            raise ValidationError(f"{self.display_name} 的图生模式需要 1 张首帧或尾帧图片")
        if task_mode == TASK_MODE_FIRST_LAST and n_img < 1:
            raise ValidationError(f"{self.display_name} 的首尾帧模式至少需要 1 张图(首帧和/或尾帧)")
        if task_mode == TASK_MODE_REFERENCE and n_img + n_vid + n_aud < 1:
            raise ValidationError(f"{self.display_name} 的全能参考模式至少需要 1 个图片/视频/音频素材")

    async def unavailable_reason(self) -> str:
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            return await binding.channel.unavailable_reason()
        return f"{self.display_name} 无可用供应商"

    async def prepare_request(self, request: GenerationRequest) -> GenerationRequest:
        """参考视频/音频时长钳位 + 参考图短边/宽高比(复用 Seedance ffmpeg 预处理)。

        单段钳到 [2,15]s;多段合计若仍 >15s,再按预算裁到 ~14.5s,不拒请求。
        """
        return await prepare_ref_media_request(
            request,
            RefMediaPrep(
                video_min_s=self.ref_video_min_s,
                video_max_s=self.ref_video_max_s,
                video_loop_target_s=self.ref_video_loop_target_s,
                video_trim_target_s=self.ref_video_trim_target_s,
                video_min_pixels=0,
                audio_max_s=self.ref_audio_max_s,
                audio_trim_target_s=self.ref_audio_trim_target_s,
                audio_min_s=self.ref_audio_min_s,
                audio_loop_target_s=self.ref_audio_loop_target_s,
                h3_audio=True,
                total_max_s=self.ref_av_total_max_s,
                total_target_s=self.ref_video_trim_target_s,
                reject_unprobeable_audio=True,
                image_log="minimax_h3",
            ),
        )

    def channel_bindings(self) -> list[ChannelBinding]:
        node = self.node
        builtins = builtin_minimax_h3_channels()
        external = channel_registry.bindings_for(node.name)
        if node.provider:
            return lock_bindings_to_provider_family(
                node.provider,
                builtins,
                external,
                builtin_vendor_model="MiniMax-H3",
            )
        bindings: list[ChannelBinding] = [ChannelBinding(ch, vendor_model="MiniMax-H3") for ch in builtins.values()]
        bindings.extend(external)
        return bindings

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> NodeOutput:
        return await binding.channel.invoke(
            request=request,
            node=self.node,
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )


class Wan30VideoModel(VideoPipelineModel):
    """万相 3.0:对齐 Seedance 2.0 的文生 / 首帧 / 首尾帧 / 多参考,另加参考文件

    官方 media:first_frame / last_frame 与 reference_* / file / link 互斥。
    任务 id 走 vendor_task_id 支持 resume_poll;发往上游后不支持取消。
    """

    MAX_IMAGES = 10
    MAX_VIDEOS = 5
    MAX_AUDIOS = 5
    MAX_PROMPT_CHARS = 20000
    ref_video_min_s = 1.0
    ref_video_max_s = 15.0
    ref_video_loop_target_s = 2.5
    ref_video_trim_target_s = 14.5
    ref_video_min_pixels = 407696
    ref_audio_max_s = 15.0
    ref_audio_trim_target_s = 14.5

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
            VideoTaskShape.MULTIMODAL,
        }
        self.supported_resolutions = ["480p", "720p", "1080p"]
        self.supported_ratios = ["adaptive", "16:9", "4:3", "1:1", "3:4", "9:16"]
        self.supports_generate_audio = True
        self.max_reference_total = self.MAX_IMAGES + self.MAX_VIDEOS + self.MAX_AUDIOS
        self.card = ModelCard(
            description=node.description or "万相 3.0 统一视频生成:文生/首帧/首尾帧/多参考,另支持 PDF 等参考文件",
            strengths=[
                "文生 / 首帧 / 首尾帧 / 图+视频+音频多参考",
                "参考 PDF/PPT/文档 或网页生视频",
                "最高 1080P、最长 30 秒",
                "复用 DashScope API Key",
            ],
            categories=["短视频", "多素材合成", "文档生视频", "音画同步"],
            weaknesses=["邀测中", "首尾帧不能与参考音视频/文件混用", "参考视频/音频合计各不超过 15 秒"],
            sample_prompts=[
                "图片1为主角,音频1为配乐,他在海边迎风奔跑",
                "根据这份产品手册做一支极简科技广告",
            ],
            languages=["zh", "en"],
            speed_hint="slow",
        )

    def shape_of(self, request: GenerationRequest) -> VideoTaskShape:
        from ...utils.backends.wan30.classify import classify_wan30

        return classify_wan30(request).shape

    def validate(self, request: GenerationRequest) -> None:
        from ...utils.backends.wan30.classify import file_url_of, link_url_of, classify_wan30

        file_url = file_url_of(request.params or {})
        link_url = link_url_of(request.params or {})
        if file_url and link_url:
            raise ValidationError(f"{self.display_name} 的参考文件与网页链接不能同时使用,请只保留一项")

        spec = classify_wan30(request)
        n_img = len(spec.images())
        n_vid = len(spec.videos())
        n_aud = len(spec.audios())
        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")
        if n_vid > self.MAX_VIDEOS:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_VIDEOS} 段参考视频,当前 {n_vid} 段")
        if n_aud > self.MAX_AUDIOS:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_AUDIOS} 段参考音频,当前 {n_aud} 段")

        prompt = (request.prompt or "").strip()
        if len(prompt) > self.MAX_PROMPT_CHARS:
            raise ValidationError(f"{self.display_name} 提示词最长 {self.MAX_PROMPT_CHARS} 字符,当前 {len(prompt)}")

        duration = request.duration
        if duration is not None and duration != 0 and duration != -1 and not (2 <= int(duration) <= 30):
            raise ValidationError(f"{self.display_name} 时长须为 2~30 秒或 -1(智能时长),当前 {duration}")

        frame_like = spec.shape in (VideoTaskShape.IMAGE2VIDEO, VideoTaskShape.FIRST_LAST_FRAME)
        if frame_like and (n_vid or n_aud or file_url or link_url):
            raise ValidationError(
                f"{self.display_name} 的首帧/首尾帧不能同时传参考视频、音频、文件或网页;"
                "请改用 frame_mode=reference,或移除这些素材"
            )
        has_media = bool(n_img or n_vid or n_aud or file_url or link_url)
        if spec.shape == VideoTaskShape.TEXT2VIDEO and not prompt:
            raise ValidationError(f"{self.display_name} 文生视频需要填写提示词")
        if not prompt and not has_media:
            raise ValidationError(f"{self.display_name} 需要提示词或至少 1 个参考素材(图/视频/音频/文件/网页)")

        super().validate(request)

    async def prepare_request(self, request: GenerationRequest) -> GenerationRequest:
        return await prepare_ref_media_request(
            request,
            RefMediaPrep(
                video_min_s=self.ref_video_min_s,
                video_max_s=self.ref_video_max_s,
                video_loop_target_s=self.ref_video_loop_target_s,
                video_trim_target_s=self.ref_video_trim_target_s,
                video_min_pixels=self.ref_video_min_pixels,
                audio_max_s=self.ref_audio_max_s,
                audio_trim_target_s=self.ref_audio_trim_target_s,
                image_log="seedance",
            ),
        )

    def channel_bindings(self) -> list[ChannelBinding]:
        node = self.node
        builtins = builtin_wan30_channels()
        external = channel_registry.bindings_for(node.name)
        if node.provider:
            return lock_bindings_to_provider_family(
                node.provider,
                builtins,
                external,
                builtin_vendor_model="wan3.0-video",
            )
        bindings: list[ChannelBinding] = [ChannelBinding(ch, vendor_model="wan3.0-video") for ch in builtins.values()]
        bindings.extend(external)
        return bindings

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> NodeOutput:
        return await binding.channel.invoke(
            request=request,
            node=self.node,
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )

    async def unavailable_reason(self) -> str:
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            return await binding.channel.unavailable_reason()
        return f"{self.display_name} 无可用供应商"


class GeminiOmniVideoModel(VideoPipelineModel):
    """Gemini Omni 视频(Interactions API):文生/图生/首尾帧/多图参考/视频编辑续拍

    任务 id 走 vendor_task_id 支持 resume_poll;发往上游后不支持取消。
    原生音频常开(上游无静音开关,generate_audio 端口不暴露)。
    """

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
            VideoTaskShape.MULTIMODAL,
        }
        self.supports_generate_audio = True
        # 官方上限:6 图 + 3 视频(11~15s 时仅 1 视频);audio 上游不收
        self.max_reference_total = 9
        self.card = ModelCard(
            description=node.description or "Gemini Omni 1.2 Flash 视频生成/编辑",
            strengths=["原生音频", "最多 15s", "视频编辑与续拍", "6 图主体一致性参考"],
            categories=["短视频", "写实", "音画同步"],
            weaknesses=["4K 为放大档耗时与积分更高"],
            sample_prompts=["霓虹城市的雨夜航拍,镜头缓慢推进,环境声真实"],
            languages=["zh", "en"],
            speed_hint="slow",
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        from ...core.schema.types import ContentItemType
        from ...utils.mappers.gemini_omni import iter_video_refs, iter_image_bytes

        # 与 mapper 同一去重口径(并集),不是 max(flat,oc):flat+OC 合起来超 6 也拒
        n_images = len(iter_image_bytes(request))
        if n_images > 6:
            raise ValidationError(f"{self.display_name} 最多接受 6 张参考图,当前 {n_images} 张")
        n_videos = len(iter_video_refs(request))
        if request.audio_refs or any(
            it.type == ContentItemType.AUDIO and it.media is not None for it in request.ordered_content
        ):
            raise ValidationError(f"{self.display_name} 不接受参考音频")
        # 原生音频常开,上游无静音开关;显式传 False 是契约误解,直接拒
        if request.generate_audio is False:
            raise ValidationError(f"{self.display_name} 输出恒含原生音频,不支持 generate_audio=False")
        try:
            raw_dur = request.duration if request.duration is not None else (request.params or {}).get("duration")
            dur = float(raw_dur) if raw_dur is not None else 10.0
        except (TypeError, ValueError):
            dur = 10.0
        # 官方:11~15s 输出仅收 1 段 ≤3s 参考视频;3~10s 最多 3 段
        if dur > 10 and n_videos > 1:
            raise ValidationError(f"{self.display_name} 输出超 10s 时最多 1 段参考视频(≤3s),当前 {n_videos} 段")
        if n_videos > 3:
            raise ValidationError(f"{self.display_name} 最多接受 3 段参考视频,当前 {n_videos} 段")

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...utils.backends.gemini_omni.channel import GeminiOmniChannel

        bindings = [
            ChannelBinding(
                GeminiOmniChannel(logical_model=self.name),
                vendor_model=self.node.backend_model,
            )
        ]
        bindings.extend(channel_registry.bindings_for(self.name))
        return bindings

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> NodeOutput:
        return await binding.channel.invoke(
            request=request,
            node=self.node,
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )

    async def unavailable_reason(self) -> str:
        notes: list[str] = []
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            notes.append(f"{binding.channel.name}: {await binding.channel.unavailable_reason()}")
        if notes:
            return f"{self.display_name} 无可用供应商({'; '.join(notes)})"
        return f"{self.display_name} 无可用供应商:请配置 Gemini 或外部供应商插件"


class HappyWanVideoModel(VideoPipelineModel):
    """HappyWan:文生 / 首帧 / 尾帧 / 首尾帧 / 全能参考(≤70) / 编辑 / 续写。

    阿里云百炼业务空间专属域名({WorkspaceId}.{region}.maas.aliyuncs.com) + fal / 外部插件通道。
    """

    MAX_IMAGES = 50
    MAX_VIDEOS = 10
    MAX_AUDIOS = 10
    MAX_REFERENCE_TOTAL = 70
    MAX_PROMPT_CHARS = 25000
    ref_video_min_s = 2.0
    ref_video_max_s = 45.0
    ref_video_loop_target_s = 2.5
    ref_video_trim_target_s = 44.5
    ref_video_min_pixels = 407696
    ref_audio_max_s = 45.0
    ref_audio_trim_target_s = 44.5

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.supported_shapes = {
            VideoTaskShape.TEXT2VIDEO,
            VideoTaskShape.IMAGE2VIDEO,
            VideoTaskShape.FIRST_LAST_FRAME,
            VideoTaskShape.MULTIMODAL,
            VideoTaskShape.VIDEO_EDIT,
            VideoTaskShape.VIDEO_EXTEND,
        }
        self.supported_resolutions = ["480p", "720p", "1080p"]
        self.supported_ratios = ["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]
        self.supports_generate_audio = True
        self.max_reference_total = self.MAX_REFERENCE_TOTAL
        self.card = ModelCard(
            description=node.description or "阿里云百炼 HappyWan 统一视频生成:最长 45 秒,支持多参考/编辑/续写",
            strengths=[
                "最长 45 秒输出与最长 45 秒音视频参考",
                "最多 70 个多模态参考(50 图 / 10 视频 / 10 音频)",
                "支持首帧 / 尾帧 / 首尾帧 / 全能参考 / 视频编辑 / 视频续写",
                "支持返回尾帧图与 MP4 / MOV 输出",
            ],
            categories=["短视频", "长视频", "多素材合成", "视频编辑", "音画同步"],
            weaknesses=[
                "官方直连仅支持阿里云百炼业务空间专属域名(不支持 dashscope.aliyuncs.com)",
                "视频编辑强制 adaptive 且自动使用 -1 时长;视频续写仅接受视频素材",
            ],
            sample_prompts=[
                "图1为主角,视频1为运镜参考,音频1为配乐,在雨夜霓虹街区奔跑",
                "将视频1中的背景替换为雪山日落,保持主体动作一致",
            ],
            languages=["zh", "en"],
            speed_hint="medium" if node.name == "happywan-prime" else "slow",
        )

    def shape_of(self, request: GenerationRequest) -> VideoTaskShape:
        from ...utils.backends.happywan.classify import classify_happywan

        return classify_happywan(request).shape

    def validate(self, request: GenerationRequest) -> None:
        from ...utils.backends.happywan.classify import classify_happywan

        spec = classify_happywan(request)
        n_img = len(spec.images())
        n_vid = len(spec.videos())
        n_aud = len(spec.audios())
        total_media = n_img + n_vid + n_aud

        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")
        if n_vid > self.MAX_VIDEOS:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_VIDEOS} 段参考视频,当前 {n_vid} 段")
        if n_aud > self.MAX_AUDIOS:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_AUDIOS} 段参考音频,当前 {n_aud} 段")
        if total_media > self.MAX_REFERENCE_TOTAL:
            raise ValidationError(
                f"{self.display_name} 参考素材合计最多 {self.MAX_REFERENCE_TOTAL} 个,当前 {total_media} 个"
            )

        prompt = (request.prompt or "").strip()
        if len(prompt) > self.MAX_PROMPT_CHARS:
            raise ValidationError(f"{self.display_name} 提示词最长 {self.MAX_PROMPT_CHARS} 字符,当前 {len(prompt)}")

        duration = request.duration
        if duration is None and isinstance(request.params, dict) and "duration" in request.params:
            raw_dur = request.params["duration"]
            if isinstance(raw_dur, int) and not isinstance(raw_dur, bool):
                duration = raw_dur
        if duration is not None and duration != 0 and duration != -1 and not (2 <= int(duration) <= 45):
            raise ValidationError(f"{self.display_name} 时长须为 2~45 秒或 -1(智能时长),当前 {duration}")

        if spec.output_format and spec.output_format not in ("mp4", "mov"):
            raise ValidationError(f"{self.display_name} 输出格式仅支持 mp4 / mov,当前 {spec.output_format}")

        frame_like = spec.shape in (VideoTaskShape.IMAGE2VIDEO, VideoTaskShape.FIRST_LAST_FRAME)
        if frame_like and (n_vid or n_aud):
            raise ValidationError(
                f"{self.display_name} 的首帧/尾帧/首尾帧不能同时传参考视频或音频;"
                "请改用 frame_mode=reference,或移除音视频素材"
            )
        if spec.shape == VideoTaskShape.IMAGE2VIDEO and n_img > 1:
            raise ValidationError(f"{self.display_name} 的单帧图生模式只接受 1 张图片,当前 {n_img} 张")
        if spec.shape == VideoTaskShape.FIRST_LAST_FRAME and n_img > 2:
            raise ValidationError(f"{self.display_name} 的首尾帧模式最多接受 2 张图片,当前 {n_img} 张")

        if spec.shape == VideoTaskShape.VIDEO_EDIT:
            if n_vid < 1:
                raise ValidationError(f"{self.display_name} 视频编辑模式需要至少 1 段参考视频")
            if spec.ratio and spec.ratio != "adaptive":
                raise ValidationError(f"{self.display_name} 视频编辑模式 ratio 必须为 adaptive,当前 {spec.ratio}")
        elif spec.shape == VideoTaskShape.VIDEO_EXTEND:
            if n_vid < 1:
                raise ValidationError(f"{self.display_name} 视频续写模式需要至少 1 段参考视频")
            if n_img > 0 or n_aud > 0:
                raise ValidationError(f"{self.display_name} 视频续写模式仅接受参考视频,不可同时传入参考图片或音频")
            if spec.ratio and spec.ratio != "adaptive":
                raise ValidationError(f"{self.display_name} 视频续写模式 ratio 必须为 adaptive,当前 {spec.ratio}")

        has_media = total_media > 0
        if spec.shape == VideoTaskShape.TEXT2VIDEO and not prompt:
            raise ValidationError(f"{self.display_name} 文生视频需要填写提示词")
        if not prompt and not has_media:
            raise ValidationError(f"{self.display_name} 需要提示词或至少 1 个参考素材(图/视频/音频)")

        super().validate(request)

    async def prepare_request(self, request: GenerationRequest) -> GenerationRequest:
        return await prepare_ref_media_request(
            request,
            RefMediaPrep(
                video_min_s=self.ref_video_min_s,
                video_max_s=self.ref_video_max_s,
                video_loop_target_s=self.ref_video_loop_target_s,
                video_trim_target_s=self.ref_video_trim_target_s,
                video_min_pixels=self.ref_video_min_pixels,
                audio_max_s=self.ref_audio_max_s,
                audio_trim_target_s=self.ref_audio_trim_target_s,
                total_max_s=self.ref_video_max_s,
                total_target_s=self.ref_video_trim_target_s,
                image_log="happywan",
            ),
        )

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...utils.backends.fal.channel import fal_binding

        node = self.node
        vendor_model = node.backend_model or "happywan"
        builtins = builtin_happywan_channels(
            dashscope_model=node.name,
            display_name=node.display_name,
        )
        external = channel_registry.bindings_for(node.name)
        if node.provider:
            return lock_bindings_to_provider_family(
                node.provider,
                builtins,
                external,
                builtin_vendor_model=vendor_model,
            )
        bindings: list[ChannelBinding] = [ChannelBinding(ch, vendor_model=vendor_model) for ch in builtins.values()]
        if node.name == "happywan":
            bindings.append(fal_binding("happywan"))
        bindings.extend(external)
        return bindings

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> NodeOutput:
        return await binding.channel.invoke(
            request=request,
            node=self.node,
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )

    async def unavailable_reason(self) -> str:
        notes: list[str] = []
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            notes.append(f"{binding.channel.name}: {await binding.channel.unavailable_reason()}")
        if notes:
            return f"{self.display_name} 无可用供应商({'; '.join(notes)})"
        return f"{self.display_name} 无可用供应商"


__all__ = [
    "SeedanceVideoModel",
    "Seedance25VideoModel",
    "Wan22VideoModel",
    "HappyHorseVideoModel",
    "HappyWanVideoModel",
    "MiniMaxH3VideoModel",
    "Wan30VideoModel",
    "GeminiOmniVideoModel",
]
