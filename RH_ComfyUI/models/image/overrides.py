"""图片模态的编程式模型类 — 跨字段校验与多供应商通道覆写

首个需要跨字段校验的入口:Seedream 5.0 Pro 的像素积约束
(参 ARK Seedream 文档「Seedream 5.0 pro — 方式 2」:
总像素范围 [`1280x720` (921600), `2048x2048x1.1025` (4624220)],
宽高比范围 [1/16, 16])。PortSpec 只能约束单字段上下限,乘积必须
由 validate() 覆盖(参见 utils/core/types.py:84-96 的设计说明)。

模式镜像 models/video/overrides.py(SeedanceVideoModel / Wan22VideoModel)。
"""

from __future__ import annotations

from typing import Optional
from collections.abc import Mapping

from ..bridge import ImagePipelineModel
from ...core.base.errors import ValidationError
from ...core.schema.card import ModelCard
from ...core.schema.types import MediaKind
from ...core.schema.request import GenerationRequest
from ...utils.core.pipeline import NodeDef
from ...core.channels.family import lock_bindings_to_provider_family
from ...core.channels.channel import ChannelBinding
from ...core.channels.registry import channel_registry


class Seedream5ProImageModel(ImagePipelineModel):
    """Seedream 5.0 Pro:像素积 [921600, 4624220] + 宽高比 [1/16, 16] 双重校验

    当 NodeDef 暴露 width/height 端口(显式像素模式 / 方式 2)时生效;
    若仅暴露 size_mode + ratio(方式 1,ARK 自定像素),无需校验。
    为安全起见,本类同时覆盖宽高比上下界,防止上游返回 4xx 时污染用户。
    """

    # 像素积上下界(单位:像素²),来自 ARK Seedream 5.0 Pro 文档
    MIN_PIXELS = 921600  # 1280*720
    MAX_PIXELS = 4624220  # 2048*2048*1.1025 取整

    # 宽高比上下界(来自同一文档)
    MIN_ASPECT_RATIO = 1 / 16
    MAX_ASPECT_RATIO = 16

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = self.card.__class__(  # 复用基类 ModelCard,只覆盖 description
            description=node.description or "Seedream 5.0 Pro 火山方舟高质量图片生成/编辑",
            strengths=[
                "高画质",
                "参考图上限 10 张",
                "支持 1K/2K 档位 + 显式像素",
            ],
            categories=["二次元", "写实", "创意图像", "商品图"],
            speed_hint="normal",
        )

    def validate(self, request: GenerationRequest) -> None:
        # ★ 先跑 schema 通用校验(图像数量等)
        super().validate(request)

        width = int(getattr(request, "width", 0) or 0)
        height = int(getattr(request, "height", 0) or 0)

        # width/height = 0 视为未设置(用户只用了 size_mode 档位方式),不校验
        if width <= 0 or height <= 0:
            return

        pixels = width * height
        if pixels < self.MIN_PIXELS:
            raise ValidationError(
                f"Seedream 5.0 Pro 总像素不得低于 {self.MIN_PIXELS} "
                f"(≈1280×720),当前 {width}×{height}={pixels} 像素过小。"
                "可改用 size_mode 档位(1K/2K)由模型自动选像素,"
                "或改用 Seedream 5.0 Lite(支持 2560×1440 起)。"
            )
        if pixels > self.MAX_PIXELS:
            raise ValidationError(
                f"Seedream 5.0 Pro 总像素不得超过 {self.MAX_PIXELS} "
                f"(≈2048×2048×1.1025),当前 {width}×{height}={pixels} 像素过大。"
                "请缩小 width/height,或改用 Seedream 5.0 Lite。"
            )

        ratio = width / height
        if ratio < self.MIN_ASPECT_RATIO or ratio > self.MAX_ASPECT_RATIO:
            raise ValidationError(
                f"Seedream 5.0 Pro 宽高比需在 [{self.MIN_ASPECT_RATIO:.4f}, "
                f"{self.MAX_ASPECT_RATIO}] 范围内,当前 {width}/{height}={ratio:.4f}。"
            )


