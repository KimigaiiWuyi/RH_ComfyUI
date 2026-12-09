"""Nano Banana 3 (gemini-nano-banana-3) 完整离线单测

覆盖:
1. 计费口径(1K/2K/4K/8K、输入图、图层拆分 3~6 层、直接超分、硬遮罩、point_range、usage 结算)
2. 零网络参数校验(透明+JPEG、图层拆分、放大 1K/8K patch 预算、硬遮罩底图/PNG 尺寸与像素)
3. 媒体工具(EXIF 归正硬遮罩精确对齐、alpha>=16 紧致裁切与 bbox 映射、SVG 文本兜底提取)
4. 协议与映射(extra_body 的 background/task/responseFormat/imageMetadata、thought 草图过滤、X-Server-Timeout 提示)
5. 模型注册、通道装配(无 fal 伪通道)、模型清单与 estimate 端点
"""

from __future__ import annotations

import io
import base64
from types import SimpleNamespace

import pytest
from PIL import Image

import RH_ComfyUI.rh_config.comfyui_config as cfgmod
from RH_ComfyUI.rh_models.api import build_model_catalog, estimate_model_points
from RH_ComfyUI.core.base.errors import ValidationError
from RH_ComfyUI.models.image.defs import Banana3Def
from RH_ComfyUI.utils.core.request import TaskType, GenerationRequest
from RH_ComfyUI.utils.mappers.gemini_image import gemini_flash_image_mapper
from RH_ComfyUI.utils.backends.gemini_image.api import (
    GeminiImageAPI,
    GeminiInputImage,
    GeminiGeneratedOutput,
    _server_timeout_headers,
    _extract_generate_outputs,
)
from RH_ComfyUI.utils.mappers.gemini_image_media import (
    count_32px_patches,
    build_hard_mask_pair,
    extract_svg_from_text,
    inspect_image_dimensions,
    nearest_gemini_aspect_ratio,
    extract_layer_decomposition_assets,
)
from RH_ComfyUI.utils.mappers.nanobanana3_billing import (
    OUTPUT_TOKENS_BY_SIZE,
    NANO_BANANA3_RESOLUTIONS,
    settle_nanobanana3_points,
    estimate_nanobanana3_points,
)
from RH_ComfyUI.utils.backends.gemini_image.config import GEMINI_MODEL_BANANA3, GEMINI_MODEL_OPTIONS


class _FakeCfg:
    """按 key 返回配置值的假 PLUGIN_CONFIG(缺省键返回 None 触发回落)。"""

    def __init__(self, **values: object) -> None:
        self._values = values

    def get_config(self, key: str) -> SimpleNamespace:
        return SimpleNamespace(data=self._values.get(key))


