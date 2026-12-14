"""HappyWan 模型(DashScope 业务空间 / FAL 五端点 / 计费结算 / 恢复)与可灵可扩展通道测试。"""

from __future__ import annotations

import httpx
import pytest

from RH_ComfyUI.core.dispatch import resume as resume_mod
from RH_ComfyUI.rh_models.api import estimate_model_points
from RH_ComfyUI.core.base.errors import ChannelError, ValidationError
from RH_ComfyUI.core.schema.types import MediaRef, MediaKind, ContentItem, ContentItemType
from RH_ComfyUI.models.video.defs import HappyWanDef, HappyWanPrimeDef
from RH_ComfyUI.core.schema.request import TaskType, GenerationRequest
from RH_ComfyUI.core.channels.channel import ChannelBinding
from RH_ComfyUI.core.channels.failure import Phase, FailureKind
from RH_ComfyUI.core.routing.registry import model_registry
from RH_ComfyUI.core.channels.registry import channel_registry
from RH_ComfyUI.utils.backends.kling.api import KlingAPI
from RH_ComfyUI.utils.backends.fal.catalog import APP_PREFIXES, FAL_SHARED_MODELS, HAPPYWAN_FAL_ENDPOINTS
from RH_ComfyUI.utils.backends.fal.channel import FalChannel
from RH_ComfyUI.utils.backends.fal.payload import prepare as fal_prepare
from RH_ComfyUI.utils.backends.kling.channel import KlingChannel, KlingRuntime
from RH_ComfyUI.utils.backends.seedance.spec import MediaRole, VideoTaskShape
from RH_ComfyUI.utils.mappers.happywan_billing import (
    happywan_region,
    settle_happywan_points,
    estimate_happywan_points,
    calculate_happywan_points,
)
from RH_ComfyUI.utils.backends.dashscope.config import (
    DASHSCOPE_MODEL_HAPPYWAN,
    DASHSCOPE_MODEL_HAPPYWAN_PRIME,
    ProviderCredentials,
    is_generic_dashscope_url,
    normalize_workspace_base_url,
    dashscope_workspace_url_reason,
    dashscope_workspace_credentials,
)
from RH_ComfyUI.utils.backends.happywan.channel import HappyWanChannel
from RH_ComfyUI.utils.backends.happywan.classify import classify_happywan
from RH_ComfyUI.utils.backends.happywan.provider import HappyWanProvider
from RH_ComfyUI.utils.backends.seedance.provider import NormalizedTask, NormalizedStatus

# ── 计费与结算 ──


def test_happywan_billing_exact_rates() -> None:
    """统一按华北2北京计费: 480p=30/s, 720p=60/s, 1080p=120/s。"""
    cn_url = "https://ws1.cn-beijing.maas.aliyuncs.com/api/v1"
    sg_url = "https://ws1.ap-southeast-1.maas.aliyuncs.com/api/v1"
    assert happywan_region(cn_url) == "cn"
    assert happywan_region("https://ws1.ap-northeast-1.maas.aliyuncs.com/api/v1") == "cn"
    assert happywan_region(sg_url) == "intl"
    assert happywan_region("https://dashscope-intl.aliyuncs.com/api/v1") == "intl"

    # 无论 base_url 为何区域,统一走华北2北京费率
    assert calculate_happywan_points("480p", 5, base_url=cn_url) == 150
    assert calculate_happywan_points("720p", 5, base_url=cn_url) == 300
    assert calculate_happywan_points("1080p", 5, base_url=cn_url) == 600
    assert calculate_happywan_points("1080P", 45, base_url=cn_url) == 5400
    assert calculate_happywan_points("720p", 10, input_video_duration=5.0, base_url=cn_url) == 900
    assert calculate_happywan_points("1080p", 45, input_video_duration=45.0, base_url=sg_url) == 10800
    assert estimate_happywan_points("1080p", 5) == 600
    assert settle_happywan_points({"raw_usage": {"output_video_duration": 5.0, "SR": 1080}}, "1080p") == 600


