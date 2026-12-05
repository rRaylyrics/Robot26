"""Live MCP surface: the arguments a host actually sends must be accepted.

`build_mcp` regressions used to slip through the in-process tests because the
core tools were called directly with Python keyword arguments. Real MCP hosts
send a JSON `arguments` object, which FastMCP expands into kwargs of the
registered function - a wrapper taking `**kwargs` then raises "Field required".
These tests drive the FastMCP server itself (tools/list and tools/call) so that
mismatch can never come back.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import platform_mcp  # noqa: E402

CORE_TOOLS = ("platform", "motion", "look", "rap", "pipeline")


class _FakeClient(platform_mcp.ControlPlaneClient):
    """Records every call instead of touching HTTP."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = []

    def read(self, params, **kwargs):
        self.calls.append(("read", dict(params), kwargs))
        return {"ok": True, "sections": {}}

    def write(self, body, **kwargs):
        self.calls.append(("write", dict(body), kwargs))
        return {"ok": True, "changed": []}

    def call(self, domain, operation="get", payload=None, **kwargs):
        self.calls.append(("call", {"domain": domain, "operation": operation,
                                    "payload": dict(payload or {})}, kwargs))
        return {"ok": True, "domain": domain, "operation": operation}

    def motion_run(self, body, **kwargs):
        self.calls.append(("motion_run", dict(body), kwargs))
        return {"ok": True, "mode": body.get("mode")}

    def queue_run(self, request, **kwargs):
        self.calls.append(("queue_run", dict(request), kwargs))
        return {"ok": True, "accepted": False, "preview": True}

    def motion_action(self, action, params=None, **kwargs):
        self.calls.append(("motion_action", {"action": action,
                                            "params": dict(params or {})}, kwargs))
        return {"ok": True, "action": action}

    def rap(self, op, params, **kwargs):
        self.calls.append(("rap", {"op": op, "params": dict(params or {})}, kwargs))
        if op in {"dynamic_tools", "profiles"}:
            return {"ok": True, "tools": []}
        return {"ok": True, "op": op}

    def look(self, params, **kwargs):
        self.calls.append(("look", dict(params), kwargs))
        return {"ok": True, "sections": {"frames": {"what": "current"}}}

    def cards(self, **kwargs):
        self.calls.append(("cards", dict(kwargs), {}))
        return {"ok": True, "op": kwargs.get("op", "list")}

    def pipeline(self, steps, **kwargs):
        self.calls.append(("pipeline", {"steps": list(steps or [])}, kwargs))
        return {"ok": True, "steps_total": len(steps or [])}

    def attachment(self, ref, **kwargs):
        self.calls.append(("attachment", {"ref": ref}, kwargs))
        return {"ok": True, "ref": ref}


def _server(client):
    return platform_mcp.build_mcp(client, rap_tools=False)


def _call(mcp, name, arguments):
    result = asyncio.run(mcp.call_tool(name, arguments))
    text = result[0].text if isinstance(result, (list, tuple)) else getattr(result, "text", "")
    if not text:
        text = str(result)
    return json.loads(text)


def test_tools_list_publishes_typed_arguments():
    mcp = _server(_FakeClient("http://127.0.0.1:5006"))
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert tuple(tools) == CORE_TOOLS
    assert tools["platform"].inputSchema["required"] == ["op"]
    assert tools["motion"].inputSchema["required"] == ["op"]
    assert set(tools["platform"].inputSchema["properties"]["op"]["enum"]) == {
        "snapshot", "run_context", "read", "write", "control", "cards", "attachment",
        "recording_start", "recording_stop", "recording_status"}
    assert tools["motion"].inputSchema["properties"]["op"]["enum"] == ["run", "action"]
    # 参数以 JSON arguments 对象下发时必须被展开成关键字参数。
    for name in CORE_TOOLS:
        assert "kwargs" not in tools[name].inputSchema.get("properties", {}), name


