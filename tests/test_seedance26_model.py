"""Seedance 2.6 / 2.6 Flash 模型契约:身份 / schema / 校验 / ARK 请求体 / 官方精准计费 / 回算"""

from __future__ import annotations

import json
import asyncio

import pytest

from RH_ComfyUI.core.base.errors import ValidationError
from RH_ComfyUI.core.schema.types import MediaRef, MediaKind
from RH_ComfyUI.models.video.defs import (
    ALL_MODELS,
    Seedance25Def,
    Seedance26Def,
    Seedance26FlashDef,
)
from RH_ComfyUI.core.schema.request import TaskType, GenerationRequest
from RH_ComfyUI.utils.video_process import (
    is_seedance26_vendor_model,
    seedance_ref_video_clamp_for_vendor,
)
from RH_ComfyUI.utils.backends.seedance.spec import VideoTaskShape
from RH_ComfyUI.utils.mappers.seedance_billing import (
    settle_seedance26_points,
    estimate_seedance26_points,
    settle_seedance26_flash_points,
    estimate_seedance26_flash_points,
)
from RH_ComfyUI.utils.backends.seedance.classify import classify_video_spec
from RH_ComfyUI.utils.backends.seedance.providers.ark import ArkSeedanceProvider


@pytest.fixture(autouse=True)
def _seedance_vendors_all_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """启用列表热读宿主配置;绑定组装与本机勾选无关,一律视为全启用。"""
    monkeypatch.setattr(
        "RH_ComfyUI.models.video.overrides.is_seedance_model_enabled_on",
        lambda model, vendor: True,
    )


def _png(tag: bytes = b"") -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + tag


# ── 身份 / schema / 通道 ──


def test_seedance26_and_flash_identity_and_registration() -> None:
    assert Seedance26Def in ALL_MODELS
    assert Seedance26FlashDef in ALL_MODELS

    n26 = Seedance26Def.node_def()
    assert n26.name == "seedance2.6"
    assert n26.display_name == "Seedance 2.6"
    assert n26.backend == "seedance"
    assert n26.backend_model == "doubao-seedance-2-6-261215"
    assert n26.backend_models == {"ark": "doubao-seedance-2-6-261215"}
    assert n26.point_cost == 756

    n26f = Seedance26FlashDef.node_def()
    assert n26f.name == "seedance2.6_flash"
    assert n26f.display_name == "Seedance 2.6 Flash"
    assert n26f.backend == "seedance"
    assert n26f.backend_model == "doubao-seedance-2-6-flash-261215"
    assert n26f.backend_models == {"ark": "doubao-seedance-2-6-flash-261215"}
    assert n26f.point_cost == 302

    assert Seedance25Def.node_def().backend_model == "doubao-seedance-2-5-260628"


def test_schema_ports_and_limits() -> None:
    n26 = Seedance26Def.node_def()
    n26f = Seedance26FlashDef.node_def()

    for node in (n26, n26f):
        for port in (
            "prompt",
            "images",
            "video_refs",
            "audio_refs",
            "task_mode",
            "frame_mode",
            "ratio",
            "resolution",
            "duration",
            "output_format",
            "omni_reference_task_type",
            "generate_audio",
            "watermark",
            "return_last_frame",
            "web_search",
        ):
            assert port in node.inputs, f"{node.name} 缺少端口 {port}"
        assert "draft" not in node.inputs
        assert "draft_task_id" not in node.inputs
        assert "camera_fixed" not in node.inputs
        assert "seed" not in node.inputs
        assert node.inputs["duration"].minimum == -1
        assert node.inputs["duration"].maximum == 30
        assert node.inputs["output_format"].values == ["mp4", "mov"]
        assert node.inputs["ratio"].default == "adaptive"

    # 2.6: 720p / 1080p / 4k(无 480p),50 参考
    assert n26.inputs["resolution"].values == ["720p", "1080p", "4k"]
    assert n26.inputs["resolution"].default == "720p"
    assert n26.inputs["images"].max_items == 30
    assert n26.inputs["video_refs"].max_items == 10
    assert n26.inputs["audio_refs"].max_items == 10

    # 2.6 Flash: 720p / 1080p(无 480p / 4k),20 参考
    assert n26f.inputs["resolution"].values == ["720p", "1080p"]
    assert n26f.inputs["resolution"].default == "720p"
    assert n26f.inputs["images"].max_items == 10
    assert n26f.inputs["video_refs"].max_items == 5
    assert n26f.inputs["audio_refs"].max_items == 5


