"""models/image/defs.py — 编程式模型定义(自 pipelines YAML 迁移,2026-07)

每个模型一个类:node_def() 用代码声明身份/端口/映射,执行链沿用
桥接层(NodeDef + Adapter)。修改参数面直接改本文件,改完跑
`python -m pytest tests/ -q` 验证。
"""

from __future__ import annotations

import asyncio

from .qwen import QWEN_IMAGE_MODELS
from .kling import KLING_IMAGE_MODELS
from ..bridge import AdapterChannel, ImagePipelineModel
from .overrides import (
    GeminiImageModel,
    Banana3ImageModel,
    GptImageFamilyModel,
    MiniMaxH3ImageModel,
    Seedream55ImageModel,
    Seedream5ProImageModel,
)
from ...core.base.errors import ValidationError
from ...utils.core.types import PortSpec, PortType, CapabilityManifest
from ...core.schema.types import NodeOutput, ProgressCallback
from ...utils.core.request import TaskType, GenerationRequest
from ...utils.core.pipeline import NodeDef
from ...core.channels.channel import ChannelBinding
from ...utils.mappers.seedream import seedream_mapper as _seedream_mapper, seedream55_mapper as _seedream55_mapper
from ...utils.mappers.gpt_image2 import gpt_image2_mapper as _gpt_image2_mapper
from ...utils.mappers.image_edit import qwen_edit_mapper as _qwen_edit_mapper
from ...utils.mappers.gemini_image import GEMINI_ASPECT_RATIOS
from ...utils.backends.minimax.config import (
    minimax_disabled_reason,
    is_minimax_model_enabled,
)
from ...utils.mappers.gpt_image2_params import (
    GPT_IMAGE2_QUALITIES,
    GPT_IMAGE25_QUALITIES,
    GPT_IMAGE2_OUTPUT_FORMATS,
    GPT_IMAGE26_OUTPUT_FORMATS,
    gpt_image_family_inputs,
)
from ...utils.mappers.banana_pro_billing import estimate_banana_pro_points
from ...utils.mappers.gpt_image2_billing import ratio_enum_values as _gpt_image2_ratio_values
from ...utils.mappers.minimax_text2image import minimax_image01_mapper as _minimax_image01_mapper
from ...utils.mappers.nanobanana1_billing import estimate_nanobanana1_points
from ...utils.mappers.nanobanana2_billing import settle_nanobanana2_points, estimate_nanobanana2_points
from ...utils.mappers.nanobanana21_billing import settle_nanobanana21_points, estimate_nanobanana21_points
from ...utils.mappers.nanobanana2_lite_billing import (
    settle_nanobanana2_lite_points,
    estimate_nanobanana2_lite_points,
)

# ── CameraAngleDef 参数范围 — 复用 RunningHub 工作流 2080138749291356162 的合法域 ──
CAMERA_ANGLE_HORIZ_MIN: float = 0.0
CAMERA_ANGLE_HORIZ_MAX: float = 360.0
CAMERA_ANGLE_VERT_MIN: float = -30.0
CAMERA_ANGLE_VERT_MAX: float = 60.0
CAMERA_ANGLE_ZOOM_MIN: float = 0.0
CAMERA_ANGLE_ZOOM_MAX: float = 10.0
# 中性视角(0/0/5)是原图,调用方应直接拒绝,避免积分白扣
CAMERA_ANGLE_NEUTRAL: tuple[float, float, float] = (0.0, 0.0, 5.0)


def is_camera_angle_neutral(
    horizontal: float | None,
    vertical: float | None,
    zoom: float | None,
) -> bool:
    """中性视角判定:与 CAMERA_ANGLE_NEUTRAL 三元组全部相等视为「原图」。
    缺省值取中性值后再比较,允许调用方省略参数但仍能正确识别。"""
    h = CAMERA_ANGLE_NEUTRAL[0] if horizontal is None else float(horizontal)
    v = CAMERA_ANGLE_NEUTRAL[1] if vertical is None else float(vertical)
    z = CAMERA_ANGLE_NEUTRAL[2] if zoom is None else float(zoom)
    return h == CAMERA_ANGLE_NEUTRAL[0] and v == CAMERA_ANGLE_NEUTRAL[1] and z == CAMERA_ANGLE_NEUTRAL[2]


class AnimaDef(ImagePipelineModel):
    """Anima — 定义迁移自 pipelines YAML(2026-07 起以代码为准)"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="anima",
            display_name="Anima",
            task_type=TaskType("image"),
            backend="rh_app",
            point_cost=2,
            description="二次元角色与插画",
            knowledge_content=(
                "Anima 是一款专精于二次元风格图像生成的 AI 应用。"
                "\n"
                "优势：二次元动漫风格表现力强，角色立绘质量高，色彩鲜明，细节丰富。"
                "\n"
                "适用场景：动漫角色生成、二次元插画、萌系头像、动漫场景、同人创作。"
                "\n"
                "不适用场景：写实照片、3D 渲染、非二次元风格图像。"
                "\n"
                "提示词建议：使用中文或日文描述角色特征、服装、表情、背景、画风等。"
                "\n"
            ),
            requirements=["rh_apikey"],
            workflow_file="2059263409362923521",
            mode="declarative",
            mappings=[
                {"source": "prompt", "target": "12.prompt", "description": "prompt"},
                {"source": "width", "target": "7.width", "default": "720", "description": "width"},
                {"source": "height", "target": "7.height", "default": "1280", "description": "height"},
            ],
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述"),
                "width": PortSpec(type=PortType.INTEGER, default=720, title="宽度", description="图片宽度"),
                "height": PortSpec(type=PortType.INTEGER, default=1280, title="高度", description="图片高度"),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的二次元图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="async_poll",
                priority=50,
            ),
        )


class CameraAngleDef(ImagePipelineModel):
    """RH 多角度 — RunningHub 工作流 2080138749291356162

    复用 RH App 后端(走 OpenAPI v2 nodeInfoList 协议),单张参考图 +
    三个摄像机参数(水平环绕 / 垂直俯仰 / 景别缩放) → 新视角图像。

    参数语义(与 RH 工作流节点 2 完全一致):
      - horizontal_angle (0~360):  摄像机绕主体水平方向旋转的角度,向右旋转
      - vertical_angle   (-30~60): 摄像机俯仰角度,越大越俯视
      - zoom             (0~10):   景别缩放,越大越近

    (0, 0, 5) 是中性视角(原图),validate() 会拒绝提交以免白扣积分。
    固定 5 积分/次(由 point_cost 兜底,无动态计费)。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="rh_camera_angle",
            display_name="RH 多角度",
            task_type=TaskType("image"),
            catalog_group="tool",
            backend="rh_app",
            point_cost=5,
            description="旋转俯仰换机位",
            knowledge_content=(
                "RH 多角度是基于 RunningHub 工作流 2080138749291356162 实现的图片多视角生成节点。"
                "\n"
                "优势:保持原图主体与构图,仅改变摄像机视角,适合同一场景下多角度展示、物料复用。"
                "\n"
                "参数:horizontal_angle(0~360,水平旋转,向右);vertical_angle(-30~60,俯仰,越大越俯视);zoom(0~10,越大越近)。"
                "\n"
                "中性视角(0, 0, 5) 即原图,调用方应拒绝提交以免白扣积分。"
                "\n"
                "凭证:复用 RH_apikey(RunningHub 通用 key)。"
                "\n"
            ),
            requirements=["rh_apikey"],
            workflow_file="2080138749291356162",
            mode="declarative",
            mappings=[
                {
                    "source": "images.0",
                    "target": "1.image",
                    "type": "upload_image",
                    "description": "image",
                },
                {
                    "source": "params.horizontal_angle",
                    "target": "2.horizontal_angle",
                    "description": "horizontal_angle",
                },
                {
                    "source": "params.vertical_angle",
                    "target": "2.vertical_angle",
                    "description": "vertical_angle",
                },
                {
                    "source": "params.zoom",
                    "target": "2.zoom",
                    "description": "zoom",
                },
            ],
            inputs={
                "images": PortSpec(
                    type=PortType.LIST,
                    required=True,
                    min_items=1,
                    max_items=1,
                    item_type=PortType.IMAGE,
                    title="参考图",
                    description="原始图片(必传 1 张)",
                ),
                "horizontal_angle": PortSpec(
                    type=PortType.NUMBER,
                    default=CAMERA_ANGLE_NEUTRAL[0],
                    minimum=CAMERA_ANGLE_HORIZ_MIN,
                    maximum=CAMERA_ANGLE_HORIZ_MAX,
                    title="水平环绕",
                    description="摄像机绕主体水平方向旋转的角度,0~360 度,向右旋转",
                ),
                "vertical_angle": PortSpec(
                    type=PortType.NUMBER,
                    default=CAMERA_ANGLE_NEUTRAL[1],
                    minimum=CAMERA_ANGLE_VERT_MIN,
                    maximum=CAMERA_ANGLE_VERT_MAX,
                    title="垂直俯仰",
                    description="摄像机俯仰角度,-30~60 度,越大越俯视",
                ),
                "zoom": PortSpec(
                    type=PortType.NUMBER,
                    default=CAMERA_ANGLE_NEUTRAL[2],
                    minimum=CAMERA_ANGLE_ZOOM_MIN,
                    maximum=CAMERA_ANGLE_ZOOM_MAX,
                    title="景别缩放",
                    description="摄像机景别缩放,0~10,越大越近",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="新视角的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="async_poll",
                priority=55,
            ),
        )

    def validate(self, request: GenerationRequest) -> None:
        # 基类会校验图片数量(本节点 max=1)
        super().validate(request)
        params = request.params
        horizontal = params.get("horizontal_angle")
        vertical = params.get("vertical_angle")
        zoom = params.get("zoom")
        if horizontal is None and vertical is None and zoom is None:
            # 没传任何参数视为中性,直接拒绝避免白扣
            raise ValidationError(f"{self.display_name}:三参数均为中性值(0/0/5),提交后等于生成原图,请调整至少一个参数")
        if horizontal is not None and not (CAMERA_ANGLE_HORIZ_MIN <= float(horizontal) <= CAMERA_ANGLE_HORIZ_MAX):
            raise ValidationError(f"horizontal_angle 必须在 {CAMERA_ANGLE_HORIZ_MIN:g}~{CAMERA_ANGLE_HORIZ_MAX:g} 之间")
        if vertical is not None and not (CAMERA_ANGLE_VERT_MIN <= float(vertical) <= CAMERA_ANGLE_VERT_MAX):
            raise ValidationError(f"vertical_angle 必须在 {CAMERA_ANGLE_VERT_MIN:g}~{CAMERA_ANGLE_VERT_MAX:g} 之间")
        if zoom is not None and not (CAMERA_ANGLE_ZOOM_MIN <= float(zoom) <= CAMERA_ANGLE_ZOOM_MAX):
            raise ValidationError(f"zoom 必须在 {CAMERA_ANGLE_ZOOM_MIN:g}~{CAMERA_ANGLE_ZOOM_MAX:g} 之间")
        if is_camera_angle_neutral(horizontal, vertical, zoom):
            raise ValidationError(f"{self.display_name}:三参数均为中性值(0/0/5),提交后等于生成原图,请调整至少一个参数")

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        """预处理参考图:最长边 ≤ 1080px 且宽高均为 4 的倍数(RunningHub 工作流要求)。"""
        if request.images:
            from ...utils.image_process import preprocess_for_camera_angle

            request.images = [preprocess_for_camera_angle(img) for img in request.images]
        return super().normalize(request)


