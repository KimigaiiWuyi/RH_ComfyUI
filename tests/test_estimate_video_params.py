"""回归: estimate_model_points 必须支持视频参数 (resolution / duration / generate_audio)。

历史 bug: 后端 estimate_model_points 签名只声明 ratio/image_size/quality,
调用方 estimateParams 给 seedance2 等视频模型发的 duration/resolution 被 FastAPI
直接 422 拒绝,导致调用方拿不到正确的预览积分。
"""

from __future__ import annotations

import asyncio

import pytest

from RH_ComfyUI.models import discover_builtin_models
from RH_ComfyUI.rh_models.api import estimate_model_points
from RH_ComfyUI.utils.backends import init_backends
from RH_ComfyUI.core.routing.registry import model_registry


@pytest.fixture(autouse=True)
def _setup():
    init_backends()
    discover_builtin_models()
    yield
    model_registry.clear()


def test_seedance2_accepts_resolution_and_duration():
    """不报 TypeError 就算过(从调用方发过来的 resolution+duration 必须被接受)"""
    r = asyncio.run(estimate_model_points("seedance2", resolution="720p", duration=5))
    assert r["point_cost"] > 0


def test_seedance2_resolution_changes_cost():
    """同 duration 不同 resolution → 不同积分"""
    r_low = asyncio.run(estimate_model_points("seedance2", resolution="480p", duration=5))
    r_high = asyncio.run(estimate_model_points("seedance2", resolution="1080p", duration=5))
    assert r_high["point_cost"] > r_low["point_cost"]


def test_seedance2_duration_changes_cost():
    """同 resolution 不同 duration → 不同积分"""
    r_short = asyncio.run(estimate_model_points("seedance2", resolution="720p", duration=4))
    r_long = asyncio.run(estimate_model_points("seedance2", resolution="720p", duration=15))
    assert r_long["point_cost"] > r_short["point_cost"]


def test_seedance2_video_refs_increases_cost():
    """有输入视频参考 → 比无输入贵(费率有差异)"""
    r_none = asyncio.run(estimate_model_points("seedance2", resolution="720p", duration=5, num_video_refs=0))
    r_some = asyncio.run(estimate_model_points("seedance2", resolution="720p", duration=5, num_video_refs=1))
    assert r_some["point_cost"] > r_none["point_cost"], (
        f"seedance2 输入视频参考应该更贵,但 {r_none['point_cost']} >= {r_some['point_cost']}"
    )


def test_seedance15_pro_generate_audio_changes_cost():
    """Seedance 1.5 Pro: 有声 vs 无声应不同(有声 16 元/M, 无声 8 元/M)"""
    r_silent = asyncio.run(estimate_model_points("seedance15_pro", resolution="720p", duration=5, generate_audio=False))
    r_audio = asyncio.run(estimate_model_points("seedance15_pro", resolution="720p", duration=5, generate_audio=True))
    assert r_audio["point_cost"] > r_silent["point_cost"], (
        f"有声应该比无声贵,但 {r_audio['point_cost']} <= {r_silent['point_cost']}"
    )


def test_estimate_video_params_echoed_in_response():
    """新参数应回显在 response.params 里,调用方可观测"""
    r = asyncio.run(
        estimate_model_points(
            "seedance2",
            resolution="1080p",
            duration=10,
            generate_audio=False,
            num_video_refs=2,
            input_video_duration=12.0,
        )
    )
    assert r["params"]["resolution"] == "1080p"
    assert r["params"]["duration"] == 10
    assert r["params"]["generate_audio"] is False
    assert r["params"]["num_video_refs"] == 2
    assert r["params"]["input_video_duration"] == 12.0


def test_seedance25_input_video_duration_changes_cost():
    """Seedance 2.5:显式输入视频时长进入 token 公式"""
    r_short = asyncio.run(
        estimate_model_points(
            "seedance2.5",
            resolution="720p",
            duration=5,
            num_video_refs=1,
            input_video_duration=5.0,
        )
    )
    r_long = asyncio.run(
        estimate_model_points(
            "seedance2.5",
            resolution="720p",
            duration=5,
            num_video_refs=1,
            input_video_duration=15.0,
        )
    )
    assert r_long["point_cost"] > r_short["point_cost"]
    assert r_long["point_cost"] == 1814


def test_image_model_ignores_video_params_gracefully():
    """图片模型收到 video 参数应忽略,不应报错"""
    r = asyncio.run(
        estimate_model_points(
            "gpt-image-2",
            ratio="1:1",
            image_size="4K",
            quality="high",
            resolution="1080p",
            duration=10,  # 视频参数对图片模型无意义
        )
    )
    assert r["point_cost"] > 0
    # 验证图片模型只按图片参数算,不受视频参数影响
    r_no_video = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="4K", quality="high"))
    assert r["point_cost"] == r_no_video["point_cost"]


def test_wan22_videogen_accepts_video_params():
    """wan2.2_videogen 也必须支持 resolution+duration"""
    r = asyncio.run(estimate_model_points("wan2.2_videogen", resolution="720p", duration=5))
    assert r["point_cost"] > 0