def _make_png(w: int, h: int, color: tuple[int, int, int] | tuple[int, int, int, int] = (20, 40, 60)) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    img = Image.new(mode, (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg(w: int, h: int, color: tuple[int, int, int] = (20, 40, 60)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_exif_rotated_jpeg(raw_w: int, raw_h: int) -> bytes:
    """构造带 EXIF Orientation=6(顺时针 90°,归正后宽高互换)的 JPEG。"""
    img = Image.new("RGB", (raw_w, raw_h), (80, 120, 160))
    exif = img.getexif()
    exif[274] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


# ── 1. 计费与分辨率表 ──


def test_nanobanana3_resolution_table_complete():
    assert len(NANO_BANANA3_RESOLUTIONS) == 14
    for ratio, tiers in NANO_BANANA3_RESOLUTIONS.items():
        assert set(tiers.keys()) == {"1K", "2K", "4K", "8K"}, ratio
    assert NANO_BANANA3_RESOLUTIONS["1:1"]["8K"] == (8192, 8192)
    assert NANO_BANANA3_RESOLUTIONS["16:9"]["8K"] == (10880, 6120)
    assert NANO_BANANA3_RESOLUTIONS["9:16"]["4K"] == (3060, 5440)


def test_nanobanana3_tier_estimation():
    assert OUTPUT_TOKENS_BY_SIZE == {"1K": 1120, "2K": 1680, "4K": 3780, "8K": 11340}
    # 0 输入图: 纯输出四档
    assert estimate_nanobanana3_points("1K") == 24
    assert estimate_nanobanana3_points("2K") == 36
    assert estimate_nanobanana3_points("4K") == 80
    assert estimate_nanobanana3_points("8K") == 239
    assert estimate_nanobanana3_points(None) == 24  # 官方默认 1K

    # 输入图增量(1120 tokens * 1050 / 1e6 = 1.176 pts/图)
    assert estimate_nanobanana3_points("1K", num_input_images=1) == 25
    assert estimate_nanobanana3_points("1K", num_input_images=1, has_mask=True) == 26
    assert estimate_nanobanana3_points("8K", num_input_images=3) == 242

    # 图层拆分(1 输入图 + N 输出图层)
    assert estimate_nanobanana3_points("1K", num_input_images=1, layer_decomposition=True, layer_max_images=4) == 96
    assert estimate_nanobanana3_points("2K", num_input_images=1, layer_decomposition=True, layer_max_images=6) == 213

    # 直接超分(N 输入 + N 输出;默认 2K;传入 1K 时估算自动回落 2K)
    assert estimate_nanobanana3_points(None, num_input_images=1, image_task="upscale") == 37
    assert estimate_nanobanana3_points("1K", num_input_images=1, image_task="upscale") == 37
    assert estimate_nanobanana3_points("4K", num_input_images=2, image_task="upscale") == 162
    assert estimate_nanobanana3_points("8K", num_input_images=14, image_task="upscale") == 3351


def test_nanobanana3_settlement_usage_metadata():
    # 原生 Gemini usage_metadata(含输入 + 思考 + 8K 出图)
    usage = {
        "prompt_token_count": 1200,
        "candidates_token_count": 11400,
        "thoughts_token_count": 500,
        "candidates_tokens_details": [
            {"modality": "IMAGE", "token_count": 11340},
            {"modality": "TEXT", "token_count": 60},
        ],
    }
    # input: 1200*1050 = 1_260_000
    # text+thoughts: (60+500)*5250 = 2_940_000
    # image: 11340*21000 = 238_140_000
    # total = 242_340_000 -> ceil(/1e6) = 243
    assert settle_nanobanana3_points(usage) == 243
    assert settle_nanobanana3_points({}) is None


def test_banana3_model_point_range_and_channels():
    model = Banana3Def()
    assert model.name == "banana3"
    assert model.node.backend_model == "gemini-nano-banana-3"
    lo, hi = model.point_range()
    assert lo == 24
    assert hi == 3351
    assert lo < hi

    ch_names = [b.channel.name for b in model.channel_bindings()]
    assert "gemini" in ch_names
    assert "fal" not in ch_names
    assert GEMINI_MODEL_BANANA3 == "banana3"
    assert "banana3" in GEMINI_MODEL_OPTIONS


# ── 2. 零网络校验(预检) ──


def test_banana3_validate_basic_and_transparent_jpeg():
    model = Banana3Def()
    # 常规文生图合法
    model.validate(GenerationRequest(task_type=TaskType.IMAGE, prompt="a glowing cat", params={"image_size": "8K"}))
    # 透明背景 + PNG 合法
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="sticker",
            params={"background": "transparent", "output_format": "png"},
        )
    )
    # 空提示词在常规模式被拒
    with pytest.raises(ValidationError, match="提示词"):
        model.validate(GenerationRequest(task_type=TaskType.IMAGE, prompt="   "))
    # 透明背景 + JPEG 被拒
    with pytest.raises(ValidationError, match="transparent"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="sticker",
                params={"background": "transparent", "output_format": "jpeg"},
            )
        )


def test_banana3_validate_layer_decomposition():
    model = Banana3Def()
    img = _make_png(512, 512)
    # 合法:1 图 + 空提示词 + 4 层
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="",
            images=[img],
            params={"layer_decomposition": True, "layer_max_images": 4},
        )
    )
    # 缺输入图
    with pytest.raises(ValidationError, match="恰好 1 张"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[],
                params={"layer_decomposition": True},
            )
        )
    # layer_max_images 越界(官方 3~6)
    with pytest.raises(ValidationError, match="layer_max_images"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[img],
                params={"layer_decomposition": True, "layer_max_images": 8},
            )
        )
    # 图层拆分不能配 transparent 背景
    with pytest.raises(ValidationError, match="background"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[img],
                params={"layer_decomposition": True, "background": "transparent"},
            )
        )
    # 图层拆分不能与 upscale 混用
    with pytest.raises(ValidationError, match="image_task"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[img],
                params={"layer_decomposition": True, "image_task": "upscale"},
            )
        )