class ImageMattingDef(ImagePipelineModel):
    """RH 抠图 — RunningHub AI App 2084821698574114817

    单张输入图 → 去除背景，输出透明底主体图。
    走 rh_app OpenAPI v2（nodeInfoList），凭证复用 RH_apikey。
    固定积分 point_cost（无动态计费）。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="rh_image_matting",
            display_name="RH 抠图",
            task_type=TaskType("image"),
            catalog_group="tool",
            backend="rh_app",
            point_cost=2,
            description="抠图出透明底",
            knowledge_content=(
                "RH 抠图基于 RunningHub AI App 2084821698574114817 实现主体抠图。"
                "\n"
                "优势:单图一键去背景，输出透明底 PNG，适合贴图合成、电商主图、素材提取。"
                "\n"
                "输入:必传 1 张参考图；无需提示词与其它参数。"
                "\n"
                "凭证:复用 RH_apikey（RunningHub 通用 key）。"
                "\n"
            ),
            requirements=["rh_apikey"],
            workflow_file="2084821698574114817",
            mode="declarative",
            mappings=[
                {
                    "source": "images.0",
                    "target": "29.image",
                    "type": "upload_image",
                    "description": "image",
                },
            ],
            inputs={
                "images": PortSpec(
                    type=PortType.LIST,
                    required=True,
                    min_items=1,
                    max_items=1,
                    item_type=PortType.IMAGE,
                    title="参考图",
                    description="待抠图原图(必传 1 张)",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="抠图后的透明底图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="async_poll",
                priority=55,
            ),
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        if not request.images:
            raise ValidationError(f"{self.display_name}:必须提供 1 张待抠图原图")


class ImageUpscaleDef(ImagePipelineModel):
    """RH 高清放大 — RunningHub AI App 2084945150656212993

    单张输入图 → 高清放大输出。
    走 rh_app OpenAPI v2（nodeInfoList），凭证复用 RH_apikey。
    固定积分 point_cost（无动态计费）。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="rh_image_upscale",
            display_name="RH 高清放大",
            task_type=TaskType("image"),
            catalog_group="tool",
            backend="rh_app",
            point_cost=3,
            description="提升清晰度",
            knowledge_content=(
                "RH 高清放大基于 RunningHub AI App 2084945150656212993 实现图片超分放大。"
                "\n"
                "优势:单图一键提升清晰度与分辨率，适合模糊图修复、印刷/展示前放大。"
                "\n"
                "输入:必传 1 张参考图；无需提示词与其它参数。"
                "\n"
                "凭证:复用 RH_apikey（RunningHub 通用 key）。"
                "\n"
            ),
            requirements=["rh_apikey"],
            workflow_file="2084945150656212993",
            mode="declarative",
            mappings=[
                {
                    "source": "images.0",
                    "target": "2.image",
                    "type": "upload_image",
                    "description": "image",
                },
            ],
            inputs={
                "images": PortSpec(
                    type=PortType.LIST,
                    required=True,
                    min_items=1,
                    max_items=1,
                    item_type=PortType.IMAGE,
                    title="参考图",
                    description="待放大原图(必传 1 张)",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="高清放大后的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="async_poll",
                priority=55,
            ),
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        if not request.images:
            raise ValidationError(f"{self.display_name}:必须提供 1 张待放大原图")


class ImageOutpaintDef(ImagePipelineModel):
    """RH 扩图 — RunningHub AI App 2089261625797861377

    单张输入图 + 四向扩展像素 + 可选提示词 → 扩图输出。
    走 rh_app OpenAPI v2(nodeInfoList),凭证复用 RH_apikey。
    上游输出最长边上限 1280:normalize() 会按目标尺寸等比缩小原图与 padding。
    固定积分 point_cost(无动态计费)。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="rh_image_outpaint",
            display_name="RH 扩图",
            task_type=TaskType("image"),
            catalog_group="tool",
            backend="rh_app",
            point_cost=2,
            description="四向扩展补全画面",
            knowledge_content=(
                "RH 扩图基于 RunningHub AI App 2089261625797861377 实现四向扩图。"
                "\n"
                "优势:在原图四周按指定像素向外延展画面,可配合简短提示词引导补全内容。"
                "\n"
                "输入:必传 1 张参考图;params.top/left/right/bottom 为原图像素空间的扩展量,"
                "至少一侧 > 0;prompt 可选。"
                "\n"
                "限制:上游工作流四向都不能为 0,提交前会把 0 边抬到 100;"
                "调用方应按用户本意在回图后裁掉抬升量。"
                "上游输出最长边不超过 1280。原图或目标尺寸过大时会先等比缩小再扩图。"
                "\n"
                "凭证:复用 RH_apikey(RunningHub 通用 key)。"
                "\n"
            ),
            requirements=["rh_apikey"],
            workflow_file="2089261625797861377",
            mode="declarative",
            mappings=[
                {
                    "source": "images.0",
                    "target": "141.image",
                    "type": "upload_image",
                    "description": "image",
                },
                {
                    "source": "params.top",
                    "target": "237.top",
                    "description": "top",
                },
                {
                    "source": "params.left",
                    "target": "237.left",
                    "description": "left",
                },
                {
                    "source": "params.right",
                    "target": "237.right",
                    "description": "right",
                },
                {
                    "source": "params.bottom",
                    "target": "237.bottom",
                    "description": "bottom",
                },
                {
                    "source": "prompt",
                    "target": "142.text",
                    "description": "text",
                },
            ],
            inputs={
                "images": PortSpec(
                    type=PortType.LIST,
                    required=True,
                    min_items=1,
                    max_items=1,
                    item_type=PortType.IMAGE,
                    title="参考图",
                    description="待扩图原图(必传 1 张)",
                ),
                "top": PortSpec(
                    type=PortType.INTEGER,
                    default=0,
                    minimum=0,
                    title="上扩展",
                    description="原图像素空间的上方扩展量",
                ),
                "left": PortSpec(
                    type=PortType.INTEGER,
                    default=0,
                    minimum=0,
                    title="左扩展",
                    description="原图像素空间的左侧扩展量",
                ),
                "right": PortSpec(
                    type=PortType.INTEGER,
                    default=0,
                    minimum=0,
                    title="右扩展",
                    description="原图像素空间的右侧扩展量",
                ),
                "bottom": PortSpec(
                    type=PortType.INTEGER,
                    default=0,
                    minimum=0,
                    title="下扩展",
                    description="原图像素空间的下方扩展量",
                ),
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=False,
                    default="",
                    title="提示词",
                    description="可选,描述希望如何补全扩展区域",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="扩图后的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="async_poll",
                priority=55,
            ),
        )

    @staticmethod
    def _read_pad(params: dict, key: str) -> int:
        raw = params.get(key, 0)
        try:
            n = int(round(float(raw)))
        except (TypeError, ValueError):
            return 0
        return max(0, n)

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        if not request.images:
            raise ValidationError(f"{self.display_name}:必须提供 1 张待扩图原图")
        params = request.params or {}
        top = self._read_pad(params, "top")
        left = self._read_pad(params, "left")
        right = self._read_pad(params, "right")
        bottom = self._read_pad(params, "bottom")
        if top + left + right + bottom <= 0:
            raise ValidationError(f"{self.display_name}:至少需要一侧扩展量大于 0")

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        """0 边抬到 100 并补回目标比例;pad 用原图像素传给上游。"""
        params = dict(request.params or {})
        top = self._read_pad(params, "top")
        left = self._read_pad(params, "left")
        right = self._read_pad(params, "right")
        bottom = self._read_pad(params, "bottom")
        keep_iw = params.get("intended_width")
        keep_ih = params.get("intended_height")
        if request.images:
            from ...utils.image_process import bump_zero_outpaint_pads

            send, _crop = bump_zero_outpaint_pads(top, left, right, bottom)
            from io import BytesIO

            from PIL import Image

            from ...utils.image_process import expand_pads_to_aspect

            raw = request.images[0]
            sw, sh = 1, 1
            try:
                src_im = Image.open(BytesIO(raw))
                src_im.load()
                sw, sh = src_im.size
            except Exception:  # noqa: BLE001
                src_im = None
            try:
                iw = float(keep_iw) if keep_iw is not None else 0.0
                ih = float(keep_ih) if keep_ih is not None else 0.0
            except (TypeError, ValueError):
                iw, ih = 0.0, 0.0
            if iw > 1 and ih > 1 and sw > 1 and sh > 1:
                send = expand_pads_to_aspect(sw, sh, send[0], send[1], send[2], send[3], iw / ih)
            params["top"] = max(1, int(send[0]))
            params["left"] = max(1, int(send[1]))
            params["right"] = max(1, int(send[2]))
            params["bottom"] = max(1, int(send[3]))
            if keep_iw is not None:
                params["intended_width"] = keep_iw
            else:
                params["intended_width"] = max(1, sw + send[1] + send[2] - _crop[1] - _crop[2])
            if keep_ih is not None:
                params["intended_height"] = keep_ih
            else:
                params["intended_height"] = max(1, sh + send[0] + send[3] - _crop[0] - _crop[3])
            params.setdefault("user_top", top)
            params.setdefault("user_left", left)
            params.setdefault("user_right", right)
            params.setdefault("user_bottom", bottom)
            request.params = params
        return super().normalize(request)

    async def run(self, request: GenerationRequest, *, on_progress=None):
        output = await super().run(request, on_progress=on_progress)
        return await asyncio.to_thread(self._crop_output, output, request)

    def _crop_output(self, output, request: GenerationRequest):
        """回图等比铺满 intended,再裁到规划像素。"""
        data = getattr(output, "data", None)
        if not data or getattr(output, "status", "ok") != "ok":
            return output
        params = request.params or {}
        from ...utils.image_process import scale_and_crop_outpaint

        try:
            iw = int(round(float(params.get("intended_width") or 0)))
            ih = int(round(float(params.get("intended_height") or 0)))
        except (TypeError, ValueError):
            return output
        if iw < 2 or ih < 2:
            return output

        def _opt(key: str, fallback: int) -> int:
            if key not in params or params.get(key) is None:
                return fallback
            return self._read_pad(params, key)

        def _opt_or_none(key: str) -> int | None:
            if key not in params or params.get(key) is None:
                return None
            return self._read_pad(params, key)

        cropped, box = scale_and_crop_outpaint(
            data,
            iw,
            ih,
            crop_top=_opt_or_none("crop_top"),
            crop_left=_opt_or_none("crop_left"),
            crop_right=_opt_or_none("crop_right"),
            crop_bottom=_opt_or_none("crop_bottom"),
            user_top=_opt("user_top", 0),
            user_left=_opt("user_left", 0),
            user_right=_opt("user_right", 0),
            user_bottom=_opt("user_bottom", 0),
        )
        if not cropped or cropped is data:
            return output
        output.data = cropped
        output.mime_type = "image/png"
        outs = getattr(output, "outputs", None)
        if isinstance(outs, dict):
            if "image" in outs:
                outs["image"] = cropped
            if "main" in outs:
                outs["main"] = cropped
        meta = getattr(output, "metadata", None)
        if isinstance(meta, dict):
            meta["outpaint_crop"] = {"box": box, "intended": [iw, ih]}
        return output


def _apply_outpaint_intended_crop(output, request: GenerationRequest, read_pad):
    """回图按 intended 等比裁切;RH / 腾讯扩图共用。"""
    data = getattr(output, "data", None)
    if not data or getattr(output, "status", "ok") != "ok":
        return output
    params = request.params or {}
    from ...utils.image_process import scale_and_crop_outpaint

    try:
        iw = int(round(float(params.get("intended_width") or 0)))
        ih = int(round(float(params.get("intended_height") or 0)))
    except (TypeError, ValueError):
        return output
    if iw < 2 or ih < 2:
        return output

    def _opt(key: str, fallback: int) -> int:
        if key not in params or params.get(key) is None:
            return fallback
        return read_pad(params, key)

    def _opt_or_none(key: str):
        if key not in params or params.get(key) is None:
            return None
        return read_pad(params, key)

    cropped, box = scale_and_crop_outpaint(
        data,
        iw,
        ih,
        crop_top=_opt_or_none("crop_top"),
        crop_left=_opt_or_none("crop_left"),
        crop_right=_opt_or_none("crop_right"),
        crop_bottom=_opt_or_none("crop_bottom"),
        user_top=_opt("user_top", 0),
        user_left=_opt("user_left", 0),
        user_right=_opt("user_right", 0),
        user_bottom=_opt("user_bottom", 0),
    )
    if not cropped or cropped is data:
        return output
    output.data = cropped
    output.mime_type = "image/png"
    outs = getattr(output, "outputs", None)
    if isinstance(outs, dict):
        if "image" in outs:
            outs["image"] = cropped
        if "main" in outs:
            outs["main"] = cropped
    meta = getattr(output, "metadata", None)
    if isinstance(meta, dict):
        meta["outpaint_crop"] = {"box": box, "intended": [iw, ih]}
    return output


class TxImageOutpaintDef(ImagePipelineModel):
    """腾讯云混元扩图 — ImageOutpainting

    单张输入图 + 官方 Ratio(1:1 / 4:3 / 3:4 / 16:9 / 9:16) → 扩图。
    Ratio 不得与原图宽高比相同。凭证:TX_AIArt_secret_id / TX_AIArt_secret_key。
    固定积分 point_cost(无动态计费)。
    """

    required_config = ["TX_AIArt_secret_id", "TX_AIArt_secret_key"]

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        from ...utils.image_process import TX_OUTPAINT_RATIOS

        return NodeDef(
            name="tx_image_outpaint",
            display_name="腾讯云扩图",
            task_type=TaskType("image"),
            catalog_group="tool",
            backend="tx_aiart",
            point_cost=2,
            description="按比例向外扩图",
            knowledge_content=(
                "腾讯云混元扩图走 ImageOutpainting(aiart.tencentcloudapi.com)。"
                "\n"
                "优势:按官方比例(1:1 / 4:3 / 3:4 / 16:9 / 9:16)向外延展画面,无需四向 padding。"
                "\n"
                "输入:必传 1 张参考图;params.ratio 或顶层 ratio 为官方比例,且不能与原图宽高比相同。"
                "\n"
                "限制:不支持保持原图比例扩边;原图已是目标比例时会被拒绝。"
                "\n"
                "凭证:TX_AIArt_secret_id + TX_AIArt_secret_key(可选 TX_AIArt_region,默认 ap-guangzhou)。"
                "\n"
            ),
            requirements=["TX_AIArt_secret_id", "TX_AIArt_secret_key"],
            mode="programmatic",
            inputs={
                "images": PortSpec(
                    type=PortType.LIST,
                    required=True,
                    min_items=1,
                    max_items=1,
                    item_type=PortType.IMAGE,
                    title="参考图",
                    description="待扩图原图(必传 1 张)",
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    required=False,
                    values=list(TX_OUTPAINT_RATIOS),
                    title="画幅比例",
                    description="官方 Ratio,不能与原图宽高比相同",
                ),
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=False,
                    default="",
                    title="提示词",
                    description="可选;本接口不消费提示词,仅透传记录",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="扩图后的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=60,
            ),
        )

    @staticmethod
    def _read_pad(params: dict, key: str) -> int:
        raw = params.get(key, 0)
        try:
            n = int(round(float(raw)))
        except (TypeError, ValueError):
            return 0
        return max(0, n)

    @staticmethod
    def _image_size(raw: bytes) -> tuple[int, int]:
        from io import BytesIO

        from PIL import Image

        try:
            im = Image.open(BytesIO(raw))
            im.load()
            return im.size
        except Exception:  # noqa: BLE001
            return 1, 1

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        if not request.images:
            raise ValidationError(f"{self.display_name}:必须提供 1 张待扩图原图")
        params = request.params or {}
        preferred = str(params.get("ratio") or request.ratio or "").strip()
        if preferred:
            from ...utils.image_process import TX_OUTPAINT_RATIOS, source_matches_tx_ratio

            if preferred not in TX_OUTPAINT_RATIOS:
                raise ValidationError(f"{self.display_name}:ratio 必须是 {', '.join(TX_OUTPAINT_RATIOS)}")
            sw, sh = self._image_size(request.images[0])
            if source_matches_tx_ratio(sw, sh, preferred):
                raise ValidationError(f"{self.display_name}:目标比例 {preferred} 与原图相同,请换一个画幅")

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        params = dict(request.params or {})
        preferred = str(params.get("ratio") or request.ratio or "").strip() or None
        keep_iw = params.get("intended_width")
        keep_ih = params.get("intended_height")
        try:
            iw = int(round(float(keep_iw))) if keep_iw is not None else 0
        except (TypeError, ValueError):
            iw = 0
        try:
            ih = int(round(float(keep_ih))) if keep_ih is not None else 0
        except (TypeError, ValueError):
            ih = 0
        sw, sh = (1, 1)
        if request.images:
            sw, sh = self._image_size(request.images[0])
        if iw < 2 or ih < 2:
            top = self._read_pad(params, "top")
            left = self._read_pad(params, "left")
            right = self._read_pad(params, "right")
            bottom = self._read_pad(params, "bottom")
            if top + left + right + bottom > 0:
                iw = sw + left + right
                ih = sh + top + bottom
        from ...utils.image_process import pick_tx_outpaint_ratio

        ratio = pick_tx_outpaint_ratio(sw, sh, preferred, iw or None, ih or None)
        if not ratio:
            raise ValidationError(
                f"{self.display_name}:无法确定合法画幅比例(不能与原图相同,且须为 1:1/4:3/3:4/16:9/9:16)"
            )
        params["ratio"] = ratio
        request.ratio = ratio
        if iw > 1:
            params["intended_width"] = iw
        if ih > 1:
            params["intended_height"] = ih
        request.params = params
        return super().normalize(request)

    async def run(self, request: GenerationRequest, *, on_progress=None):
        output = await super().run(request, on_progress=on_progress)
        return await asyncio.to_thread(_apply_outpaint_intended_crop, output, request, self._read_pad)


class Banana2Def(GeminiImageModel):
    """Nano Banana 2 — 走原生 Gemini generate_content(非 OpenAI 兼容网关)

    独立于 gpt-image-2,也独立于 banana2.1。唯一通道是 GeminiImageChannel。
    上游 gemini-3.1-flash-image,AI Studio 与 Vertex 用同一个 ID,
    只拨 Gemini_Image_Use_Vertex。价格与 2.1 不是同一条曲线。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="banana2",
            display_name="Nano Banana 2",
            task_type=TaskType("image"),
            backend="gemini-image",
            point_cost=71,
            description="速度快，支持多图参考",
            knowledge_content=(
                "Nano Banana 2 图像生成/编辑模型(Gemini 3.1 Flash,原生 generate_content)。"
                "\n"
                "优势:生成速度快,质量稳定,支持图片编辑(传入 1~N 张参考图自动进入编辑)。"
                "\n"
                "适用场景:较快速度但保持较好质量的图像,精细画面,快速图片编辑。"
                "\n"
                "预扣按输出分辨率;成功后按厂商回传的输入、出图、文本和思考 token 结算。"
                "\n"
                "不适用场景:需要极高细节的专业商业图(建议用 banana_pro);"
                "需要 2.1 的全景比例或更低单价时用 banana2.1。"
                "\n"
                "凭证:须在「启用的 Gemini 模型」勾选 banana2。"
                "AI Studio 与 Vertex 共用模型 ID,只拨「使用 VertexAI」开关。"
                "\n"
            ),
            requirements=["gemini_image_apikey"],
            backend_model="gemini-3.1-flash-image",
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述或编辑指令"),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=14,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="参考图片:0 张=文生图,1+ 张=图片编辑/多图参考",
                ),
                # Gemini 只吃 aspect_ratio + image_size,不吃宽高像素
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=["1:1", "16:9", "8:5", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    # 8:5 是产品面(图片包 640×400);Gemini generate_content 不认,
                    # mapper 会就近折成 3:2 再发给上游。
                    title="宽高比",
                    description="宽高比",
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    default="2K",
                    values=["512", "1K", "2K", "4K"],
                    title="尺寸档位",
                    description="输出尺寸档位",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=73,
            ),
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """动态计费:按输出分辨率分档计费(60 美元/1M tokens)。

        image_size 缺失 → 按 2K 档(默认值)估算。输入和思考 token 在成功后结算。
        """
        image_size = request.params["image_size"] if "image_size" in request.params else None
        text = image_size if isinstance(image_size, str) else None
        return estimate_nanobanana2_points(text)

    def settle_cost(self, request: GenerationRequest, usage: dict) -> int | None:
        """按厂商 usage_metadata 分项实扣;没有 token 时维持预扣。"""
        return settle_nanobanana2_points(usage)

    def point_range(self) -> tuple[int, int]:
        """积分范围:512 档(最小) ~ 4K 档(最大)。"""
        return (
            estimate_nanobanana2_points("512"),
            estimate_nanobanana2_points("4K"),
        )


