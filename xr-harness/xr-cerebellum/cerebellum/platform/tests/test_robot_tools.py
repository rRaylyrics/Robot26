"""Platform HTTP/MCP -> upstream gateway -> gRPC, without a physical robot."""
import asyncio
from contextlib import contextmanager
import importlib.util
import io
import json
from pathlib import Path
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))
import robot_tools
bridge = robot_tools.bridge()
import agent_mcp
import agent_tool_profiles
import platform_mcp
import system1_tool_profiles
import control_plane
from routes.get_dispatch_mixin import GetDispatchMixin
from routes.post_dispatch_mixin import PostDispatchMixin

spec = importlib.util.spec_from_file_location("robot_mcp_fixture", bridge.ROOT / "tests/test_rap_mcp.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def install_manifest(monkeypatch, tmp_path, selection):
    reply = system1_tool_profiles.prepare(selection, base_url="http://127.0.0.1:5006")
    return reply["header_value"]


class ImageBackend(fixture.Backend):
    def Read(self, request, context):
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (32, 24), "red").save(buffer, format="PNG")
        for frame in super().Read(request, context):
            for sample in frame.samples:
                if sample.target.capability == "rgb":
                    sample.data = buffer.getvalue()
                    sample.encoding = "png"
            yield frame


@pytest.fixture
def connected(tmp_path, monkeypatch):
    backend = ImageBackend()
    monkeypatch.setenv("CEREBELLUM_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("CEREBELLUM_ROBOT_MCP_CONFIG", raising=False)
    connection = {"id": "test-robot", "motion_addr": f"127.0.0.1:{backend.port}", "selected": True}
    monkeypatch.setattr(bridge, "_selected_connection", lambda: connection)
    server = SimpleNamespace(_run_lock=threading.Lock(), _active={}, _teleop_state={})
    guards = []
    @contextmanager
    def guard(domains, **kwargs):
        guards.append((domains, kwargs))
        yield
    server._control_guarded = guard
    server._proxy_brain = lambda *a: False
    server._control_ws_relay = lambda *a: False
    server._xrh_ws_relay = lambda *a: False
    server._agent_mcp_rpc = agent_mcp.rpc
    monkeypatch.setitem(sys.modules, "server", server)
    monkeypatch.setitem(sys.modules, "trajectory_replay", SimpleNamespace(is_busy=lambda: False))
    yield backend, server, connection, guards
    for gateway in bridge._GATEWAYS.values():
        gateway.close()
    bridge._GATEWAYS.clear()
    bridge._FAILURES.clear()
    backend.close()


@pytest.fixture
def http_client(connected, monkeypatch):
    class Handler(GetDispatchMixin, PostDispatchMixin, BaseHTTPRequestHandler):
        def _get_api_v1(self, path, query):
            return False
        def do_POST(self):
            self._do_POST_unlocked()
        def _strip_api_prefix(self, path):
            return path
        def _send(self, status, value):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def log_message(self, *args):
            pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    client = platform_mcp.ControlPlaneClient(f"http://127.0.0.1:{http.server_port}", actor="agent")
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="":
        platform_mcp.ControlPlaneClient(client.base_url, actor=actor or "agent"))
    monkeypatch.setattr(agent_mcp, "_rap_tools", lambda *a: [])
    yield client
    http.shutdown()
    http.server_close()
    thread.join()


def structured(result):
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def test_robot_compact_receipt_preserves_contracts_images_and_original(tmp_path):
    from robot_mcp.model_receipt import project_receipt
    from mcp_result_view import ReceiptStore
    body = {'status': 'failed', 'error': 'no collision-free path',
            'last_action_reference': {'request_id': 'recover-me'},
            'recording': {'recording_id': 'video', 'status': 'saved', 'files': ['large/path']},
            'calibration': {'matrix': [1, 0, 1], 'sha256': 'contract-field'},
            'visual_feedback': {'frames': [{'camera': 'front', 'width': 480, 'native_width': 640,
                'native_to_display': [[.75, 0, 0]], 'sha256': 'unneeded'}]},
            'planning': {'reason': 'unreachable', 'search': {'verbose': [1]*100}}}
    image = {'type': 'image', 'data': 'exact-pixels', 'mimeType': 'image/jpeg'}
    original = {'content': [{'type': 'text', 'text': json.dumps(body)}, image], 'structuredContent': body}
    store = ReceiptStore(str(tmp_path))
    result = project_receipt('execute_action', original, store=store)
    compact = json.loads(result['content'][0]['text'])
    assert result['content'][1] is image and result['structuredContent'] is body
    assert compact['error'] == body['error'] and compact['last_action_reference'] == body['last_action_reference']
    assert compact['calibration'] == body['calibration']
    assert compact['visual_feedback']['frames'][0]['native_to_display'] == [[.75, 0, 0]]
    assert 'files' not in compact['recording'] and 'search' not in compact['planning']
    assert store.read(compact['full_receipt']) == original
    for name in ('robot_describe', 'robot_env_describe', 'robot_get_recording', 'unknown'):
        assert project_receipt(name, original, store=store) is original
    class Broken:
        def save(self, result): raise OSError('disk full')
    assert project_receipt('execute_action', original, store=Broken()) is original