def test_happywan_billing_auto_and_edit_duration() -> None:
    # duration=-1 无参考视频按 15s 代理预留: 15 * 60 = 900
    assert estimate_happywan_points("720p", -1) == 900
    # duration=-1 有 8s 输入视频: (8+8) * 60 = 960
    assert estimate_happywan_points("720p", -1, input_video_duration=8.0) == 960
    # edit 模式强制按输入视频时长估输出: (6+6) * 120 = 1440
    assert estimate_happywan_points("1080p", 5, input_video_duration=6.0, task_mode="edit") == 1440


def test_happywan_settle_dashscope_and_fal_usage() -> None:
    # DashScope usage 含精确输入输出时长与 SR: 10 * 60 = 600
    ds_usage: dict[str, object] = {
        "raw_usage": {
            "input_video_duration": 4.5,
            "output_video_duration": 5.5,
            "duration": 10.0,
            "SR": 720,
        }
    }
    assert settle_happywan_points(ds_usage, "1080p") == 600

    # DashScope 仅报总 duration: 12 * 30 = 360
    ds_total: dict[str, object] = {"raw_usage": {"duration": 12.0, "SR": 480}}
    assert settle_happywan_points(ds_total, "1080p") == 360

    # FAL 顶层 duration 是输出秒数,需叠加已知输入视频时长: (4+6) * 60 = 600
    fal_usage: dict[str, object] = {"duration": 6.0, "provider": "fal"}
    assert settle_happywan_points(fal_usage, "720p", input_video_duration=4.0) == 600

    # 无视频时长时返回 None 维持预扣
    assert settle_happywan_points({"raw_usage": {"totalTokens": 3072}}, "1080p") is None


@pytest.mark.asyncio
async def test_happywan_def_estimate_and_point_range() -> None:
    model = HappyWanDef()
    assert model.name == "happywan"
    assert model.point_cost == 600
    assert model.point_range() == (60, 10800)

    req = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="海边日出",
        resolution="720p",
        duration=10,
        params={"input_video_duration": 5.0},
    )
    assert model.estimate_cost(req) == 900

    model_registry.register(model)
    est = await estimate_model_points(
        "happywan",
        resolution="480p",
        duration=10,
        num_video_refs=1,
        input_video_duration=5.0,
    )
    assert est["is_dynamic"] is True
    assert est["point_cost"] == 450
    assert est["point_range"] == {"min": 60, "max": 10800}


# ── 业务空间专属域名配置 ──


def test_workspace_base_url_normalization_and_generic_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_generic_dashscope_url("https://dashscope.aliyuncs.com/api/v1") is True
    assert is_generic_dashscope_url("https://dashscope-intl.aliyuncs.com/api/v1") is True
    assert is_generic_dashscope_url("https://ws123.cn-beijing.maas.aliyuncs.com/api/v1") is False

    assert normalize_workspace_base_url("ws123.cn-beijing.maas.aliyuncs.com") == (
        "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1"
    )
    assert normalize_workspace_base_url("https://ws123.cn-beijing.maas.aliyuncs.com/") == (
        "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1"
    )
    assert normalize_workspace_base_url("https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/") == (
        "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1"
    )
    assert normalize_workspace_base_url("https://proxy.example.com/custom") == "https://proxy.example.com/custom"

    cfg_map: dict[str, object] = {
        "HappyHorse_Enable_dashscope": True,
        "HappyHorse_apikey_dashscope": "test-key",
        "HappyHorse_BaseURL_dashscope": "https://dashscope.aliyuncs.com/api/v1",
        "DashScope_Workspace_BaseURL": "",
        "DashScope_Enabled_Models": [DASHSCOPE_MODEL_HAPPYWAN],
    }
    monkeypatch.setattr("RH_ComfyUI.utils.backends.dashscope.config._cfg", lambda k: cfg_map.get(k))

    # 仅配通用 dashscope 域名 → 不可用并提示业务空间域名
    creds = dashscope_workspace_credentials()
    assert creds.base_url is None
    reason = dashscope_workspace_url_reason("HappyWan")
    assert reason is not None and "maas.aliyuncs.com" in reason

    # 误把 dashscope.aliyuncs.com 填到 Workspace URL → 拒绝
    cfg_map["DashScope_Workspace_BaseURL"] = "https://dashscope.aliyuncs.com/api/v1"
    assert dashscope_workspace_credentials().base_url is None
    reason2 = dashscope_workspace_url_reason("HappyWan")
    assert reason2 is not None and "dashscope.aliyuncs.com" in reason2

    # 主 BaseURL 已是 maas 域名时留空自动复用
    cfg_map["DashScope_Workspace_BaseURL"] = ""
    cfg_map["HappyHorse_BaseURL_dashscope"] = "https://ws999.cn-beijing.maas.aliyuncs.com"
    creds3 = dashscope_workspace_credentials()
    assert creds3.base_url == "https://ws999.cn-beijing.maas.aliyuncs.com/api/v1"
    assert dashscope_workspace_url_reason("HappyWan") is None