class Banana21Def(GeminiImageModel):
    """Nano Banana 2.1 — 与 banana2 并存,上游与价格都不同

    目录名 banana2.1,上游 gemini-nano-banana-2.1。通道仍是 GeminiImageChannel,
    须在「启用的 Gemini 模型」单独勾选。尺寸只有 1K/2K/4K,并多一个思考深度。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="banana2.1",
            display_name="Nano Banana 2.1",
            task_type=TaskType("image"),
            backend="gemini-image",
            point_cost=24,
            description="2.1 高速，支持多图参考",
            knowledge_content=(
                "Nano Banana 2.1 图像生成/编辑模型(gemini-nano-banana-2.1,原生 generate_content)。"
                "\n"
                "与 banana2(Gemini 3.1 Flash)不是同一个模型,积分更低,且没有 512 档。"
                "\n"
                "优势:Flash 级速度,支持 1K/2K/4K、全景比例,以及最多 14 张参考图。"
                "\n"
                "思考深度 minimal/medium/high(默认 medium)。预扣按输出分辨率;"
                "成功后按厂商回传的输入、出图、文本和思考 token 结算。"
                "\n"
                "适用场景:较快速度但保持较好质量的图像,精细画面,快速图片编辑。"
                "\n"
                "不适用场景:需要极高细节的专业商业图(建议用 banana_pro)。"
                "\n"
                "凭证:须在「启用的 Gemini 模型」勾选 banana2.1;"
                "与 banana2 共用 Gemini 配置(VertexAI 或 AI Studio)。"
                "\n"
            ),
            requirements=["gemini_image_apikey"],
            backend_model="gemini-nano-banana-2.1",
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述或编辑指令"),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=14,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="参考图片:0 张=文生图,1+ 张=图片编辑/多图参考",
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=[*GEMINI_ASPECT_RATIOS, "8:5"],
                    # 8:5 是产品面(图片包 640×400);上游白名单没有,
                    # mapper 会就近折成 3:2 再发给上游。
                    title="宽高比",
                    description="宽高比",
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    default="1K",
                    values=["1K", "2K", "4K"],
                    title="尺寸档位",
                    description="输出尺寸档位,官方默认 1K",
                ),
                "thinking_level": PortSpec(
                    type=PortType.ENUM,
                    default="medium",
                    values=["minimal", "medium", "high"],
                    title="思考深度",
                    description="minimal 更快,medium 为官方默认,high 更贴提示但更慢",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=74,
            ),
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """动态计费:按输出分辨率分档(图片输出 30 美元/1M tokens)。

        image_size 缺失 → 按 1K 档(官方默认)估算。输入和思考 token 在成功后结算。
        """
        image_size = request.params["image_size"] if "image_size" in request.params else None
        text = image_size if isinstance(image_size, str) else None
        return estimate_nanobanana21_points(text)

    def settle_cost(self, request: GenerationRequest, usage: dict) -> int | None:
        """按厂商 usage_metadata 分项实扣;没有 token 时维持预扣。"""
        return settle_nanobanana21_points(usage)

    def point_range(self) -> tuple[int, int]:
        """积分范围:1K 档(最小) ~ 4K 档(最大)。"""
        return (
            estimate_nanobanana21_points("1K"),
            estimate_nanobanana21_points("4K"),
        )


class Banana2LiteDef(GeminiImageModel):
    """Nano Banana 2 Lite — 与 banana2 / banana2.1 并存

    目录名 banana2.lite,上游 gemini-3.1-flash-lite-image。须在
    「启用的 Gemini 模型」单独勾选。只出 1K,思考档只有 minimal / high。
    """

    unavailable_state = "暂不可用"
    unavailable_hint = "请配置 Gemini,或由外部插件接入"

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="banana2.lite",
            display_name="Nano Banana 2 Lite",
            task_type=TaskType("image"),
            backend="gemini-image",
            point_cost=24,
            description="最快最省,只出 1K",
            knowledge_content=(
                "Nano Banana 2 Lite 图像生成/编辑模型"
                "(gemini-3.1-flash-lite-image,原生 generate_content)。"
                "\n"
                "与 banana2、banana2.1 不是同一个模型。只出 1K,不支持 2K/4K。"
                "\n"
                "思考深度只有 minimal / high,默认 minimal。预扣按 1K 出图;"
                "成功后按回传的输入、出图、文本和思考 token 结算。"
                "\n"
                "参考图最多 3 张。官方说明该模型不面向多张参考和多轮连续编辑。"
                "\n"
                "凭证:须在「启用的 Gemini 模型」勾选 banana2.lite;"
                "与其它 Banana 共用 Gemini 配置。"
                "\n"
            ),
            requirements=["gemini_image_apikey"],
            backend_model="gemini-3.1-flash-lite-image",
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述或编辑指令"),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=3,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="0 张=文生图,1~3 张=编辑。不面向大量参考图",
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=list(GEMINI_ASPECT_RATIOS),
                    title="宽高比",
                    description="官方 14 档宽高比",
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    default="1K",
                    values=["1K"],
                    title="尺寸档位",
                    description="只支持 1K",
                ),
                "thinking_level": PortSpec(
                    type=PortType.ENUM,
                    default="minimal",
                    values=["minimal", "high"],
                    title="思考深度",
                    description="官方只支持 minimal 与 high,默认 minimal",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=73,
            ),
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """预扣按唯一的 1K 档。2K/4K 在校验阶段拒绝,估算也不另计价。"""
        image_size = request.params["image_size"] if "image_size" in request.params else None
        text = image_size if isinstance(image_size, str) else None
        return estimate_nanobanana2_lite_points(text)

    def settle_cost(self, request: GenerationRequest, usage: dict) -> int | None:
        """按厂商 usage 分项实扣;没有 token 时维持预扣。"""
        return settle_nanobanana2_lite_points(usage)

    def point_range(self) -> tuple[int, int]:
        """只有 1K 一档,上下限相同。"""
        points = estimate_nanobanana2_lite_points("1K")
        return (points, points)


class Banana3Def(Banana3ImageModel):
    """Nano Banana 3 — Google 新一代旗舰生图模型(gemini-nano-banana-3)

    目录名 banana3,走原生 Gemini generate_content(v1beta 扩展字段)。
    支持 1K/2K/4K/8K、14 档官方比例、原生 RGBA 透明图、3~6 层全图对齐图层拆分、
    直接高清放大(2K/4K/8K)、分层矢量 SVG、以及硬遮罩精确区域编辑。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="banana3",
            display_name="Nano Banana 3",
            task_type=TaskType("image"),
            backend="gemini-image",
            point_cost=24,
            description="最高8K，原生透明/图层拆分/放大/精确编辑",
            knowledge_content=(
                "Nano Banana 3(gemini-nano-banana-3,原生 generate_content)是 Google 新一代全能生图与编辑模型。"
                "\n"
                "优势:1K/2K/4K/8K 最高 8K 输出、14 档官方宽高比、原生 RGBA 透明图(background=transparent)、"
                "3~6 层全图注册图层拆分(layer_decomposition)、直接高清放大(image_task=upscale,2K/4K/8K)、"
                "分层矢量 SVG(image_task=svg_layering)与硬遮罩精确区域编辑(params.edit_mask / mask_image)。"
                "\n"
                "参考图:0~14 张;图层拆分恰需 1 张;高清放大需 1~14 张(8K 放大要求输入 ≥2K)。"
                "\n"
                "计费:输入 $1.50/1M tokens(约 1120 tokens/图)、文本/思考 $7.50/1M tokens、"
                "图片输出 $30/1M tokens(1K=24 / 2K=36 / 4K=80 / 8K=239 积分);成功后按厂商 usage_metadata 实扣差额结算。"
                "\n"
                "约束:transparent 背景必须配 png 输出;图层拆分与放大/硬遮罩互斥;放大不支持 1K。"
                "\n"
                "凭证:须在「启用的 Gemini 模型」勾选 banana3,与其它 Banana 共用 Gemini 配置(AI Studio / VertexAI)。"
                "\n"
            ),
            requirements=["gemini_image_apikey"],
            backend_model="gemini-nano-banana-3",
            inputs={
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=False,  # 图层拆分与高清放大可留空;其余模式由 validate 判必填
                    title="提示词",
                    description="生成描述、编辑指令或图层拆分说明;图层拆分与高清放大时可留空",
                ),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=14,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="0 张=文生图;1~14 张=编辑/多图参考/批量放大;图层拆分恰需 1 张;硬遮罩最多 13 张",
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="auto",
                    values=["auto", *GEMINI_ASPECT_RATIOS, "8:5"],
                    title="宽高比",
                    description="auto 按输入图自动保持比例(文生图默认 1:1);官方 14 档,8:5 会吸附到最接近的官方比例",
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    values=["1K", "2K", "4K", "8K"],
                    title="分辨率档位",
                    description="输出分辨率档位;未选时常规生成按官方默认 1K,高清放大按 2K(放大仅支持 2K/4K/8K)",
                ),
                "thinking_level": PortSpec(
                    type=PortType.ENUM,
                    default="medium",
                    values=["minimal", "medium", "high"],
                    title="思考深度",
                    description="minimal 更快,medium 为官方默认,high 适合复杂构图与图层拆分",
                ),
                "background": PortSpec(
                    type=PortType.ENUM,
                    default="auto",
                    values=["auto", "transparent", "opaque"],
                    value_titles={"auto": "自动", "transparent": "透明", "opaque": "不透明"},
                    title="背景",
                    description="auto=自动;transparent=原生 RGBA 透明图(须配 png);opaque=强制不透明",
                ),
                "output_format": PortSpec(
                    type=PortType.ENUM,
                    default="png",
                    values=["png", "jpeg"],
                    title="输出格式",
                    description="输出图片格式(png / jpeg;transparent 背景必须用 png)",
                ),
                "image_task": PortSpec(
                    type=PortType.ENUM,
                    default="generate",
                    values=["generate", "upscale", "svg_layering"],
                    value_titles={
                        "generate": "常规生成/编辑",
                        "upscale": "高清放大",
                        "svg_layering": "矢量分层SVG",
                    },
                    title="任务模式",
                    description=(
                        "generate=常规生图/编辑;upscale=直接高清放大(2K/4K/8K);svg_layering=生成分层 SVG 与预览图"
                    ),
                ),
                "layer_decomposition": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="图层拆分",
                    description="开启后把单张输入图拆成 1 底图 + 多个全图对齐透明前景图层(3~6 层)",
                ),
                "layer_max_images": PortSpec(
                    type=PortType.INTEGER,
                    default=4,
                    minimum=3,
                    maximum=6,
                    title="最大拆分图层数量",
                    description="图层拆分目标图层数(含底图),3~6,默认 4;层数越多积分越高",
                ),
            },
            outputs={
                "image": PortSpec(
                    type=PortType.OUTPUT_IMAGE,
                    description="生成的图片(图层拆分为底图,SVG 模式为预览图)",
                ),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=75,
            ),
        )