def test_robot_compact_mode_uses_existing_platform_store(connected, http_client, monkeypatch, tmp_path):
    from mcp_result_view import ReceiptStore
    monkeypatch.setenv('CEREBELLUM_ROBOT_MODEL_RECEIPTS', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path/'receipts'))
    result = bridge.call('robot_get_obs', {})
    first = json.loads(result['content'][0]['text'])
    original = ReceiptStore(str(tmp_path/'receipts')).read(first['full_receipt'])
    assert result['content'][1:] == original['content'][1:]
    assert result.get('structuredContent') == original.get('structuredContent')
    assert not result.get('isError')


def test_task_tool_catalog_http_keeps_selection_and_backend_status(connected, http_client):
    selection = {'profile': 'custom', 'tools': ['robot:robot_get_obs', 'platform:look']}
    connected[1]._settings_snapshot = lambda: {'agent_tools': selection}
    data = http_client.get('/agent-tool-profiles')
    assert len(data['tools']) == 26
    assert data['selection']['profile'] == 'custom'
    assert {row['id'] for row in data['tools'] if row['selected']} == set(selection['tools'])
    assert data['missing'] == []
    assert all(row['source'] in {'robot', 'platform'} for row in data['tools'])


def test_prepare_route_returns_copyable_direct_mcp_connection(connected, http_client):
    connected[1]._settings_snapshot = lambda: {'agent_tools': {
        'profile': 'system1-robot-v1'}}
    reply = http_client.request("POST", "/agent-tool-presets/prepare", body={},
                                headers={"Origin": "https://workbench.example:8443"})
    assert reply['ok'] is True
    # The copied URL uses the exact public browser origin (HTTPS/reverse proxy),
    # never the loopback bind address.
    assert reply['mcp_url'] == 'https://workbench.example:8443/mcp'
    assert reply['connection']['url'] == 'https://workbench.example:8443/mcp'
    assert reply['header_name'] == 'X-Tool-Profile'
    assert reply['header_value'].startswith('system1-tools-')
    assert reply['connection']['headers'] == {
        'X-Tool-Profile': reply['header_value']}
    assert reply['tools']
    assert reply['tool_call_timeout_ms'] >= 630_000
    manifest = system1_tool_profiles.load_manifest(reply['header_value'])
    assert 'tool_call_timeout_ms' not in manifest
    # No header still means the ordinary ten-tool MCP surface.
    response, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert "execute_action" not in {t["name"] for t in response["result"]["tools"]}


def test_robot_timeout_tracks_backend_without_changing_tool_permissions(connected):
    from dataclasses import replace
    from robot_toolset_mcp.config import McpConfig
    config = McpConfig(sam3_address='', pose_address='', grasp_address='',
                       robot_address='', motion_timeout_s=4200)
    assert bridge._tool_call_timeout_ms(config) == 4_230_000
    with pytest.raises(ValueError, match='positive'):
        bridge._tool_call_timeout_ms(replace(config, motion_timeout_s=float('inf')))
    connection = system1_tool_profiles.prepare({'profile': 'system1-platform-v1'})
    assert connection['tool_call_timeout_ms'] is None


def test_prepare_route_uses_relative_mcp_without_public_origin(
        connected, http_client, monkeypatch):
    monkeypatch.delenv('CEREBELLUM_SELF_URL', raising=False)
    connected[1]._settings_snapshot = lambda: {'agent_tools': {
        'profile': 'system1-robot-v1'}}
    reply = http_client.request("POST", "/agent-tool-presets/prepare", body={})
    assert reply['mcp_url'] == '/mcp'
    assert reply['connection']['url'] == '/mcp'
    assert '127.0.0.1' not in json.dumps(reply)