@pytest.mark.asyncio
async def test_happywan_channel_availability_and_last_frame_mov(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_map: dict[str, object] = {
        "HappyHorse_Enable_dashscope": True,
        "HappyHorse_apikey_dashscope": "test-key",
        "HappyHorse_BaseURL_dashscope": "https://dashscope.aliyuncs.com/api/v1",
        "DashScope_Workspace_BaseURL": "",
        "DashScope_Enabled_Models": [DASHSCOPE_MODEL_HAPPYWAN],
    }
    monkeypatch.setattr("RH_ComfyUI.utils.backends.dashscope.config._cfg", lambda k: cfg_map.get(k))
    ch = HappyWanChannel()
    assert await ch.check_available() is False
    assert "maas.aliyuncs.com" in await ch.unavailable_reason()

    cfg_map["DashScope_Workspace_BaseURL"] = "https://ws-abc.cn-beijing.maas.aliyuncs.com/api/v1"
    assert await ch.check_available() is True

    # 验证 mov mime_type 与 last_frame 产物下载
    class _FakeProvider(HappyWanProvider):
        async def run(self, spec, *, model=None, on_progress=None) -> NormalizedTask:
            return NormalizedTask(
                id="hw-task-1",
                status=NormalizedStatus.SUCCEEDED,
                video_url="https://cdn.example/out.mov",
                last_frame_url="https://cdn.example/last.jpg",
                usage={"duration": 5.0, "raw_usage": {"output_video_duration": 5.0, "SR": 1080}},
                raw={"output": {"output_format": "mov"}},
            )

    async def _fake_download(url: str, **kwargs: object) -> bytes:
        return b"mov-bytes" if url.endswith(".mov") else b"jpg-bytes"

    monkeypatch.setattr("RH_ComfyUI.utils.backends.dashscope.video_channel.download_video_result", _fake_download)
    monkeypatch.setattr("RH_ComfyUI.utils.backends.happywan.channel.download_video_result", _fake_download)
    ch2 = HappyWanChannel(
        _FakeProvider,
        credentials_resolver=lambda: ProviderCredentials(
            enabled=True,
            api_key="test-key",
            base_url="https://ws-abc.cn-beijing.maas.aliyuncs.com/api/v1",
        ),
    )
    req = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="日落海岸",
        resolution="1080p",
        duration=5,
        return_last_frame=True,
        params={"output_format": "mov"},
    )
    out = await ch2.invoke(request=req, vendor_model="happywan")
    assert out.mime_type == "video/quicktime"
    assert out.data == b"mov-bytes"
    assert out.outputs["last_frame"] == b"jpg-bytes"
    assert out.usage["task_id"] == "hw-task-1"


# ── 形态分类、跨字段校验与 DashScope Wire 渲染 ──