def test_channel_bindings_ark_only_builtin() -> None:
    b26 = Seedance26Def().channel_bindings()
    names26 = {b.channel.name for b in b26}
    assert "ark" in names26
    assert "runninghub" not in names26
    assert next(b for b in b26 if b.channel.name == "ark").vendor_model == "doubao-seedance-2-6-261215"

    b26f = Seedance26FlashDef().channel_bindings()
    names26f = {b.channel.name for b in b26f}
    assert "ark" in names26f
    assert "runninghub" not in names26f
    assert next(b for b in b26f if b.channel.name == "ark").vendor_model == "doubao-seedance-2-6-flash-261215"


def test_enabled_models_config_includes_26_and_26_flash() -> None:
    from RH_ComfyUI.rh_config.service_config import SERVICE_CONFIG_DEFAULT
    from gsuid_core.utils.plugins_config.models import GsListStrConfig

    item = SERVICE_CONFIG_DEFAULT["Seedance_Enabled_Models"]
    assert isinstance(item, GsListStrConfig)
    assert "seedance2.6" in item.options
    assert "seedance2.6" in item.data
    assert "seedance2.6_flash" in item.options
    assert "seedance2.6_flash" in item.data


# ── 分辨率 / 样片 / 媒体 / 约束校验 ──


def test_resolution_validation_26_and_flash() -> None:
    m26 = Seedance26Def()
    for res in ("720p", "1080p", "4k", "4K"):
        m26.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", resolution=res, duration=5))
    with pytest.raises(ValidationError, match="480p|分辨率"):
        m26.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", resolution="480p", duration=5))
    with pytest.raises(ValidationError, match="480p|分辨率"):
        m26.validate(
            GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", duration=5, params={"resolution": "480p"})
        )

    m26f = Seedance26FlashDef()
    for res in ("720p", "1080p", "1080P"):
        m26f.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", resolution=res, duration=5))
    for bad_res in ("480p", "4k", "4K"):
        with pytest.raises(ValidationError, match="分辨率|480p|4k"):
            m26f.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", resolution=bad_res, duration=5))


@pytest.mark.parametrize("cls", [Seedance26Def, Seedance26FlashDef])
def test_reject_draft_and_draft_final(cls: type[Seedance26Def] | type[Seedance26FlashDef]) -> None:
    m = cls()
    with pytest.raises(ValidationError, match="样片|成片"):
        m.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="样片",
                resolution="720p",
                duration=5,
                params={"draft": True},
            )
        )
    with pytest.raises(ValidationError, match="样片|成片"):
        m.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="",
                resolution="1080p",
                duration=5,
                channel="ark",
                params={"draft_task_id": "cgt-2026-draft"},
            )
        )


@pytest.mark.parametrize("cls", [Seedance26Def, Seedance26FlashDef])
def test_edit_requires_video_adaptive_ratio_and_minus_one_duration(
    cls: type[Seedance26Def] | type[Seedance26FlashDef],
) -> None:
    m = cls()
    vid = MediaRef(kind=MediaKind.VIDEO, url="https://ex.com/v.mp4")

    # 合法: 有视频 + adaptive + duration=-1
    m.validate(
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="编辑视频1:替换背景",
            video_refs=[vid],
            duration=-1,
            ratio="adaptive",
            params={"task_mode": "edit"},
        )
    )

    # 缺视频
    with pytest.raises(ValidationError, match="参考视频"):
        m.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="编辑视频",
                duration=-1,
                ratio="adaptive",
                params={"task_mode": "edit"},
            )
        )

    # 非 adaptive 比例
    with pytest.raises(ValidationError, match="adaptive"):
        m.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="编辑视频",
                video_refs=[vid],
                duration=-1,
                ratio="16:9",
                params={"task_mode": "edit"},
            )
        )

    # 官方硬限制: 视频编辑 duration 必须为 -1
    with pytest.raises(ValidationError, match="-1|时长"):
        m.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="编辑视频",
                video_refs=[vid],
                duration=5,
                ratio="adaptive",
                params={"task_mode": "edit"},
            )
        )


