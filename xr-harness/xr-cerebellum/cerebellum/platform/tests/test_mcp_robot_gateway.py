"""Focused end-to-end Robot MCP unification checks.

Real loopback HTTP + real platform command gateway + fake RAP gRPC only.
No live platform, physical robot, model, or external service is contacted.
"""
from contextlib import contextmanager
import importlib.util
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading

import grpc
import pytest

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))
import agent_mcp
import agent_tool_profiles
import control_plane
import platform_mcp
import robot_tools
import system1_tool_profiles
from execution.gateway import Gateway
from execution.ipc import Server as CommandServer
from routes.get_dispatch_mixin import GetDispatchMixin
from routes.post_dispatch_mixin import PostDispatchMixin

bridge = robot_tools.bridge()
spec = importlib.util.spec_from_file_location(
    "robot_mcp_gateway_fixture", bridge.ROOT / "tests/test_rap_mcp.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class ImageBackend(fixture.Backend):
    reject_handoff_stop = False

    def Control(self, request, context):
        if (self.reject_handoff_stop and request.HasField("stop")
                and request.stop.reason == "platform ownership handoff"):
            context.abort(grpc.StatusCode.UNAVAILABLE, "stop acknowledgement lost")
        return super().Control(request, context)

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


def install_manifest(monkeypatch, tmp_path, selection):
    reply = system1_tool_profiles.prepare(selection, base_url="http://127.0.0.1:5006")
    return reply["header_value"], system1_tool_profiles.load_manifest(
        reply["header_value"])


def structured(result):
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


@pytest.fixture
def stack(tmp_path, monkeypatch):
    backend = ImageBackend()
    address = f"127.0.0.1:{backend.port}"
    connection = {"id": "test-robot", "motion_addr": address, "selected": True}
    monkeypatch.setenv("CEREBELLUM_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("CEREBELLUM_ROBOT_MCP_CONFIG", raising=False)
    monkeypatch.setattr(bridge, "_selected_connection", lambda: connection)
    monkeypatch.setattr(control_plane, "CONTROL_POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.setattr(control_plane, "CONTROL_POLICY_LOCK_PATH",
                        str(tmp_path / "policy.json.lock"))
    gateway = Gateway(lambda: {address})
    command = CommandServer(gateway).start()
    server = type("Server", (), {})()
    server._run_lock = threading.Lock()
    server._active = {}
    server._teleop_state = {}
    server._takeover = {}
    server._command_service = command
    server._control_guarded = control_plane.request_guard
    server._system0_motion_addr = lambda: address
    server._state_lock = threading.RLock()
    server._stop_epoch = 0
    server._home_operation = None
    server._sentinel_file = lambda kind, task_id: str(tmp_path / f"{kind}-{task_id}")
    server._proxy_brain = lambda *args: False
    server._control_ws_relay = lambda *args: False
    server._xrh_ws_relay = lambda *args: False
    server._agent_mcp_rpc = agent_mcp.rpc
    server._settings_snapshot = lambda: {"agent_tools": {"profile": "robot-direct-v1"}}
    monkeypatch.setitem(sys.modules, "server", server)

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
    base_url = f"http://127.0.0.1:{http.server_port}"
    monkeypatch.setattr(
        agent_mcp, "_in_process_client",
        lambda actor="": platform_mcp.ControlPlaneClient(base_url, actor=actor or "agent"))
    client = platform_mcp.ControlPlaneClient(base_url, actor="agent")

    def rpc(method, params=None, scope="", request_id=1):
        body = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            body["params"] = params
        headers = {"X-Tool-Profile": scope} if scope else {}
        data = client.request("POST", "/mcp", body=body, headers=headers)
        return data if "result" in data else data

    yield type("Stack", (), {
        "backend": backend, "address": address, "gateway": gateway,
        "command": command, "server": server, "client": client,
        "rpc": staticmethod(rpc),
        "tmp_path": tmp_path, "monkeypatch": monkeypatch,
    })()
    http.shutdown()
    http.server_close()
    thread.join(timeout=5)
    command.close()
    backend.close()
    bridge._GATEWAYS.clear()
    bridge._FAILURES.clear()


@pytest.mark.parametrize('enhanced', [False, True])
def test_tcp_auto_duration_preserves_platform_admission_and_legacy_contract(stack, enhanced):
    from google.protobuf.json_format import MessageToDict
    if enhanced:
        for cap in stack.backend.description['capabilities']:
            if cap['capability'] != 'move_eef':
                continue
            definition = cap['definition']
            definition['input']['properties'].update({
                'duration_mode': {'enum': ['fixed_steps', 'auto']},
                'pose_reference': {'enum': ['native_eef', 'grasp_center']},
                'require_gripper_reached': {'type': 'boolean'},
            })
            definition['semantics']['agent_action_defaults'] = {
                'duration_mode': 'auto', 'pose_reference': 'grasp_center',
                'require_gripper_reached': False,
            }
            definition['semantics']['automatic_duration'] = 'Full native path plus settling.'
        stack.backend.plan_result = {'ok': True, 'required_steps': 40}
    scope, _ = install_manifest(stack.monkeypatch, stack.tmp_path, {
        'profile': 'custom', 'tools': ['robot:execute_action']})
    action = {'target_pose': [0, 0, .5, 0, 0, 0, 1]}
    args = {'batches': [[{'instance_id': 'left', 'capability': 'move_eef',
                          'action': action}]], 'expected_episode_id': 'episode-1'}
    preview = structured(stack.rpc('tools/call', {
        'name': 'execute_action', 'arguments': args}, scope=scope)['result'])
    assert preview['executed'] is False and not stack.backend.actions
    done = structured(stack.rpc('tools/call', {
        'name': 'execute_action', 'arguments': {**args, 'confirm_motion': True}},
        scope=scope)['result'])
    assert done['ok'] and len(stack.backend.actions) == 1
    sent = MessageToDict(stack.backend.actions[0].targets[0].action)
    if enhanced:
        assert sent == {**action, 'duration_mode': 'auto',
                        'pose_reference': 'grasp_center', 'require_gripper_reached': False}
    else:
        assert sent == action
    assert action == {'target_pose': [0, 0, .5, 0, 0, 0, 1]}


def test_profile_reads_preview_motion_ambiguous_stop_and_recovery(stack):
    scope, _manifest = install_manifest(stack.monkeypatch, stack.tmp_path, {
        "profile": "custom", "tools": [
            "robot:robot_get_state", "robot:robot_get_obs",
            "robot:execute_action", "robot:robot_safe_stop"]})

    listing = stack.rpc("tools/list", scope=scope)["result"]["tools"]
    assert {t["name"] for t in listing} == {
        "robot_get_state", "robot_get_obs", "execute_action", "robot_safe_stop"}
    # Safe read returns exact image blocks.
    read = stack.rpc("tools/call", {"name": "robot_get_obs", "arguments": {}},
                     scope=scope)["result"]
    assert not read["isError"]
    assert sum(block["type"] == "image" for block in read["content"]) == 3
    # Explicit preview never reaches the backend.
    args = {"batches": [[fixture.target()]], "expected_episode_id": "episode-1"}
    preview = structured(stack.rpc("tools/call", {
        "name": "execute_action", "arguments": args}, scope=scope)["result"])
    assert preview["executed"] is False
    assert not stack.backend.actions
    # Confirmed motion goes through platform admission -> command gateway -> RAP.
    done = structured(stack.rpc("tools/call", {
        "name": "execute_action", "arguments": {**args, "confirm_motion": True}},
        scope=scope)["result"])
    assert done["ok"] is True and done["executed"] is True
    assert len(stack.backend.actions) == 1
    # An omitted terminal and failed cleanup leave motion unconfirmed.
    # A successful automatic Stop plus idle proof would clear the barrier.
    stack.backend.omit_terminal = True
    stack.backend.reject_handoff_stop = True
    broken = stack.rpc("tools/call", {
        "name": "execute_action", "arguments": {**args, "confirm_motion": True}},
        scope=scope)["result"]
    assert broken["isError"]
    assert len(stack.backend.actions) == 2
    assert stack.gateway.snapshot(stack.address)["blocked"]
    before = len(stack.backend.actions)
    refused = stack.rpc("tools/call", {
        "name": "execute_action", "arguments": {**args, "confirm_motion": True}},
        scope=scope)["result"]
    assert refused["isError"]
    assert structured(refused)["code"] == "stop_unconfirmed"
    assert structured(refused)["stop_unconfirmed"] is True
    assert len(stack.backend.actions) == before
    # Scoped stop bypasses the run lock, targets the exact device, and clears
    # the barrier only after the gateway confirms idle + prior stream exit.
    stack.server._run_lock.acquire()
    try:
        stop = structured(stack.rpc("tools/call", {
            "name": "robot_safe_stop", "arguments": {"reason": "test", "wait_s": 5}},
            scope=scope)["result"])
    finally:
        stack.server._run_lock.release()
    assert stop["ok"] is True and stop["stop_unconfirmed"] is False
    assert stop["address"] == stack.address
    assert not stack.gateway.snapshot(stack.address)["blocked"]
    # Recovery after the confirmed stop.
    stack.backend.omit_terminal = False
    recovered = structured(stack.rpc("tools/call", {
        "name": "execute_action", "arguments": {**args, "confirm_motion": True}},
        scope=scope)["result"])
    assert recovered["ok"] is True and recovered["executed"] is True
    assert len(stack.backend.actions) == before + 1


def test_unprofiled_and_profile_call_filtering_are_authoritative(stack):
    unprofiled = stack.rpc("tools/list")["result"]["tools"]
    names = {t["name"] for t in unprofiled}
    assert "motion" in names
    assert "execute_action" not in names

    scope, _manifest = install_manifest(stack.monkeypatch, stack.tmp_path, {
        "profile": "custom", "tools": ["robot:robot_get_state"]})
    listing = stack.rpc("tools/list", scope=scope)["result"]["tools"]
    assert [t["name"] for t in listing] == ["robot_get_state"]
    denied = stack.rpc("tools/call", {
        "name": "execute_action", "arguments": {
            "batches": [[fixture.target()]], "confirm_motion": True}},
        scope=scope)["result"]
    assert denied["isError"]
    assert not stack.backend.actions

    malformed = stack.rpc("tools/list", scope="system1-tools-../../other")
    assert malformed["error"]["code"] == -32602

    control_scope, _manifest = install_manifest(stack.monkeypatch, stack.tmp_path, {
        "profile": "custom", "tools": ["platform:platform_control"]})
    alias = stack.rpc("tools/call", {
        "name": "platform_control",
        "arguments": {"domain": "system0", "operation": "activate",
                      "payload": {"system0": "other"}}},
        scope=control_scope)["result"]
    assert alias["isError"]
    assert not stack.backend.actions


def test_schema_runtime_binding_and_optional_recording(stack):
    scope, manifest = install_manifest(stack.monkeypatch, stack.tmp_path, {
        "profile": "custom", "tools": ["robot:execute_action"]})
    drifted = json.loads(json.dumps(manifest))
    drifted["provider_schema_hashes"]["execute_action"] = "changed"
    with pytest.raises(RuntimeError, match="contract changed"):
        bridge.call("execute_action", {
            "batches": [[fixture.target()]], "confirm_motion": True},
            server=stack.server, tool_manifest=drifted)
    moved = json.loads(json.dumps(manifest))
    moved["endpoint"] = "127.0.0.1:1"
    with pytest.raises(RuntimeError, match="connection changed"):
        bridge.call("execute_action", {
            "batches": [[fixture.target()]], "confirm_motion": True},
            server=stack.server, tool_manifest=moved)
    assert not stack.backend.actions

    frozen = agent_tool_profiles.resolve({"profile": "system1-robot-v1"})
    assert "robot_get_recording" not in frozen["groups"]["robot"]
    assert any(item["name"] == "robot_get_recording" for item in frozen["omitted"])
    assert "robot_safe_stop" in frozen["groups"]["robot"]


def test_catalog_reports_selected_runtime_and_write_gateway(stack):
    stack.server._settings_snapshot = lambda: {"agent_tools": {
        "profile": "custom", "tools": ["robot:robot_get_state"]}}
    data = stack.client.get("/agent-tool-profiles")
    assert data["runtime"] == "test-robot"
    assert data["endpoint"] == stack.address
    assert data["mcp_path"] == "/mcp"
    assert data["selection"] == {"profile": "custom", "tools": ["robot:robot_get_state"]}
    assert data["missing"] == []
    robot = stack.client.get("/robot-tools")
    assert robot["write_available"] is True
    rows = {row["name"]: row for row in robot["tools"]}
    assert rows["execute_action"]["write_available"] is True
    assert rows["robot_safe_stop"]["status"] == "ready"


def test_embedded_mcp_reads_share_resident_state_and_environment_pool(stack):
    from observations.service import Service
    from observations.ipc import Server as ObservationServer
    from cerebellum_robot import platform_observations as pool
    from cerebellum_robot.rap_protocol import rap_pb2 as wire
    # This older MCP fixture returns one frame even for CONTINUOUS. Give its
    # state producer a real live stream for the resident subscription contract.
    import time
    original=fixture.Backend.Read
    def live_read(self,request,context):
        while context.is_active():
            for frame in original(self,request,context):
                for sample in frame.samples:
                    sample.timestamp_unix_ns=time.time_ns()
                    sample.clock_id='fixture:unix'
                yield frame
            if request.mode != fixture.pb.CONTINUOUS:return
            time.sleep(.03)
    stack.monkeypatch.setattr(fixture.Backend,'Read',live_read)
    service=Service(allowed=lambda:[stack.address])
    owner=ObservationServer(service).start()
    try:
        stack.server._settings_snapshot=lambda:{'agent_tools':{
            'profile':'custom','tools':['robot:robot_get_state','robot:robot_env_state']}}
        # Construct the embedded MCP client through the actual catalog path.
        listing=stack.client.get('/robot-tools')
        assert listing['ok']
        gateways=list(bridge._GATEWAYS.values())
        gateway=next(g for g in gateways if getattr(g,'client',None) is not None)
        assert isinstance(gateway.client.state,pool.Reader)
        gateway.client.read(targets=[{'instance_id':'left','capability':'state'}])
        gateway.client.env_state()
        gateway.client.read(targets=[{'instance_id':'left','capability':'state'}])
        assert service.stats['upstream_reads']==1
        assert any(row['instance']=='left' and not row['variant'] for row in service.store.status())
        assert any(row['instance']=='environment' and row['variant'].startswith('native:') for row in service.store.status())
    finally:
        # Release clients before their shared owner, as platform shutdown does.
        for gateway in list(bridge._GATEWAYS.values()):gateway.close()
        bridge._GATEWAYS.clear()
        owner.close()