@pytest.mark.asyncio
async def test_happywan_classify_validate_and_render_create() -> None:
    model = HappyWanDef()
    provider = HappyWanProvider(api_key="test-key", base_url="https://ws1.cn-beijing.maas.aliyuncs.com/api/v1")

    # 1. 仅尾帧图生
    req_last = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="镜头拉远",
        images=[b"\x89PNG\r\n\x1a\n" + b"0" * 32],
        ratio="16:9",
        resolution="720p",
        duration=6,
        params={"frame_mode": "last_frame"},
    )
    model.validate(req_last)
    spec_last = classify_happywan(req_last)
    assert spec_last.shape == VideoTaskShape.IMAGE2VIDEO
    assert spec_last.images()[0].role == MediaRole.LAST_FRAME
    method, url, headers, body = await provider.render_create(spec_last, model="happywan")
    assert method == "POST"
    assert url == "https://ws1.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis"
    assert headers["X-DashScope-Async"] == "enable"
    assert body["model"] == "happywan"
    assert body["input"]["media"][0]["type"] == "last_frame"
    assert body["parameters"]["reference_task_type"] == "auto"
    assert body["parameters"]["resolution"] == "720P"
    assert body["parameters"]["duration"] == 6

    # 2. 视频编辑: 合法 + 默认 duration=5 自动归一化 -1 + 非法 ratio / 越界 duration 校验
    vid_ref = MediaRef(kind=MediaKind.VIDEO, url="https://example.com/in.mp4")
    req_edit_default_dur = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="把[@参考视频1]转成粘土风",
        video_refs=[vid_ref],
        ratio="adaptive",
        params={"task_mode": "edit"},
    )
    model.validate(req_edit_default_dur)
    edit_spec = classify_happywan(req_edit_default_dur)
    assert edit_spec.shape == VideoTaskShape.VIDEO_EDIT
    assert edit_spec.duration == -1
    provider.validate_spec(edit_spec)
    _, _, _, edit_body = await provider.render_create(edit_spec, model="happywan")
    assert edit_body["input"]["prompt"] == "把视频1转成粘土风"
    assert edit_body["parameters"]["reference_task_type"] == "edit"
    assert edit_body["parameters"]["ratio"] == "adaptive"
    assert edit_body["parameters"]["duration"] == -1

    with pytest.raises(ValidationError, match="adaptive"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="编辑",
                video_refs=[vid_ref],
                ratio="16:9",
                duration=-1,
                params={"task_mode": "edit"},
            )
        )
    with pytest.raises(ValidationError, match="2~45"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="编辑",
                video_refs=[vid_ref],
                ratio="adaptive",
                duration=99,
                params={"task_mode": "edit"},
            )
        )

    # 3. 视频续写: 仅接受视频素材,拒图片/音频
    req_extend_ok = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="继续奔跑",
        video_refs=[vid_ref],
        ratio="adaptive",
        duration=10,
        params={"task_mode": "extend"},
    )
    model.validate(req_extend_ok)
    _, _, _, ext_body = await provider.render_create(classify_happywan(req_extend_ok), model="happywan")
    assert ext_body["parameters"]["reference_task_type"] == "extend"
    assert ext_body["parameters"]["duration"] == 10

    with pytest.raises(ValidationError, match="仅接受参考视频"):
        model.validate(
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="续写",
                images=[b"\x89PNG\r\n\x1a\n" + b"0" * 16],
                video_refs=[vid_ref],
                ratio="adaptive",
                duration=5,
                params={"task_mode": "extend"},
            )
        )


def test_happywan_parse_task_extracts_last_frame_and_usage() -> None:
    provider = HappyWanProvider(api_key="test-key", base_url="https://ws1.cn-beijing.maas.aliyuncs.com/api/v1")
    task = provider._parse_task(
        {
            "output": {
                "task_id": "t-hw-1",
                "task_status": "SUCCEEDED",
                "video_url": "https://cdn.example/v.mp4",
                "last_frame_url": "https://cdn.example/last.jpg",
            },
            "usage": {
                "input_video_duration": 5.0,
                "output_video_duration": 8.0,
                "duration": 13.0,
                "SR": 1080,
                "ratio": "16:9",
            },
        }
    )
    assert task.id == "t-hw-1"
    assert task.status == NormalizedStatus.SUCCEEDED
    assert task.video_url == "https://cdn.example/v.mp4"
    assert task.last_frame_url == "https://cdn.example/last.jpg"
    assert task.usage["output_video_duration"] == 8.0
    assert task.usage["SR"] == 1080


# ── FAL HappyWan 五端点与 CAPABILITY 换源 ──