class Banana1Def(GeminiImageModel):
    """Nano Banana 1 — 一代模型(gemini-2.5-flash-image),走同一条 Gemini 通道

    与 banana2 同构:唯一内置通道是 GeminiImageChannel(AI Studio / VertexAI 双模),
    vendor model 换成一代 ID;外部插件可经 channel_registry 追加供应商。
    一代不支持 image_size 尺寸档(mapper 对 2.5 系自动不发该字段),故无此端口。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="banana1",
            display_name="Nano Banana 1",
            task_type=TaskType("image"),
            backend="gemini-image",
            point_cost=28,
            description="轻量快速，适合预览",
            knowledge_content=(
                "Nano Banana 1 图像生成/编辑模型(Gemini 2.5 Flash,一代)。"
                "\n"
                "优势:速度快、成本低,支持图片编辑(传入 1~3 张参考图自动进入编辑)。"
                "\n"
                "适用场景:快速预览、批量测试、对细节要求不高的日常生成。"
                "\n"
                "不适用场景:高分辨率/高细节输出(无尺寸档位,建议用 banana2 / banana_pro)。"
                "\n"
                "凭证:须在「启用的 Gemini 模型」勾选 banana1;"
                "与 banana2 共用 Gemini 配置(VertexAI 或 AI Studio)。"
                "\n"
            ),
            requirements=["gemini_image_apikey"],
            backend_model="gemini-2.5-flash-image",
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述或编辑指令"),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=3,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="参考图片:0 张=文生图,1+ 张=图片编辑/多图参考",
                ),
                # 一代只吃 aspect_ratio(无 image_size 尺寸档)
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    title="宽高比",
                    description="宽高比",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=71,
            ),
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """动态计费:一代模型无尺寸档位,固定 1290 tokens(30 美元/1M tokens)。"""
        return estimate_nanobanana1_points()

    def point_range(self) -> tuple[int, int]:
        """积分范围:固定值(min=max)。"""
        pts = estimate_nanobanana1_points()
        return (pts, pts)


class BananaProDef(ImagePipelineModel):
    """Nano Banana Pro — 高质量 Nano Banana

    通道:
    1. 原生 Gemini(``gemini-3-pro-image``),与 banana1/2 共用 Gemini_* 配置;
       AI Studio 与 Vertex 用同一个 ID,只拨 Gemini_Image_Use_Vertex;
    2. 内置 OpenAI 兼容 gpt-image-2 适配(``nano-banana-2-2k``);
    3. 外部插件经 channel_registry 注入(如 aifoundation NBP)。

    计费独立:输入 0.0011 美元/张 + 输出 120 美元/1M tokens 按分辨率分档
    (1K~2K 同价,4K 单独一档)。point_cost 仅作未知参数时的兜底。

    ⚠️ 注意:此模型 schema 中**没有** quality 字段。官方计费曲线不区分 quality
    档位 —— 暴露会让用户在切换 quality 时看到积分不变,造成"积分 bug"误判。
    调用方要切 quality 请用 gpt-image-2。
    """

    # 原生 Gemini 侧的 vendor model id(与 banana2 的 flash 代际区分)
    GEMINI_VENDOR_MODEL = "gemini-3-pro-image"

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="banana_pro",
            display_name="Nano Banana Pro",
            task_type=TaskType("image"),
            backend="gpt-image-2",
            point_cost=95,
            description="高质量精修，适合成片",
            knowledge_content=(
                "Nano Banana Pro 高质量图像生成/编辑模型。"
                "\n"
                "优势:图像质量非常高,细节丰富细腻,色彩表现优秀,适合专业输出;"
                "\n"
                "同时支持图片编辑(传入 1~N 张参考图时自动进入编辑模式)。"
                "\n"
                "内置供应商:Gemini 3 Pro Image(须在「启用的 Gemini 模型」勾选 banana_pro,"
                "与 banana1/2 共用 Gemini 配置)+ OpenAI 兼容 gpt-image-2 通道;"
                "未勾选时仍可走兼容通道。外部插件可追加更多供应商。"
                "\n"
                "适用场景:需要最终输出的高质量图像,专业创作场景,商业项目,精细细节的画面,精细图片编辑。"
                "\n"
                "不适用场景:快速预览、批量测试(建议用 banana2)。"
                "\n"
            ),
            requirements=["gpt_image2_apikey"],
            backend_model="nano-banana-2-2k",
            mode="programmatic",
            mapper_func=_gpt_image2_mapper,
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述或编辑指令"),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=14,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="参考图片:0 张=文生图,1+ 张=图片编辑",
                ),
                # 上游按 ratio + image_size → size 映射请求(与计费表同源)
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="auto",
                    values=_gpt_image2_ratio_values(),
                    title="宽高比",
                    description="输出宽高比,与分辨率组合映射为 size 参数",
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    default="2K",
                    values=["1K", "2K", "4K"],
                    title="分辨率",
                    description="输出分辨率档位,与宽高比组合映射为 size 参数",
                ),
                # 注:故意不暴露 quality 字段 —— 官方计费曲线不区分 quality 档位,
                # 暴露会让调用方误以为切 quality 会影响积分(实际不影响)。
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=72,
            ),
        )

    def channel_bindings(self) -> list[ChannelBinding]:
        """Gemini Pro 优先 + 内置 gpt-image-2 适配 + fal + 外部注入通道。"""
        from ...core.channels.registry import channel_registry
        from ...utils.backends.fal.channel import fal_binding
        from ...utils.backends.gemini_image.channel import GeminiImageChannel

        bindings = [
            ChannelBinding(
                GeminiImageChannel(logical_model=self.name),
                vendor_model=self.GEMINI_VENDOR_MODEL,
            ),
            ChannelBinding(channel=self._channel, vendor_model=self.node.backend_model),
            fal_binding("banana_pro"),
        ]
        bindings.extend(channel_registry.bindings_for(self.name))
        return bindings

    async def unavailable_reason(self) -> str:
        return (
            "Nano Banana Pro 无可用供应商:配置 Gemini(Gemini_Image_apikey / Vertex) "
            "或 OpenAI 兼容生图(OpenAI_Image_apikey / 配置池)或外部供应商插件"
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """动态计费:独立于 gpt-image-2,按输入图片数 + 输出分辨率分档计费。

        输入:每张 0.0011 美元;输出:120 美元/1M tokens,按 image_size 分档
        (1K~2K 同价 95 积分,4K 168 积分,按官方文档 token 数表)。
        image_size 缺失 → 按 2K 档(默认值)估算。

        ⚠️ 故意不读 quality:banana_pro 计费曲线无 quality 维度,读它会导致
        切换 quality 时积分预期变化但实际不变的"假 bug"。
        """
        image_size = request.params.get("image_size")
        num_input_images = len(request.images) if request.images else 0
        return estimate_banana_pro_points(num_input_images, image_size)

    def point_range(self) -> tuple[int, int]:
        """积分范围:最小(0 输入 + 1K) ~ 最大(3 输入 + 4K)。"""
        return (
            estimate_banana_pro_points(0, "1K"),
            estimate_banana_pro_points(3, "4K"),
        )


def _gpt_image_family_node(
    *,
    name: str,
    display_name: str,
    description: str,
    knowledge_content: str,
    priority: int,
    qualities: tuple[str, ...] = GPT_IMAGE2_QUALITIES,
    output_formats: tuple[str, ...] = GPT_IMAGE2_OUTPUT_FORMATS,
) -> NodeDef:
    """gpt-image 家族 NodeDef:catalog name = 上游 model;端口/mapper 共用。"""
    return NodeDef(
        name=name,
        display_name=display_name,
        task_type=TaskType("image"),
        backend="gpt-image-2",
        backend_model=name,
        point_cost=2,
        description=description,
        knowledge_content=knowledge_content,
        requirements=["gpt_image2_apikey"],
        mode="programmatic",
        mapper_func=_gpt_image2_mapper,
        inputs=gpt_image_family_inputs(qualities=qualities, output_formats=output_formats),
        outputs={
            "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
        },
        capabilities=CapabilityManifest(
            supported_tasks=["image"],
            mode="sync",
            priority=priority,
        ),
    )


class GptImage2Def(GptImageFamilyModel):
    """GPT-Image-2 — OpenAI Images API 2.0。动态计费同家族。"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return _gpt_image_family_node(
            name="gpt-image-2",
            display_name="GPT-Image2",
            description="文生图与编辑一体",
            knowledge_content=(
                "GPT-Image-2 是 OpenAI Images API 2.0 生图模型。"
                "\n"
                "优势:文生图 / 图生图 / 编辑同一节点;兼容 /v1/images/generations。"
                "\n"
                "适用:统一生图、按上传图切换模式、画风转变。"
                "\n"
                "不要跟 gpt-image-2.5-flare / gpt-image-2.5-sunburst 混淆:"
                "2.0 更慢、画质与编辑一致性弱于 2.5;未点名 2.5 时才用本模型。"
                "\n"
            ),
            priority=76,
        )

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...utils.backends.fal.channel import fal_binding

        bindings = super().channel_bindings()
        bindings.insert(1, fal_binding("gpt-image-2"))
        return bindings


