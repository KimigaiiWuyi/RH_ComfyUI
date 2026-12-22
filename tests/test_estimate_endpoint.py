"""GET /api/RH_ComfyUI/models/estimate — 动态积分估算接口"""

import asyncio

import pytest

from RH_ComfyUI.rh_models.api import estimate_model_points


@pytest.fixture(autouse=True)
def _register_models():
    """确保模型注册表中加载了全部内置模型"""
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.routing.registry import model_registry

    init_backends()
    discover_builtin_models()
    yield
    model_registry.clear()


def test_estimate_banana2_lite_flat_1k():
    """/models 估算:Lite 只有 1K,传 4K 也不加价。"""
    listed = asyncio.run(estimate_model_points("banana2.lite"))
    assert listed["model"] == "banana2.lite"
    assert listed["point_cost"] == 24
    assert listed["point_range"] == {"min": 24, "max": 24}
    bigger = asyncio.run(estimate_model_points("banana2.lite", image_size="4K"))
    assert bigger["point_cost"] == 24


def test_estimate_gpt_image2_dynamic():
    """gpt-image-2 走动态计费,不同参数返回不同积分"""
    r_default = asyncio.run(estimate_model_points("gpt-image-2"))
    assert r_default["model"] == "gpt-image-2"
    assert r_default["point_cost"] > 0

    r_high = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="4K", quality="high"))
    assert r_high["point_cost"] > r_default["point_cost"]
    assert r_high["is_dynamic"] is True

    r_low = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="1K", quality="low"))
    assert r_low["point_cost"] < r_default["point_cost"]


def test_estimate_gpt_image25_token_anchors_and_keeps_own_name():
    """2.5 max=2.0 high;2.5 high=2.0 medium;estimate 回显各自 catalog name。"""
    r2_high = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="2K", quality="high"))
    r2_med = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="2K", quality="medium"))
    r_sun_max = asyncio.run(
        estimate_model_points("gpt-image-2.5-sunburst", ratio="1:1", image_size="2K", quality="max")
    )
    r_flare_max = asyncio.run(estimate_model_points("gpt-image-2.5-flare", ratio="1:1", image_size="2K", quality="max"))
    r_sun_high = asyncio.run(
        estimate_model_points("gpt-image-2.5-sunburst", ratio="1:1", image_size="2K", quality="high")
    )
    r_flare_high = asyncio.run(
        estimate_model_points("gpt-image-2.5-flare", ratio="1:1", image_size="2K", quality="high")
    )
    assert r_sun_max["model"] == "gpt-image-2.5-sunburst"
    assert r_flare_max["model"] == "gpt-image-2.5-flare"
    assert r_sun_max["point_cost"] == r2_high["point_cost"]
    assert r_flare_max["point_cost"] == r2_high["point_cost"]
    assert r_sun_high["point_cost"] == r2_med["point_cost"]
    assert r_flare_high["point_cost"] == r2_med["point_cost"]
    assert r_sun_max["is_dynamic"] is True and r_flare_max["is_dynamic"] is True
    r2_label_med = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="2K", quality="medium"))
    r25_label_med = asyncio.run(
        estimate_model_points("gpt-image-2.5-flare", ratio="1:1", image_size="2K", quality="medium")
    )
    assert r25_label_med["point_cost"] != r2_label_med["point_cost"]


def test_estimate_gpt_image2_auto_ratio_uses_default_square():
    """ratio=auto → 1024x1024 估算,与显式 1:1 1K 同尺寸应相同"""
    r_auto = asyncio.run(estimate_model_points("gpt-image-2", ratio="auto", image_size="4K", quality="high"))
    r_1k = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="1K", quality="high"))
    assert r_auto["point_cost"] == r_1k["point_cost"]
    r_4k = asyncio.run(estimate_model_points("gpt-image-2", ratio="1:1", image_size="4K", quality="high"))
    assert r_auto["point_cost"] != r_4k["point_cost"]


def test_estimate_banana_pro_dynamic():
    """banana_pro 走动态计费(与 gpt-image-2 公式独立,只断言自身动态)"""
    r_bp = asyncio.run(estimate_model_points("banana_pro", ratio="16:9", image_size="4K", quality="medium"))
    assert r_bp["model"] == "banana_pro"
    assert r_bp["point_cost"] > 0
    assert r_bp["is_dynamic"] is True
    r_1k = asyncio.run(estimate_model_points("banana_pro", ratio="16:9", image_size="1K", quality="medium"))
    assert r_bp["point_cost"] > r_1k["point_cost"]