def test_fal_happywan_five_endpoints_and_capabilities() -> None:
    assert "happywan" in FAL_SHARED_MODELS
    assert APP_PREFIXES["happywan"] == "alibaba/happy-wan"

    # 1. text-to-video (duration=-1 -> None)
    sub_t2v = fal_prepare(
        "happywan",
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="A kitten on a rooftop",
            resolution="720p",
            ratio="16:9",
            duration=-1,
            generate_audio=True,
        ),
    )
    assert sub_t2v.path == f"/{HAPPYWAN_FAL_ENDPOINTS['text_to_video']}"
    assert sub_t2v.app == "alibaba/happy-wan"
    assert sub_t2v.body["duration"] is None
    assert sub_t2v.body["aspect_ratio"] == "16:9"
    assert sub_t2v.body["audio"] is True

    # 2. image-to-video (first + last frame)
    img1 = MediaRef(kind=MediaKind.IMAGE, url="https://example.com/start.jpg", role="first_frame")
    img2 = MediaRef(kind=MediaKind.IMAGE, url="https://example.com/end.jpg", role="last_frame")
    sub_i2v = fal_prepare(
        "happywan",
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="Warrior raises sword",
            ordered_content=[
                ContentItem(type=ContentItemType.IMAGE, media=img1, role="first_frame"),
                ContentItem(type=ContentItemType.IMAGE, media=img2, role="last_frame"),
            ],
            duration=8,
        ),
    )
    assert sub_i2v.path == f"/{HAPPYWAN_FAL_ENDPOINTS['image_to_video']}"
    assert sub_i2v.body["start_image_url"] == "https://example.com/start.jpg"
    assert sub_i2v.body["end_image_url"] == "https://example.com/end.jpg"
    assert sub_i2v.body["duration"] == 8

    # 3. reference-to-video
    vid1 = MediaRef(kind=MediaKind.VIDEO, url="https://example.com/v1.mp4")
    aud1 = MediaRef(kind=MediaKind.AUDIO, url="https://example.com/a1.mp3")
    sub_r2v = fal_prepare(
        "happywan",
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="[@参考图片1] walks past [@参考视频1] with [@参考音频1]",
            images=[b"\x89PNG\r\n\x1a\n" + b"1" * 16],
            video_refs=[vid1],
            audio_refs=[aud1],
            duration=10,
        ),
    )
    assert sub_r2v.path == f"/{HAPPYWAN_FAL_ENDPOINTS['reference_to_video']}"
    assert sub_r2v.body["prompt"] == "Image 1 walks past Video 1 with Audio 1"
    assert sub_r2v.body["reference_video_urls"] == ["https://example.com/v1.mp4"]
    assert sub_r2v.body["reference_audio_urls"] == ["https://example.com/a1.mp3"]

    # 4. edit-video (splits video_url + reference_video_urls, 省略/默认 duration=5 自动通过)
    vid2 = MediaRef(kind=MediaKind.VIDEO, url="https://example.com/v2.mp4")
    sub_edit = fal_prepare(
        "happywan",
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="Convert to clay style",
            video_refs=[vid1, vid2],
            ratio="adaptive",
            params={"task_mode": "edit"},
        ),
    )
    assert sub_edit.path == f"/{HAPPYWAN_FAL_ENDPOINTS['edit_video']}"
    assert sub_edit.body["video_url"] == "https://example.com/v1.mp4"
    assert sub_edit.body["reference_video_urls"] == ["https://example.com/v2.mp4"]
    assert "duration" not in sub_edit.body
    assert "aspect_ratio" not in sub_edit.body

    # 5. extend-video (no aspect_ratio, rejects image/audio)
    sub_ext = fal_prepare(
        "happywan",
        GenerationRequest(
            task_type=TaskType.VIDEO,
            prompt="Continue indoors",
            video_refs=[vid1],
            ratio="adaptive",
            duration=6,
            params={"task_mode": "extend"},
        ),
    )
    assert sub_ext.path == f"/{HAPPYWAN_FAL_ENDPOINTS['extend_video']}"
    assert sub_ext.body["video_url"] == "https://example.com/v1.mp4"
    assert sub_ext.body["duration"] == 6
    assert "aspect_ratio" not in sub_ext.body

    with pytest.raises(ValidationError, match="仅支持参考视频"):
        fal_prepare(
            "happywan",
            GenerationRequest(
                task_type=TaskType.VIDEO,
                prompt="Continue",
                video_refs=[vid1],
                audio_refs=[aud1],
                ratio="adaptive",
                duration=6,
                params={"task_mode": "extend"},
            ),
        )