def test_prepare_route_is_read_only_and_binds_explicit_ui_drafts(
        connected, http_client):
    saved = {'agent_tools': {'profile': 'system1-platform-v1'}, 'cycles': 7}
    connected[1]._settings_snapshot = lambda: saved
    first = http_client.request("POST", "/agent-tool-presets/prepare", body={
        "profile": "custom",
        "tools": ["robot:robot_get_state", "platform:platform_read"],
        "public_origin": "https://ui.example",
    })
    second = http_client.request("POST", "/agent-tool-presets/prepare", body={
        "profile": "custom",
        "tools": ["robot:robot_get_obs", "platform:look"],
        "public_origin": "https://ui.example",
    })
    assert first['mcp_url'] == second['mcp_url'] == 'https://ui.example/mcp'
    assert first['header_value'] != second['header_value']
    assert set(first['tools']) == {'robot_get_state', 'platform'}
    assert set(second['tools']) == {'robot_get_obs', 'look'}
    # Preparing a local custom draft never mutates the saved settings.
    assert saved == {'agent_tools': {'profile': 'system1-platform-v1'}, 'cycles': 7}


def test_prepare_route_without_selection_returns_header_free_default(connected, http_client):
    connected[1]._settings_snapshot = lambda: {'agent_tools': {
        'profile': 'system1-robot-v1'}}
    reply = http_client.request("POST", "/agent-tool-presets/prepare",
                                body={"selection": None})
    assert reply['selection'] is None
    assert reply['header_value'] == '' and reply['connection']['headers'] == {}
    assert len(reply['unprofiled_tools']) == 5
    assert len(reply['unprofiled_tool_ids']) == 13
    assert all(item.startswith('platform:') for item in reply['unprofiled_tool_ids'])


def test_malformed_saved_selection_returns_actionable_error(connected, http_client):
    connected[1]._settings_snapshot = lambda: {'agent_tools': {'profile': 'retired-profile'}}
    with pytest.raises(platform_mcp.PlatformHttpError) as exc:
        http_client.get('/agent-tool-profiles')
    assert exc.value.status == 400
    assert '未知工具配置' in str(exc.value)
    assert '工具面板' in str(exc.value)


def test_catalog_and_native_mcp_image_result(connected, http_client, tmp_path, monkeypatch):
    catalog = http_client.get("/robot-tools")
    assert len(catalog["tools"]) == 26
    assert catalog["exposed_count"] == 12
    rows = {r["name"]: r for r in catalog["tools"]}
    assert rows["vla_infer"]["status"] == "unsupported"
    assert rows["object_segment"]["status"] == "disabled"
    assert rows["robot_safe_stop"]["status"] == "ready"
    # Unprofiled legacy /mcp keeps the 10 platform tools and never gains robot
    # motion tools implicitly.
    response, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in response["result"]["tools"]}
    assert "motion" in names
    assert "execute_action" not in names
    scope = install_manifest(monkeypatch, tmp_path, {
        'profile': 'custom', 'tools': ['robot:robot_get_obs']})
    response, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                tool_profile=scope)
    assert [t["name"] for t in response["result"]["tools"]] == ["robot_get_obs"]
    response, _ = agent_mcp.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "robot_get_obs", "arguments": {}}}, tool_profile=scope)
    result = response["result"]
    assert not result["isError"]
    assert sum(b["type"] == "image" for b in result["content"]) == 3
    assert structured(result)["visual_feedback"]["status"] == "ready"


def test_stdio_proxy_uses_same_schema_and_pixels(connected, http_client):
    async def run():
        mcp = platform_mcp.build_mcp(http_client, rap_tools=False, robot_tools=True)
        specs = {t.name: t for t in await mcp.list_tools()}
        live = {t["name"]: t for t in platform_mcp.robot_tool_specs(http_client)}
        assert specs["execute_action"].inputSchema == live["execute_action"]["inputSchema"]
        result = await mcp.call_tool("robot_get_obs", {})
        assert any(getattr(b, "type", None) == "image" for b in result.content)
        preview = await mcp.call_tool("execute_action", {
            "batches": [[fixture.target()]], "expected_episode_id": "episode-1"})
        assert preview.structuredContent["executed"] is False
        assert not connected[0].actions
    asyncio.run(run())