def test_banana3_validate_upscale_rules():
    model = Banana3Def()
    img_1k = _make_png(1024, 1024)
    img_2k = _make_png(2048, 2048)

    # 1K 图放大到 2K/4K 合法(prompt 可空)
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="",
            images=[img_1k],
            params={"image_task": "upscale", "image_size": "2K"},
        )
    )
    # 2K 图放大到 8K 合法(4096 patches > 2048)
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="",
            images=[img_2k],
            params={"image_task": "upscale", "image_size": "8K"},
        )
    )
    # 未显式选择档位时合法,由 mapper 按 upscale 默认 2K 发送
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="",
            images=[img_1k],
            params={"image_task": "upscale"},
        )
    )
    # upscale 不支持显式 1K 档
    with pytest.raises(ValidationError, match="2K/4K/8K"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[img_1k],
                params={"image_task": "upscale", "image_size": "1K"},
            )
        )
    # 1K 图(1024 patches <= 2048)不能直放 8K
    with pytest.raises(ValidationError, match="至少达到 2K"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[img_1k],
                params={"image_task": "upscale", "image_size": "8K"},
            )
        )
    # upscale 至少需要 1 张图
    with pytest.raises(ValidationError, match="至少需要 1 张"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="",
                images=[],
                params={"image_task": "upscale", "image_size": "2K"},
            )
        )


def test_banana3_validate_hard_mask_rules():
    model = Banana3Def()
    base = _make_png(512, 512)
    small = _make_png(256, 256)
    mask_ok = _make_png(512, 512, (255, 255, 255))
    mask_black = _make_png(512, 512, (0, 0, 0))
    mask_wrong_size = _make_png(600, 600, (255, 255, 255))
    mask_jpg = _make_jpeg(512, 512, (255, 255, 255))

    # 合法:归一化选区
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="change sky to sunset",
            images=[base],
            params={"edit_mask": {"base_image_index": 0, "regions": [[100, 100, 400, 400]]}},
        )
    )
    # 合法:显式 PNG 遮罩
    model.validate(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="change sky",
            images=[base],
            params={"mask_image": mask_ok},
        )
    )
    # 底图小于 512x512 被拒
    with pytest.raises(ValidationError, match="512"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="edit",
                images=[small],
                params={"edit_mask": {"base_image_index": 0, "regions": [[0, 0, 500, 500]]}},
            )
        )
    # 显式 JPEG 遮罩被拒
    with pytest.raises(ValidationError, match="PNG"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="edit",
                images=[base],
                params={"mask_image": mask_jpg},
            )
        )
    # 遮罩尺寸不匹配被拒
    with pytest.raises(ValidationError, match="尺寸"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="edit",
                images=[base],
                params={"mask_image": mask_wrong_size},
            )
        )
    # 全黑遮罩被拒
    with pytest.raises(ValidationError, match="白色"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="edit",
                images=[base],
                params={"mask_image": mask_black},
            )
        )
    # 14 张输入图再加服务端插入的遮罩会超过上游 14 个图片输入位
    with pytest.raises(ValidationError, match="最多 13 张"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.IMAGE,
                prompt="edit",
                images=[base] * 14,
                params={"edit_mask": {"base_image_index": 0, "regions": [[0, 0, 500, 500]]}},
            )
        )


def test_banana3_normalize_preserves_rgba_png():
    """Nano Banana 3 normalize 不把 RGBA PNG 压成灰底 JPEG。"""
    model = Banana3Def()
    rgba_png = _make_png(64, 64, (255, 0, 0, 0))
    req = GenerationRequest(task_type=TaskType.IMAGE, prompt="edit", images=[rgba_png])
    out = model.normalize(req)
    assert out.images[0] == rgba_png
    assert out.images[0].startswith(b"\x89PNG\r\n\x1a\n")


# ── 3. 媒体辅助工具 ──