class GptImage25SunburstDef(GptImageFamilyModel):
    """GPT-Image-2.5 Sunburst — 高精度编辑,耗时更长。"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return _gpt_image_family_node(
            name="gpt-image-2.5-sunburst",
            display_name="GPT-Image-2.5 Sunburst",
            description="高精度编辑，成片更稳",
            knowledge_content=(
                "GPT-Image-2.5 Sunburst(上游 model=gpt-image-2.5-sunburst)。"
                "\n"
                "优势:多轮编辑时主体/构图/背景更稳,适合成片级精修。"
                "\n"
                "适用:活动主视觉、商品精修、需要反复改局部且其余区域不能跑偏。"
                "\n"
                "不适用:要快、要量大(改用 gpt-image-2.5-flare);只要 2.0 兼容(用 gpt-image-2)。"
                "\n"
                "协议与 gpt-image-2 相同,禁止当成 gpt-image-2 的通道或 quality 档。"
                "\n"
            ),
            priority=77,
            qualities=GPT_IMAGE25_QUALITIES,
        )


class GptImage25FlareDef(GptImageFamilyModel):
    """GPT-Image-2.5 Flare — 日常高速档,默认 2.5。"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return _gpt_image_family_node(
            name="gpt-image-2.5-flare",
            display_name="GPT-Image-2.5 Flare",
            description="日常高质量，比 2.0 更快",
            knowledge_content=(
                "GPT-Image-2.5 Flare(上游 model=gpt-image-2.5-flare)。"
                "\n"
                "优势:画质优于 gpt-image-2,延迟约低一半;2.5 系列默认选型。"
                "\n"
                "适用:社交图、产品体验图、快速打样、大批量生图。"
                "\n"
                "不适用:成片级精细多轮编辑(改用 gpt-image-2.5-sunburst)。"
                "\n"
                "协议与 gpt-image-2 相同,禁止当成 gpt-image-2 的通道或 quality 档。"
                "\n"
            ),
            priority=78,
            qualities=GPT_IMAGE25_QUALITIES,
        )


