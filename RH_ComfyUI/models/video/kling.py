"""可灵视频。按模型能力拆开路径、校验与计费。"""

from __future__ import annotations

import asyncio
from typing import ClassVar

from gsuid_core.logger import logger

from ..bridge import VideoPipelineModel
from ...core.base.errors import ValidationError
from ...utils.core.types import PortSpec, PortType, CapabilityManifest
from ...utils.core.request import TaskType, GenerationRequest
from ...utils.core.pipeline import NodeDef
from ...core.channels.channel import ChannelBinding
from ...utils.backends.kling.draft import (
    is_kling_draft_flag,
    kling_draft_id_from_request,
    apply_kling45_round_resolution,
)
from ...utils.backends.kling.billing import video_yuan, cny_to_points, video_point_bounds
from ...utils.backends.kling.catalog import VIDEO_RATIOS, VIDEO_RATIOS_40, VIDEO_RATIOS_45
from ...utils.backends.kling.channel import bindings_for
from ...utils.backends.kling.payload import prepare
from ...utils.backends.seedance.spec import VideoTaskShape

_RATIOS = list(VIDEO_RATIOS)
_RATIOS_40 = list(VIDEO_RATIOS_40)
_RATIOS_45 = list(VIDEO_RATIOS_45)


class _KlingVideo(VideoPipelineModel):
    """子类只填身份和能力。校验、计费、通道都走可灵客户端。"""

    _name: ClassVar[str] = ""
    _display: ClassVar[str] = ""
    _description: ClassVar[str] = ""
    _knowledge: ClassVar[str] = ""
    _resolutions: ClassVar[list[str]] = ["720p", "1080p"]
    _duration: ClassVar[tuple[int, int]] = (3, 15)
    _max_images: ClassVar[int] = 1
    _allow_video: ClassVar[bool] = False
    _max_videos: ClassVar[int] = 1
    _ratios: ClassVar[list[str]] = _RATIOS
    _ratio_default: ClassVar[str] = "16:9"
    _prompt_required: ClassVar[bool] = True
    _prompt_help: ClassVar[str] = "视频描述"
    _point_cost: ClassVar[int] = 400
    _priority: ClassVar[int] = 48
    _audio_help: ClassVar[str] = "是否生成有声视频"
    _images_help: ClassVar[str] = "0 张为文生。1 张为首帧。支持尾帧的模型可以再给 1 张。"
    _video_role_help: ClassVar[str] = "feature: 特征参考,只可配首帧且无声。base: 编辑该视频,不能配首尾帧。"

    def __init__(self) -> None:
        super().__init__(self.node_def())
        # 请求默认 generate_audio=True。端口打开后基类才不会误拒。
        self.supports_generate_audio = True

    @classmethod
    def node_def(cls) -> NodeDef:
        inputs: dict[str, PortSpec] = {
            "prompt": PortSpec(
                type=PortType.TEXT,
                required=cls._prompt_required,
                title="提示词",
                description=cls._prompt_help,
            ),
            "images": PortSpec(
                type=PortType.LIST,
                item_type=PortType.IMAGE,
                min_items=0,
                max_items=cls._max_images,
                title="参考图片",
                description=cls._images_help,
            ),
            "ratio": PortSpec(
                type=PortType.ENUM,
                default=cls._ratio_default,
                values=list(cls._ratios),
                title="宽高比",
                description=(
                    "文生视频与多图参考使用。首尾帧图生跟随首帧,不单独传纵横比。"
                    if cls._name == "kling-4.5-preview"
                    else "文生视频使用。图生视频跟随首帧,不单独传纵横比。"
                ),
            ),
            "resolution": PortSpec(
                type=PortType.ENUM,
                default=cls._resolutions[0],
                values=list(cls._resolutions),
                title="分辨率",
                description="输出清晰度",
            ),
            "duration": PortSpec(
                type=PortType.INTEGER,
                default=5,
                minimum=cls._duration[0],
                maximum=cls._duration[1],
                title="时长",
                description=f"秒,{cls._duration[0]}~{cls._duration[1]}。部分模型只接受 5 或 10。",
            ),
            "generate_audio": PortSpec(
                type=PortType.BOOLEAN,
                default=True,
                title="有声",
                description=cls._audio_help,
            ),
            "watermark": PortSpec(
                type=PortType.BOOLEAN,
                default=False,
                title="水印",
                description="是否同时生成带水印的结果",
            ),
        }
        if cls._allow_video:
            inputs["video_refs"] = PortSpec(
                type=PortType.LIST,
                item_type=PortType.VIDEO,
                max_items=cls._max_videos,
                title="参考视频",
                description="只接受可访问的 URL。video_role=feature 为特征参考,base 为待编辑视频。",
            )
            inputs["video_role"] = PortSpec(
                type=PortType.ENUM,
                default="feature",
                values=["feature", "base"],
                value_titles={"feature": "特征参考", "base": "待编辑视频"},
                title="视频角色",
                description=cls._video_role_help,
            )
        if cls._name == "kling-4.5-preview":
            inputs["frame_mode"] = PortSpec(
                type=PortType.ENUM,
                default="auto",
                values=["auto", "first_last", "reference"],
                title="多图角色",
                description=(
                    "图生视频图片角色(首尾帧与多图参考不可混用):\n"
                    "  - auto: 1~2 张默认首尾帧,3~9 张默认多图参考\n"
                    "  - first_last: 首帧或首尾帧(1~2 张,画面比例跟随首帧)\n"
                    "  - reference: 多图参考(1~9 张,支持自定义宽高比,提示词用 @image_1/@image_2 引用)"
                ),
            )
            inputs["prompt_mode"] = PortSpec(
                type=PortType.ENUM,
                default="director",
                values=["director", "precision"],
                value_titles={"director": "导演模式", "precision": "精准模式(白名单)"},
                title="提示词模式",
                description="默认 director;precision 需白名单开通。正片轮次不传。",
            )
            inputs["draft"] = PortSpec(
                type=PortType.BOOLEAN,
                default=False,
                title="样片",
                description="先生成 480p 样片,积分与普通 480p 相同。其它分辨率也会改成 480p。与 draft_task_id 互斥。",
            )
            inputs["draft_task_id"] = PortSpec(
                type=PortType.STRING,
                required=False,
                title="样片ID",
                description=(
                    "480p 样片返回的 draft_id(outputs[].id,也兼容样片任务号),用来生成 1080p 正片。"
                    "不能再传提示词、素材、宽高比与 prompt_mode。"
                    "duration 只参与本地计价,不会上行。有效期 14 天,且须走样片同一通道。"
                ),
            )
        if cls._name in {"kling-4.0", "kling-4.0-flash"}:
            role_titles = {"first": "首帧", "middle": "中间帧", "last": "尾帧", "refer": "参考图"}
            inputs["frame_roles"] = PortSpec(
                type=PortType.LIST,
                item_type=PortType.TEXT,
                max_items=10,
                values=(["first", "middle", "last", "refer"] if cls._name == "kling-4.0" else ["first", "refer"]),
                value_titles=role_titles,
                title="关键帧角色",
                description=(
                    "与参考图片一一对应:first/middle/last/refer。"
                    "缺省按位置:首图首帧、末图尾帧、其余中间帧。refer 为纯参考图(走 Omni)。"
                    if cls._name == "kling-4.0"
                    else "与参考图片一一对应:first/refer。缺省首图=首帧、其余=参考图(走 Omni)。"
                ),
            )
        if cls._name == "kling-3.0":
            inputs["multi_shot"] = PortSpec(
                type=PortType.BOOLEAN,
                default=True,
                title="多镜头",
                description="关闭后,提示词里的分镜格式也不会切成多镜头。",
            )
            inputs["omni"] = PortSpec(
                type=PortType.BOOLEAN,
                default=False,
                title="Omni",
                description="打开后走 Omni 接口。有参考视频、主体或 3 张以上图片时也会自动走 Omni。",
            )
        return NodeDef(
            name=cls._name,
            display_name=cls._display,
            task_type=TaskType.VIDEO,
            backend="kling",
            backend_model=cls._name,
            point_cost=cls._point_cost,
            description=cls._description,
            knowledge_content=cls._knowledge,
            requirements=["Kling_API_Key"],
            mode="programmatic",
            inputs=inputs,
            outputs={"video": PortSpec(type=PortType.OUTPUT_VIDEO, description="生成的视频")},
            capabilities=CapabilityManifest(supported_tasks=["video"], mode="async_poll", priority=cls._priority),
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        prepare(self.name, request)

    async def prepare_request(self, request: GenerationRequest) -> GenerationRequest:
        """参考图提交前自动兜底：短边不足 300px 等比放大，宽高比超出 2:5–5:2 补白边。"""
        request = await super().prepare_request(request)
        if not request.images and not request.ordered_content:
            return request
        from ...utils.core.types import ContentItem, ContentItemType
        from ...utils.image_process import prepare_seedance_image_ref, prepare_seedance_image_bytes_async

        if request.images:
            prepared = await asyncio.gather(*[prepare_seedance_image_bytes_async(raw) for raw in request.images])
            out_images: list[bytes] = []
            for data, info in prepared:
                if info:
                    logger.info(f"[{self.display_name}] 参考图预处理: {info}")
                out_images.append(data)
            request.images = out_images
        if request.ordered_content:

            async def _prep_oc_item(item: ContentItem) -> ContentItem:
                if item.type != ContentItemType.IMAGE or item.media is None:
                    return item
                new_media = await prepare_seedance_image_ref(item.media)
                if new_media is item.media:
                    return item
                return ContentItem(type=item.type, media=new_media, role=item.role, text=item.text)

            request.ordered_content = list(
                await asyncio.gather(*[_prep_oc_item(item) for item in request.ordered_content])
            )
        return request

    def estimate_cost(self, request: GenerationRequest) -> int:
        return cny_to_points(prepare(self.name, request, for_estimate=True).yuan)

    def point_range(self) -> tuple[int, int]:
        return video_point_bounds(self.name)

    def channel_bindings(self) -> list[ChannelBinding]:
        return bindings_for(self.name)

    async def unavailable_reason(self) -> str:
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            return await binding.channel.unavailable_reason()
        return f"{self.display_name} 暂不可用"


class Kling45PreviewVideo(_KlingVideo):
    _name = "kling-4.5-preview"
    _display = "Kling 4.5 Preview"
    _description = "文生、首尾帧(1~2张)或多图参考(1~9张)，支持 480p 样片与 1080p 样片生正片，3~45 秒"
    _knowledge = (
        "0 张文生(支持 adaptive/16:9/9:16/1:1/4:3/3:4/21:9);图生支持「首尾帧」与「多图参考」两种互斥场景:"
        "首尾帧(frame_mode=first_last,或 auto 且 1~2 张)仅首帧或首帧+尾帧,不支持仅尾帧,画面比例跟随首帧;"
        "多图参考(frame_mode=reference,或 auto 且 3~9 张)支持 1~9 张参考图(refer_image),支持自定义宽高比,"
        "提示词必填且通过 @image_1/@image_2 引用各图用途。首尾帧与多图参考不可混用。"
        "时长 3~45 秒,分辨率 480p(样片) / 1080p(正片)。"
        "声音写在提示词中,没有独立开关。prompt_mode 默认 director,precision 需白名单。"
        "\n样片和正片是两轮,由用户分开确认。用户只说生成视频时走普通生成,不要擅自开样片,"
        "也不要在样片返回后同一轮自动接正片。用户明确要先看预览时才 draft=true(或 resolution=480p),"
        "仅 480p。样片返回 draft_id 后停下来给用户看。用户之后明确同意,才单独提交正片:"
        "draft_task_id 为该样片 ID,只出 1080p,另计 1080p 积分。正片不能再传提示词、参考素材、宽高比与 prompt_mode。"
        "样片自生成成功起 14 天内有效,且须走样片同一通道。"
    )
    _resolutions = ["1080p", "480p"]
    _duration = (3, 45)
    _max_images = 9
    _allow_video = False
    _ratios = _RATIOS_45
    _ratio_default = "adaptive"
    _prompt_required = False
    _prompt_help = "视频描述(多图参考必填并引用 @image_1 等;正片轮次填写 draft_task_id 时留空,再传会报错)。"
    _point_cost = 750
    _audio_help = "4.5 Preview 的声音写在提示词(对白/环境声/配乐),没有独立开关;此项不改变上游请求与积分。"
    _images_help = (
        "0~9 张。0 张文生;首尾帧模式 1~2 张(首帧/首尾帧);多图参考模式 1~9 张(提示词用 @image_1 引用)。正片轮次请留空。"
    )
    _priority = 54

    def __init__(self) -> None:
        super().__init__()
        self.supported_shapes.add(VideoTaskShape.MULTIMODAL)

    def validate(self, request: GenerationRequest) -> None:
        apply_kling45_round_resolution(request)
        super().validate(request)
        if kling_draft_id_from_request(request):
            pinned = (request.channel or "").strip()
            if not pinned or pinned == "auto":
                raise ValidationError(f"{self.display_name} 正片必须指定样片所在通道")

    def settle_cost(self, request: GenerationRequest, usage: dict[str, object]) -> int | None:
        """若上游返回实际计费时长 output_duration,按实测时长对齐积分。"""
        if "output_duration" not in usage:
            return None
        raw_dur = usage["output_duration"]
        if isinstance(raw_dur, bool) or raw_dur is None:
            return None
        if isinstance(raw_dur, (int, float)):
            seconds = int(round(float(raw_dur)))
        elif isinstance(raw_dur, str) and raw_dur.strip():
            try:
                seconds = int(round(float(raw_dur.strip())))
            except ValueError:
                return None
        else:
            return None
        if seconds < 1:
            return None
        if kling_draft_id_from_request(request):
            resolution = "1080p"
        elif is_kling_draft_flag(request.params):
            resolution = "480p"
        else:
            resolution = (request.resolution or "1080p").strip().lower() or "1080p"
        if resolution not in {"480p", "1080p"}:
            return None
        return cny_to_points(video_yuan(self.name, resolution=resolution, seconds=seconds, sound="", ref_video=False))


class Kling40Video(_KlingVideo):
    _name = "kling-4.0"
    _display = "Kling 4.0 & 4.0 Omni"
    _description = "文生、灵活关键帧(最多 10 帧)或 Omni 参考,3~30 秒,720p/1080p"
    _knowledge = (
        "0 张文生;图片默认首图=首帧、末图=尾帧、其余=中间帧,frame_roles 可逐张指定 "
        "first/middle/last/refer。refer 图、参考视频(URL,至多 5 段)、主体或音色(至多 3 个)"
        "走 Omni,素材合计 ≤15。文生选 adaptive 宽高比也走 Omni。素材在提示词里用 "
        "@image_N/@video_N/@element_N/@voice_N 引用。声音写进提示词,没有独立开关和静音档。"
        "有参考视频时按 input_video_duration 计入输入时长计费。"
    )
    _resolutions = ["1080p", "720p"]
    _duration = (3, 30)
    _max_images = 10
    _max_videos = 5
    _allow_video = True
    _ratios = _RATIOS_40
    _point_cost = 750
    _audio_help = "4.0 的声音写在提示词(对白/环境声/配乐),没有独立开关;此项不改变上游请求与积分。"
    _images_help = (
        "0~10 张。0 张文生;默认首图=首帧、末图=尾帧、其余=中间帧;"
        "frame_roles 可逐张指定 first/middle/last/refer(纯参考图)。"
    )
    _video_role_help = "feature: 特征参考,至多 5 段,可与关键帧同用。base: 待编辑视频,只能 1 段,不能配关键帧。"
    _priority = 53


class Kling40FlashVideo(_KlingVideo):
    _name = "kling-4.0-flash"
    _display = "Kling 4.0 Flash"
    _description = "文生、单首帧或 Omni 参考,3~20 秒,只支持 720p"
    _knowledge = (
        "0 张文生;1 张图走图生(仅首帧);多图、参考视频(URL,至多 5 段)或主体走 Omni。"
        "frame_roles 只支持 first/refer,没有中间帧与尾帧,也不支持音色。"
        "素材在提示词里用 @image_N/@video_N/@element_N 引用,合计 ≤15。"
        "Omni 关闭有声且有参考视频时保留原声;其余音画同出,没有静音档。"
        "有参考视频时按 input_video_duration 计入输入时长计费。"
    )
    _resolutions = ["720p"]
    _duration = (3, 20)
    _max_images = 10
    _max_videos = 5
    _allow_video = True
    _ratios = _RATIOS_40
    _point_cost = 300
    _audio_help = "Flash 始终音画同出;Omni 且有参考视频时关闭表示保留原声。文生/图生此项不改变上游请求。"
    _images_help = "0~10 张。0 张文生;1 张为首帧;多图或 frame_roles 带 refer 时走 Omni 参考。"
    _video_role_help = "feature: 特征参考,至多 5 段。base: 待编辑视频,只能 1 段,不能配首帧。"
    _priority = 52


class Kling30TurboVideo(_KlingVideo):
    _name = "kling-3.0-turbo"
    _display = "Kling 3.0 Turbo"
    _description = "文生或单张首帧,3~15 秒,720p/1080p,按有声计价"
    _knowledge = "只支持文生和一张首帧。没有尾帧、参考视频和 4k。多镜头写在提示词里。"
    _max_images = 1
    _point_cost = 400
    _audio_help = "该模型没有静音档,开关不改变请求,仍按有声计价。"
    _priority = 52


class Kling30Video(_KlingVideo):
    _name = "kling-3.0"
    _display = "Kling 3.0 & 3.0 Omni"
    _description = "文生、首尾帧或 Omni 参考,3~15 秒,最高 4k"
    _knowledge = "没有参考视频、主体和第三张图时走文生或图生。否则走 Kling 3.0 Omni。特征参考视频固定无声。"
    _resolutions = ["720p", "1080p", "4k"]
    _max_images = 7
    _allow_video = True
    _point_cost = 450
    _audio_help = "打开为 native。特征参考视频会固定关闭声音。"
    _priority = 51


class KlingO1Video(_KlingVideo):
    _name = "kling-o1"

    _display = "Kling O1"
    _description = "Omni 视频,3~10 秒,720p/1080p。纯文生和单首帧只支持 5 或 10 秒"
    _knowledge = "始终走 Omni。不能生成新音轨;有参考视频且打开有声时保留原声。"
    _duration = (3, 10)
    _max_images = 7
    _allow_video = True
    _point_cost = 300
    _audio_help = "没有 native。有参考视频时打开表示保留原声,否则关闭。"
    _priority = 50


class Kling26Video(_KlingVideo):
    _name = "kling-2.6"
    _display = "Kling 2.6"
    _description = "文生、首帧或首尾帧,只支持 5 或 10 秒"
    _knowledge = "有声只支持 1080p。首尾帧只支持 1080p 且必须无声。音色通过 voice_id 传入,最多 2 个。"
    _duration = (5, 10)
    _max_images = 2
    _point_cost = 500
    _audio_help = "打开后分辨率必须是 1080p。首尾帧请关闭。"
    _priority = 49


class Kling25TurboVideo(_KlingVideo):
    _name = "kling-2.5-turbo"
    _display = "Kling 2.5 Turbo"
    _description = "无声文生、首帧或首尾帧,只支持 5 或 10 秒"
    _knowledge = "没有声音字段。首尾帧只支持 1080p。"
    _duration = (5, 10)
    _max_images = 2
    _point_cost = 150
    _audio_help = "该模型只出无声视频,开关不生效。"
    _priority = 48


KLING_VIDEO_MODELS = [
    Kling45PreviewVideo,
    Kling40Video,
    Kling40FlashVideo,
    Kling30TurboVideo,
    Kling30Video,
    KlingO1Video,
    Kling26Video,
    Kling25TurboVideo,
]

__all__ = [
    "KLING_VIDEO_MODELS",
    "Kling25TurboVideo",
    "Kling26Video",
    "Kling30TurboVideo",
    "Kling30Video",
    "Kling40FlashVideo",
    "Kling40Video",
    "Kling45PreviewVideo",
    "KlingO1Video",
]