def test_estimate_static_model_fallback():
    """未覆盖 estimate_cost 的模型返回静态 point_cost"""
    r = asyncio.run(estimate_model_points("qwen_2512", ratio="1:1", image_size="4K", quality="high"))
    assert r["model"] == "qwen_2512"
    assert r["point_cost"] == 15  # defs 静态值
    assert r["is_dynamic"] is False


def test_estimate_unknown_model():
    """未知模型返回 0 积分 + error"""
    r = asyncio.run(estimate_model_points("nonexistent_model"))
    assert r["point_cost"] == 0
    assert "error" in r


def test_estimate_params_normalized():
    """返回的 params 与传入一致"""
    r = asyncio.run(estimate_model_points("gpt-image-2", ratio="9:16", image_size="2K", quality="low"))
    assert r["params"] == {
        "ratio": "9:16",
        "image_size": "2K",
        "quality": "low",
        "resolution": None,
        "duration": None,
        "generate_audio": None,
        "num_input_images": 0,
        "num_video_refs": 0,
        "input_video_duration": None,
        "n": None,
        "layer_decomposition": None,
        "layer_max_images": None,
        "image_task": None,
        "has_mask": None,
        "prompt": None,
        "task_mode": None,
        "num_audio_refs": 0,
        "input_audio_duration": None,
        "track_count": None,
    }


def test_estimate_partial_params():
    """只传部分参数,缺失的为 None"""
    r = asyncio.run(estimate_model_points("gpt-image-2", quality="high"))
    assert r["params"] == {
        "ratio": None,
        "image_size": None,
        "quality": "high",
        "resolution": None,
        "duration": None,
        "generate_audio": None,
        "num_input_images": 0,
        "num_video_refs": 0,
        "input_video_duration": None,
        "n": None,
        "layer_decomposition": None,
        "layer_max_images": None,
        "image_task": None,
        "has_mask": None,
        "prompt": None,
        "task_mode": None,
        "num_audio_refs": 0,
        "input_audio_duration": None,
        "track_count": None,
    }
    r_default = asyncio.run(estimate_model_points("gpt-image-2"))
    assert r["point_cost"] > r_default["point_cost"]


def test_estimate_seedream55_layer_params():
    """layer_decomposition/layer_max_images 透传进估算:拖滑杆积分实时变化。"""
    off = asyncio.run(estimate_model_points("seedream5_5", image_size="2K", num_input_images=1))
    on5 = asyncio.run(
        estimate_model_points(
            "seedream5_5", image_size="2K", num_input_images=1, layer_decomposition=True, layer_max_images=5
        )
    )
    on30 = asyncio.run(
        estimate_model_points(
            "seedream5_5", image_size="2K", num_input_images=1, layer_decomposition=True, layer_max_images=30
        )
    )
    assert off["point_cost"] == 5 + 23
    assert on5["point_cost"] == 5 + 5 * 23
    assert on30["point_cost"] == 5 + 30 * 23
    assert on5["params"]["layer_decomposition"] is True
    assert on5["params"]["layer_max_images"] == 5


def test_estimate_banana3_modes():
    """banana3 的 image_size/image_task/layer_decomposition/has_mask 透传估算。"""
    base_1k = asyncio.run(estimate_model_points("banana3", image_size="1K"))
    base_8k = asyncio.run(estimate_model_points("banana3", image_size="8K"))
    masked = asyncio.run(estimate_model_points("banana3", image_size="1K", num_input_images=1, has_mask=True))
    layers = asyncio.run(
        estimate_model_points(
            "banana3", image_size="2K", num_input_images=1, layer_decomposition=True, layer_max_images=5
        )
    )
    upscale = asyncio.run(estimate_model_points("banana3", image_size="4K", num_input_images=2, image_task="upscale"))

    assert base_1k["point_cost"] == 24
    assert base_8k["point_cost"] == 239
    assert masked["point_cost"] == 26
    assert layers["point_cost"] == 178
    assert upscale["point_cost"] == 162
    assert upscale["params"]["image_task"] == "upscale"
    assert masked["params"]["has_mask"] is True