class GptImage26SunburstDef(GptImageFamilyModel):
    """GPT-Image-2.6 Sunburst — 高精度编辑,支持 output_format=gif 直出。"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return _gpt_image_family_node(
            name="gpt-image-2.6-sunburst",
            display_name="GPT-Image-2.6 Sunburst",
            description="高精度编辑，可直接生成 GIF",
            knowledge_content=(
                "GPT-Image-2.6 Sunburst(上游 model=gpt-image-2.6-sunburst)。"
                "\n"
                "优势:多轮编辑稳定,且是家族中唯一支持 output_format=gif 直出动图的型号。"
                "\n"
                "适用:成片级精修、需要直接产出 GIF 动图的编辑/文生图任务。"
                "\n"
                "不适用:要快、要量大(改用 gpt-image-2.6-flare);静态图同 2.5 选型即可。"
                "\n"
                "计费与 quality 档同 2.5;协议同 gpt-image-2,禁止当通道混用。"
                "\n"
            ),
            priority=79,
            qualities=GPT_IMAGE25_QUALITIES,
            output_formats=GPT_IMAGE26_OUTPUT_FORMATS,
        )


class GptImage26FlareDef(GptImageFamilyModel):
    """GPT-Image-2.6 Flare — 日常高速档,支持 output_format=gif 直出。"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return _gpt_image_family_node(
            name="gpt-image-2.6-flare",
            display_name="GPT-Image-2.6 Flare",
            description="日常高质量，可直接生成 GIF",
            knowledge_content=(
                "GPT-Image-2.6 Flare(上游 model=gpt-image-2.6-flare)。"
                "\n"
                "优势:2.6 系列日常档,延迟低;支持 output_format=gif 直出 GIF 动图。"
                "\n"
                "适用:社交图、快速打样、大批量生图,以及需要动图产物的场景。"
                "\n"
                "不适用:成片级精细多轮编辑(改用 gpt-image-2.6-sunburst)。"
                "\n"
                "计费与 quality 档同 2.5;协议同 gpt-image-2,禁止当通道混用。"
                "\n"
            ),
            priority=80,
            qualities=GPT_IMAGE25_QUALITIES,
            output_formats=GPT_IMAGE26_OUTPUT_FORMATS,
        )


class MinimaxImage01Def(ImagePipelineModel):
    """MiniMax Image-01 — 定义迁移自 pipelines YAML(2026-07 起以代码为准)"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    async def check_available(self) -> bool:
        if not is_minimax_model_enabled(self.name):
            return False
        return await super().check_available()

    async def unavailable_reason(self) -> str:
        disabled = minimax_disabled_reason(self.name, self.display_name)
        if disabled is not None:
            return disabled
        return await super().unavailable_reason()

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="minimax_image01",
            display_name="MiniMax Image-01",
            task_type=TaskType("image"),
            backend="minimax",
            point_cost=3,
            description="人像与场景，画质高",
            knowledge_content=(
                "MiniMax image-01 是 MiniMax 推出的高质量文生图模型。"
                "\n"
                "优势：图像质量高，支持多种宽高比（1:1/16:9/4:3/3:2/2:3/3:4/9:16/21:9），支持 prompt 优化。"
                "\n"
                "适用场景：人像写真、场景生成、创意图像、产品图、插画等。"
                "\n"
                "不适用场景：需要精确像素控制的专业设计场景。"
                "\n"
                "提示词建议：支持中英文描述，建议详细描述主体、场景、风格、光线等要素。"
                "\n"
            ),
            requirements=["minimax_apikey"],
            mode="programmatic",
            mapper_func=_minimax_image01_mapper,
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述"),
                # MiniMax image-01 实际请求参数是 aspect_ratio(mapper 不发宽高像素)
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    title="宽高比",
                    description="宽高比,对应 MiniMax aspect_ratio 参数",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="async_poll",
                priority=65,
            ),
        )


# 工作流 moss-image.json 与 AI 应用 2112878888463462401 节点一致。
MOSS_IMAGE_APP_ID: str = "2112878888463462401"
MOSS_IMAGE_WIDTH: int = 1200
MOSS_IMAGE_HEIGHT: int = 1600


def _moss_image_inputs() -> dict[str, PortSpec]:
    """文生图参数面:提示词 + 像素宽高。不声明 images,基类会拒绝参考图。"""
    return {
        "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述"),
        "width": PortSpec(
            type=PortType.INTEGER,
            default=MOSS_IMAGE_WIDTH,
            minimum=256,
            maximum=2048,
            title="宽度",
            description="图片宽度",
        ),
        "height": PortSpec(
            type=PortType.INTEGER,
            default=MOSS_IMAGE_HEIGHT,
            minimum=256,
            maximum=2048,
            title="高度",
            description="图片高度",
        ),
    }


class MossImageDef(ImagePipelineModel):
    """MOSS Image — 同一模型,两个供应商。

    comfyui:工作流 moss-image.json。rh_app:AI 应用 2112878888463462401。
    参数面一致,仅文生图。固定价格 15 积分/次。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())
        self._app_node = self.app_node()
        self._app_channel = AdapterChannel(
            "rh_app",
            model_name=self.name,
            workflow_file=MOSS_IMAGE_APP_ID,
        )

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="moss-image",
            display_name="MOSS Image",
            task_type=TaskType("image"),
            backend="comfyui",
            point_cost=15,
            description="文生图，像素宽高",
            knowledge_content=(
                "MOSS Image 是仅支持文生图的模型,有两个供应商。"
                "\n"
                "comfyui:本地/RunningHub ComfyUI 工作流 moss-image.json。"
                "\n"
                f"rh_app:RunningHub AI 应用 {MOSS_IMAGE_APP_ID},节点与工作流一致。"
                "\n"
                "优势:提示词直接出图,尺寸按像素宽高控制,默认 1200×1600。"
                "\n"
                "适用场景:从零生成图片,不需要参考图。"
                "\n"
                "不适用场景:图生图、改图、多参考图。带参考图请改用编辑模型。"
                "\n"
                "参数:prompt 写入节点 62 的「编辑文本」;width/height 写入节点 7。"
                "\n"
                "指定供应商:channel=comfyui 或 channel=rh_app。不指定则在已启用通道间负载均衡。"
                "\n"
                "rh_app 不能取消,只能继续轮询;comfyui 可以取消。"
                "\n"
            ),
            requirements=["comfyui_url", "rh_apikey"],
            workflow_file="moss-image.json",
            mode="declarative",
            mappings=[
                {"source": "prompt", "target": "62.inputs.编辑文本"},
                {"source": "width", "target": "7.inputs.width", "default": MOSS_IMAGE_WIDTH},
                {"source": "height", "target": "7.inputs.height", "default": MOSS_IMAGE_HEIGHT},
            ],
            inputs=_moss_image_inputs(),
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                max_concurrency=1,  # 本地 ComfyUI 共用一块 GPU,工作流必须串行
                priority=62,
            ),
        )

    @staticmethod
    def app_node() -> NodeDef:
        """RH AI 应用侧节点:同一 name,映射改成 nodeInfoList 的 fieldName。"""
        node = MossImageDef.node_def()
        node.backend = "rh_app"
        node.workflow_file = MOSS_IMAGE_APP_ID
        node.backend_model = MOSS_IMAGE_APP_ID
        node.requirements = ["rh_apikey"]
        node.mappings = [
            {
                "source": "prompt",
                "target": "62.编辑文本",
                "description": "编辑文本",
            },
            {
                "source": "width",
                "target": "7.width",
                "default": MOSS_IMAGE_WIDTH,
                "description": "width",
            },
            {
                "source": "height",
                "target": "7.height",
                "default": MOSS_IMAGE_HEIGHT,
                "description": "height",
            },
        ]
        node.capabilities = CapabilityManifest(
            supported_tasks=["image"],
            mode="async_poll",
            priority=62,
        )
        return node

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...core.channels.registry import channel_registry

        bindings = [
            ChannelBinding(channel=self._channel, vendor_model="moss-image.json"),
            ChannelBinding(channel=self._app_channel, vendor_model=MOSS_IMAGE_APP_ID),
        ]
        bindings.extend(channel_registry.bindings_for(self.name))
        return bindings

    def _node_for(self, channel_name: str) -> NodeDef:
        if channel_name == "rh_app":
            return self._app_node
        return self.node

    def _align_cancel(self, channel_name: str) -> None:
        # rh_app 无取消接口,禁止本地打断;切回 comfyui 时恢复。
        from ...core.dispatch.active_tasks import get_active_task_registry

        ag = get_active_task_registry().current()
        if ag is None:
            return
        ag.allow_cancel = channel_name != "rh_app"

    async def execute_on_channel(
        self,
        request: GenerationRequest,
        binding: ChannelBinding,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> NodeOutput:
        self._align_cancel(binding.channel.name)
        return await binding.channel.invoke(
            request=request,
            node=self._node_for(binding.channel.name),
            on_progress=on_progress,
            vendor_model=binding.vendor_model,
        )

    async def unavailable_reason(self) -> str:
        reasons: list[str] = []
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            reason = await binding.channel.unavailable_reason()
            reasons.append(f"{binding.channel.name}: {reason}")
        if not reasons:
            return "无可用通道"
        return "; ".join(reasons)


class Qwen2511Def(ImagePipelineModel):
    """Qwen-Edit 2511 — 定义迁移自 pipelines YAML(2026-07 起以代码为准)

    固定价格:15 积分/次。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="qwen_2511",
            display_name="Qwen-Edit 2511",
            task_type=TaskType("image"),
            backend="comfyui",
            point_cost=15,
            description="中文指令改图",
            knowledge_content=(
                "专业的图像编辑模型(Qwen-Image-Edit 2511)。"
                "\n"
                "优势:中文指令理解准确,支持精确的区域编辑,可同时处理多图输入。"
                "\n"
                "适用场景:局部修图和编辑,多图融合处理,照片精修,添加或删除元素。"
                "\n"
                "不适用场景:从零生图(建议用 qwen_2512),本节点需要至少 1 张参考图。"
                "\n"
            ),
            requirements=["comfyui_url"],
            workflow_file="qwen_edit_2511.json",
            mode="programmatic",
            mapper_func=_qwen_edit_mapper,
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="编辑指令", description="编辑指令"),
                "images": PortSpec(
                    type=PortType.LIST,
                    required=True,
                    min_items=1,
                    max_items=3,
                    item_type=PortType.IMAGE,
                    title="待编辑图片",
                    description="待编辑图片",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="编辑后的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                max_concurrency=1,  # 本地 ComfyUI 共用一块 GPU,工作流必须串行
                priority=70,
            ),
        )


class Qwen2512Def(ImagePipelineModel):
    """Qwen-Image 2512 — 定义迁移自 pipelines YAML(2026-07 起以代码为准)

    固定价格:15 积分/次。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="qwen_2512",
            display_name="Qwen-Image 2512",
            task_type=TaskType("image"),
            backend="comfyui",
            point_cost=15,
            description="中文提示词，多风格",
            knowledge_content=(
                "千问Image2512模型，擅长中文提示词理解，适合各种风格的图像生成。"
                "\n"
                "优势：中文提示词理解能力强，支持复杂风格描述，输出质量稳定可靠，成本低。"
                "\n"
                "适用场景：中文场景的图像生成，简单需求，二次元动漫头像，通用图像生成。"
                "\n"
                "不适用场景：需要极高细节的专业商业图、超写实人像。"
                "\n"
            ),
            requirements=["comfyui_url"],
            workflow_file="qwen_2512.json",
            mode="declarative",
            mappings=[
                {"source": "prompt", "target": "108.inputs.text"},
                {"source": "width", "target": "107.inputs.width", "default": 720},
                {"source": "height", "target": "107.inputs.height", "default": 1280},
            ],
            inputs={
                "prompt": PortSpec(type=PortType.TEXT, required=True, title="提示词", description="生成描述"),
                "width": PortSpec(
                    type=PortType.INTEGER, default=720, minimum=256, maximum=2048, title="宽度", description="图片宽度"
                ),
                "height": PortSpec(
                    type=PortType.INTEGER, default=1280, minimum=256, maximum=2048, title="高度", description="图片高度"
                ),
                "negative_prompt": PortSpec(
                    type=PortType.TEXT, title="负向提示词", description="负向提示词,不希望出现在画面中的内容"
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                max_concurrency=1,  # 本地 ComfyUI 共用一块 GPU,工作流必须串行
                priority=64,
            ),
        )


class Seedream5Def(ImagePipelineModel):
    """Seedream 5.0 Lite — 火山方舟 Doubao Seedream 5.0 Lite 图片生成/编辑模型

    注:以下 backend_model 字段为占位符,请按 ARK 控制台开通页返回的 Model ID
    核对修改(`[开通模型服务]` 入口:console.volcengine.com/ark)。Lite 与 Pro 同属
    「Seedream 5.0 系列」,API Key 与 Base URL 直接复用 Seedance_apikey_ark /
    Seedance_BaseURL_ark(同源 ARK 平台,凭证通用)。

    固定价格:输入图免费,输出图 0.22 元 = 22 积分。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="seedream5",
            display_name="Seedream 5.0 Lite",
            task_type=TaskType("image"),
            backend="seedream",
            point_cost=22,
            description="中文理解强，2K–4K",
            knowledge_content=(
                "Seedream 5.0 Lite 是字节跳动火山方舟推出的图片生成/编辑模型(Lite 版)。"
                "\n"
                "优势:中文提示词理解强,支持 0~14 张参考图(2~10 张时效果最佳),"
                "\n"
                "支持 2K/3K/4K 分辨率档位与显式像素模式,出图速度较快。"
                "\n"
                "适用场景:高质量写实/二次元/创意图像生成,商品图,场景插画,概念设计。"
                "\n"
                "不适用场景:需要极高高分辨率或商业级精修(可改用 Pro)。"
                "\n"
                "凭证:复用 Seedance 面板的火山方舟 API Key(Seedance_apikey_ark),"
                "\n"
                "与 Seedance 视频共用同一 ARK Key,无需单独配置。"
                "\n"
                "提示词建议:中文为主,可在 prompt 末尾用「横构图/竖构图/正方形」"
                "\n"
                "等自然语言 hint 描述宽高比,模型会自动映射到 ARK 的 size 档位。"
                "\n"
            ),
            requirements=["seedance_apikey"],
            # 占位 Model ID —— 实际开通后请按 ARK 控制台返回的 ID 修改
            backend_model="doubao-seedream-5-0-lite-250915",
            mode="programmatic",
            mapper_func=_seedream_mapper,
            inputs={
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=True,
                    title="提示词",
                    description="生成描述,支持中英文。建议不超过 300 字。",
                ),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=14,  # Lite 上限(ARK Seedream 5.0 lite/4.5/4.0 通用)
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description=(
                        "参考图片:0 张=文生图;1 张=图生图/编辑;2~14 张=多图参考。"
                        "格式 jpeg/png/webp/bmp/tiff/gif/heic/heif,单张 ≤30MB。"
                    ),
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    title="宽高比",
                    description=("输出宽高比,会以自然语言方式拼到 prompt 末尾;具体像素由 ARK 按 size 档位自主选择。"),
                ),
                "size_mode": PortSpec(
                    type=PortType.ENUM,
                    default="2K",
                    values=["2K", "3K", "4K"],
                    title="分辨率档位",
                    description="Lite 支持 2K/3K/4K 三档,默认 2K。",
                ),
                "output_format": PortSpec(
                    type=PortType.ENUM,
                    default="png",
                    values=["png", "jpeg"],
                    title="输出格式",
                    description="生成图片的文件格式(PNG 透明 / JPEG 体积小)。",
                ),
                "response_format": PortSpec(
                    type=PortType.ENUM,
                    default="url",
                    values=["url", "b64_json"],
                    title="返回格式",
                    description=("url=返回 24h 有效下载链接(本节点会立即下载转 bytes);b64_json=直接返回 Base64。"),
                ),
                "watermark": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="添加水印",
                    description="是否在生成图右下角添加「AI 生成」水印。",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=66,
            ),
        )


class Seedream5ProDef(Seedream5ProImageModel):
    """Seedream 5.0 Pro — 火山方舟 Doubao Seedream 5.0 Pro 图片生成/编辑模型(高质量档)

    Pro 在 Lite 能力基础上:
    - 参考图上限降为 10 张(ARK Seedream 5.0 pro 上限,见 ARK 文档);
    - 分辨率档位仅 1K/2K 两档(Pro 不支持 3K/4K);
    - 显式像素模式 (size=WxH) 额外受像素积约束:[921600, 4624220]、
      宽高比约束:[1/16, 16](由 Seedream5ProImageModel.validate() 覆盖);
    - 不支持 sequential_image_generation / web_search 工具(mapper 防御性拦截)。

    注:backend_model 为占位符,请按 ARK 控制台开通页返回的 Model ID 修改。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="seedream5_pro",
            display_name="Seedream 5.0 Pro",
            task_type=TaskType("image"),
            backend="seedream",
            point_cost=4,
            description="中文理解强，细节更好",
            knowledge_content=(
                "Seedream 5.0 Pro 是字节跳动火山方舟的高质量图片生成/编辑模型(Pro 版)。"
                "\n"
                "优势:画面细节、色彩、构图明显优于 Lite,适合最终输出与商业级场景;"
                "\n"
                "支持 0~10 张参考图(单图编辑 + 多图参考)。"
                "\n"
                "适用场景:商业级人像/产品/场景图,概念精修,海报与封面图。"
                "\n"
                "不适用场景:实时预览 / 批量草图(可改用 Lite 节省积分)。"
                "\n"
                "约束:显式像素模式总像素需在 [921600, 4624220],"
                "\n"
                "宽高比需在 [1/16, 16] 范围内;"
                "\n"
                "分辨率档位仅 1K/2K,不支持 3K/4K。"
                "\n"
                "凭证:复用 Seedance 面板的火山方舟 API Key,与 Seedance 视频共用。"
                "\n"
            ),
            requirements=["seedance_apikey"],
            # 占位 Model ID —— 实际开通后请按 ARK 控制台返回的 ID 修改
            backend_model="doubao-seedream-5-0-pro-250915",
            mode="programmatic",
            mapper_func=_seedream_mapper,
            inputs={
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=True,
                    title="提示词",
                    description="生成描述,支持中英文。建议不超过 300 字。",
                ),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=10,  # Pro 上限(文档「Seedream 5.0 pro 最多支持传入 10 张参考图」)
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description=(
                        "参考图片:0 张=文生图;1 张=图生图/编辑;2~10 张=多图参考。"
                        "格式 jpeg/png/webp/bmp/tiff/gif/heic/heif,单张 ≤30MB。"
                    ),
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="9:16",
                    values=["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    title="宽高比",
                    description=("输出宽高比,会以自然语言方式拼到 prompt 末尾;具体像素由 ARK 按 size 档位自主选择。"),
                ),
                "size_mode": PortSpec(
                    type=PortType.ENUM,
                    default="2K",
                    values=["1K", "2K"],  # Pro 仅支持 1K/2K
                    title="分辨率档位",
                    description="Pro 仅支持 1K/2K 两档,默认 2K。",
                ),
                "output_format": PortSpec(
                    type=PortType.ENUM,
                    default="png",
                    values=["png", "jpeg"],
                    title="输出格式",
                    description="生成图片的文件格式(PNG 透明 / JPEG 体积小)。",
                ),
                "response_format": PortSpec(
                    type=PortType.ENUM,
                    default="url",
                    values=["url", "b64_json"],
                    title="返回格式",
                    description=("url=返回 24h 有效下载链接(本节点会立即下载转 bytes);b64_json=直接返回 Base64。"),
                ),
                "watermark": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="添加水印",
                    description="是否在生成图右下角添加「AI 生成」水印。",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=68,
            ),
        )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """动态计费:输入图首张免费 + 第 2 张起 2 积分/张,输出图按分辨率分档。

        输出:1K (≤236 万像素) = 30 积分,2K (>236 万像素) = 60 积分。
        """
        from ...utils.mappers.seedream5_pro_billing import estimate_seedream5_pro_points

        num_input_images = len(request.images) if request.images else 0
        # 通用 estimate API 用 image_size(同 gpt-image-2 / banana_pro 一致);
        # 节点定义内部叫 size_mode,这里兼容两种 key 以防漏传。
        size_mode = request.params.get("image_size") or request.params.get("size_mode")
        return estimate_seedream5_pro_points(num_input_images, size_mode)

    def point_range(self) -> tuple[int, int]:
        """积分范围:最小(0 输入 + 1K) ~ 最大(10 输入 + 2K)。"""
        from ...utils.mappers.seedream5_pro_billing import estimate_seedream5_pro_points

        return (
            estimate_seedream5_pro_points(0, "1K"),
            estimate_seedream5_pro_points(10, "2K"),
        )