class GptImageFamilyModel(ImagePipelineModel):
    """gpt-image 家族(2.0 / 2.5 / 2.6 sunburst / flare):同协议;2.5+ 多 xhigh/max,2.6 多 gif。"""

    def validate(self, request: GenerationRequest) -> None:
        from ...utils.mappers.gpt_image2_params import (
            gpt_image2_transparent_jpeg,
            resolve_gpt_image2_output_format,
        )

        params = dict(request.params or {})
        params["output_format"] = resolve_gpt_image2_output_format(params)
        request.params = params
        super().validate(request)
        if gpt_image2_transparent_jpeg(request.params):
            raise ValidationError(f"{self.display_name}:透明背景不能使用 jpeg,请改用 png")

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        from ...utils.mappers.gpt_image2_params import (
            resolve_gpt_image2_background,
            resolve_gpt_image2_output_format,
        )

        params = dict(request.params or {})
        params["background"] = resolve_gpt_image2_background(params)
        params["output_format"] = resolve_gpt_image2_output_format(params)
        request.params = params
        return super().normalize(request)

    def estimate_cost(self, request: GenerationRequest) -> int:
        """动态计费:按 quality + ratio + image_size 折算 tokens。

        210 元 / 1M tokens;2.5 与 2.0 同单价。缺省 medium + 1024x1024。
        2.5 high 对齐 2.0 medium;2.5 max 对齐 2.0 high。
        """
        from ...utils.mappers.gpt_image2_billing import estimate_gpt_image2_points

        params = request.params
        raw_q = params["quality"] if "quality" in params else None
        quality = raw_q if isinstance(raw_q, str) else None
        raw_sz = params["image_size"] if "image_size" in params else None
        image_size = raw_sz if isinstance(raw_sz, str) else None
        return estimate_gpt_image2_points(quality, request.ratio, image_size, model=self.name)

    def settle_cost(self, request: GenerationRequest, usage: dict) -> Optional[int]:
        """供应商 usage 实扣;无法解析则维持预扣。"""
        from ...utils.mappers.gpt_image2_billing import settle_gpt_image2_points

        del request
        return settle_gpt_image2_points(usage)

    def point_range(self) -> tuple[int, int]:
        """积分范围:最小(low + 1K) ~ 最大(2.5 max / 2.0 high + 4K)。"""
        from ...utils.mappers.gpt_image2_billing import IMAGE_MODEL_SPECS, estimate_gpt_image2_points

        spec_name = self.name if self.name in IMAGE_MODEL_SPECS else "gpt-image-2"
        factors = IMAGE_MODEL_SPECS[spec_name]["quality_axis_factors"]
        q_hi = "max" if "max" in factors else "high"
        return (
            estimate_gpt_image2_points("low", "1:1", "1K", model=self.name),
            estimate_gpt_image2_points(q_hi, "1:1", "4K", model=self.name),
        )