def test_media_helpers_exif_mask_and_layer_crop():
    # EXIF Orientation=6: 原始 800x600 → 归正后 600x800
    rotated = _make_exif_rotated_jpeg(800, 600)
    assert inspect_image_dimensions(rotated) == (600, 800)
    assert nearest_gemini_aspect_ratio(600, 800) == "3:4"
    assert count_32px_patches(2048, 2048) == 4096

    base_png, mask_png = build_hard_mask_pair(rotated, regions=[(100, 200, 500, 600)])
    assert inspect_image_dimensions(base_png) == (600, 800)
    assert inspect_image_dimensions(mask_png) == (600, 800)
    with Image.open(io.BytesIO(mask_png)) as m_img:
        assert m_img.getpixel((180, 320)) == 255  # 框内白色
        assert m_img.getpixel((5, 5)) == 0  # 框外黑色

    # 图层拆分紧致裁切: 前景层仅 [100..250, 50..150] 有 alpha=255,其余有 alpha=4 噪点
    base_layer = _make_png(400, 300, (10, 20, 30))
    fg = Image.new("RGBA", (400, 300), (0, 0, 0, 4))
    for x in range(100, 250):
        for y in range(50, 150):
            fg.putpixel((x, y), (255, 0, 0, 255))
    fg_buf = io.BytesIO()
    fg.save(fg_buf, format="PNG")

    base_out, outputs, layers_meta = extract_layer_decomposition_assets([base_layer, fg_buf.getvalue()])
    assert base_out == outputs["image"]
    assert "layer_01" in outputs
    assert inspect_image_dimensions(outputs["layer_01"]) == (150, 100)
    assert layers_meta[0]["z_index"] == 0
    assert layers_meta[0]["size"] == "400x300"
    assert layers_meta[1]["z_index"] == 1
    assert layers_meta[1]["size"] == "150x100"
    assert layers_meta[1]["bounding_box"] == {"absolute": [100, 50, 250, 150]}

    # SVG 文本提取
    svg = extract_svg_from_text('Here is your SVG:\n<svg viewBox="0 0 10 10"><rect/></svg>\nDone.')
    assert svg == b'<svg viewBox="0 0 10 10"><rect/></svg>'


# ── 4. Mapper 与 GeminiImageAPI 协议层 ──


class _CapturingMultiAPI:
    def __init__(self, returns: list[GeminiGeneratedOutput]) -> None:
        self.returns = returns
        self.calls: list[dict[str, object]] = []

    async def generate(self, **kwargs: object) -> bytes:  # pragma: no cover
        self.calls.append(dict(kwargs))
        return self.returns[0].data

    async def generate_outputs(self, **kwargs: object) -> list[GeminiGeneratedOutput]:
        self.calls.append(dict(kwargs))
        return list(self.returns)