class Seedream55Def(Seedream55ImageModel):
    """Seedream 5.5 — 火山方舟 Doubao Seedream 5.5 图片生成/编辑模型

    相对 5.0 的新能力(全部官方功能):
    - 多轮编辑一致性:把上一轮输出 URL 作为 image 回喂,保持角色/场景一致;
    - 原生 RGBA:background=transparent 生成带透明通道的 PNG;
    - 图层拆分(layer_decomposition):1 底图 + ≤99 透明图层,
      layer_decomposition_options.max_images 2~100(默认 5,含底图),
      text_recognition 逐文字层返回 OCR 文本/位置/样式;
    - size 档位 1K/1.5K/2K(拆分场景额外支持 auto),或显式 'WxH' 像素
      (像素积 [921600, 4624220]、宽高比 [1/16,16],validate 收口);
    - 参考图 0~10 张(多图参考);多轮对话编辑用上一轮图作为输入。

    不支持:sequential_image_generation 连续组图 / stream / tools 联网,
    图层拆分不支持显式像素 size 与 background(validate 拦截)。

    计费:输入图 5 积分/张(首张起计),输出图按像素 13/23 积分/张,
    拆分按 max_images 预扣、按 data[] 实际张数结算。

    凭证:复用 Seedance 面板的火山方舟 API Key(同源 ARK 平台)。
    """

    def __init__(self) -> None:
        super().__init__(self.node_def())

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="seedream5_5",
            display_name="Seedream 5.5",
            task_type=TaskType("image"),
            backend="seedream",
            point_cost=23,
            description="图层拆分+原生RGBA，多轮编辑一致",
            knowledge_content=(
                "Seedream 5.5 是字节跳动火山方舟的图片生成/编辑模型"
                "(doubao-seedream-5-5-261028)。"
                "\n"
                "优势:多轮编辑一致性、原生 RGBA 透明图(background=transparent)、"
                "\n"
                "图层拆分(1 底图 + ≤99 透明图层 + 可选富文本 OCR)、"
                "\n"
                "多图参考(0~10 张)、1K/1.5K/2K 档位或显式像素尺寸。"
                "\n"
                "图层拆分:开 layer_decomposition 后恰需 1 张输入图;"
                "layer_max_images 控制最大输出图片数(2~100,默认 5,含底图);"
                "text_recognition 为真时逐文字层返回 OCR 文本与样式;"
                "拆分场景 prompt 可留空(模型自动识别全部主要元素),"
                "size 仅档位或 auto,不支持显式像素与 background。"
                "\n"
                "不适用场景:连续组图/绘本(仅 Seedream 5.0 Lite 支持)。"
                "\n"
                "约束:显式像素总像素需在 [921600, 4624220],宽高比 [1/16, 16];"
                "transparent 背景必须配 png 输出。"
                "\n"
                "计费:输入图 5 积分/张;输出图 ≤2.61M 像素 13 积分、"
                "2.61M~4.63M 像素 23 积分、>4.63M 像素 52 积分;"
                "图层拆分按实际张数与各层像素逐张结算。"
                "\n"
                "凭证:复用 Seedance 面板的火山方舟 API Key,与 Seedance 视频共用。"
                "\n"
            ),
            requirements=["seedance_apikey"],
            backend_model="doubao-seedream-5-5-261028",
            mode="programmatic",
            mapper_func=_seedream55_mapper,
            inputs={
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=False,  # 图层拆分可留空;生成场景由 validate 判必填
                    title="提示词",
                    description=(
                        "生成/编辑描述,支持中英文。图层拆分场景可留空,由模型自动识别全部主要元素;图片生成场景必填。"
                    ),
                ),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=10,  # 官方上限(多图参考 2~10 张)
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description=(
                        "参考图片:0 张=文生图;1 张=图生图/编辑/多轮一致性回喂;"
                        "2~10 张=多图参考;图层拆分恰需 1 张。"
                        "格式 jpeg/png/webp/bmp/tiff/gif/heic/heif,单张 ≤30MB。"
                    ),
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="auto",
                    values=["auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    title="宽高比",
                    description=(
                        "输出宽高比;默认 auto 仅传 image_size 档位,由模型自适应(编辑时跟随参考图);"
                        "选择标准比例时与 image_size 映射为官方像素(如 2K+16:9→2816x1584);"
                        "显式 size 像素或图层拆分时忽略。"
                    ),
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    default="2K",
                    values=["1K", "1.5K", "2K", "auto"],
                    title="分辨率档位",
                    description=("1K/1.5K/2K 档位;auto 仅图层拆分可用(由模型按内容自选)。显式 size 像素优先于本档位。"),
                ),
                "size": PortSpec(
                    type=PortType.TEXT,
                    default="",
                    title="像素尺寸",
                    description=(
                        "显式 '宽x高'(如 2048x2048),仅图片生成场景;"
                        "总像素 [921600, 4624220]、宽高比 [1/16, 16];"
                        "留空按 image_size 档位;图层拆分不支持。"
                    ),
                ),
                "background": PortSpec(
                    type=PortType.ENUM,
                    default="auto",
                    values=["auto", "transparent", "opaque"],
                    title="背景",
                    description=(
                        "auto=不透明;transparent=原生 RGBA 透明(须配 png);"
                        "opaque=强制不透明(多轮编辑建议保持一致)。图层拆分不支持。"
                    ),
                    value_titles={"auto": "自动", "transparent": "透明", "opaque": "不透明"},
                ),
                "layer_decomposition": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="图层拆分",
                    description=(
                        "开启后把输入图拆成 1 底图 + 最多 99 张透明图层;"
                        "恰需 1 张输入图,prompt 可留空;不支持显式像素与 background。"
                    ),
                ),
                "layer_max_images": PortSpec(
                    type=PortType.INTEGER,
                    default=5,
                    minimum=2,
                    maximum=100,
                    title="最大拆分图层数量",
                    description="图层拆分最大输出图片数(含底图),2~100,默认 5;越大越贵",
                ),
                "text_recognition": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="富文本 OCR",
                    description="图层拆分时逐文字图层返回 OCR 文本、位置与样式信息",
                ),
                "output_format": PortSpec(
                    type=PortType.ENUM,
                    default="png",
                    values=["png", "jpeg"],
                    title="输出格式",
                    description=("生成图片的文件格式;transparent 背景必须用 png。图层拆分只控制底图,图层一律 png。"),
                ),
                "response_format": PortSpec(
                    type=PortType.ENUM,
                    default="url",
                    values=["url", "b64_json"],
                    title="返回格式",
                    description=("url=返回 24h 有效下载链接(本节点会立即下载转 bytes);b64_json=直接返回 Base64。"),
                ),
                "watermark": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="添加水印",
                    description="是否在生成图右下角添加「AI 生成」水印。",
                ),
                "safety_identifier": PortSpec(
                    type=PortType.STRING,
                    default="",
                    title="用户标识",
                    description="可选,终端用户唯一标识(≤64 字符),用于安全审计",
                ),
            },
            outputs={
                "image": PortSpec(
                    type=PortType.OUTPUT_IMAGE,
                    description="生成的图片;图层拆分时为底图,其余图层见附属输出 layer_01~",
                ),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=70,
            ),
        )