@pytest.mark.asyncio
async def test_fal_happywan_unsupported_params_failover_as_capability() -> None:
    ch = FalChannel("happywan")
    for req in (
        GenerationRequest(task_type=TaskType.VIDEO, prompt="test", watermark=True),
        GenerationRequest(task_type=TaskType.VIDEO, prompt="test", return_last_frame=True),
        GenerationRequest(task_type=TaskType.VIDEO, prompt="test", params={"output_format": "mov"}),
        GenerationRequest(task_type=TaskType.VIDEO, prompt="", images=[b"\x89PNG\r\n\x1a\n" + b"0" * 16]),
    ):
        with pytest.raises(ChannelError) as exc_info:
            await ch.invoke(request=req)
        assert exc_info.value.kind == FailureKind.CAPABILITY
        assert exc_info.value.phase == Phase.BEFORE_SEND


def test_happywan_unlabelled_oc_images_follow_auto_and_explicit_ref() -> None:
    """未标角色 OC 图应按 1=首帧/2=首尾帧自动分类;显式 role=reference 才强制全能参考。"""
    u1 = MediaRef(kind=MediaKind.IMAGE, url="https://example.com/1.png")
    u2 = MediaRef(kind=MediaKind.IMAGE, url="https://example.com/2.png")
    r1 = MediaRef(kind=MediaKind.IMAGE, url="https://example.com/ref.png", role="reference")

    req_oc_one = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="镜头推进",
        ordered_content=[ContentItem(type=ContentItemType.IMAGE, media=u1)],
    )
    spec_one = classify_happywan(req_oc_one)
    assert spec_one.shape == VideoTaskShape.IMAGE2VIDEO
    assert spec_one.images()[0].role == MediaRole.FIRST_FRAME
    fal_one = fal_prepare("happywan", req_oc_one)
    assert fal_one.path == f"/{HAPPYWAN_FAL_ENDPOINTS['image_to_video']}"
    assert fal_one.body["start_image_url"] == "https://example.com/1.png"
    assert "end_image_url" not in fal_one.body

    req_oc_two = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="平滑转场",
        ordered_content=[
            ContentItem(type=ContentItemType.IMAGE, media=u1),
            ContentItem(type=ContentItemType.IMAGE, media=u2),
        ],
    )
    spec_two = classify_happywan(req_oc_two)
    assert spec_two.shape == VideoTaskShape.FIRST_LAST_FRAME
    assert [m.role for m in spec_two.images()] == [MediaRole.FIRST_FRAME, MediaRole.LAST_FRAME]
    fal_two = fal_prepare("happywan", req_oc_two)
    assert fal_two.path == f"/{HAPPYWAN_FAL_ENDPOINTS['image_to_video']}"
    assert fal_two.body["start_image_url"] == "https://example.com/1.png"
    assert fal_two.body["end_image_url"] == "https://example.com/2.png"

    req_oc_ref = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="按图1风格运动",
        ordered_content=[ContentItem(type=ContentItemType.IMAGE, media=r1, role="reference")],
    )
    spec_ref = classify_happywan(req_oc_ref)
    assert spec_ref.shape == VideoTaskShape.MULTIMODAL
    fal_ref = fal_prepare("happywan", req_oc_ref)
    assert fal_ref.path == f"/{HAPPYWAN_FAL_ENDPOINTS['reference_to_video']}"
    assert fal_ref.body["reference_image_urls"] == ["https://example.com/ref.png"]