def test_minimax_h3_images_and_input_video_change_cost():
    """H3:前 5 张图免费;第 6 张起加价;输入视频秒数与输出同档计费。"""
    r5 = asyncio.run(estimate_model_points("minimax_h3", resolution="2k", duration=5, num_input_images=5))
    r6 = asyncio.run(estimate_model_points("minimax_h3", resolution="2k", duration=5, num_input_images=6))
    assert r6["point_cost"] - r5["point_cost"] == 20
    r_in = asyncio.run(
        estimate_model_points(
            "minimax_h3",
            resolution="768p",
            duration=10,
            num_video_refs=1,
            input_video_duration=10.0,
        )
    )
    assert r_in["point_cost"] == 1000


def test_wan30_accepts_resolution_and_duration():
    r_low = asyncio.run(estimate_model_points("wan3.0", resolution="480p", duration=2))
    r_high = asyncio.run(estimate_model_points("wan3.0", resolution="1080p", duration=30))
    assert r_low["point_cost"] == 60
    assert r_high["point_cost"] == 3600
    assert r_high["point_cost"] > r_low["point_cost"]


def test_kling_45_preview_resolution_and_placeholder_images_estimate():
    """kling-4.5-preview: 480p(40/s) 与 1080p(150/s) 带占位参考图时都应正常动态估算。"""
    r480_t2v = asyncio.run(estimate_model_points("kling-4.5-preview", resolution="480p", duration=5))
    r1080_t2v = asyncio.run(estimate_model_points("kling-4.5-preview", resolution="1080p", duration=5))
    r480_i2v = asyncio.run(
        estimate_model_points("kling-4.5-preview", resolution="480p", duration=5, num_input_images=1)
    )
    r1080_i2v = asyncio.run(
        estimate_model_points("kling-4.5-preview", resolution="1080p", duration=10, num_input_images=2)
    )
    assert r480_t2v["point_cost"] == 200
    assert r1080_t2v["point_cost"] == 750
    assert r480_i2v["point_cost"] == 200
    assert "error" not in r480_i2v
    assert r1080_i2v["point_cost"] == 1500
    assert "error" not in r1080_i2v


def test_kling_40_and_image_accept_placeholder_media_in_estimate():
    """kling-4.0 占位视频与 kling-image-2.1 占位多图估价不再误报空图/缺 URL。"""
    r40_img = asyncio.run(estimate_model_points("kling-4.0", resolution="720p", duration=5, num_input_images=1))
    r40_vid = asyncio.run(
        estimate_model_points(
            "kling-4.0",
            resolution="720p",
            duration=5,
            num_video_refs=1,
            input_video_duration=10.0,
        )
    )
    r_img21 = asyncio.run(estimate_model_points("kling-image-2.1", num_input_images=2))
    assert r40_img["point_cost"] == 500
    assert "error" not in r40_img
    assert r40_vid["point_cost"] == 900
    assert "error" not in r40_vid
    assert r_img21["point_cost"] == 40
    assert "error" not in r_img21


def test_h3max_and_turbo_accept_placeholder_media_in_estimate():
    """h3max / h3maxturbo 带占位图/视频估价不再报空图或缺少内容,且 Turbo 参考模式按参考档计价。"""
    for model in ("h3max", "h3maxturbo"):
        r480 = asyncio.run(estimate_model_points(model, resolution="480p", duration=5, num_input_images=1))
        r1080 = asyncio.run(estimate_model_points(model, resolution="1080p", duration=5, num_input_images=1))
        r_ref = asyncio.run(
            estimate_model_points(model, resolution="768p", duration=5, num_input_images=1, num_video_refs=1)
        )
        assert "error" not in r480
        assert "error" not in r1080
        assert "error" not in r_ref
        assert r1080["point_cost"] > r480["point_cost"]
    # Turbo 文图生半价 vs 参考模式同按标准档:1080p 5s 图生应显著低于参考模式
    turbo_i2v = asyncio.run(estimate_model_points("h3maxturbo", resolution="1080p", duration=5, num_input_images=1))
    turbo_ref = asyncio.run(estimate_model_points("h3maxturbo", resolution="1080p", duration=5, num_input_images=3))
    assert turbo_ref["point_cost"] > turbo_i2v["point_cost"]


def test_kling_generate_audio_top_level_propagates_in_estimate():
    """estimate_model_points 必须把 generate_audio 传到 GenerationRequest 顶层,kling-3.0/2.6 无声档生效。"""
    k3_on = asyncio.run(estimate_model_points("kling-3.0", resolution="720p", duration=5, generate_audio=True))
    k3_off = asyncio.run(estimate_model_points("kling-3.0", resolution="720p", duration=5, generate_audio=False))
    assert k3_on["point_cost"] == 450
    assert k3_off["point_cost"] == 300

    k26_720_off = asyncio.run(estimate_model_points("kling-2.6", resolution="720p", duration=5, generate_audio=False))
    k26_1080_off = asyncio.run(estimate_model_points("kling-2.6", resolution="1080p", duration=5, generate_audio=False))
    k26_1080_on = asyncio.run(estimate_model_points("kling-2.6", resolution="1080p", duration=5, generate_audio=True))
    assert "error" not in k26_720_off
    assert k26_720_off["point_cost"] == 150
    assert k26_1080_off["point_cost"] == 250
    assert k26_1080_on["point_cost"] == 500
