"""Kling 4.5 Preview: 文生 / 首尾帧图生 / 480p 样片与 1080p 样片生正片(全离线)。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta

import pytest

from RH_ComfyUI.core import ValidationError
from RH_ComfyUI.utils.core.types import (
    MediaRef,
    MediaKind,
    NodeOutput,
    ContentItem,
    ContentItemType,
    text_item,
    video_ref,
    draft_task_item,
)
from RH_ComfyUI.models.video.kling import Kling45PreviewVideo
from RH_ComfyUI.utils.core.request import TaskType, GenerationRequest
from RH_ComfyUI.utils.backends.kling import config
from RH_ComfyUI.utils.database.models import KlingDraftOrigin, RHComfyuiTaskRecord
from RH_ComfyUI.utils.backends.kling.api import KlingAPI
from RH_ComfyUI.utils.backends.kling.draft import (
    KLING45_MODEL,
    split_kling45_round,
    resolve_kling45_final,
    kling45_ai_success_text,
    kling45_draft_user_text,
    prepare_kling45_final_request,
)
from RH_ComfyUI.utils.backends.kling.parse import parse_poll
from RH_ComfyUI.utils.backends.kling.billing import cny_to_points
from RH_ComfyUI.utils.backends.kling.catalog import DEFAULT_ENDPOINT, KLING_MODEL_NAMES
from RH_ComfyUI.utils.backends.kling.payload import prepare

_PNG = b"\x89PNG-kling45"


def _req(
    prompt: str = "特写：一滴水从叶尖落下",
    *,
    images: list[bytes] | None = None,
    duration: int = 5,
    resolution: str | None = None,
    ratio: str | None = None,
    watermark: bool = False,
    channel: str | None = None,
    video_refs: list[MediaRef] | None = None,
    ordered_content: list[ContentItem] | None = None,
    params: dict[str, object] | None = None,
) -> GenerationRequest:
    return GenerationRequest(
        task_type=TaskType.VIDEO,
        model=KLING45_MODEL,
        prompt=prompt,
        images=list(images or []),
        duration=duration,
        resolution=resolution,
        ratio=ratio,
        watermark=watermark,
        channel=channel,
        video_refs=list(video_refs or []),
        ordered_content=list(ordered_content or []),
        params=dict(params or {}),
    )


def _obj(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    out: dict[str, object] = {}
    for k, v in value.items():
        assert isinstance(k, str)
        out[k] = v
    return out


def _img_oc(*, url: str | None = None, data: bytes | None = None, role: str | None = None) -> ContentItem:
    return ContentItem(
        type=ContentItemType.IMAGE,
        media=MediaRef(kind=MediaKind.IMAGE, url=url, data=data, role=role),
        role=role,
    )


def _items(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [_obj(item) for item in value]


def test_kling45_schema_exposes_draft_and_prompt_mode() -> None:
    model = Kling45PreviewVideo()
    node = model.node_def()
    assert node.name == "kling-4.5-preview"
    assert node.display_name == "Kling 4.5 Preview"
    assert node.inputs["prompt"].required is False
    assert node.inputs["images"].max_items == 9
    assert node.inputs["frame_mode"].default == "auto"
    assert node.inputs["frame_mode"].values == ["auto", "first_last", "reference"]
    assert "video_refs" not in node.inputs
    assert node.inputs["resolution"].values == ["1080p", "480p"]
    assert node.inputs["ratio"].default == "adaptive"
    assert node.inputs["ratio"].values == ["adaptive", "16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
    assert node.inputs["duration"].minimum == 3
    assert node.inputs["duration"].maximum == 45
    assert node.inputs["prompt_mode"].values == ["director", "precision"]
    assert "draft" in node.inputs
    assert "draft_task_id" in node.inputs
    assert model.point_range() == (120, 6750)


def test_kling45_t2v_i2v_and_prompt_limits() -> None:
    t2v = prepare(KLING45_MODEL, _req(duration=45, resolution="1080p"))
    assert t2v.path == "/text-to-video/kling-4.5-preview"
    assert t2v.is_draft is False
    settings = _obj(t2v.body["settings"])
    assert settings == {"resolution": "1080p", "aspect_ratio": "adaptive", "duration": 45}
    assert cny_to_points(t2v.yuan) == 6750

    t2v_pm = prepare(
        KLING45_MODEL,
        _req(ratio="21:9", resolution="480p", duration=6, params={"prompt_mode": "precision"}),
    )
    assert t2v_pm.is_draft is True
    assert _obj(t2v_pm.body["settings"]) == {
        "resolution": "480p",
        "aspect_ratio": "21:9",
        "duration": 6,
        "prompt_mode": "precision",
    }
    assert cny_to_points(t2v_pm.yuan) == 240

    i2v = prepare(
        KLING45_MODEL,
        _req("以 [@参考图片1] 为起点过渡到 [@参考图片2]", images=[_PNG, _PNG], resolution="480p", duration=10),
    )
    assert i2v.path == "/image-to-video/kling-4.5-preview"
    assert i2v.is_draft is True
    assert "aspect_ratio" not in _obj(i2v.body["settings"])
    contents = _items(i2v.body["contents"])
    assert [c["type"] for c in contents] == ["prompt", "first_frame", "last_frame"]
    assert contents[0]["text"] == "以 @image_1 为起点过渡到 @image_2"
    assert contents[1]["id"] == "image_1"
    assert contents[2]["id"] == "image_2"

    # 52000 英文合法,52001 拒绝;22000 中文合法,22001 拒绝
    assert prepare(KLING45_MODEL, _req("a" * 52000)).path == "/text-to-video/kling-4.5-preview"
    with pytest.raises(ValidationError, match="52000"):
        prepare(KLING45_MODEL, _req("a" * 52001))
    assert prepare(KLING45_MODEL, _req("猫" * 22000)).path == "/text-to-video/kling-4.5-preview"
    with pytest.raises(ValidationError, match="22000"):
        prepare(KLING45_MODEL, _req("猫" * 22001))

    # 不支持的输入全部拒绝
    with pytest.raises(ValidationError, match="最多 9 张"):
        prepare(KLING45_MODEL, _req(images=[_PNG] * 10))
    with pytest.raises(ValidationError, match="首尾帧模式最多 2 张"):
        prepare(KLING45_MODEL, _req(images=[_PNG, _PNG, _PNG], params={"frame_mode": "first_last"}))
    with pytest.raises(ValidationError, match="参考视频"):
        prepare(KLING45_MODEL, _req(video_refs=[video_ref(url="https://cdn.example/a.mp4")]))
    with pytest.raises(ValidationError, match="主体"):
        prepare(KLING45_MODEL, _req(params={"element_id": "1"}))
    with pytest.raises(ValidationError, match="音色"):
        prepare(KLING45_MODEL, _req(params={"voice_id": "v1"}))
    with pytest.raises(ValidationError, match="分辨率"):
        prepare(KLING45_MODEL, _req(resolution="720p"))
    with pytest.raises(ValidationError, match="时长"):
        prepare(KLING45_MODEL, _req(duration=46))
    with pytest.raises(ValidationError, match="prompt_mode"):
        prepare(KLING45_MODEL, _req(params={"prompt_mode": "unknown"}))
    with pytest.raises(ValidationError, match="frame_mode"):
        prepare(KLING45_MODEL, _req(images=[_PNG], params={"frame_mode": "invalid"}))


def test_kling45_multi_image_reference_and_ordered_content() -> None:
    model = Kling45PreviewVideo()

    # 1. 显式 frame_mode=reference: 1~9 张图走 refer_image,支持 settings.aspect_ratio
    ref1 = _req(
        "[@参考图片1] 是主角,走进霓虹雨夜街道",
        images=[_PNG],
        ratio="16:9",
        resolution="1080p",
        duration=15,
        params={"frame_mode": "reference"},
    )
    model.validate(ref1)
    sub1 = prepare(KLING45_MODEL, ref1)
    assert sub1.path == "/image-to-video/kling-4.5-preview"
    assert _obj(sub1.body["settings"]) == {
        "resolution": "1080p",
        "aspect_ratio": "16:9",
        "duration": 15,
    }
    c1 = _items(sub1.body["contents"])
    assert [c["type"] for c in c1] == ["prompt", "refer_image"]
    assert c1[0]["text"] == "@image_1 是主角,走进霓虹雨夜街道"
    assert c1[1]["id"] == "image_1"

    # 2. auto 下 3~9 张图自动走多图参考,缺省 aspect_ratio=adaptive
    ref9 = _req(
        "参考 [@参考图片1] 到 [@参考图片9] 拍摄追逐戏",
        images=[_PNG] * 9,
        resolution="480p",
        duration=10,
        params={"draft": True},
    )
    model.validate(ref9)
    sub9 = prepare(KLING45_MODEL, ref9)
    assert sub9.is_draft is True
    assert _obj(sub9.body["settings"]) == {
        "resolution": "480p",
        "aspect_ratio": "adaptive",
        "duration": 10,
    }
    c9 = _items(sub9.body["contents"])
    assert [c["type"] for c in c9] == ["prompt"] + ["refer_image"] * 9
    assert [c["id"] for c in c9[1:]] == [f"image_{i}" for i in range(1, 10)]

    # 3. ordered_content 多图参考(重复图去重 + URL 透传 + 自动重建 @image_N 提示词)
    oc_req = _req(
        "",
        ratio="21:9",
        duration=12,
        ordered_content=[
            text_item("男主"),
            _img_oc(url="https://cdn.example/actor.png", role="reference"),
            text_item("驾驶"),
            _img_oc(url="https://cdn.example/car.png", role="reference"),
            text_item("回头看向"),
            _img_oc(url="https://cdn.example/actor.png", role="reference"),
        ],
        params={"frame_mode": "reference"},
    )
    model.validate(oc_req)
    sub_oc = prepare(KLING45_MODEL, oc_req)
    assert sub_oc.path == "/image-to-video/kling-4.5-preview"
    assert _obj(sub_oc.body["settings"]) == {
        "resolution": "1080p",
        "aspect_ratio": "21:9",
        "duration": 12,
    }
    c_oc = _items(sub_oc.body["contents"])
    assert [c["type"] for c in c_oc] == ["prompt", "refer_image", "refer_image"]
    assert c_oc[0]["text"] == "男主 @image_1 驾驶 @image_2 回头看向 @image_1 "
    assert c_oc[1] == {"type": "refer_image", "url": "https://cdn.example/actor.png", "id": "image_1"}
    assert c_oc[2] == {"type": "refer_image", "url": "https://cdn.example/car.png", "id": "image_2"}

    # 4. 首尾帧与多图参考不可混用;不支持仅尾帧;不支持 OC 里的视频/音频
    with pytest.raises(ValidationError, match="不可混用"):
        prepare(
            KLING45_MODEL,
            _req(
                "混用",
                ordered_content=[
                    _img_oc(url="https://cdn.example/a.png", role="first_frame"),
                    _img_oc(url="https://cdn.example/b.png", role="reference"),
                ],
            ),
        )
    with pytest.raises(ValidationError, match="不可混用"):
        prepare(
            KLING45_MODEL,
            _req(
                "混用",
                ordered_content=[_img_oc(url="https://cdn.example/a.png", role="first_frame")],
                params={"frame_mode": "reference"},
            ),
        )
    with pytest.raises(ValidationError, match="仅传尾帧"):
        prepare(
            KLING45_MODEL,
            _req(
                "仅尾帧",
                ordered_content=[_img_oc(url="https://cdn.example/b.png", role="last_frame")],
            ),
        )
    with pytest.raises(ValidationError, match="各最多 1 张"):
        prepare(
            KLING45_MODEL,
            _req(
                "双首帧",
                ordered_content=[
                    _img_oc(url="https://cdn.example/a.png", role="first_frame"),
                    _img_oc(url="https://cdn.example/b.png", role="first_frame"),
                ],
            ),
        )
    with pytest.raises(ValidationError, match="参考视频"):
        prepare(
            KLING45_MODEL,
            _req(
                "带视频",
                ordered_content=[
                    ContentItem(
                        type=ContentItemType.VIDEO,
                        media=MediaRef(kind=MediaKind.VIDEO, url="https://cdn.example/v.mp4"),
                    )
                ],
            ),
        )
    with pytest.raises(ValidationError, match="必须填写提示词"):
        prepare(KLING45_MODEL, _req("", images=[_PNG], params={"frame_mode": "reference"}))


def test_kling45_parse_error_supports_msg_fallback() -> None:
    from RH_ComfyUI.core import ChannelError
    from RH_ComfyUI.utils.backends.kling.parse import raise_if_error

    with pytest.raises(ChannelError, match="参数不合法") as exc_info:
        raise_if_error(200, {"code": 1201, "msg": "参数不合法"}, stage="create")
    assert exc_info.value.user_message == "参数不合法"


def test_kling45_draft_flag_forces_480p_and_omits_wire_draft_field() -> None:
    model = Kling45PreviewVideo()
    req = _req("样片测试", resolution="1080p", duration=6, params={"draft": True})
    model.validate(req)
    assert req.resolution == "480p"
    assert req.params["resolution"] == "480p"
    assert model.estimate_cost(req) == 240
    sub = prepare(KLING45_MODEL, req)
    assert sub.is_draft is True
    assert _obj(sub.body["settings"])["resolution"] == "480p"
    assert "draft" not in sub.body


def test_kling45_draft_to_video_payload_and_validation() -> None:
    model = Kling45PreviewVideo()
    ok = _req(
        "",
        resolution="480p",
        duration=6,
        channel="kling",
        watermark=True,
        params={"draft_task_id": "959936926239691806"},
    )
    model.validate(ok)
    assert ok.resolution == "1080p"
    assert ok.params["resolution"] == "1080p"
    assert model.estimate_cost(ok) == 900

    sub = prepare(KLING45_MODEL, ok)
    assert sub.path == "/draft-to-video/kling-4.5-preview"
    assert sub.is_draft is False
    assert sub.body == {
        "draft_id": "959936926239691806",
        "settings": {"resolution": "1080p"},
        "options": {"watermark_info": {"enabled": True}},
    }

    # ordered_content 传 draft_task_item 同样生效
    ordered = _req(
        "",
        resolution="480p",
        duration=5,
        channel="kling",
        ordered_content=[draft_task_item("959936926239691806")],
    )
    model.validate(ordered)
    assert ordered.resolution == "1080p"
    assert ordered.params["draft_task_id"] == "959936926239691806"
    assert prepare(KLING45_MODEL, ordered).body["draft_id"] == "959936926239691806"

    # 拒绝复用字段与非法组合
    with pytest.raises(ValidationError, match="提示词"):
        model.validate(_req("不要再传", channel="kling", params={"draft_task_id": "959936926239691806"}))
    with pytest.raises(ValidationError, match="参考素材"):
        model.validate(_req("", images=[_PNG], channel="kling", params={"draft_task_id": "959936926239691806"}))
    with pytest.raises(ValidationError, match="宽高比"):
        model.validate(_req("", ratio="16:9", channel="kling", params={"draft_task_id": "959936926239691806"}))
    with pytest.raises(ValidationError, match="宽高比"):
        model.validate(_req("", channel="kling", params={"draft_task_id": "959936926239691806", "ratio": "9:16"}))
    with pytest.raises(ValidationError, match="prompt_mode"):
        model.validate(
            _req("", channel="kling", params={"draft_task_id": "959936926239691806", "prompt_mode": "precision"})
        )
    with pytest.raises(ValidationError, match="通道"):
        model.validate(_req("", params={"draft_task_id": "959936926239691806"}))
    with pytest.raises(ValidationError, match="样片和正片"):
        model.validate(_req("", channel="kling", params={"draft": True, "draft_task_id": "959936926239691806"}))
    with pytest.raises(ValidationError, match="无效"):
        model.validate(_req("", channel="kling", params={"draft_task_id": "bad id!"}))


def test_kling45_parse_and_api_extract_draft_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    payload: dict[str, object] = {
        "code": 0,
        "data": [
            {
                "id": "893605946402811985",
                "status": "succeeded",
                "outputs": [
                    {
                        "type": "video",
                        "id": "959936926239691806",
                        "url": "https://cdn.example/draft.mp4",
                        "duration": "6",
                        "expires_at": 1796781696000,
                    }
                ],
                "usage": {"input_duration": "0", "output_duration": "6"},
            }
        ],
    }
    polled = parse_poll(payload)
    assert polled.done is True and polled.failed is False
    assert polled.output_id == "959936926239691806"
    assert polled.expires_at == 1796781696000
    assert polled.output_duration == "6"

    cfg_data: dict[str, object] = {
        "Kling_Enable": True,
        "Kling_API_Key": "kling-key-123456",
        "Kling_Access_Key": "",
        "Kling_Secret_Key": "",
        "Kling_Endpoint": DEFAULT_ENDPOINT,
        "Kling_Max_Concurrency": "2",
        "Kling_Enabled_Models": list(KLING_MODEL_NAMES),
    }
    monkeypatch.setattr(config, "_cfg", lambda k: cfg_data[k])

    class _Resp:
        def __init__(self, data: dict[str, object]) -> None:
            self.status_code = 200
            self._data = data

        def json(self) -> dict[str, object]:
            return self._data

    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def request(self, method: str, url: str, **_kwargs: object) -> _Resp:
            if method == "POST":
                assert url == f"{DEFAULT_ENDPOINT}/text-to-video/kling-4.5-preview"
                return _Resp({"code": 0, "data": {"id": "893605946402811985", "status": "submitted"}})
            return _Resp(payload)

    async def _download(_url: str, **_kwargs: object) -> bytes:
        return b"draft-mp4"

    monkeypatch.setattr("RH_ComfyUI.utils.backends.kling.api.RetryingAsyncClient", _Client)
    monkeypatch.setattr("RH_ComfyUI.utils.backends.kling.api.download_with_network_retry", _download)

    sub = prepare(KLING45_MODEL, _req("样片", duration=6, params={"draft": True}))
    out: NodeOutput = asyncio.run(KlingAPI().run(sub, model_name=KLING45_MODEL))
    assert out.metadata["vendor_task_id"] == "v:893605946402811985"
    assert out.metadata["output_id"] == "959936926239691806"
    assert out.metadata["draft_id"] == "959936926239691806"
    assert out.metadata["draft_expires_at"] == 1796781696000
    assert out.raw["output_id"] == "959936926239691806"
    assert out.usage["output_duration"] == "6"

    # settle_cost 按 output_duration 实扣
    model = Kling45PreviewVideo()
    assert (
        model.settle_cost(_req("", channel="kling", params={"draft_task_id": "959936926239691806"}), out.usage) == 900
    )
    assert model.settle_cost(_req("样片", params={"draft": True}), out.usage) == 240
    assert model.settle_cost(_req("样片"), {}) is None


def test_kling45_resolve_and_prepare_final_checks_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    future_ms = int((now + timedelta(days=10)).timestamp() * 1000)
    expired_ms = int((now - timedelta(hours=1)).timestamp() * 1000)
    origin_ok = KlingDraftOrigin(
        channel="kling",
        status="ok",
        created_at=now - timedelta(hours=1),
        duration_seconds=5,
        output_duration=6,
        resolution="480p",
        user_id="u1",
        draft_output_id="959936926239691806",
        draft_expires_at=future_ms,
    )

    async def _find_ok(_raw_id: str) -> KlingDraftOrigin | None:
        return origin_ok

    monkeypatch.setattr(RHComfyuiTaskRecord, "find_kling_draft_origin", classmethod(lambda cls, rid: _find_ok(rid)))

    # 传任务号也能还原出真实 outputs[].id 并钉扎通道与时长
    req = _req(
        "",
        resolution="480p",
        duration=5,
        ordered_content=[draft_task_item("v:893605946402811985")],
    )
    asyncio.run(prepare_kling45_final_request(req, user_id="u1"))
    assert req.channel == "kling"
    assert req.resolution == "1080p"
    assert req.duration == 6
    assert req.params["draft_task_id"] == "959936926239691806"
    assert req.ordered_content[0].type == ContentItemType.DRAFT_TASK
    assert req.ordered_content[0].draft_task_id == "959936926239691806"

    # 通道不符拒绝
    with pytest.raises(ValidationError, match="通道"):
        asyncio.run(resolve_kling45_final("959936926239691806", channel="other_kling", user_id="u1"))
    # 他人任务拒绝
    with pytest.raises(ValidationError, match="所属用户"):
        asyncio.run(resolve_kling45_final("959936926239691806", user_id="u2"))

    # 非 480p 拒绝
    not_480 = origin_ok._replace(resolution="1080p")
    monkeypatch.setattr(
        RHComfyuiTaskRecord,
        "find_kling_draft_origin",
        classmethod(lambda cls, rid: asyncio.sleep(0, result=not_480)),
    )
    with pytest.raises(ValidationError, match="480p"):
        asyncio.run(resolve_kling45_final("959936926239691806", user_id="u1"))

    # expires_at 已过期拒绝
    expired = origin_ok._replace(draft_expires_at=expired_ms)
    monkeypatch.setattr(
        RHComfyuiTaskRecord,
        "find_kling_draft_origin",
        classmethod(lambda cls, rid: asyncio.sleep(0, result=expired)),
    )
    with pytest.raises(ValidationError, match="过期"):
        asyncio.run(resolve_kling45_final("959936926239691806", user_id="u1"))

    # 无 expires_at 且超过 14 天拒绝
    old_origin = origin_ok._replace(draft_expires_at=None, created_at=now - timedelta(days=15))
    monkeypatch.setattr(
        RHComfyuiTaskRecord,
        "find_kling_draft_origin",
        classmethod(lambda cls, rid: asyncio.sleep(0, result=old_origin)),
    )
    with pytest.raises(ValidationError, match="14 天"):
        asyncio.run(resolve_kling45_final("959936926239691806", user_id="u1"))

    # 缺少 output_id 拒绝
    no_oid = origin_ok._replace(draft_output_id="")
    monkeypatch.setattr(
        RHComfyuiTaskRecord,
        "find_kling_draft_origin",
        classmethod(lambda cls, rid: asyncio.sleep(0, result=no_oid)),
    )
    with pytest.raises(ValidationError, match="draft_id"):
        asyncio.run(resolve_kling45_final("v:893605946402811985", user_id="u1"))


def test_kling45_round_helpers_and_submit_api() -> None:
    from RH_ComfyUI.api import submit_kling45_final

    assert split_kling45_round(KLING45_MODEL, "女孩抱着狐狸") == ("normal", "女孩抱着狐狸")
    assert split_kling45_round(KLING45_MODEL, "draft 女孩抱着狐狸") == ("draft", "女孩抱着狐狸")
    assert split_kling45_round(KLING45_MODEL, "样片 女孩抱着狐狸") == ("draft", "女孩抱着狐狸")
    assert split_kling45_round(KLING45_MODEL, "final 959936926239691806") == ("final", "959936926239691806")
    assert split_kling45_round(KLING45_MODEL, "正片 v:893605946402811985") == ("final", "v:893605946402811985")
    assert split_kling45_round(KLING45_MODEL, "正片要电影感") == ("normal", "正片要电影感")
    assert split_kling45_round("kling-4.0", "draft 猫") == ("normal", "draft 猫")

    user_msg = kling45_draft_user_text("959936926239691806")
    assert "kling-4.5-preview final 959936926239691806" in user_msg

    ai_draft = kling45_ai_success_text(
        model_used="Kling 4.5 Preview",
        params={"draft": True},
        draft_id="959936926239691806",
        vendor_task_id="v:893605946402811985",
        channel="kling",
        is_draft_output=True,
    )
    assert "draft_id: 959936926239691806" in ai_draft
    assert "不要再调用生视频" in ai_draft
    assert "kling-4.5-preview final 959936926239691806" in ai_draft

    ai_final = kling45_ai_success_text(
        model_used="Kling 4.5 Preview",
        params={"draft_task_id": "959936926239691806"},
        draft_id="",
        vendor_task_id="v:final-1",
        channel="kling",
    )
    assert ai_final.startswith("正片已生成")

    with pytest.raises(ValidationError, match="样片 ID"):
        asyncio.run(submit_kling45_final("   "))
    with pytest.raises(ValidationError, match="无效"):
        asyncio.run(submit_kling45_final("bad id"))


def test_kling45_estimate_endpoint() -> None:
    from RH_ComfyUI.models import discover_builtin_models
    from RH_ComfyUI.rh_models.api import estimate_model_points
    from RH_ComfyUI.utils.backends import init_backends
    from RH_ComfyUI.core.routing.registry import model_registry

    init_backends()
    discover_builtin_models()
    try:
        r_draft = asyncio.run(estimate_model_points(KLING45_MODEL, resolution="480p", duration=6))
        r_final = asyncio.run(estimate_model_points(KLING45_MODEL, resolution="1080p", duration=6))
        assert r_draft["point_cost"] == 240
        assert r_final["point_cost"] == 900
        assert r_draft["point_range"] == {"min": 120, "max": 6750}
    finally:
        model_registry.clear()


def test_find_kling_draft_origin_against_real_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    """实测 SQLite 建表 + 落库 + find_kling_draft_origin 与 resolve_kling45_final 端到端反查。"""
    import json

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from gsuid_core.utils.database import base_models

    async def _go() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(RHComfyuiTaskRecord.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr(base_models, "async_maker", maker)
        monkeypatch.setattr(base_models, "read_async_maker", maker, raising=False)

        now = datetime.now(timezone.utc)
        expires_ms = int((now + timedelta(days=14)).timestamp() * 1000)
        async with maker() as session:
            session.add(
                RHComfyuiTaskRecord(
                    user_id="user-42",
                    task_type="video",
                    task_name="kling-4.5-preview",
                    backend="kling",
                    backend_provider="kling",
                    resolution="480p",
                    duration_seconds=5,
                    status="ok",
                    created_at=now,
                    extra_params_json=json.dumps(
                        {"vendor_task_id": "v:893605946402811985", "vendor_channel": "kling", "draft": True}
                    ),
                    raw_response_json=json.dumps(
                        {
                            "task_id": "893605946402811985",
                            "output_id": "959936926239691806",
                            "draft_expires_at": expires_ms,
                            "output_duration": "6",
                        }
                    ),
                )
            )
            await session.commit()

        by_draft_id = await RHComfyuiTaskRecord.find_kling_draft_origin("959936926239691806")
        assert by_draft_id is not None
        assert by_draft_id.draft_output_id == "959936926239691806"
        assert by_draft_id.channel == "kling"
        assert by_draft_id.resolution == "480p"
        assert by_draft_id.output_duration == 6
        assert by_draft_id.draft_expires_at == expires_ms
        assert by_draft_id.user_id == "user-42"

        by_encoded = await RHComfyuiTaskRecord.find_kling_draft_origin("v:893605946402811985")
        assert by_encoded is not None and by_encoded.draft_output_id == "959936926239691806"

        by_bare = await RHComfyuiTaskRecord.find_kling_draft_origin("893605946402811985")
        assert by_bare is not None and by_bare.draft_output_id == "959936926239691806"

        # 前缀碰撞不能误命中
        assert await RHComfyuiTaskRecord.find_kling_draft_origin("959936") is None

        # 端到端 resolve_kling45_final（传任务号还原真实 draft_id、钉扎通道与 6s 时长）
        planned = await resolve_kling45_final("v:893605946402811985", user_id="user-42")
        assert planned.draft_id == "959936926239691806"
        assert planned.channel == "kling"
        assert planned.duration == 6

        await engine.dispose()

    asyncio.run(_go())


def _real_png(w: int, h: int) -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (w, h), (40, 80, 120)).save(buf, format="PNG")
    return buf.getvalue()


def _image_size(data: bytes) -> tuple[int, int]:
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(data)) as img:
        return img.size


def test_kling_video_prepare_request_upscales_and_pads_reference_images() -> None:
    from RH_ComfyUI.models.video.kling import Kling40Video

    async def _go() -> None:
        model45 = Kling45PreviewVideo()
        model40 = Kling40Video()

        # 1) 宽或高 < 300px：自动等比放大到宽高均 ≥ 300px
        out_small = await model45.prepare_request(_req(images=[_real_png(150, 200), _real_png(480, 200)]))
        w1, h1 = _image_size(out_small.images[0])
        w2, h2 = _image_size(out_small.images[1])
        assert w1 >= 300 and h1 >= 300
        assert w2 >= 300 and h2 >= 300

        # 2) 宽高比超出 2:5–5:2 (0.40–2.50)：自动补白边到合法范围且两维仍 ≥ 300px
        out_wide = await model45.prepare_request(_req(images=[_real_png(1200, 300)]))
        ww, wh = _image_size(out_wide.images[0])
        assert ww >= 300 and wh >= 300
        assert 0.40 <= (ww / wh) <= 2.50

        out_tall = await model40.prepare_request(_req(images=[_real_png(100, 400)]))
        tw, th = _image_size(out_tall.images[0])
        assert tw >= 300 and th >= 300
        assert 0.40 <= (tw / th) <= 2.50

        # 3) 合法图片：尺寸不变
        out_ok = await model45.prepare_request(_req(images=[_real_png(640, 360)]))
        assert _image_size(out_ok.images[0]) == (640, 360)

        # 4) ordered_content 里的参考图同样自动放大/补白边
        out_oc = await model45.prepare_request(
            _req(
                "多图参考",
                ordered_content=[
                    _img_oc(data=_real_png(150, 200), role="reference"),
                    _img_oc(data=_real_png(1200, 300), role="reference"),
                ],
                params={"frame_mode": "reference"},
            )
        )
        m1 = out_oc.ordered_content[0].media
        m2 = out_oc.ordered_content[1].media
        assert m1 is not None and m1.data is not None
        assert m2 is not None and m2.data is not None
        ow1, oh1 = _image_size(m1.data)
        ow2, oh2 = _image_size(m2.data)
        assert ow1 >= 300 and oh1 >= 300
        assert ow2 >= 300 and oh2 >= 300 and 0.40 <= (ow2 / oh2) <= 2.50

    asyncio.run(_go())


def test_kling45_ordered_keyframes_reorder_and_fill() -> None:
    # OC 反序 [last_frame(b), first_frame(a)] → 按角色归位,首尾帧模式不传纵横比
    sub = prepare(
        KLING45_MODEL,
        _req(
            "从 a 过渡到 b",
            ordered_content=[
                _img_oc(url="https://cdn.example/b.png", role="last_frame"),
                _img_oc(url="https://cdn.example/a.png", role="first_frame"),
            ],
        ),
    )
    assert sub.path == "/image-to-video/kling-4.5-preview"
    assert "aspect_ratio" not in _obj(sub.body["settings"])
    contents = _items(sub.body["contents"])
    assert [c["type"] for c in contents] == ["prompt", "first_frame", "last_frame"]
    assert contents[1]["url"] == "https://cdn.example/a.png"
    assert contents[2]["url"] == "https://cdn.example/b.png"

    # OC [first_frame(a), 无角色(b)] → b 补到尾帧
    sub_fill = prepare(
        KLING45_MODEL,
        _req(
            "补位",
            ordered_content=[
                _img_oc(url="https://cdn.example/a.png", role="first_frame"),
                _img_oc(url="https://cdn.example/b.png"),
            ],
        ),
    )
    c_fill = _items(sub_fill.body["contents"])
    assert [c["type"] for c in c_fill] == ["prompt", "first_frame", "last_frame"]
    assert c_fill[2]["url"] == "https://cdn.example/b.png"

    # auto + 关键帧角色 + 3 张 → 首尾帧上限报错,不静默滑入多图参考
    with pytest.raises(ValidationError, match="首尾帧模式最多 2 张"):
        prepare(
            KLING45_MODEL,
            _req(
                "三张",
                ordered_content=[
                    _img_oc(url="https://cdn.example/a.png", role="first_frame"),
                    _img_oc(url="https://cdn.example/b.png", role="last_frame"),
                    _img_oc(url="https://cdn.example/c.png"),
                ],
            ),
        )

    # 扁平 images 2 张 + frame_mode auto:顺序不变(首图首帧、次图尾帧)
    flat = prepare(KLING45_MODEL, _req("扁平", images=[_PNG, _PNG], params={"frame_mode": "auto"}))
    c_flat = _items(flat.body["contents"])
    assert [c["type"] for c in c_flat] == ["prompt", "first_frame", "last_frame"]
    assert c_flat[1]["id"] == "image_1" and c_flat[2]["id"] == "image_2"

    # 反序 + 用户提示词带 [@参考图片N]:mentions 跟着线上 id 重排(b 是 OC#1,a 是 OC#2)
    sub_m = prepare(
        KLING45_MODEL,
        _req(
            "从 [@参考图片2] 过渡到 [@参考图片1]",
            ordered_content=[
                _img_oc(url="https://cdn.example/b.png", role="last_frame"),
                _img_oc(url="https://cdn.example/a.png", role="first_frame"),
            ],
        ),
    )
    c_m = _items(sub_m.body["contents"])
    assert c_m[0]["text"] == "从 @image_1 过渡到 @image_2"
    assert sub_m.prompt == "从 @image_1 过渡到 @image_2"
    assert c_m[1]["url"] == "https://cdn.example/a.png"
    assert c_m[2]["url"] == "https://cdn.example/b.png"

    # 空 prompt + OC 文本段(labeled prompt 路径)反序:mentions 同样跟着换
    sub_l = prepare(
        KLING45_MODEL,
        _req(
            "",
            ordered_content=[
                text_item("从"),
                _img_oc(url="https://cdn.example/b.png", role="last_frame"),
                text_item("过渡到"),
                _img_oc(url="https://cdn.example/a.png", role="first_frame"),
            ],
        ),
    )
    c_l = _items(sub_l.body["contents"])
    assert c_l[0]["text"] == "从 @image_2 过渡到 @image_1 "
    assert c_l[1]["url"] == "https://cdn.example/a.png"
    assert c_l[2]["url"] == "https://cdn.example/b.png"

    # 顺序本就一致:prompt 原样不动
    sub_same = prepare(
        KLING45_MODEL,
        _req(
            "从 [@参考图片1] 过渡到 [@参考图片2]",
            ordered_content=[
                _img_oc(url="https://cdn.example/a.png", role="first_frame"),
                _img_oc(url="https://cdn.example/b.png", role="last_frame"),
            ],
        ),
    )
    assert _items(sub_same.body["contents"])[0]["text"] == "从 @image_1 过渡到 @image_2"

    # 不在映射里的编号(如 @image_12)原样保留,哪怕发生交换
    sub_keep = prepare(
        KLING45_MODEL,
        _req(
            "参考 @image_12 从 [@参考图片2] 起",
            ordered_content=[
                _img_oc(url="https://cdn.example/b.png", role="last_frame"),
                _img_oc(url="https://cdn.example/a.png", role="first_frame"),
            ],
        ),
    )
    assert _items(sub_keep.body["contents"])[0]["text"] == "参考 @image_12 从 @image_1 起"


def test_kling45_oc_url_scheme_and_flat_shadowing() -> None:
    # 非 http(s)/data 的 URL 方案拒绝
    with pytest.raises(ValidationError, match="只接受图片数据或可访问的 http"):
        prepare(
            KLING45_MODEL,
            _req(
                "asset",
                ordered_content=[_img_oc(url="asset://abc", role="reference")],
                params={"frame_mode": "reference"},
            ),
        )

    # OC 有图时扁平 images 被忽略:wire 只有 OC 的 2 张 refer_image
    sub = prepare(
        KLING45_MODEL,
        _req(
            "双写",
            images=[_PNG, _PNG, _PNG],
            ordered_content=[
                _img_oc(url="https://cdn.example/a.png", role="reference"),
                _img_oc(url="https://cdn.example/b.png", role="reference"),
            ],
        ),
    )
    contents = _items(sub.body["contents"])
    assert [c["type"] for c in contents] == ["prompt", "refer_image", "refer_image"]


def test_kling45_parse_error_msg_fallback_after_empty_message() -> None:
    from RH_ComfyUI.core import ChannelError
    from RH_ComfyUI.utils.backends.kling.parse import raise_if_error

    with pytest.raises(ChannelError, match="boom"):
        raise_if_error(200, {"code": 1201, "message": "", "msg": "boom"}, stage="create")