def test_every_tool_publishes_a_usable_description():
    """描述是模型选工具的唯一依据：空 description 等于让模型盲猜。"""
    mcp = _server(_FakeClient("http://127.0.0.1:5006"))
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    for name, tool in tools.items():
        assert (tool.description or "").strip(), name
        assert len(tool.description) > 40, name


def test_tool_calls_accept_json_arguments_like_a_real_host():
    client = _FakeClient("http://127.0.0.1:5006")
    mcp = _server(client)
    assert _call(mcp, "platform", {"op": "read",
        "params": {"sections": "overview"}})["ok"] is True
    assert _call(mcp, "platform", {"op": "write", "params": {
        "changes": [{"path": "settings.cycles", "value": 3}]}})["ok"] is True
    assert _call(mcp, "platform", {"op": "control", "params": {
        "domain": "policy", "operation": "get"}})["ok"] is True
    assert _call(mcp, "motion", {"op": "run", "params": {
        "mode": "queue", "plan": ["pick"]}})["preview"] is True
    assert _call(mcp, "motion", {"op": "run", "params": {
        "mode": "infer", "instruction": "pick", "execute": False}})["mode"] == "infer"
    assert _call(mcp, "motion", {"op": "action", "params": {
        "action": "stop"}})["ok"] is True
    assert _call(mcp, "rap", {"op": "profiles"})["ok"] is True
    assert _call(mcp, "look", {"what": "current"})["ok"] is True
    assert _call(mcp, "pipeline", {"steps": [{"op": "look", "what": "current"}]})["ok"] is True
    assert _call(mcp, "platform", {"op": "attachment",
        "params": {"ref": "act:abc"}})["ok"] is True
    kinds = [entry[0] for entry in client.calls]
    # pipeline 内部会真的调用核心工具（走同一个 client），所以序列里会多一条 look
    expected = ["read", "write", "call", "queue_run", "motion_run", "motion_action",
                "rap", "look", "look", "attachment"]
    assert kinds == expected, kinds


def test_motion_run_forwards_plan_and_confirm_semantics():
    client = _FakeClient("http://127.0.0.1:5006")
    mcp = _server(client)
    _call(mcp, "motion", {"op": "run", "params": {
        "mode": "queue", "plan": ["a", "b"], "card_id": "tc-1", "wait_s": 0}})
    kind, body, kwargs = client.calls[-1]
    assert kind == "queue_run"
    assert body == {"instructions": ["a", "b"], "card_id": "tc-1"}
    assert kwargs["confirm"] is False


def test_observe_overrides_build_the_current_wire_contract():
    client = _FakeClient("http://127.0.0.1:5006")
    mcp = _server(client)
    _call(mcp, "motion", {"op": "run", "params": {
        "mode": "queue", "instruction": "observe",
        "run_mode": "watcher", "overrides": {"monitor": "mid_term"}}})
    kind, body, _kwargs = client.calls[-1]
    assert kind == "queue_run"
    assert body == {"instruction": "observe", "execution_scheme": "observe",
                    "monitor": "mid_term"}


def test_unknown_tool_argument_never_reaches_the_platform():
    """未知参数被宿主的参数模型吃掉，不会原样转发给平台。"""
    client = _FakeClient("http://127.0.0.1:5006")
    mcp = _server(client)
    asyncio.run(mcp.call_tool("platform", {"op": "write",
        "params": {"changes": []}, "nonsense": 1}))
    assert client.calls, "the valid part of the arguments must still run"
    kind, body, _kwargs = client.calls[0]
    assert kind == "write"
    assert "nonsense" not in json.dumps(body, ensure_ascii=False)


def _jpeg_b64(color=(10, 40, 10)):
    import base64
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, format="JPEG")
    return base64.b64encode(buffer.getvalue()).decode()