@pytest.mark.parametrize("cls", [Seedance26Def, Seedance26FlashDef])
def test_extend_and_audio_only_and_priority_validation(
    cls: type[Seedance26Def] | type[Seedance26FlashDef],
) -> None:
    m = cls()
    vid = MediaRef(kind=MediaKind.VIDEO, url="https://ex.com/v.mp4")
    aud = MediaRef(kind=MediaKind.AUDIO, url="https://ex.com/a.mp3")

    # extend 允许指定时长或 -1
    m.validate(
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="向后延长视频1",
            video_refs=[vid],
            duration=10,
            ratio="adaptive",
            params={"task_mode": "extend"},
        )
    )
    # 2.6 支持仅传音频参考
    m.validate(
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="配合音频1生成节奏感画面",
            audio_refs=[aud],
            duration=8,
            ratio="16:9",
        )
    )
    # camera_fixed 拒绝
    with pytest.raises(ValidationError, match="camera_fixed|固定镜头"):
        m.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", duration=5, camera_fixed=True))
    # priority 合法与非法
    m.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", duration=5, params={"priority": 5}))
    with pytest.raises(ValidationError, match="priority"):
        m.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", duration=5, params={"priority": 10}))
    with pytest.raises(ValidationError, match="priority"):
        m.validate(GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", duration=5, params={"priority": True}))
    # safety_identifier 合法与超长
    m.validate(
        GenerationRequest(task_type=TaskType.VIDEO, prompt="测试", duration=5, params={"safety_identifier": "u_hash_1"})
    )
    with pytest.raises(ValidationError, match="safety_identifier"):
        m.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO, prompt="测试", duration=5, params={"safety_identifier": "a" * 65}
            )
        )


def test_ref_caps_and_30s_clamp_for_26_and_flash() -> None:
    m26 = Seedance26Def()
    assert m26.MAX_IMAGES == 30
    assert m26.MAX_VIDEOS == 10
    assert m26.MAX_AUDIOS == 10
    assert m26.max_reference_total == 50
    assert m26.ref_video_max_s == 30.0
    assert m26.ref_audio_max_s == 30.2

    m26f = Seedance26FlashDef()
    assert m26f.MAX_IMAGES == 10
    assert m26f.MAX_VIDEOS == 5
    assert m26f.MAX_AUDIOS == 5
    assert m26f.max_reference_total == 20
    assert m26f.ref_video_max_s == 30.0
    assert m26f.ref_audio_max_s == 30.2

    for mid in (
        "doubao-seedance-2-6-261215",
        "doubao-seedance-2-6-flash-261215",
        "doubao-seedance-2.6",
        "doubao-seedance-2.6-flash",
        "seedance2.6",
        "seedance2.6_flash",
    ):
        assert is_seedance26_vendor_model(mid) is True
        clamp = seedance_ref_video_clamp_for_vendor(mid)
        assert clamp.max_s == 30.0
        assert clamp.trim_target_s == 29.5

    # Flash 超出 10 图被拒
    with pytest.raises(ValidationError, match="最多 10"):
        m26f.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="多图",
                images=[_png(bytes([i])) for i in range(11)],
                duration=5,
                ratio="16:9",
                params={"frame_mode": "reference"},
            )
        )


# ── ARK 请求体渲染 ──


@pytest.mark.parametrize(
    "vendor_model",
    [
        "doubao-seedance-2-6-261215",
        "doubao-seedance-2-6-flash-261215",
        "doubao-seedance-2.6",
        "doubao-seedance-2.6-flash",
    ],
)
def test_ark_render_26_multimodal_edit_and_options(vendor_model: str) -> None:
    req = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="编辑视频1:换成夜景",
        video_refs=[MediaRef(kind=MediaKind.VIDEO, url="https://ex.com/v.mp4")],
        resolution="4K",
        duration=-1,
        ratio="adaptive",
        generate_audio=False,
        watermark=True,
        camera_fixed=True,
        return_last_frame=True,
        params={
            "task_mode": "edit",
            "output_format": "mov",
            "draft": False,
            "priority": 5,
            "safety_identifier": "uid_sha256_abc",
            "web_search": True,
        },
    )
    spec = classify_video_spec(req)
    assert spec.shape == VideoTaskShape.VIDEO_EDIT
    p = ArkSeedanceProvider(api_key="test-key")
    method, _url, _headers, body = asyncio.run(p.render_create(spec, model=vendor_model))
    assert method == "POST"
    assert body["model"] == vendor_model
    assert body["resolution"] == "4k"
    assert body["duration"] == -1
    assert body["ratio"] == "adaptive"
    assert body["output_format"] == "mov"
    assert body["omni_reference_task_type"] == "edit"
    assert body["generate_audio"] is False
    assert body["watermark"] is True
    assert body["return_last_frame"] is True
    assert body["priority"] == 5
    assert body["safety_identifier"] == "uid_sha256_abc"
    assert body["tools"] == [{"type": "web_search"}]
    assert "camera_fixed" not in body
    assert "draft" not in body