@pytest.mark.asyncio
async def test_mapper_banana3_layer_upscale_svg_and_mask():
    base_img = _make_png(512, 512, (30, 30, 30))

    # 1) 图层拆分: 自动拼装全图对齐指令 + PNG + high thinking + 紧致打包
    fg = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    for x in range(50, 150):
        for y in range(60, 160):
            fg.putpixel((x, y), (0, 255, 0, 255))
    fg_buf = io.BytesIO()
    fg.save(fg_buf, format="PNG")
    api_layers = _CapturingMultiAPI(
        [
            GeminiGeneratedOutput(data=base_img, mime_type="image/png"),
            GeminiGeneratedOutput(data=fg_buf.getvalue(), mime_type="image/png"),
        ]
    )
    out_layers = await gemini_flash_image_mapper(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="isolate foreground",
            images=[base_img],
            ratio="auto",
            params={
                "model": "gemini-nano-banana-3",
                "layer_decomposition": True,
                "layer_max_images": 3,
                "image_size": "2K",
            },
        ),
        api_layers,
    )
    assert api_layers.calls[0]["thinking_level"] == "high"
    assert api_layers.calls[0]["output_mime_type"] == "image/png"
    assert api_layers.calls[0]["aspect_ratio"] == "1:1"
    assert "layer_01" in out_layers.outputs
    assert isinstance(out_layers.usage.get("layers"), list)
    assert len(out_layers.usage["layers"]) == 2

    # 2) 直接超分: 清空 prompt、不传 aspect_ratio、默认 2K、支持多图输出
    api_up = _CapturingMultiAPI(
        [
            GeminiGeneratedOutput(data=base_img, mime_type="image/png"),
            GeminiGeneratedOutput(data=base_img, mime_type="image/png"),
        ]
    )
    out_up = await gemini_flash_image_mapper(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="should be omitted",
            images=[base_img, base_img],
            ratio="16:9",
            params={"model": "gemini-nano-banana-3", "image_task": "upscale", "image_size": "4K"},
        ),
        api_up,
    )
    assert api_up.calls[0]["image_task"] == "upscale"
    assert api_up.calls[0]["prompt"] == ""
    assert api_up.calls[0]["aspect_ratio"] is None
    assert api_up.calls[0]["output_mime_type"] == "image/png"
    assert "image_02" in out_up.outputs

    api_up_default = _CapturingMultiAPI([GeminiGeneratedOutput(data=base_img, mime_type="image/png")])
    await gemini_flash_image_mapper(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="",
            images=[base_img],
            params={"model": "gemini-nano-banana-3", "image_task": "upscale"},
        ),
        api_up_default,
    )
    assert api_up_default.calls[0]["image_size"] == "2K"

    # 3) 分层 SVG: 主产物预览图 + outputs["svg"]
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="10"/></svg>'
    api_svg = _CapturingMultiAPI(
        [
            GeminiGeneratedOutput(data=base_img, mime_type="image/png"),
            GeminiGeneratedOutput(data=svg_bytes, mime_type="image/svg+xml"),
        ]
    )
    out_svg = await gemini_flash_image_mapper(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="minimalist fox badge",
            params={"model": "gemini-nano-banana-3", "image_task": "svg_layering"},
        ),
        api_svg,
    )
    assert api_svg.calls[0]["image_task"] == "svg_layering"
    assert api_svg.calls[0]["response_modalities"] == ["TEXT", "IMAGE"]
    assert out_svg.outputs["svg"] == svg_bytes
    assert out_svg.usage.get("has_svg") is True

    # 4) 硬遮罩编辑: 构造 BASE_IMAGE + MASK + 其余参考图
    style_ref = _make_png(512, 512, (200, 100, 50))
    api_mask = _CapturingMultiAPI([GeminiGeneratedOutput(data=base_img, mime_type="image/png")])
    await gemini_flash_image_mapper(
        GenerationRequest(
            task_type=TaskType.IMAGE,
            prompt="turn masked area gold",
            images=[base_img, style_ref],
            params={
                "model": "gemini-nano-banana-3",
                "edit_mask": {"base_image_index": 0, "regions": [[200, 200, 600, 600]]},
            },
        ),
        api_mask,
    )
    sent_inputs = api_mask.calls[0]["input_images"]
    assert isinstance(sent_inputs, list)
    assert len(sent_inputs) == 3
    assert isinstance(sent_inputs[0], GeminiInputImage) and sent_inputs[0].reference_type == "BASE_IMAGE"
    assert isinstance(sent_inputs[1], GeminiInputImage) and sent_inputs[1].reference_type == "MASK"
    assert isinstance(sent_inputs[2], GeminiInputImage) and sent_inputs[2].reference_type is None
    assert api_mask.calls[0]["aspect_ratio"] is None


@pytest.mark.asyncio
async def test_banana3_rejects_single_output_client():
    class _SingleOutputAPI:
        async def generate(self, **kwargs: object) -> bytes:
            return b"IMG"

    req = GenerationRequest(task_type=TaskType.IMAGE, prompt="cat", params={"model": "gemini-nano-banana-3"})
    with pytest.raises(TypeError, match="generate_outputs"):
        await gemini_flash_image_mapper(req, _SingleOutputAPI())