class _ImageClient(_FakeClient):
    """Answers with N per-camera image payloads (N configurable: no fixed views)."""

    def __init__(self, *args, cameras: int = 3, **kwargs):
        super().__init__(*args, **kwargs)
        self.cameras = cameras

    def read(self, params, **kwargs):
        if params.get("include_frames") != "inline":
            return {"ok": True, "sections": {}}
        images = [
            {"stream_id": f"camera_{index}", "frame_id": f"f-{index}",
             "media_type": "image/jpeg", "timestamp_unix_ms": 1000 + index,
             "byte_length": 321, "base64": _jpeg_b64((10 + index, 20, 30))}
            for index in range(self.cameras)
        ]
        frames = {"frames": [
            {key: value for key, value in image.items() if key != "base64"}
            for image in images], "images": images}
        return {"ok": True, "sections": {"frames": {
            "frames": frames, "status": {"busy": False, "task_id": None}}}}

    def attachment(self, ref, **kwargs):
        if kwargs.get("format") in {"jpeg", "jpg", "png"}:
            return {"ok": True, "status": 200, "bytes": 321,
                    "content_type": "image/jpeg", "base64": _jpeg_b64((40, 10, 10))}
        return {"ok": True, "ref": ref, "format": kwargs.get("format")}


def test_inline_frames_return_one_image_block_per_camera():
    """一次调用返回 N 张图：N=相机路数，不做拼图（未来加视角无需改协议）。"""
    client = _ImageClient("http://127.0.0.1:5006", cameras=4)
    mcp = _server(client)
    result = asyncio.run(mcp.call_tool("platform",
                                       {"op": "read", "params": {
                                        "sections": "frames",
                                        "include_frames": "inline"}}))
    images = [block for block in result if block.type == "image"]
    texts = [block for block in result if block.type == "text"]
    assert len(images) == 4, f"4 路相机就该有 4 个图片块，实际 {len(images)}"
    assert len(texts) == 1
    meta = json.loads(texts[0].text)
    frames = meta["sections"]["frames"]["frames"]["images"]
    assert len(frames) == 4
    assert all("base64" not in frame for frame in frames), \
        "像素已在图片块里，JSON 不再重复 base64"
    assert [frame["stream_id"] for frame in frames] == [f"camera_{i}" for i in range(4)]


def test_attachment_image_formats_return_native_image_blocks():
    mcp = _server(_ImageClient("http://127.0.0.1:5006"))
    result = asyncio.run(mcp.call_tool("platform",
                                       {"op": "attachment", "params": {
                                        "ref": "attachment://frame/camera_front/x",
                                        "format": "jpeg"}}))
    assert result[0].type == "image"
    assert json.loads(result[1].text)["content_type"] == "image/jpeg"


def test_attachment_non_image_formats_stay_json():
    mcp = _server(_ImageClient("http://127.0.0.1:5006"))
    result = asyncio.run(mcp.call_tool("platform", {
        "op": "attachment", "params": {"ref": "act:abc", "format": "meta"}}))
    assert [block.type for block in result] == ["text"]
    assert json.loads(result[0].text)["ref"] == "act:abc"


def test_frames_section_inline_is_n_images_and_tiny_json():
    client = _ImageClient("http://127.0.0.1:5006")
    mcp = _server(client)
    result = asyncio.run(mcp.call_tool("platform",
                                       {"op": "read", "params": {
                                        "sections": "frames",
                                        "include_frames": "inline"}}))
    images = [block for block in result if block.type == "image"]
    texts = [block for block in result if block.type == "text"]
    assert len(images) == 3 and len(texts) == 1
    meta = json.loads(texts[0].text)
    assert set(meta["sections"]) == {"frames"}
    assert len(texts[0].text) < 20_000