class MiniMaxH3ImageModel(ImagePipelineModel):
    """MiniMax H3-Image:官方 / fal 双通道,文生图 + 图片编辑(≤16 参考图)。

    模型与供应商正交:channel_bindings 挂官方 minimax-h3-image 通道 +
    fal 通道 + 外部插件注入;跨字段约束(编辑模式恒增强、n=1)在本类收口。
    """

    MAX_IMAGES = 16
    MAX_PROMPT_CHARS = 32000
    VENDOR_MODEL = "MiniMax-H3-Image"
    VENDOR_MODEL_HIGHSPEED = "MiniMax-H3-Image-Highspeed"

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = ModelCard(
            description=node.description or "MiniMax H3-Image 文生图与多图编辑,最高 4K/20MP",
            strengths=[
                "文生图与 1~16 图编辑同节点",
                "1K/2K/4K 档位或显式像素尺寸",
                "宽高比 auto 或 1:3~3:1 任意比例",
                "官方 MiniMax 与 fal 双通道正交",
            ],
            categories=["写实", "商品图", "海报", "多图合成", "局部编辑"],
            weaknesses=[
                "编辑模式提示词恒被增强,不能关",
                "fal 通道文生图不支持 auto 宽高比 / 水印 / highspeed",
            ],
            sample_prompts=[
                "一杯拿铁放在原木桌上,俯拍,暖光",
                "把图片1里的猫换成图片2里的狗,其余保持不变",
            ],
            languages=["zh", "en"],
            speed_hint="normal",
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        prompt = (request.prompt or "").strip()
        if not prompt:
            raise ValidationError(f"{self.display_name} 必须填写提示词")
        if len(prompt) > self.MAX_PROMPT_CHARS:
            raise ValidationError(f"{self.display_name} 提示词最长 {self.MAX_PROMPT_CHARS} 字符,当前 {len(prompt)}")
        if request.video_refs or request.audio_refs:
            raise ValidationError(f"{self.display_name} 是生图模型,不接受音视频参考素材")
        n_img = len(request.images)
        if request.ordered_content:
            n_oc = 0
            for item in request.ordered_content:
                if item.media is None:
                    continue
                if item.media.kind != MediaKind.IMAGE:
                    raise ValidationError(f"{self.display_name} 只接受图片素材,实际收到 {item.media.kind.value}")
                n_oc += 1
            n_img = max(n_img, n_oc)
        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")
        # 编辑模式两家上游都恒开提示词增强,关掉会静默失效 → 请求级拒绝
        if n_img and _is_false_param(request, "prompt_enhanced"):
            raise ValidationError(f"{self.display_name} 的图片编辑模式始终开启提示词增强,prompt_enhanced 不能为否")
        if "n" in request.params:
            n_raw: object = request.params["n"]
            if n_raw is not None:
                try:
                    n_val = int(str(n_raw))
                except (TypeError, ValueError):
                    raise ValidationError(f"{self.display_name} 的 n 必须是整数,实际收到 {n_raw!r}") from None
                if n_val != 1:
                    raise ValidationError(f"{self.display_name} 单次返回 1 张图,不支持 n={n_val}")

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...utils.backends.minimax.h3_image_channel import builtin_minimax_h3_image_channels

        node = self.node
        builtins = builtin_minimax_h3_image_channels()
        external = channel_registry.bindings_for(node.name)
        if node.provider:
            return lock_bindings_to_provider_family(
                node.provider,
                builtins,
                external,
                builtin_vendor_model=self.VENDOR_MODEL,
            )
        bindings: list[ChannelBinding] = [
            ChannelBinding(ch, vendor_model=self.VENDOR_MODEL) for ch in builtins.values()
        ]
        bindings.extend(external)
        return bindings

    async def unavailable_reason(self) -> str:
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            return await binding.channel.unavailable_reason()
        return f"{self.display_name} 无可用供应商"

    def estimate_cost(self, request: GenerationRequest) -> int:
        """token 计费曲线:文本 4000 + 输入图 3000/张 + 输出按档位/像素折算。"""
        from ...utils.mappers.minimax_h3_image_billing import estimate_minimax_h3_image_points

        params = request.params
        image_size = params["image_size"] if "image_size" in params else None
        variant = params["model_variant"] if "model_variant" in params else "standard"
        width, height = _explicit_size_params(params)
        n_img = len(request.images)
        if request.ordered_content:
            n_oc = sum(
                1 for item in request.ordered_content if item.media is not None and item.media.kind == MediaKind.IMAGE
            )
            n_img = max(n_img, n_oc)
        return estimate_minimax_h3_image_points(image_size, n_img, variant=variant, width=width, height=height)

    def settle_cost(self, request: GenerationRequest, usage: dict) -> Optional[int]:
        """上游 usage 实报 token 实扣;解析不出则维持预扣。"""
        from ...utils.mappers.minimax_h3_image_billing import settle_minimax_h3_image_points

        del request
        return settle_minimax_h3_image_points(usage)

    def point_range(self) -> tuple[int, int]:
        """最小 1K 文生(标准);最大 4K + 16 参考图(highspeed)。"""
        from ...utils.mappers.minimax_h3_image_billing import estimate_minimax_h3_image_points

        return (
            estimate_minimax_h3_image_points("1K", 0, variant="standard"),
            estimate_minimax_h3_image_points("4K", self.MAX_IMAGES, variant="highspeed"),
        )


class Seedream55ImageModel(ImagePipelineModel):
    """Seedream 5.5:图层拆分 / 原生 RGBA 的跨字段约束 + 动态计费

    PortSpec 表达不了的组合规则(参 ARK Seedream 5.5 文档):
    - 图片生成:prompt 必填;size 为 1K/1.5K/2K 档位或 'WxH'(像素积
      [921600, 4624220]、宽高比 [1/16, 16]);transparent 背景必须配 png。
    - 图层拆分(layer_decomposition):恰好 1 张输入图;prompt 可空;
      size 仅档位或 auto;不支持 background。
    - 通用:safety_identifier ≤64 字符;仅 standard 提示词优化;
      不支持 sequential_image_generation / stream / tools。
    - 计费:输入图 5 积分/张(首张起计),输出按像素 13/23/52 积分/张(三档)。
    """

    # 像素积 / 宽高比上下界('WxH' 显式模式;同 Seedream 5.0 Pro 口径)
    MIN_PIXELS = 921600
    MAX_PIXELS = 4624220
    MIN_ASPECT_RATIO = 1 / 16
    MAX_ASPECT_RATIO = 16

    MAX_IMAGES = 10  # 多参考上限(与端口 max_items 一致,ordered_content 兜底)
    LAYER_MIN_IMAGES = 2
    LAYER_MAX_IMAGES = 100  # layer_decomposition_options.max_images 官方上限
    SAFETY_ID_MAX_LEN = 64
    TIERS = ("1K", "1.5K", "2K")
    BACKGROUNDS = ("auto", "transparent", "opaque")
    # 5.5 官方不支持的字段(仅 Lite 组图 / 流式 / 联网工具)
    FORBIDDEN_PARAMS = ("sequential_image_generation", "sequential_image_generation_options", "tools", "stream")

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = ModelCard(
            description=node.description or "Seedream 5.5 火山方舟图片生成/编辑(图层拆分 / 原生 RGBA)",
            strengths=[
                "文生图与 ≤10 张参考图编辑同节点",
                "1K/1.5K/2K 档位或显式像素尺寸",
                "原生 RGBA 透明图(background=transparent)",
                "图层拆分:1 底图 + ≤99 图层,可选富文本 OCR",
            ],
            categories=["写实", "商品图", "海报", "设计素材", "图层拆分"],
            weaknesses=[
                "不支持连续组图(sequential_image_generation)",
                "transparent 背景不能配 jpeg 输出",
            ],
            sample_prompts=[
                "一张电商主图,纯白背景,产品居中",
                "把这张海报拆成可编辑图层",
            ],
            languages=["zh", "en"],
            speed_hint="normal",
        )

    def validate(self, request: GenerationRequest) -> None:
        super().validate(request)
        params = request.params
        layer_mode = _is_true_param(request, "layer_decomposition")

        for key in self.FORBIDDEN_PARAMS:
            if key in params and params[key] is not None:
                raise ValidationError(f"{self.display_name} 不支持参数 {key}(连续组图仅 Seedream 5.0 Lite 支持)")

        opt = params["optimize_mode"] if "optimize_mode" in params else None
        if opt is not None and opt != "standard":
            raise ValidationError(f"{self.display_name} 仅支持 standard 提示词优化,实际收到 {opt!r}")

        sid = params["safety_identifier"] if "safety_identifier" in params else None
        if sid is not None and (not isinstance(sid, str) or len(sid) > self.SAFETY_ID_MAX_LEN):
            raise ValidationError(
                f"{self.display_name} 的 safety_identifier 须为 ≤{self.SAFETY_ID_MAX_LEN} 字符的字符串"
            )

        layer_max_raw = params["layer_max_images"] if "layer_max_images" in params else None
        layer_max = _opt_int(layer_max_raw)
        if layer_max_raw is not None and layer_max is None:
            raise ValidationError(f"{self.display_name} 的 layer_max_images 须为整数,实际收到 {layer_max_raw!r}")
        if layer_max is not None and not (self.LAYER_MIN_IMAGES <= layer_max <= self.LAYER_MAX_IMAGES):
            raise ValidationError(
                f"{self.display_name} 的 layer_max_images 须在 "
                f"[{self.LAYER_MIN_IMAGES}, {self.LAYER_MAX_IMAGES}] 内,实际 {layer_max}"
            )

        n_img = _image_count(request)
        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")

        explicit_w, explicit_h = _explicit_size_params(params)
        size_raw = params["size"] if "size" in params else None
        size_tier: Optional[str] = None
        if isinstance(size_raw, str) and size_raw.strip():
            s = size_raw.strip()
            if s.upper() in self.TIERS:
                size_tier = s.upper()
            elif s.lower() == "auto":
                size_tier = "auto"
            elif explicit_w is None:
                raise ValidationError(
                    f"{self.display_name} 的 size 仅接受 1K/1.5K/2K/auto 档位或 '宽x高' 像素,实际 {size_raw!r}"
                )
        elif size_raw is not None and not isinstance(size_raw, str):
            raise ValidationError(f"{self.display_name} 的 size 须为字符串,实际收到 {size_raw!r}")

        tier_raw = (
            params["image_size"] if "image_size" in params else (params["size_mode"] if "size_mode" in params else None)
        )
        tier = str(tier_raw).strip().upper() if tier_raw is not None else "2K"
        eff_tier = size_tier or tier

        bg_raw = params["background"] if "background" in params else None
        background = bg_raw.strip().lower() if isinstance(bg_raw, str) else ""

        if layer_mode:
            if n_img != 1:
                raise ValidationError(f"{self.display_name} 图层拆分只接受恰好 1 张输入图,当前 {n_img} 张")
            if explicit_w is not None or explicit_h is not None:
                raise ValidationError(f"{self.display_name} 图层拆分的 size 仅支持 1K/1.5K/2K/auto 档位,不支持显式像素")
            if eff_tier != "auto" and eff_tier not in self.TIERS:
                raise ValidationError(f"{self.display_name} 图层拆分的 image_size 仅支持 1K/1.5K/2K/auto")
            if background and background != "auto":
                raise ValidationError(f"{self.display_name} 图层拆分不支持 background 参数")
        else:
            if not (request.prompt or "").strip():
                raise ValidationError(f"{self.display_name} 必须填写提示词")
            if size_tier == "auto" or (explicit_w is None and eff_tier == "auto"):
                raise ValidationError(f"{self.display_name} 图片生成不支持 size/image_size=auto(仅图层拆分可用)")
            if explicit_w is None and eff_tier not in self.TIERS:
                raise ValidationError(f"{self.display_name} 的 image_size 仅支持 1K/1.5K/2K,实际 {tier_raw!r}")
            if explicit_w is not None and explicit_h is not None:
                self._check_pixel_bounds(explicit_w, explicit_h)
            if background and background not in self.BACKGROUNDS:
                raise ValidationError(
                    f"{self.display_name} 的 background 仅接受 auto/transparent/opaque,实际 {bg_raw!r}"
                )
            output_format_raw = params["output_format"] if "output_format" in params else None
            output_format = output_format_raw.strip().lower() if isinstance(output_format_raw, str) else "png"
            if background == "transparent" and output_format == "jpeg":
                raise ValidationError(f"{self.display_name}:transparent 背景不能使用 jpeg,请改用 png")

    def _check_pixel_bounds(self, width: int, height: int) -> None:
        pixels = width * height
        if pixels < self.MIN_PIXELS or pixels > self.MAX_PIXELS:
            raise ValidationError(
                f"{self.display_name} 显式尺寸总像素须在 [{self.MIN_PIXELS}, {self.MAX_PIXELS}] "
                f"(≈1280×720 ~ 2048×2048×1.1025),当前 {width}×{height}={pixels}"
            )
        ratio = width / height
        if ratio < self.MIN_ASPECT_RATIO or ratio > self.MAX_ASPECT_RATIO:
            raise ValidationError(
                f"{self.display_name} 宽高比需在 [{self.MIN_ASPECT_RATIO:.4f}, {self.MAX_ASPECT_RATIO}] 内,"
                f"当前 {width}/{height}={ratio:.4f}"
            )

    def estimate_cost(self, request: GenerationRequest) -> int:
        """输入图 5 积分/张 + 输出按档位/像素 13/23 积分/张;拆分按 max_images 预扣。"""
        from ...utils.mappers.seedream55_billing import (
            DEFAULT_MAX_IMAGES,
            estimate_seedream55_points,
        )

        params = request.params
        layer_max = _opt_int(params["layer_max_images"] if "layer_max_images" in params else None)
        return estimate_seedream55_points(
            _image_count(request),
            self._resolve_size_hint(params),
            layer_decomposition=_is_true_param(request, "layer_decomposition"),
            layer_max_images=layer_max or DEFAULT_MAX_IMAGES,
        )

    def settle_cost(self, request: GenerationRequest, usage: dict) -> Optional[int]:
        """上游实扣:data[] 逐张按实际像素分档 + usage.input_images。"""
        from ...utils.mappers.seedream55_billing import settle_seedream55_points

        del request
        return settle_seedream55_points(usage)

    def point_range(self) -> tuple[int, int]:
        """最小 1K 文生(13);最大 auto 图层拆分 1 输入 + 100 输出(2305)。"""
        from ...utils.mappers.seedream55_billing import estimate_seedream55_points

        return (
            estimate_seedream55_points(0, "1K"),
            estimate_seedream55_points(1, "auto", layer_decomposition=True, layer_max_images=self.LAYER_MAX_IMAGES),
        )

    @staticmethod
    def _resolve_size_hint(params: Mapping[str, object]) -> object:
        """估算计费用的 size 形态:显式 WxH > size 原文 > image_size > size_mode。"""
        w, h = _explicit_size_params(params)
        if w is not None and h is not None:
            return f"{w}x{h}"
        size_raw = params["size"] if "size" in params else None
        if isinstance(size_raw, str) and size_raw.strip():
            return size_raw.strip()
        if "image_size" in params:
            return params["image_size"]
        if "size_mode" in params:
            return params["size_mode"]
        return None


class GeminiImageModel(ImagePipelineModel):
    """原生 Gemini 生图家族基类(banana1 / banana2 / banana2.1 / banana2.lite / banana3)。

    统一声明 GeminiImageChannel + 可选 fal 通道 + 外部插件注入通道及不可用原因聚合,
    避免在各 Banana*Def 里重复写通道装配代码。
    """

    include_fal: bool = True
    unavailable_state: str = "无可用供应商"
    unavailable_hint: str = "请配置 Gemini 或外部供应商插件"

    def channel_bindings(self) -> list[ChannelBinding]:
        from ...utils.backends.gemini_image.channel import GeminiImageChannel

        bindings: list[ChannelBinding] = [
            ChannelBinding(
                GeminiImageChannel(logical_model=self.name),
                vendor_model=self.node.backend_model,
            )
        ]
        if self.include_fal:
            from ...utils.backends.fal.channel import fal_binding

            bindings.append(fal_binding(self.name))
        bindings.extend(channel_registry.bindings_for(self.name))
        return bindings

    async def unavailable_reason(self) -> str:
        notes: list[str] = []
        for binding in self.channel_bindings():
            if await binding.channel.check_available():
                continue
            notes.append(f"{binding.channel.name}: {await binding.channel.unavailable_reason()}")
        if notes:
            return f"{self.display_name} {self.unavailable_state}({'; '.join(notes)})"
        return f"{self.display_name} {self.unavailable_state}:{self.unavailable_hint}"


class Banana3ImageModel(GeminiImageModel):
    """Nano Banana 3 (gemini-nano-banana-3):8K / 原生 RGBA / 图层拆分 / 直接超分 / 分层 SVG / 硬遮罩。

    - 校验零网络:按官方规范在本地拦截透明+JPEG、1K 放大、8K 放大输入不足 2K、
      硬遮罩底图/PNG 尺寸及像素边界等无效组合,避免白扣积分。
    - 保留输入图原字节(不走父类 JPEG 扁平化),确保 RGBA 透明参考图、超分原图与硬遮罩精度。
    """

    include_fal: bool = False

    MAX_IMAGES: int = 14
    LAYER_MIN_IMAGES: int = 3
    LAYER_MAX_IMAGES: int = 6
    TIERS: tuple[str, ...] = ("1K", "2K", "4K", "8K")
    UPSCALE_TIERS: tuple[str, ...] = ("2K", "4K", "8K")
    BACKGROUNDS: tuple[str, ...] = ("auto", "transparent", "opaque")
    OUTPUT_FORMATS: tuple[str, ...] = ("png", "jpeg")
    TASKS: tuple[str, ...] = ("generate", "upscale", "svg_layering")
    THINKING_LEVELS: tuple[str, ...] = ("minimal", "medium", "high")

    def __init__(self, node: NodeDef) -> None:
        super().__init__(node)
        self.card = ModelCard(
            description=node.description or "Nano Banana 3(最高 8K / 透明图 / 图层拆分 / 高清放大 / 硬遮罩编辑)",
            strengths=[
                "支持 1K/2K/4K/8K 输出与 14 档官方宽高比",
                "原生 RGBA 透明图(background=transparent)",
                "全图注册图层拆分(3~6 层 RGBA)与硬遮罩精确区域编辑",
                "支持直接高清放大(2K/4K/8K)与分层矢量 SVG",
            ],
            categories=["写实", "设计素材", "海报", "图层拆分", "局部精修", "高清放大"],
            weaknesses=[
                "transparent 背景必须配 png 输出",
                "8K 放大要求输入图至少达到 2K(>2048 patches 或长边 ≥4096px)",
            ],
            sample_prompts=[
                "赛博朋克风格的透明背景机械猫咪贴纸",
                "把这张海报拆分为背景与独立前景图层",
            ],
            languages=["zh", "en"],
            speed_hint="normal",
        )

    def validate(self, request: GenerationRequest) -> None:
        from ...utils.mappers.gemini_image_media import has_hard_mask_intent, extract_hard_mask_spec

        super().validate(request)
        if request.video_refs or request.audio_refs:
            raise ValidationError(f"{self.display_name} 是生图模型,不接受音视频参考素材")
        if request.ordered_content:
            for item in request.ordered_content:
                if item.media is not None and item.media.kind != MediaKind.IMAGE:
                    raise ValidationError(f"{self.display_name} 只接受图片素材,实际收到 {item.media.kind.value}")

        n_img = _image_count(request)
        if n_img > self.MAX_IMAGES:
            raise ValidationError(f"{self.display_name} 最多 {self.MAX_IMAGES} 张参考图,当前 {n_img} 张")

        params = request.params
        layer_mode = _is_true_param(request, "layer_decomposition")
        task = self._validate_enum_param(params, "image_task", self.TASKS, default="generate", lower=True)
        background = self._validate_enum_param(params, "background", self.BACKGROUNDS, default="auto", lower=True)
        raw_fmt = self._validate_enum_param(
            params, "output_format", (*self.OUTPUT_FORMATS, "jpg"), default="png", lower=True
        )
        output_format = "jpeg" if raw_fmt == "jpg" else raw_fmt

        size_raw = params["image_size"] if "image_size" in params else None
        image_size: str | None = None
        if size_raw is not None:
            if not isinstance(size_raw, str):
                raise ValidationError(f"{self.display_name} 的 image_size 须为字符串,实际收到 {size_raw!r}")
            cleaned_sz = size_raw.strip().upper()
            if cleaned_sz:
                if cleaned_sz not in self.TIERS:
                    raise ValidationError(
                        f"{self.display_name} 的 image_size 仅支持 {'/'.join(self.TIERS)},实际 {size_raw!r}"
                    )
                image_size = cleaned_sz

        if "thinking_level" in params and params["thinking_level"] is not None:
            self._validate_enum_param(params, "thinking_level", self.THINKING_LEVELS, default="medium", lower=True)

        layer_max_raw = params["layer_max_images"] if "layer_max_images" in params else None
        layer_max = _opt_int(layer_max_raw)
        if layer_max_raw is not None and layer_max is None:
            raise ValidationError(f"{self.display_name} 的 layer_max_images 须为整数,实际收到 {layer_max_raw!r}")
        if layer_max is not None and not (self.LAYER_MIN_IMAGES <= layer_max <= self.LAYER_MAX_IMAGES):
            raise ValidationError(
                f"{self.display_name} 的 layer_max_images 须在 "
                f"[{self.LAYER_MIN_IMAGES}, {self.LAYER_MAX_IMAGES}] 内,实际 {layer_max}"
            )

        if background == "transparent" and output_format == "jpeg":
            raise ValidationError(f"{self.display_name}: transparent 背景不能使用 jpeg,请改用 png")

        mask_intent = has_hard_mask_intent(params)
        hard_mask = extract_hard_mask_spec(params) if mask_intent else None

        if layer_mode:
            if task != "generate":
                raise ValidationError(f"{self.display_name} 图层拆分不能与 image_task={task} 同时使用")
            if mask_intent:
                raise ValidationError(f"{self.display_name} 图层拆分不能与硬遮罩区域编辑同时使用")
            if n_img != 1:
                raise ValidationError(f"{self.display_name} 图层拆分只接受恰好 1 张输入图,当前 {n_img} 张")
            if background != "auto":
                raise ValidationError(f"{self.display_name} 图层拆分不支持 background={background}(请保持 auto)")
            return

        if task == "upscale":
            self._validate_upscale(request, n_img=n_img, image_size=image_size, mask_intent=mask_intent)
            return

        if mask_intent:
            self._validate_hard_mask(request, n_img=n_img, task=task, hard_mask=hard_mask)
            return

        if not (request.prompt or "").strip():
            raise ValidationError(f"{self.display_name} 必须填写提示词")

    def _validate_enum_param(
        self,
        params: Mapping[str, object],
        key: str,
        allowed: tuple[str, ...],
        *,
        default: str,
        lower: bool,
    ) -> str:
        raw = params[key] if key in params else None
        if raw is None:
            return default
        if not isinstance(raw, str):
            raise ValidationError(f"{self.display_name} 的 {key} 须为字符串,实际收到 {raw!r}")
        norm = raw.strip().lower() if lower else raw.strip()
        if not norm:
            return default
        if norm not in allowed:
            raise ValidationError(f"{self.display_name} 的 {key} 仅支持 {'/'.join(allowed)},实际 {raw!r}")
        return norm

    def _images_for_validation(self, request: GenerationRequest) -> list[bytes]:
        if request.images:
            return list(request.images)
        from ...utils.core.media_labels import flatten_image_bytes_from_ordered_content

        return flatten_image_bytes_from_ordered_content(list(request.ordered_content or []))

    def _validate_upscale(
        self,
        request: GenerationRequest,
        *,
        n_img: int,
        image_size: str | None,
        mask_intent: bool,
    ) -> None:
        from ...utils.mappers.gemini_image_media import (
            UPSCALE_MAX_EDGE,
            UPSCALE_MIN_EDGE,
            UPSCALE_MAX_RATIO,
            UPSCALE_MIN_RATIO,
            UPSCALE_MAX_PIXELS,
            UPSCALE_8K_MIN_PATCHES,
            UPSCALE_8K_MIN_LONG_EDGE,
            count_32px_patches,
            inspect_image_dimensions,
        )

        if mask_intent:
            raise ValidationError(f"{self.display_name} 高清放大不能与硬遮罩区域编辑同时使用")
        if n_img < 1:
            raise ValidationError(f"{self.display_name} 高清放大至少需要 1 张输入图")
        if image_size is not None and image_size not in self.UPSCALE_TIERS:
            raise ValidationError(
                f"{self.display_name} 高清放大仅支持 {'/'.join(self.UPSCALE_TIERS)} 档位,不支持 {image_size}"
            )
        for idx, img_bytes in enumerate(self._images_for_validation(request)):
            dims = inspect_image_dimensions(img_bytes)
            if dims is None:
                continue
            w, h = dims
            if not (UPSCALE_MIN_EDGE <= w <= UPSCALE_MAX_EDGE and UPSCALE_MIN_EDGE <= h <= UPSCALE_MAX_EDGE):
                raise ValidationError(
                    f"{self.display_name} 高清放大输入图 #{idx + 1} 边长须在 "
                    f"[{UPSCALE_MIN_EDGE}, {UPSCALE_MAX_EDGE}] 内,当前 {w}x{h}"
                )
            if w * h > UPSCALE_MAX_PIXELS:
                raise ValidationError(f"{self.display_name} 高清放大输入图 #{idx + 1} 总像素超过 8K 上限({w}x{h})")
            ratio = w / h
            if ratio < UPSCALE_MIN_RATIO or ratio > UPSCALE_MAX_RATIO:
                raise ValidationError(
                    f"{self.display_name} 高清放大输入图 #{idx + 1} 宽高比须在 1:8~8:1 内,当前 {w}x{h}"
                )
            if image_size == "8K" and (
                count_32px_patches(w, h) <= UPSCALE_8K_MIN_PATCHES and max(w, h) < UPSCALE_8K_MIN_LONG_EDGE
            ):
                raise ValidationError(
                    f"{self.display_name} 8K 高清放大要求输入图分辨率至少达到 2K"
                    f"(>2048 patches 或长边 ≥4096px),当前图 #{idx + 1} 为 {w}x{h};"
                    "请先放大到 2K/4K 或改选 2K/4K 档位"
                )

    def _validate_hard_mask(
        self,
        request: GenerationRequest,
        *,
        n_img: int,
        task: str,
        hard_mask: object,
    ) -> None:
        from ...utils.mappers.gemini_image_media import (
            HARD_MASK_MIN_EDGE,
            HARD_MASK_MAX_RATIO,
            HARD_MASK_MAX_PATCHES,
            HardMaskSpec,
            inspect_png_mask,
            count_32px_patches,
            inspect_image_dimensions,
        )

        if task != "generate":
            raise ValidationError(f"{self.display_name} 硬遮罩区域编辑不能与 image_task={task} 同时使用")
        if not isinstance(hard_mask, HardMaskSpec):
            raise ValidationError(f"{self.display_name} 硬遮罩编辑缺少有效选区(regions)或遮罩图(mask_image)")
        if n_img < 1:
            raise ValidationError(f"{self.display_name} 硬遮罩编辑至少需要 1 张底图")
        if n_img >= self.MAX_IMAGES:
            raise ValidationError(
                f"{self.display_name} 硬遮罩编辑最多 {self.MAX_IMAGES - 1} 张输入图"
                f"(需为额外遮罩图保留 1 个上游图片输入位),当前 {n_img} 张"
            )
        if not (request.prompt or "").strip():
            raise ValidationError(f"{self.display_name} 硬遮罩编辑必须填写提示词")
        if hard_mask.base_image_index >= n_img:
            raise ValidationError(
                f"{self.display_name} 硬遮罩 base_image_index={hard_mask.base_image_index} 越界(共 {n_img} 张图)"
            )
        validation_images = self._images_for_validation(request)
        if hard_mask.base_image_index >= len(validation_images):
            return
        base_dims = inspect_image_dimensions(validation_images[hard_mask.base_image_index])
        if base_dims is None:
            return
        bw, bh = base_dims
        if bw < HARD_MASK_MIN_EDGE or bh < HARD_MASK_MIN_EDGE:
            raise ValidationError(f"{self.display_name} 硬遮罩底图宽高均须 ≥{HARD_MASK_MIN_EDGE}px,当前 {bw}x{bh}")
        if count_32px_patches(bw, bh) > HARD_MASK_MAX_PATCHES:
            raise ValidationError(
                f"{self.display_name} 硬遮罩底图超过 2K 像素预算(≤{HARD_MASK_MAX_PATCHES} patches),当前 {bw}x{bh}"
            )
        if max(bw / bh, bh / bw) > HARD_MASK_MAX_RATIO:
            raise ValidationError(f"{self.display_name} 硬遮罩底图宽高比不得超过 8:1,当前 {bw}x{bh}")
        if hard_mask.mask_bytes is None:
            return
        mask_info = inspect_png_mask(hard_mask.mask_bytes)
        if mask_info is None:
            raise ValidationError(f"{self.display_name} 遮罩图无法解码,请提供无损 PNG")
        (mw, mh), is_png, has_white = mask_info
        if not is_png:
            raise ValidationError(f"{self.display_name} 显式遮罩仅支持无损 PNG 格式")
        if (mw, mh) != (bw, bh):
            raise ValidationError(f"{self.display_name} 遮罩图尺寸 {mw}x{mh} 与底图 {bw}x{bh} 不一致")
        if not has_white:
            raise ValidationError(f"{self.display_name} 遮罩图不含白色编辑区(需至少 1 个像素 > 127)")

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        """保留原图无损 PNG/RGBA/EXIF 精度,不走基类强制 JPEG 铺灰扁平化。"""
        from ...utils.core.media_labels import ensure_media_ref_labels

        return ensure_media_ref_labels(request)

    def estimate_cost(self, request: GenerationRequest) -> int:
        """按 1K/2K/4K/8K + 输入图数 + 图层拆分/高清放大/硬遮罩模式动态预估积分。"""
        from ...utils.mappers.gemini_image_media import extract_hard_mask_spec
        from ...utils.mappers.nanobanana3_billing import estimate_nanobanana3_points

        params = request.params
        raw_size = params["image_size"] if "image_size" in params else None
        image_size = raw_size if isinstance(raw_size, str) else None
        raw_task = params["image_task"] if "image_task" in params else None
        image_task = raw_task if isinstance(raw_task, str) else None
        layer_max = _opt_int(params["layer_max_images"] if "layer_max_images" in params else None)
        has_mask = extract_hard_mask_spec(params) is not None or _is_true_param(request, "has_mask")
        return estimate_nanobanana3_points(
            image_size,
            num_input_images=_image_count(request),
            layer_decomposition=_is_true_param(request, "layer_decomposition"),
            layer_max_images=layer_max,
            image_task=image_task,
            has_mask=has_mask,
        )

    def settle_cost(self, request: GenerationRequest, usage: dict) -> Optional[int]:
        """按厂商 usage_metadata 分项实扣;无法解析时维持预扣。"""
        from ...utils.mappers.nanobanana3_billing import settle_nanobanana3_points

        del request
        return settle_nanobanana3_points(usage)

    def point_range(self) -> tuple[int, int]:
        """积分范围:最小 1K 文生(24) ~ 最大 14 图 8K 批量放大(3351)。"""
        from ...utils.mappers.nanobanana3_billing import estimate_nanobanana3_points

        return (
            estimate_nanobanana3_points("1K"),
            estimate_nanobanana3_points("8K", num_input_images=self.MAX_IMAGES, image_task="upscale"),
        )


def _image_count(request: GenerationRequest) -> int:
    """输入图张数:扁平 images 与 ordered_content 取大值。"""
    n_img = len(request.images)
    if request.ordered_content:
        n_oc = sum(
            1 for item in request.ordered_content if item.media is not None and item.media.kind == MediaKind.IMAGE
        )
        n_img = max(n_img, n_oc)
    return n_img


def _is_true_param(request: GenerationRequest, key: str) -> bool:
    if key not in request.params or request.params[key] is None:
        return False
    raw: object = request.params[key]
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    if isinstance(raw, int):
        return raw != 0
    return False


def _is_false_param(request: GenerationRequest, key: str) -> bool:
    if key not in request.params or request.params[key] is None:
        return False
    raw: object = request.params[key]
    if isinstance(raw, bool):
        return not raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("false", "0", "no", "off")
    return False


def _explicit_size_params(params: Mapping[str, object]) -> tuple[Optional[int], Optional[int]]:
    size_raw: object = params["size"] if "size" in params else None
    if isinstance(size_raw, str) and "x" in size_raw.lower():
        parts = size_raw.lower().split("x")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])
    w = _opt_int(params["width"] if "width" in params else None)
    h = _opt_int(params["height"] if "height" in params else None)
    return w, h


def _opt_int(raw: object) -> Optional[int]:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


__all__ = [
    "Banana3ImageModel",
    "GeminiImageModel",
    "GptImageFamilyModel",
    "MiniMaxH3ImageModel",
    "Seedream55ImageModel",
    "Seedream5ProImageModel",
]