@pytest.mark.asyncio
async def test_gemini_api_extra_body_and_thought_filtering(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, object] = {}
    png_thought = _make_png(32, 32, (1, 1, 1))
    png_final = _make_png(64, 64, (2, 2, 2))

    fake_resp = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(
                            thought=True,
                            inline_data=SimpleNamespace(data=png_thought, mime_type="image/png"),
                        ),
                        SimpleNamespace(
                            thought=False,
                            inline_data=SimpleNamespace(data=png_final, mime_type="image/png"),
                        ),
                    ]
                )
            )
        ]
    )

    class _FakeModels:
        async def generate_content(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return fake_resp

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=_FakeModels()))
    api = GeminiImageAPI()
    monkeypatch.setattr(api, "_build_client", lambda: fake_client)
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Dispatch_Timeout=900))

    base = _make_png(64, 64)
    mask = _make_png(64, 64, (255, 255, 255))
    outputs = await api.generate_outputs(
        model="gemini-nano-banana-3",
        prompt="make masked region blue",
        input_images=[
            GeminiInputImage(data=base, mime_type="image/png", reference_type="BASE_IMAGE"),
            GeminiInputImage(data=mask, mime_type="image/png", reference_type="MASK"),
        ],
        aspect_ratio=None,
        image_size="8K",
        image_background="transparent",
        output_mime_type="image/png",
    )
    assert len(outputs) == 1
    assert outputs[0].data == png_final  # thought 草图已被过滤

    cfg = captured["config"]
    http_opts = getattr(cfg, "http_options", None)
    assert http_opts is not None
    # 客户端硬超时交给 dispatch 预算;服务端提示头取 Dispatch_Timeout=900
    assert http_opts.timeout is None
    assert http_opts.headers["X-Server-Timeout"] == "900"
    extra = http_opts.extra_body
    assert extra["generationConfig"]["imageConfig"]["background"] == "TRANSPARENT"
    assert extra["generationConfig"]["responseFormat"] == {"image": {"mimeType": "IMAGE_PNG"}}
    wire_parts = extra["contents"][0]["parts"]
    assert wire_parts[0]["imageMetadata"] == {"referenceType": "BASE_IMAGE"}
    assert wire_parts[1]["imageMetadata"] == {"referenceType": "MASK"}
    assert wire_parts[0]["inlineData"]["data"] == base64.b64encode(base).decode("ascii")
    assert wire_parts[2] == {"text": "make masked region blue"}


def test_server_timeout_headers_budget_and_fallback(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Dispatch_Timeout=3600))
    assert _server_timeout_headers() == {"X-Server-Timeout": "3600"}

    # 0=不限时与非法值回落 1800s 服务端提示
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg(Dispatch_Timeout=0))
    assert _server_timeout_headers() == {"X-Server-Timeout": "1800"}
    monkeypatch.setattr(cfgmod, "PLUGIN_CONFIG", _FakeCfg())
    assert _server_timeout_headers() == {"X-Server-Timeout": "1800"}


@pytest.mark.asyncio
async def test_extract_generate_outputs_svg_text_fallback():
    png = _make_png(32, 32)
    resp = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(thought=False, inline_data=SimpleNamespace(data=png, mime_type="image/png")),
                        SimpleNamespace(thought=False, text="<svg><path d='M0 0'/></svg>"),
                    ]
                )
            )
        ]
    )
    outputs = await _extract_generate_outputs(resp, include_text_svg=True)
    assert len(outputs) == 2
    assert outputs[0].mime_type == "image/png"
    assert outputs[1].mime_type == "image/svg+xml"
    assert outputs[1].data == b"<svg><path d='M0 0'/></svg>"


@pytest.mark.asyncio
async def test_banana3_in_catalog_and_estimate():
    catalog = await build_model_catalog(include_unavailable=True)
    entry = next((m for m in catalog["models"] if m["name"] == "banana3"), None)
    assert entry is not None
    assert entry["display_name"] == "Nano Banana 3"
    assert entry["point_range"] == {"min": 24, "max": 3351}
    schema = entry["input_schema"]
    assert schema["image_size"]["values"] == ["1K", "2K", "4K", "8K"]
    assert schema["image_size"].get("default") is None
    assert schema["image_task"]["values"] == ["generate", "upscale", "svg_layering"]
    assert schema["layer_decomposition"]["type"] == "boolean"
    assert schema["layer_max_images"]["minimum"] == 3
    assert schema["layer_max_images"]["maximum"] == 6

    est = await estimate_model_points("banana3", image_size="8K", num_input_images=2, image_task="upscale")
    # 2 * 1120 * 1050 + 2 * 11340 * 21000 = 478_632_000 -> ceil(/1e6) = 479
    assert est["point_cost"] == 479
    assert est["is_dynamic"] is True