def test_ark_render_26_omits_omni_on_t2v_and_first_frame() -> None:
    p = ArkSeedanceProvider(api_key="test-key")
    for req in (
        GenerationRequest(task_type=TaskType.VIDEO, prompt="纯文生", duration=5, ratio="16:9"),
        GenerationRequest(task_type=TaskType.VIDEO, prompt="首帧", images=[_png()], duration=5, ratio="adaptive"),
    ):
        spec = classify_video_spec(req)
        _m, _u, _h, body = asyncio.run(p.render_create(spec, model="doubao-seedance-2-6-261215"))
        assert "omni_reference_task_type" not in body


# ── 官方定价表全量精准核对(9 + 6 = 15 项官方刊例零误差) ──


def test_seedance26_official_price_table_exact_match() -> None:
    """火山方舟《模型价格》Doubao-Seedance-2.6 全部 9 项官方示例(16:9, 5s)。"""
    # 无输入视频: 720p=7.56, 1080p=18.71, 4K=30.13
    assert estimate_seedance26_points("720p", 5, video_refs=None) == 756
    assert estimate_seedance26_points("1080p", 5, video_refs=None) == 1871
    assert estimate_seedance26_points("4k", 5, video_refs=None) == 3013
    assert estimate_seedance26_points("4K", 5, video_refs=None) == 3013

    # 有输入视频 2~4s(最低 token 下限按 4s 计): 720p=8.16, 1080p=20.12, 4K=33.24
    assert estimate_seedance26_points("720p", 5, input_video_duration=2.0) == 816
    assert estimate_seedance26_points("720p", 5, input_video_duration=4.0) == 816
    assert estimate_seedance26_points("1080p", 5, input_video_duration=2.0) == 2012
    assert estimate_seedance26_points("1080p", 5, input_video_duration=4.0) == 2012
    assert estimate_seedance26_points("4k", 5, input_video_duration=2.0) == 3324
    assert estimate_seedance26_points("4k", 5, input_video_duration=4.0) == 3324

    # 有输入视频 30s: 720p=31.75, 1080p=78.25, 4K=129.28
    assert estimate_seedance26_points("720p", 5, input_video_duration=30.0) == 3175
    assert estimate_seedance26_points("1080p", 5, input_video_duration=30.0) == 7825
    assert estimate_seedance26_points("4k", 5, input_video_duration=30.0) == 12928


def test_seedance26_flash_official_price_table_exact_match() -> None:
    """火山方舟《模型价格》Doubao-Seedance-2.6-flash 全部 6 项官方示例(16:9, 5s)。"""
    # 无输入视频: 720p=3.02, 1080p=6.08
    assert estimate_seedance26_flash_points("720p", 5, video_refs=None) == 302
    assert estimate_seedance26_flash_points("1080p", 5, video_refs=None) == 608

    # 有输入视频 2~4s: 720p=3.30, 1080p=6.56
    assert estimate_seedance26_flash_points("720p", 5, input_video_duration=2.0) == 330
    assert estimate_seedance26_flash_points("720p", 5, input_video_duration=4.0) == 330
    assert estimate_seedance26_flash_points("1080p", 5, input_video_duration=2.0) == 656
    assert estimate_seedance26_flash_points("1080p", 5, input_video_duration=4.0) == 656

    # 有输入视频 30s: 720p=12.85, 1080p=25.52
    assert estimate_seedance26_flash_points("720p", 5, input_video_duration=30.0) == 1285
    assert estimate_seedance26_flash_points("1080p", 5, input_video_duration=30.0) == 2552


def test_seedance26_auto_duration_and_ratio_pixels() -> None:
    # duration=-1 无输入按 15s 代理;有输入跟输入时长
    assert estimate_seedance26_points("720p", -1) == estimate_seedance26_points("720p", 15)
    assert estimate_seedance26_points("720p", -1, input_video_duration=6.0) == estimate_seedance26_points(
        "720p", 6, input_video_duration=6.0
    )
    assert estimate_seedance26_flash_points("1080p", -1) == estimate_seedance26_flash_points("1080p", 15)
    # 16:9 / 9:16 / 1:1 像素乘积相同 → 同价;4:3 精确按 1112×834
    assert estimate_seedance26_points("720p", 5, ratio="9:16") == 756
    assert estimate_seedance26_points("720p", 5, ratio="1:1") == 756
    assert estimate_seedance26_points("720p", 5, ratio="4:3") == 761