class _QueueClient(_FakeClient):
    """Fake /run acceptance replies (the platform returns these synchronously)."""

    def __init__(self, *args, payload: dict | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.payload = payload or {
            "ok": True, "accepted": True, "started": True, "task_id": "run-abc",
            "instruction": "把餐巾纸放到右侧", "run_mode": "joint",
            "execution_scheme": "model", "watcher_scheme": "human",
            "watcher_backend": "link",
        }
        self.reads = 0

    def queue_run(self, request, **kwargs):
        """Delegate to the real helper so its return contract is what we assert."""
        return platform_mcp._client_queue_run(self, request, **kwargs)

    def request(self, method, path, **kwargs):
        self.calls.append(("request", {"method": method, "path": path}, kwargs))
        return dict(self.payload)

    def read(self, params, **kwargs):
        self.reads += 1
        return {"ok": True, "sections": {"runtime": {"runtime": {"phase": "running"}}}}


def test_queue_confirm_returns_as_soon_as_started_without_waiting():
    """队列是自主执行：受理+启动确认就返回，不挂到终局、不做轮询。"""
    client = _QueueClient("http://127.0.0.1:5006")
    result = client.queue_run({"instructions": ["把餐巾纸放到右侧"]}, confirm=True)
    assert result["accepted"] is True and result["started"] is True
    assert result["task_id"] == "run-abc"
    assert result["effective"]["watcher_scheme"] == "human"
    assert result["effective"]["execution_scheme"] == "model"
    assert result["observe"]["mail"] and result["observe"]["events"]
    assert client.reads == 0, "默认不轮询（结果走邮件/事件流）"
    paths = [entry[1].get("path") for entry in client.calls]
    assert paths[0] == "/run"
    assert paths.count("/run") == 1, "发车只发一次"
    # 另一次 GET /mails 只为回执里的订阅提示（游标/订阅者），不是轮询终局。
    assert paths[1:] == ["/mails"], paths


def test_queue_reports_startup_failure_as_not_ok():
    client = _QueueClient("http://127.0.0.1:5006", payload={
        "ok": True, "accepted": True, "started": False, "task_id": "run-x",
        "error": "driver init failed"})
    result = client.queue_run({"instructions": ["x"]}, confirm=True)
    assert result["ok"] is False and result["started"] is False
    assert "driver init failed" in result["error"]


def test_queue_wait_s_is_opt_in_only():
    """显式 wait_s>0 才阻塞等终局（脚本用），并带上 terminal 结果。"""
    client = _QueueClient("http://127.0.0.1:5006")
    result = client.queue_run({"instructions": ["x"]}, confirm=True, wait_s=1)
    assert result["waited"] is True
    assert client.reads >= 1
    assert "terminal" in result


def test_queue_without_webhook_reports_cursor_subscription():
    """没有 webhook 订阅时，发车回执直接给出游标订阅位点（不用猜）。"""

    class _CursorClient(_QueueClient):
        def request(self, method, path, **kwargs):
            if path == "/mails":
                return {"ok": True, "cursor": 42, "subscribers": []}
            return super().request(method, path, **kwargs)

    result = _CursorClient("http://127.0.0.1:5006").queue_run(
        {"instructions": ["把餐巾纸放到右侧"]}, confirm=True)
    sub = result["subscription"]
    assert sub["mode"] == "cursor"
    assert sub["cursor"] == 42
    # Canonical compact wire, not the retired flat tool name.
    assert 'platform(op="read"' in sub["next"]
    assert "platform_read" not in sub["next"]
    # The canonical/legacy schema declares since as a string; quoting the
    # copied cursor is what makes the receipt hint directly reusable.
    assert '"since":"42"' in sub["next"] and '"task_id":"run-abc"' in sub["next"]


def test_queue_with_webhook_reports_push_subscription():
    """有订阅时回执报 webhook 模式，并保留 cursor 作为兜底补读。"""

    class _WebhookClient(_QueueClient):
        def request(self, method, path, **kwargs):
            if path == "/mails":
                return {"ok": True, "cursor": 7, "subscribers": [
                    {"id": "sub-1", "name": "harness", "enabled": True,
                     "events": ["task_result"]}]}
            return super().request(method, path, **kwargs)

    result = _WebhookClient("http://127.0.0.1:5006").queue_run(
        {"instructions": ["x"]}, confirm=True)
    sub = result["subscription"]
    assert sub["mode"] == "webhook"
    assert sub["subscribers"][0]["name"] == "harness"
    assert sub["cursor"] == 7 and "fallback" in sub