def test_preview_is_unprofiled_but_confirm_fails_closed(connected, http_client, tmp_path, monkeypatch):
    backend, server, _, guards = connected
    args = {"batches": [[fixture.target()]], "expected_episode_id": "episode-1"}
    preview = platform_mcp.call_robot_tool(http_client, "execute_action", args)
    assert structured(preview)["executed"] is False
    assert not backend.actions
    with pytest.raises(platform_mcp.PlatformHttpError) as exc:
        platform_mcp.call_robot_tool(http_client, "execute_action", {**args, "confirm_motion": True})
    assert exc.value.status == 403
    scope = install_manifest(monkeypatch, tmp_path, {
        'profile': 'custom', 'tools': ['robot:execute_action']})
    monkeypatch.setenv("CEREBELLUM_TOOL_PROFILE", scope)
    with pytest.raises(platform_mcp.PlatformHttpError) as exc:
        platform_mcp.call_robot_tool(http_client, "execute_action", {**args, "confirm_motion": True})
    assert exc.value.status == 409
    assert not backend.actions


def test_invalid_targets_do_not_execute(connected):
    backend, server, _, _ = connected
    with pytest.raises(Exception):
        bridge.call("execute_action", {"batches": [[fixture.target(instance="invented")]],
                    "confirm_motion": True}, server=server)
    assert not backend.actions


def test_no_fallback_to_other_registered_robot(connected, monkeypatch):
    monkeypatch.setattr(bridge, "_selected_connection", lambda: None)
    catalog = bridge.catalog()
    assert catalog["exposed_count"] == 0
    assert all(t["status"] == "disconnected" for t in catalog["tools"])
    with pytest.raises(RuntimeError, match="先选择"):
        bridge.call("robot_safe_stop", {})


def test_refresh_reconnects_and_env_absence_hides_tools(connected):
    backend, _, _, _ = connected
    assert bridge.catalog()["exposed_count"] == 12
    backend.has_env = False
    rows = {r["name"]: r for r in bridge.catalog(refresh=True)["tools"]}
    assert "robot_reset" not in rows
    assert not rows["robot_env_state"]["exposed"]
    assert rows["robot_env_state"]["status"] == "unsupported"


@pytest.fixture
def real_admission(connected, tmp_path, monkeypatch):
    server = connected[1]
    monkeypatch.setenv("CEREBELLUM_CONTROL_LOCK_TOKEN", "")
    monkeypatch.setattr(control_plane, "CONTROL_POLICY_PATH", str(tmp_path / "policy.json"))
    server._control_guarded = control_plane.request_guard
    yield
    token = control_plane.lock_snapshot().get("token")
    if token:
        control_plane.release_lock(token, force=True)


@pytest.mark.parametrize("native_mcp", [False, True])
def test_preview_preserves_valid_lease_without_backend_motion(connected, http_client, real_admission,
                                                               tmp_path, monkeypatch, native_mcp):
    lease = control_plane.acquire_lock("operator", ["run", "system0"], ttl_s=30)
    http_client.owner = "operator"
    http_client.lock_token = lease["token"]
    args = {"batches": [[fixture.target()]], "expected_episode_id": "episode-1"}
    if native_mcp:
        scope = install_manifest(monkeypatch, tmp_path, {
            'profile': 'custom', 'tools': ['robot:execute_action']})
        result = http_client.request("POST", "/mcp", body={"jsonrpc": "2.0", "id": 1,
            "method": "tools/call", "params": {"name": "execute_action", "arguments": args}},
            headers={"X-Tool-Profile": scope})["result"]
        assert not result["isError"], result
        assert structured(result)["executed"] is False
    else:
        result = platform_mcp.call_robot_tool(http_client, "execute_action", args)
        assert structured(result)["executed"] is False
    http_client.lock_token = "incorrect"
    # A preview is read-only, so an invalid write lease neither executes nor
    # escalates; the confirmed-write admission is covered with the real gateway.
    if not native_mcp:
        assert structured(platform_mcp.call_robot_tool(
            http_client, "execute_action", args))["executed"] is False
    assert not connected[0].actions