class MiniMaxH3ImageDef(MiniMaxH3ImageModel):
    """MiniMax H3-Image — 文生图 + 图片编辑(≤16 图),官方 MiniMax / fal 双通道正交"""

    def __init__(self) -> None:
        super().__init__(self.node_def())

    async def check_available(self) -> bool:
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                return True
        return False

    @staticmethod
    def node_def() -> NodeDef:
        return NodeDef(
            name="minimax_h3_image",
            display_name="MiniMax H3-Image",
            task_type=TaskType("image"),
            backend="minimax-h3-image",
            point_cost=17,
            description="文生图与多图编辑，最高4K/20MP",
            knowledge_content=(
                "MiniMax H3-Image 是 MiniMax 新一代图像生成模型(官方 Model ID: MiniMax-H3-Image,"
                "高速变体 MiniMax-H3-Image-Highspeed)。"
                "\n"
                "模式:0 张参考图=文生图;1~16 张参考图=图片编辑(多图合成/局部修改/换主体)。"
                "\n"
                "尺寸:image_size 档位 1K/2K/4K × ratio 宽高比(auto 或 1:3~3:1 任意比例);"
                "也可直接给 size 像素串(如 2048x2048),面积 655360~20,000,000 像素。"
                "\n"
                "供应商(模型×供应商正交,任一可用即可用):"
                "\n"
                "  - 官方 MiniMax:复用 MiniMax_apikey,须在「启用的 MiniMax 模型」勾选 minimax_h3_image;"
                "支持 auto 宽高比、aigc 水印、highspeed 变体、output_compression。"
                "\n"
                "  - fal:复用 FAL_API_Key;编辑图 ≤16 张;文生图不支持 auto 宽高比,"
                "不支持 aigc 水印与 highspeed(会自动换官方通道)。"
                "\n"
                "提示词:中英文均可,最长 32000 字符;编辑模式可用「图片1」「图片2」引用素材,"
                "编辑时提示词增强恒开(prompt_enhanced 只能为真)。"
                "\n"
                "计费按 token:文本输入 15 元/M、图片输入 10~20 元/M、图片输出 25~50 元/M"
                "(standard/highspeed);估算按输出档位折算。"
                "\n"
                "输出 1 张图,支持 png/jpeg/webp;官方接口同步返回,fal 走队列轮询。"
                "\n"
            ),
            requirements=["minimax_apikey", "FAL_API_Key"],
            backend_model="MiniMax-H3-Image",
            mode="declarative",
            inputs={
                "prompt": PortSpec(
                    type=PortType.TEXT,
                    required=True,
                    title="提示词",
                    description="生成或编辑描述(必填,最长 32000 字符);编辑模式可用「图片1」「图片2」引用参考图",
                ),
                "images": PortSpec(
                    type=PortType.LIST,
                    min_items=0,
                    max_items=16,
                    item_type=PortType.IMAGE,
                    title="参考图片",
                    description="图片输入(最多 16 张):0 张=文生图,1~16 张=图片编辑",
                ),
                "ratio": PortSpec(
                    type=PortType.ENUM,
                    default="auto",
                    values=["auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    title="宽高比",
                    description="输出宽高比:auto(官方可自动)或具体比例,范围 1:3~3:1;fal 文生图不支持 auto",
                ),
                "image_size": PortSpec(
                    type=PortType.ENUM,
                    default="2K",
                    values=["1K", "2K", "4K"],
                    title="分辨率",
                    description="输出分辨率档位,与宽高比组合决定尺寸;size 像素串优先于此",
                ),
                "size": PortSpec(
                    type=PortType.TEXT,
                    default="",
                    title="像素尺寸",
                    description="显式 '宽x高'(如 2048x2048),面积 655360~20,000,000、宽高比 1:3~3:1;留空按档位",
                ),
                "model_variant": PortSpec(
                    type=PortType.ENUM,
                    default="standard",
                    values=["standard", "highspeed"],
                    title="模型变体",
                    description="standard=MiniMax-H3-Image;highspeed=高速版(仅官方通道)",
                ),
                "prompt_enhanced": PortSpec(
                    type=PortType.BOOLEAN,
                    default=True,
                    title="提示词增强",
                    description="文生图可关(disable_prompt_enhanced);编辑模式恒开,不能为否",
                ),
                "output_format": PortSpec(
                    type=PortType.ENUM,
                    default="jpeg",
                    values=["jpeg", "png", "webp"],
                    title="输出格式",
                    description="输出图片格式(官方另接受 jpg)",
                ),
                "output_compression": PortSpec(
                    type=PortType.INTEGER,
                    minimum=0,
                    maximum=100,
                    title="压缩质量",
                    description="JPEG/WebP 压缩质量 0~100(仅官方通道;留空上游默认)",
                ),
                "watermark": PortSpec(
                    type=PortType.BOOLEAN,
                    default=False,
                    title="AIGC 水印",
                    description="是否添加 AIGC 标识水印(仅官方通道)",
                ),
            },
            outputs={
                "image": PortSpec(type=PortType.OUTPUT_IMAGE, description="生成的图片"),
            },
            capabilities=CapabilityManifest(
                supported_tasks=["image"],
                mode="sync",
                priority=73,
            ),
        )

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...utils.backends.fal.channel import fal_binding

        bindings = super().channel_bindings()
        if self.node.provider:
            return bindings
        bindings.append(fal_binding("minimax_h3_image"))
        return bindings


ALL_MODELS = [
    AnimaDef,
    Banana1Def,
    Banana2Def,
    Banana21Def,
    Banana2LiteDef,
    Banana3Def,
    BananaProDef,
    CameraAngleDef,
    ImageMattingDef,
    ImageUpscaleDef,
    ImageOutpaintDef,
    TxImageOutpaintDef,
    GptImage2Def,
    GptImage25SunburstDef,
    GptImage25FlareDef,
    GptImage26SunburstDef,
    GptImage26FlareDef,
    MinimaxImage01Def,
    MiniMaxH3ImageDef,
    MossImageDef,
    Qwen2511Def,
    Qwen2512Def,
    Seedream5Def,
    Seedream5ProDef,
    Seedream55Def,
    *KLING_IMAGE_MODELS,
    *QWEN_IMAGE_MODELS,
]