def test_seedance26_and_flash_settle_points() -> None:
    # 2.6: 4K 5s 无输入 (972000 tokens × 31 = 30.13)
    assert settle_seedance26_points({"completion_tokens": 972000}, "4K", output_duration=5.0) == 3013
    # 2.6: 4K 5s + 4s 输入 (1749600 tokens × 19 = 33.24)
    assert settle_seedance26_points({"completion_tokens": 1749600}, "4k", output_duration=5.0) == 3324
    # 2.6: 1080p 5s 无输入 (243000 × 77 = 18.71)
    assert settle_seedance26_points({"completion_tokens": 243000}, "1080p", output_duration=5.0) == 1871
    # 2.6 Flash: 720p 5s 无输入 (108000 × 28 = 3.02)
    assert settle_seedance26_flash_points({"completion_tokens": 108000}, "720p", output_duration=5.0) == 302
    # 2.6 Flash: 1080p 5s + 4s 输入 (437400 × 15 = 6.56)
    assert settle_seedance26_flash_points({"completion_tokens": 437400}, "1080p", output_duration=5.0) == 656
    # 无 usage → None
    assert settle_seedance26_points(None, "720p") is None
    assert settle_seedance26_flash_points(None, "720p") is None


def test_model_estimate_settle_and_point_range() -> None:
    m26 = Seedance26Def()
    assert (
        m26.estimate_cost(GenerationRequest(task_type=TaskType.VIDEO, prompt="a", resolution="4k", duration=5)) == 3013
    )
    assert (
        m26.settle_cost(
            GenerationRequest(task_type=TaskType.VIDEO, prompt="a", resolution="4k", duration=5),
            {"completion_tokens": 972000},
        )
        == 3013
    )
    lo26, hi26 = m26.point_range()
    assert lo26 == estimate_seedance26_points("720p", 4, video_refs=None)
    assert hi26 == estimate_seedance26_points("4k", 30, input_video_duration=30.0)
    assert lo26 < hi26

    m26f = Seedance26FlashDef()
    assert (
        m26f.estimate_cost(GenerationRequest(task_type=TaskType.VIDEO, prompt="a", resolution="1080p", duration=5))
        == 608
    )
    assert (
        m26f.settle_cost(
            GenerationRequest(task_type=TaskType.VIDEO, prompt="a", resolution="1080p", duration=5),
            {"completion_tokens": 243000},
        )
        == 608
    )
    lo26f, hi26f = m26f.point_range()
    assert lo26f == estimate_seedance26_flash_points("720p", 4, video_refs=None)
    assert hi26f == estimate_seedance26_flash_points("1080p", 30, input_video_duration=30.0)
    assert lo26f < hi26f


def test_catalog_estimate_and_reconcile_integration() -> None:
    from RH_ComfyUI.rh_models.api import estimate_model_points
    from RH_ComfyUI.core.routing.registry import model_registry
    from RH_ComfyUI.core.billing.reconcile import (
        DEFAULT_SEEDANCE_RECONCILE_MODELS,
        actual_points_for_seedance_record,
    )

    assert "seedance2.6" in DEFAULT_SEEDANCE_RECONCILE_MODELS
    assert "seedance2.6_flash" in DEFAULT_SEEDANCE_RECONCILE_MODELS

    m26 = Seedance26Def()
    m26f = Seedance26FlashDef()
    model_registry.register(m26)
    model_registry.register(m26f)
    try:
        r26 = asyncio.run(estimate_model_points("seedance2.6", resolution="4k", duration=5))
        assert r26["point_cost"] == 3013
        r26_in = asyncio.run(
            estimate_model_points("seedance2.6", resolution="1080p", duration=5, input_video_duration=30.0)
        )
        assert r26_in["point_cost"] == 7825

        r26f = asyncio.run(estimate_model_points("seedance2.6_flash", resolution="1080p", duration=5))
        assert r26f["point_cost"] == 608
        r26f_in = asyncio.run(
            estimate_model_points("seedance2.6_flash", resolution="720p", duration=5, input_video_duration=30.0)
        )
        assert r26f_in["point_cost"] == 1285
    finally:
        model_registry.unregister("seedance2.6")
        model_registry.unregister("seedance2.6_flash")

    pts_26 = actual_points_for_seedance_record(
        task_name="seedance2.6",
        raw_response=json.dumps({"resolution": "4k", "duration": 5, "usage": {"completion_tokens": 972000}}),
        request_body=json.dumps({"resolution": "4k", "duration": 5}),
    )
    assert pts_26 == 3013

    pts_26f = actual_points_for_seedance_record(
        task_name="seedance2.6_flash",
        raw_response=json.dumps({"resolution": "1080p", "duration": 5, "usage": {"completion_tokens": 437400}}),
        request_body=json.dumps({"resolution": "1080p", "duration": 5}),
    )
    assert pts_26f == 656