def test_blank_service_addresses_do_not_enable_localhost_services(connected, tmp_path, monkeypatch):
    path = tmp_path / "mcp.yaml"
    path.write_text("mcp:\n  rap_extra_tools: [object_segment, object_pose, grasp_estimate, collision_check]\nservices:\n  sam3: ''\n  object_pose: ''\n  grasp: ''\n  collision: ''\n")
    monkeypatch.setenv("CEREBELLUM_ROBOT_MCP_CONFIG", str(path))
    rows = {r["name"]: r for r in bridge.catalog()["tools"]}
    for name in ("object_segment", "object_pose", "grasp_estimate", "collision_check"):
        assert rows[name]["status"] == "needs_config", rows[name]
    with pytest.raises(RuntimeError, match="需要配置SAM3"):
        bridge.call("object_segment", {})


def test_removed_operator_tools_are_not_model_callable(connected, http_client):
    names = {t["name"] for t in platform_mcp.robot_tool_specs(http_client)}
    for name in ["robot_reset", "robot_start_recording", "robot_stop_recording", "rap_move_eef"]:
        assert name not in names
        with pytest.raises(ValueError, match="未启用工具"):
            bridge.call(name, {}, server=connected[1])
    # Stop is safety, not a broad write: it is exposed and routed through the
    # platform gateway so an Agent can recover from an unconfirmed terminal.
    assert "robot_safe_stop" in names
    assert "execute_action" in names


def test_connection_change_never_reconfigures_inflight_services(connected, tmp_path, monkeypatch):
    _, _, connection, _ = connected
    original = bridge._gateway(connection, pin=True)
    path = tmp_path / "mcp.yaml"
    path.write_text("services:\n  sam3: '127.0.0.1:59999'\n")
    monkeypatch.setenv("CEREBELLUM_ROBOT_MCP_CONFIG", str(path))
    try:
        with pytest.raises(RuntimeError, match="仍有工具调用"):
            bridge._gateway(connection)
    finally:
        original.active -= 1
    updated = bridge._gateway(connection)
    assert updated.config.sam3_address == "127.0.0.1:59999"
    assert original.loop.is_closed()
    assert len(bridge._GATEWAYS) == 1


def test_unprofiled_stdio_advertisement_matches_the_call_gate(connected, http_client, monkeypatch):
    monkeypatch.delenv("CEREBELLUM_TOOL_PROFILE", raising=False)
    catalog = http_client.get("/robot-tools")
    # The catalog's preview flag is the unprofiled /robot-tools/call admission
    # set by construction: reads, safety and execute_action's preview path.
    unprofiled = bridge.READ_ONLY_TOOLS | bridge.SAFETY_TOOLS | {"execute_action"}
    for row in catalog["tools"]:
        assert bool(row.get("preview")) == (row["name"] in unprofiled), row["name"]
    names = {t["name"] for t in platform_mcp.robot_tool_specs(http_client)}
    assert names == {r["name"] for r in catalog["tools"]
                     if r["status"] == "ready" and r.get("preview")}
    # execute_action is advertised preview-only: no write confirmation schema.
    tools = {t["name"]: t for t in platform_mcp.robot_tool_specs(http_client)}
    assert "confirm_motion" not in tools["execute_action"]["inputSchema"]["properties"]
    assert "PREVIEW ONLY" in tools["execute_action"]["description"]


def test_task_selection_applies_to_direct_http_and_nested_policy(connected, monkeypatch):
    backend,server,conn,_ = connected
    import agent_tool_profiles
    manifest = agent_tool_profiles.resolve({'profile':'custom', 'tools':['robot:execute_policy','robot:robot_get_state']})
    auth={'server':server, 'tool_manifest':manifest}
    with pytest.raises(PermissionError,match='not enabled'):
        bridge.call('execute_action',{'batches':[[fixture.target()]]},**auth)
    from mcp.server.fastmcp.exceptions import ToolError
    with pytest.raises(ToolError,match='Only advertised'):
        bridge.call('execute_policy',{'code':'result = rap.execute_action(batches=[])'},**auth)
    allowed=bridge.call('execute_policy',{'code':'result = rap.robot_get_state()'},**auth)
    assert not allowed.get('isError')
    assert structured(allowed)['ok']
    manifest['provider_schema_hashes']['robot_get_state'] = 'changed'
    with pytest.raises(RuntimeError,match='contract changed'):
        bridge.call('robot_get_state',{},**auth)
    assert not backend.actions