@pytest.mark.asyncio
async def test_resume_happywan_preserves_mov_mime_type(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResumeProvider(HappyWanProvider):
        async def poll_until_done(self, task_id: str, on_progress: object = None) -> NormalizedTask:
            return NormalizedTask(
                id=task_id,
                status=NormalizedStatus.SUCCEEDED,
                video_url="https://cdn.example/out.mov?token=1",
                usage={"output_video_duration": 5.0},
                raw={"usage": {"output_format": "mov"}},
            )

    ch = HappyWanChannel(
        _FakeResumeProvider,
        credentials_resolver=lambda: ProviderCredentials(
            enabled=True,
            api_key="test-key",
            base_url="https://ws1.cn-beijing.maas.aliyuncs.com/api/v1",
        ),
    )

    async def _fake_download(url: str, timeout: float = 300.0) -> bytes:
        return b"mov-data"

    monkeypatch.setattr(resume_mod, "_resolve_happyhorse_channel", lambda channel, model: (ch, "dashscope"))
    monkeypatch.setattr("RH_ComfyUI.utils.backends.seedance.channel._download", _fake_download)

    res = await resume_mod.resume_poll(
        vendor_task_id="hw-mov-1",
        model="happywan",
        channel="dashscope",
        update_record=False,
    )
    assert res.mime_type == "video/quicktime"
    assert res.data == b"mov-data"


# ── Resume 与可灵可扩展性 ──


def test_can_resume_happywan_fal_and_custom_kling() -> None:
    assert resume_mod.can_resume(model="happywan", channel="dashscope", vendor_task_id="t1") is True
    assert resume_mod.can_resume(model="happywan", channel="gateway_slot1_happywan", vendor_task_id="t2") is True
    assert resume_mod.can_resume(model="happywan", channel="fal", vendor_task_id="req-1") is True
    assert resume_mod.can_resume(model="kling-4.0", channel="custom_kling", vendor_task_id="v:123") is True


@pytest.mark.asyncio
async def test_extensible_kling_api_and_resume_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_urls: list[str] = []
    captured_auths: list[str] = []

    class _DummyClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_DummyClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def request(
            self,
            method: str,
            url: str,
            headers: dict[str, str] | None = None,
            json: object = None,
            params: object = None,
        ) -> httpx.Response:
            captured_urls.append(url)
            captured_auths.append((headers or {}).get("Authorization", ""))
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "id": "k4-99",
                            "status": "succeeded",
                            "outputs": [{"type": "video", "url": "https://cdn.example/k4.mp4"}],
                        }
                    ],
                },
            )

    monkeypatch.setattr("RH_ComfyUI.utils.backends.kling.api.RetryingAsyncClient", _DummyClient)

    async def _fake_dl(url: str, **kwargs: object) -> bytes:
        return b"k4-video"

    monkeypatch.setattr("RH_ComfyUI.utils.backends.kling.api.download_with_network_retry", _fake_dl)

    api = KlingAPI(
        channel_name="partner_kling",
        endpoint_resolver=lambda: "https://kling-mirror.example.com/async/kling/",
        auth_header_resolver=lambda: "Bearer partner-token",
    )
    runtime = KlingRuntime(api=api)

    class _PartnerKlingChannel(KlingChannel):
        name = "partner_kling"

        def _credentials_ready(self) -> bool:
            return True

        def _is_model_enabled(self) -> bool:
            return True

    ch = _PartnerKlingChannel("kling-4.0", runtime=runtime)
    assert ch.health_group() == "kling-mirror.example.com"
    assert ch.get_resume_client() is api

    binding = ChannelBinding(ch, vendor_model="kling-4.0")
    channel_registry.register_binding("kling-4.0", ch, vendor_model="kling-4.0")
    try:
        res = await resume_mod.resume_poll(
            vendor_task_id="v:k4-99",
            model="kling-4.0",
            channel="partner_kling",
            update_record=False,
        )
        assert res.data == b"k4-video"
        assert res.metadata["channel"] == "partner_kling"
        assert captured_urls == ["https://kling-mirror.example.com/async/kling/tasks"]
        assert captured_auths == ["Bearer partner-token"]
    finally:
        channel_registry.unregister("kling-4.0", binding.channel.name)


# ── HappyWan Prime (优速版) ──


