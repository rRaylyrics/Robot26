"""平台自带 MCP 端点（platform/agent_mcp.py，`/mcp` on the platform port）的契约测试。

这里冻结三件事：

1. **协议面**：initialize / notifications(202) / tools/list / tools/call / ping /
   未知方法；
2. **工具面**：与 stdio 适配器同源（`platform_mcp.CORE_TOOL_SPECS`），不复制 schema；
3. **图片面**：一次调用返回 **N 张图就是 N 个 image 块**，N 由相机路数决定，
   不做拼图；像素不进 JSON（base64 必须被剥离）。
"""
from __future__ import annotations

import base64
import io
import json
import pathlib
import sys

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import agent_mcp  # noqa: E402
import platform_mcp  # noqa: E402


def _jpeg() -> str:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (32, 24), (10, 40, 10)).save(buffer, format="JPEG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _frames_payload(cameras: int) -> dict:
    images = [
        {"stream_id": f"camera_{index}", "media_type": "image/jpeg",
         "frame_id": f"f-{index}", "timestamp_unix_ms": 1000 + index,
         "byte_length": 200, "base64": _jpeg()}
        for index in range(cameras)
    ]
    return {"ok": True, "sections": {"frames": {"frames": {
        "images": images, "cache": {"stale": False}, "error": "",
    }, "status": {"busy": False}}}}


@pytest.fixture()
def fake_core(monkeypatch):
    """Replace the core tool set with one fake tool; no loopback HTTP in unit tests."""
    seen: list[dict] = []

    def fake_read(**kwargs):
        seen.append(kwargs)
        return _frames_payload(int(kwargs.get("cameras") or 3))

    monkeypatch.setattr(platform_mcp, "CORE_TOOL_SPECS", (
        {"fn": fake_read, "name": "platform_read",
         "schema": {"type": "object", "properties": {}}},
    ))
    monkeypatch.setattr(agent_mcp, "_rap_tools", lambda client, actor="": [])
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": None)
    return seen


def test_initialize_negotiates_supported_protocol(fake_core):
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "1"}}})
    assert status == 200
    result = response["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"]["tools"]["listChanged"] is False
    assert result["serverInfo"]["name"] == "xr-cerebellum"
    assert result["instructions"]


def test_unknown_protocol_falls_back_to_server_version(fake_core):
    response, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                                 "params": {"protocolVersion": "1999-01-01"}})
    assert response["result"]["protocolVersion"] == agent_mcp.PROTOCOL_VERSION


def test_notifications_get_202_without_body(fake_core):
    response, status = agent_mcp.rpc({"jsonrpc": "2.0",
                                      "method": "notifications/initialized"})
    assert response is None and status == 202


def test_tools_list_matches_the_compact_wire_spec(fake_core):
    response, status = agent_mcp.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert status == 200
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}
    # Exactly the five canonical wire names; the old fine-grained names stay
    # callable aliases but are not advertised alongside them.
    assert set(tools) == {"platform", "motion", "look", "rap", "pipeline"}
    assert set(tools["platform"]["inputSchema"]["properties"]["op"]["enum"]) == {
        "snapshot", "run_context", "read", "write", "control", "cards",
        "attachment", "recording_start", "recording_stop", "recording_status"}
    assert tools["motion"]["inputSchema"]["properties"]["op"]["enum"] == ["run", "action"]
    assert tools["platform"]["inputSchema"]["required"] == ["op"]
    # 2026-10-27：旧的 xr.* 默认下线（CEREBELLUM_MCP_LEGACY_TOOLS=1 可临时恢复）
    assert not any(name.startswith("xr.") for name in tools)


def test_tools_call_returns_one_image_block_per_camera(fake_core):
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "platform_read",
                   "arguments": {"sections": "frames", "include_frames": "inline"}}})
    assert status == 200
    blocks = response["result"]["content"]
    images = [block for block in blocks if block["type"] == "image"]
    texts = [block for block in blocks if block["type"] == "text"]
    assert len(images) == 3, "3 路相机 → 3 个 image 块"
    assert all(block["mimeType"] == "image/jpeg" for block in images)
    assert len(texts) == 1
    meta = json.loads(texts[0]["text"])
    frames = meta["sections"]["frames"]["frames"]["images"]
    assert [frame["stream_id"] for frame in frames] == [
        "camera_0", "camera_1", "camera_2"]
    assert all("base64" not in frame for frame in frames)


def test_five_cameras_produce_five_images(fake_core):
    """相机路数不写死：5 路就 5 个图片块（这是「不做拼图」的回归点）。"""
    response, _ = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "platform_read", "arguments": {"cameras": 5}}})
    images = [block for block in response["result"]["content"] if block["type"] == "image"]
    assert len(images) == 5


def test_unknown_tool_is_an_mcp_error_not_a_crash(fake_core):
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "nope", "arguments": {}}})
    assert status == 200
    assert response["result"]["isError"] is True
    text = response["result"]["content"][0]["text"]
    assert "未知工具" in text or "unknown_tool" in text
    assert "platform/motion/look/rap/pipeline" in text


def test_unknown_method_is_json_rpc_method_not_found(fake_core):
    response, status = agent_mcp.rpc({"jsonrpc": "2.0", "id": 7, "method": "nope"})
    assert status == 200
    assert response["error"]["code"] == -32601


def test_ping_and_resources_list(fake_core):
    ping, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 8, "method": "ping"})
    assert ping["result"] == {}
    resources, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 9, "method": "resources/list"})
    assert resources["result"]["resources"] == []


def test_concurrent_http_calls_keep_actor_origin_and_stdio_default(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    barrier=threading.Barrier(2)
    original=object()
    monkeypatch.setattr(platform_mcp,'_DEFAULT_CLIENT',original)
    def observe():
        barrier.wait(timeout=2)
        client=platform_mcp._client()
        return {'ok':True,'actor':client.actor,'origin':client.base_url}
    monkeypatch.setattr(platform_mcp,'CORE_TOOL_SPECS',({'name':'identity','fn':observe},))
    def call(actor,port):
        response,status=agent_mcp.rpc({'jsonrpc':'2.0','id':port,'method':'tools/call',
            'params':{'name':'identity','arguments':{}}},actor=actor,base_url=f'http://127.0.0.1:{port}')
        assert status==200
        return json.loads(response['result']['content'][0]['text'])
    with ThreadPoolExecutor(2) as pool:
        first=pool.submit(call,'operator',5011)
        second=pool.submit(call,'agent',5012)
        assert first.result()=={'ok':True,'actor':'operator','origin':'http://127.0.0.1:5011'}
        assert second.result()=={'ok':True,'actor':'agent','origin':'http://127.0.0.1:5012'}
    assert platform_mcp._client() is original
    assert agent_mcp._REQUEST_ORIGIN.get() is None
