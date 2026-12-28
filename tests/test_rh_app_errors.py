"""RunningHub AI 应用(rh_app)错误文案提取与异常保留单测(全离线)。"""

from __future__ import annotations

import pytest

from RH_ComfyUI.utils.core.request import TaskType, GenerationRequest
from RH_ComfyUI.utils.core.pipeline import NodeDef
from RH_ComfyUI.utils.backends.rh_app import api as rh_api, config as rh_cfg, executor as rh_exec


class _FakeItem:
    def __init__(self, data: object) -> None:
        self.data = data


class _FakeConfig:
    def __init__(self, mapping: dict[str, object]) -> None:
        self._m = mapping

    def get_config(self, key: str) -> _FakeItem:
        return _FakeItem(self._m[key] if key in self._m else "")


class _FakeResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._payload


class _FakeClient:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        return None

    async def post(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
        json: dict[str, object] | None = None,
    ) -> _FakeResponse:
        del url, headers, files, json
        return _FakeResponse(self._payload)


def test_format_rh_error_variants() -> None:
    assert rh_api.format_rh_error({"code": 1, "data": None, "msg": "API Key不存在"}) == "code=1 API Key不存在"
    assert rh_api.format_rh_error({"errorCode": "802", "errorMessage": "APIKEY_INVALID"}) == (
        "errorCode=802 APIKEY_INVALID"
    )
    assert rh_api.format_rh_error({"code": 412, "message": "TOKEN_INVALID"}) == "code=412 TOKEN_INVALID"
    assert rh_api.format_rh_error({"msg": "  bad input  "}) == "bad input"
    assert rh_api.format_rh_error({"code": 1, "data": None}) == "code=1 {'code': 1, 'data': None}"
    assert rh_api.format_rh_error({"detail": "x"}) == "未知错误: {'detail': 'x'}"
    assert rh_api.format_rh_error({}) == "未知错误"


@pytest.mark.asyncio
async def test_upload_file_preserves_msg_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rh_api, "SERVICE_CONFIG", _FakeConfig({"RH_apikey": "test-key", "RH_BaseURL": ""}))
    monkeypatch.setattr(
        rh_api,
        "RetryingAsyncClient",
        lambda timeout=60, follow_redirects=True: _FakeClient({"code": 1, "data": None, "msg": "API Key不存在"}),
    )

    client = rh_api.RHAppAPI()
    with pytest.raises(RuntimeError, match=r"\[RHApp\] 文件上传失败: code=1 API Key不存在"):
        await client.upload_file(b"RIFFdata", filename="input.wav")


@pytest.mark.asyncio
async def test_upload_file_handles_non_dict_and_null_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rh_api, "SERVICE_CONFIG", _FakeConfig({"RH_apikey": "test-key", "RH_BaseURL": ""}))
    client = rh_api.RHAppAPI()

    monkeypatch.setattr(
        rh_api,
        "RetryingAsyncClient",
        lambda timeout=60, follow_redirects=True: _FakeClient(["unexpected"]),
    )
    with pytest.raises(RuntimeError, match=r"\[RHApp\] 文件上传返回异常: \['unexpected'\]"):
        await client.upload_file(b"RIFFdata", filename="input.wav")

    monkeypatch.setattr(
        rh_api,
        "RetryingAsyncClient",
        lambda timeout=60, follow_redirects=True: _FakeClient({"code": 0, "data": None}),
    )
    with pytest.raises(RuntimeError, match=r"\[RHApp\] 文件上传返回异常: \{'code': 0, 'data': None\}"):
        await client.upload_file(b"RIFFdata", filename="input.wav")


@pytest.mark.asyncio
async def test_execute_submit_failure_preserves_msg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rh_cfg, "is_rh_app_enabled", lambda name="", webapp_id="": True)
    adapter = rh_exec.RHAppAdapter()

    async def _fake_submit(
        webapp_id: str,
        node_info_list: list[dict[str, object]],
    ) -> dict[str, object]:
        del webapp_id, node_info_list
        return {"code": 1, "data": None, "msg": "API Key不存在"}

    monkeypatch.setattr(adapter.api, "submit_task", _fake_submit)
    node = NodeDef(
        name="IndexTTS2.5",
        display_name="IndexTTS2.5",
        task_type=TaskType.SPEECH,
        backend="rh_app",
        point_cost=1,
        workflow_file="2089692922081009666",
        mappings=[{"source": "prompt", "target": "1.text"}],
    )
    request = GenerationRequest(task_type=TaskType.SPEECH, model="IndexTTS2.5", prompt="你好")
    with pytest.raises(RuntimeError, match=r"\[RHApp\] 提交任务失败: code=1 API Key不存在"):
        await adapter.execute(request, node)


@pytest.mark.asyncio
async def test_wait_for_result_failed_uses_msg_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    client = rh_api.RHAppAPI()

    async def _fake_query(task_id: str) -> dict[str, object]:
        del task_id
        return {"status": "FAILED", "msg": "余额不足"}

    monkeypatch.setattr(client, "query_task", _fake_query)
    with pytest.raises(RuntimeError, match="余额不足"):
        await client.wait_for_result("task-1", timeout=5, poll_interval=1)