def test_happywan_prime_billing_and_settlement() -> None:
    """happywan-prime 统一按华北2北京分项单价(输入为输出 6 折)。"""
    cn_url = "https://ws1.cn-beijing.maas.aliyuncs.com/api/v1"
    sg_url = "https://ws1.ap-southeast-1.maas.aliyuncs.com/api/v1"

    assert calculate_happywan_points("480p", 5, base_url=cn_url, model="happywan-prime") == 225
    assert calculate_happywan_points("720p", 5, base_url=cn_url, model="happywan-prime") == 450
    assert calculate_happywan_points("1080p", 5, base_url=cn_url, model="happywan-prime") == 900
    assert calculate_happywan_points("1080p", 45, base_url=sg_url, model="happywan-prime") == 8100
    # 输入(6 折) + 输出分项叠加: 5*0.54 + 10*0.90 = 11.70 元 = 1170 积分
    assert calculate_happywan_points("720p", 10, input_video_duration=5.0, model="happywan-prime") == 1170
    # 最大档: 45*1.08 + 45*1.80 = 129.60 元 = 12960 积分
    assert calculate_happywan_points("1080p", 45, input_video_duration=45.0, model="happywan-prime") == 12960

    # DashScope usage 含输入输出明细: 4*1.08 + 6*1.80 = 15.12 元 = 1512 积分
    ds_usage: dict[str, object] = {
        "raw_usage": {
            "input_video_duration": 4.0,
            "output_video_duration": 6.0,
            "duration": 10.0,
            "SR": 1080,
        }
    }
    assert settle_happywan_points(ds_usage, "720p", model="happywan-prime") == 1512
    # DashScope 仅报总 duration 时结合已知输入拆分: 4*0.54 + 6*0.90 = 7.56 元 = 756 积分
    assert (
        settle_happywan_points(
            {"raw_usage": {"duration": 10.0, "SR": 720}},
            "1080p",
            input_video_duration=4.0,
            model="happywan-prime",
        )
        == 756
    )


@pytest.mark.asyncio
async def test_happywan_prime_def_channel_wire_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    model = HappyWanPrimeDef()
    assert model.name == "happywan-prime"
    assert model.node.backend_model == "happywan-prime"
    assert model.point_cost == 900
    assert model.point_range() == (90, 12960)

    # 仅绑定 DashScope(不挂 fal),vendor_model 为 happywan-prime
    bindings = model.channel_bindings()
    ch_names = [b.channel.name for b in bindings]
    assert "dashscope" in ch_names
    assert "fal" not in ch_names
    ds_binding = next(b for b in bindings if b.channel.name == "dashscope")
    assert ds_binding.vendor_model == "happywan-prime"

    # DashScope_Enabled_Models 独立门控 happywan vs happywan-prime
    cfg_map: dict[str, object] = {
        "HappyHorse_Enable_dashscope": True,
        "HappyHorse_apikey_dashscope": "test-key",
        "DashScope_Workspace_BaseURL": "https://ws-abc.cn-beijing.maas.aliyuncs.com/api/v1",
        "DashScope_Enabled_Models": [DASHSCOPE_MODEL_HAPPYWAN],
    }
    monkeypatch.setattr("RH_ComfyUI.utils.backends.dashscope.config._cfg", lambda k: cfg_map.get(k))
    assert await ds_binding.channel.check_available() is False
    cfg_map["DashScope_Enabled_Models"] = [DASHSCOPE_MODEL_HAPPYWAN, DASHSCOPE_MODEL_HAPPYWAN_PRIME]
    assert await ds_binding.channel.check_available() is True

    # Wire body 仅 model 变为 happywan-prime,其余字段与 happywan 一致
    provider = HappyWanProvider(api_key="test-key", base_url="https://ws-abc.cn-beijing.maas.aliyuncs.com/api/v1")
    req = GenerationRequest(
        task_type=TaskType.VIDEO,
        prompt="赛博霓虹街道",
        resolution="720p",
        ratio="16:9",
        duration=8,
    )
    model.validate(req)
    spec = classify_happywan(req)
    _, _, _, body = await provider.render_create(spec, model=ds_binding.vendor_model)
    assert body["model"] == "happywan-prime"
    assert body["parameters"]["resolution"] == "720P"
    assert body["parameters"]["duration"] == 8

    # estimate API 与 resume_poll 正常识别 happywan-prime
    model_registry.register(model)
    est = await estimate_model_points(
        "happywan-prime",
        resolution="1080p",
        duration=10,
        num_video_refs=1,
        input_video_duration=5.0,
    )
    assert est["is_dynamic"] is True
    assert est["point_cost"] == 2340
    assert est["point_range"] == {"min": 90, "max": 12960}
    assert resume_mod.can_resume(model="happywan-prime", channel="dashscope", vendor_task_id="t-prime-1") is True
