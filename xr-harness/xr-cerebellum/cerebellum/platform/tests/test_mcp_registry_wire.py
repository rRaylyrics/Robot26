"""MCP registry selection through the real HTTP route and the real stdio server.

These are deliberately end-to-end (no FastMCP mocks):

* one isolated ``127.0.0.1:0`` HTTP listener using the production ``Handler``;
* one real ``platform_mcp.py --transport stdio`` subprocess speaking JSON-RPC.

Both must expose the same profile-selected toolset, and an omitted optional
argument must reach the trusted handler.  The device/RAP path is disabled so
nothing contacts 5006 or a robot.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

PLATFORM = Path(__file__).resolve().parents[1]
CEREBELLUM = PLATFORM.parent
for entry in (str(PLATFORM), str(CEREBELLUM)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import agent_mcp  # noqa: E402
import mcp_toolsets  # noqa: E402
import platform_mcp  # noqa: E402

try:  # The developer Python may omit robot-only platform dependencies.
    import server  # noqa: E402
    from client.http_api import create_server
except ImportError:  # pragma: no cover - minimal CI image
    server = None

PROFILE = json.dumps({
    "schema": 1,
    "extensions": [{"kind": "mcp-toolset", "id": "sample.readonly"}],
})
PARALLEL_PROFILE = json.dumps({
    "schema": 1,
    "extensions": [
        {"kind": "mcp-toolset", "id": "sample.readonly"},
        {"kind": "mcp-toolset", "id": "demo.readonly"},
    ],
})
CORE = {"platform", "motion", "look", "rap", "pipeline"}
TOOLSET = {
    "toolset_sample_readonly_describe",
    "toolset_sample_readonly_echo",
}
DEMO_ID = "demo.readonly"
DEMO_TOOL = "toolset_demo_readonly_describe"


def _clear(monkeypatch):
    for name in ("CEREBELLUM_EXTENSION_PROFILE", "CEREBELLUM_TOOL_PROFILE",
                 "CEREBELLUM_MCP_LEGACY_TOOLS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(agent_mcp, "_rap_tools", lambda client, actor="": [])


def _lookup():
    from plugins.extensions import PROFILE_ENV, build_registry
    registry = build_registry({PROFILE_ENV: PROFILE})
    return registry, mcp_toolsets.lookup_from_extension_registry(registry)


def _rpc(url, message):
    request = urllib.request.Request(
        url, data=json.dumps(message).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def _text(response):
    return "\n".join(block["text"] for block in response["result"]["content"]
                     if block.get("type") == "text")


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_http_route_uses_the_registry_selected_toolset(monkeypatch):
    _clear(monkeypatch)
    registry, lookup = _lookup()
    monkeypatch.setattr(server, "_mcp_toolset_lookup", lookup)
    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}/mcp"
    try:
        listed = _rpc(url, {"jsonrpc": "2.0", "id": 1,
                            "method": "tools/list", "params": {}})
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == CORE | TOOLSET
        notification = urllib.request.Request(
            url, data=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(notification, timeout=5) as response:
            assert response.status == 202
            assert response.headers["Content-Length"] == "0"
            assert response.read() == b""

        # Omit the optional "message": FastMCP must not materialize a sentinel
        # and the trusted handler must receive an empty arguments object.
        called = _rpc(url, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {}},
        })
        payload = json.loads(_text(called))
        assert payload["ok"] is True and payload["message"] == ""

        extra = _rpc(url, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {"message": "x", "extra": 1}},
        })
        assert extra["result"]["isError"] is True
        assert "invalid_arguments" in _text(extra)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_http_mcp_registers_then_uses_the_returned_vla_id(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setattr(server, "_mcp_toolset_lookup", None)
    models = {}
    monkeypatch.setattr(server, "_vla_backends",
                        lambda: {"default": "", "options": list(models.values()), "by_id": models})
    monkeypatch.setattr(server, "_probe_vla_endpoint",
                        lambda *args, **kwargs: {"ok": True, "transport": "wallx-public-v2"})

    def upsert(entry):
        models[entry["id"]] = entry
        return entry

    def admit(request, **_):
        assert request["vla_backend"] in models
        assert request["instruction"] == "Pick up the cup."
        return {"ok": True, "accepted": True, "started": True, "task_id": "run-vla-switch",
                "vla_backend": request["vla_backend"]}, 202

    monkeypatch.setattr(server, "_upsert_vla_backend", upsert)
    monkeypatch.setattr(server, "_submit_run_unlocked", admit)
    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}/mcp"

    def call(index, name, op, params):
        response = _rpc(url, {"jsonrpc": "2.0", "id": index, "method": "tools/call",
                              "params": {"name": name, "arguments": {"op": op, "params": params}}})
        assert not response["result"]["isError"], response["result"]
        return json.loads(_text(response))

    try:
        registered = call(1, "platform", "write", {"changes": [{
            "path": "vla.register", "value": {"uri": "wss://model.example.test/action"}}]})
        backend = registered["committed"][0]["result"]["backend"]["id"]
        run = call(2, "motion", "run", {"mode": "queue", "instruction": "Pick up the cup.",
                                       "vla_backend": backend, "confirm": True})
        assert run["task_id"] == "run-vla-switch"
        assert run["effective"]["vla_backend"] == backend
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_http_route_keeps_a_disabled_toolset_off(monkeypatch):
    _clear(monkeypatch)
    from plugins.extensions import PROFILE_ENV, build_registry
    registry = build_registry({PROFILE_ENV: json.dumps({
        "schema": 1,
        "extensions": [{"kind": "mcp-toolset", "id": "sample.readonly",
                        "enabled": False}],
    })})
    lookup = mcp_toolsets.lookup_from_extension_registry(registry)
    assert lookup.extension_ids == frozenset()
    monkeypatch.setattr(server, "_mcp_toolset_lookup", lookup)
    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}/mcp"
    try:
        listed = _rpc(url, {"jsonrpc": "2.0", "id": 1,
                            "method": "tools/list", "params": {}})
        assert {tool["name"] for tool in listed["result"]["tools"]} == CORE
        called = _rpc(url, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {}},
        })
        assert called["result"]["isError"] is True
        assert "toolset_not_enabled" in _text(called)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def _send(proc, message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


def _wait_response(lines, request_id, deadline_s=15):
    import time
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        try:
            line = lines.get(timeout=0.25)
        except queue.Empty:
            continue
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("id") == request_id:
            return message
    raise AssertionError(f"no JSON-RPC response for id={request_id}")


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_stdio_server_lists_and_calls_the_same_profile(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(CEREBELLUM), str(PLATFORM), env.get("PYTHONPATH", "")])
    env["CEREBELLUM_EXTENSION_PROFILE"] = PROFILE
    env.pop("CEREBELLUM_TOOL_PROFILE", None)
    env["CEREBELLUM_DATA_ROOT"] = str(tmp_path / "data")
    proc = subprocess.Popen(
        [sys.executable, str(PLATFORM / "platform_mcp.py"),
         "--transport", "stdio", "--no-rap-tools",
         "--url", "http://127.0.0.1:9"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1, env=env)
    lines: queue.Queue = queue.Queue()

    def read_stdout():
        for line in proc.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    try:
        _send(proc, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "registry-wire-qa",
                                      "version": "1"}},
        })
        assert _wait_response(lines, 1)["result"]["serverInfo"]["name"]
        _send(proc, {"jsonrpc": "2.0",
                     "method": "notifications/initialized"})
        _send(proc, {"jsonrpc": "2.0", "id": 2,
                     "method": "tools/list", "params": {}})
        tools = _wait_response(lines, 2)["result"]["tools"]
        names = {tool["name"] for tool in tools}
        for tool in tools:
            if tool["name"] in CORE:
                assert tool["description"] == agent_mcp.mcp_wire.spec_for(tool["name"])["description"]
                assert "description" not in tool["inputSchema"]
        assert names == CORE | TOOLSET

        _send(proc, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {}},
        })
        called = _wait_response(lines, 3)
        payload = json.loads(_text(called))
        assert payload["ok"] is True and payload["message"] == ""

        _send(proc, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {"message": "x", "extra": 1}},
        })
        extra = _wait_response(lines, 4)
        assert extra["result"]["isError"] is True
        assert "extra" in _text(extra).lower()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - hard cleanup
            proc.kill()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:  # noqa: BLE001 - cleanup only
                pass


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_frozen_stdio_profile_is_not_widened(tmp_path):
    import hashlib

    data_root = tmp_path / "data"
    profiles = data_root / "mcp_tool_profiles"
    profiles.mkdir(parents=True)
    look = next(spec for spec in platform_mcp.WIRE_TOOL_SPECS
                if spec["name"] == "look")
    content = {
        "version": 1,
        "selection": {"profile": "custom", "tools": ["platform:look"]},
        "groups": {"robot": [], "platform": ["look"]},
        "wire_names": ["look"],
        "specs": [{"name": "look", "description": "look",
                   "inputSchema": look["schema"]}],
        "provider_schema_hashes": {},
        "runtime": None,
        "endpoint": None,
        "omitted": [],
    }
    digest = hashlib.sha256(json.dumps(
        content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    content["sha256"] = digest
    identifier = "system1-tools-" + digest[:24]
    (profiles / f"{identifier}.json").write_text(
        json.dumps(content, ensure_ascii=False), encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(CEREBELLUM), str(PLATFORM), env.get("PYTHONPATH", "")])
    env["CEREBELLUM_DATA_ROOT"] = str(data_root)
    env["CEREBELLUM_TOOL_PROFILE"] = identifier
    # Even with a toolset profile selected, the frozen manifest is the whole
    # authority: no toolset name may appear or run.
    env["CEREBELLUM_EXTENSION_PROFILE"] = PROFILE
    proc = subprocess.Popen(
        [sys.executable, str(PLATFORM / "platform_mcp.py"),
         "--transport", "stdio", "--no-rap-tools",
         "--url", "http://127.0.0.1:9"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1, env=env)
    lines: queue.Queue = queue.Queue()

    def read_stdout():
        for line in proc.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    try:
        _send(proc, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "frozen-wire-qa",
                                      "version": "1"}},
        })
        assert _wait_response(lines, 1)["result"]["serverInfo"]["name"]
        _send(proc, {"jsonrpc": "2.0",
                     "method": "notifications/initialized"})
        _send(proc, {"jsonrpc": "2.0", "id": 2,
                     "method": "tools/list", "params": {}})
        names = [tool["name"]
                 for tool in _wait_response(lines, 2)["result"]["tools"]]
        assert names == ["look"]

        _send(proc, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {}},
        })
        called = _wait_response(lines, 3)
        assert called["result"]["isError"] is True
        assert "unknown tool" in _text(called).lower()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - hard cleanup
            proc.kill()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:  # noqa: BLE001 - cleanup only
                pass


class _SnapshotPlatformHandler(BaseHTTPRequestHandler):
    """Minimal loopback platform for one real core ``platform(snapshot)`` call."""

    requests = []

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        parsed = urlsplit(self.path)
        type(self).requests.append((parsed.path, parse_qs(parsed.query)))
        if parsed.path != "/agent-surface":
            self.send_error(404)
            return
        payload = {
            "ok": True,
            "as_of_unix_ms": 1762800000000,
            "refs": {},
            "revisions": {},
            "sections": {
                "snapshot": {
                    "ok": True,
                    "marker": "fake-http-platform-snapshot",
                },
            },
            "truncated": False,
            "warnings": [],
        }
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # noqa: D401 - silence test HTTP noise
        pass


@pytest.mark.parametrize("launch", ["script", "start_mcp.sh"])
def test_documented_stdio_entrypoint_calls_platform_snapshot(tmp_path, launch):
    """The real launcher must execute a core tool through its bound client.

    This is the regression for the direct-script split-module bug: the script
    binds ``_DEFAULT_CLIENT`` in ``__main__`` while ``mcp_wire`` imports a
    second ``platform_mcp``.  Listing tools alone never exercises the client,
    so the call goes to a tiny loopback platform instead of a mocked handler.
    """
    pytest.importorskip("mcp")
    _SnapshotPlatformHandler.requests.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SnapshotPlatformHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_port}"

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(CEREBELLUM), str(PLATFORM), env.get("PYTHONPATH", "")])
    env["PYTHONUNBUFFERED"] = "1"
    env["CEREBELLUM_PLATFORM_MCP_PYTHON"] = sys.executable
    env["CEREBELLUM_DATA_ROOT"] = str(tmp_path / "data")
    for name in ("CEREBELLUM_TOOL_PROFILE", "CEREBELLUM_EXTENSION_PROFILE",
                 "CEREBELLUM_MCP_LEGACY_TOOLS"):
        env.pop(name, None)
    if launch == "start_mcp.sh":
        command = ["bash", str(PLATFORM / "start_mcp.sh")]
    else:
        command = [sys.executable, str(PLATFORM / "platform_mcp.py")]
    command += ["--url", base_url, "--transport", "stdio", "--no-rap-tools"]
    proc = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1, env=env)
    lines: queue.Queue = queue.Queue()

    def read_stdout():
        for line in proc.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    try:
        _send(proc, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "stdio-snapshot-qa",
                                      "version": "1"}},
        })
        assert _wait_response(lines, 1)["result"]["serverInfo"]["name"]
        _send(proc, {"jsonrpc": "2.0",
                     "method": "notifications/initialized"})
        _send(proc, {"jsonrpc": "2.0", "id": 2,
                     "method": "tools/list", "params": {}})
        assert {tool["name"]
                for tool in _wait_response(lines, 2)["result"]["tools"]} == CORE

        _send(proc, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "platform",
                       "arguments": {"op": "snapshot"}},
        })
        called = _wait_response(lines, 3)
        assert called["result"]["isError"] is False, _text(called)
        payload = json.loads(_text(called))
        assert payload["sections"]["snapshot"]["marker"] == \
            "fake-http-platform-snapshot"
        path, query = _SnapshotPlatformHandler.requests[-1]
        assert path == "/agent-surface"
        assert query["sections"] == ["snapshot"]
        assert query["include_frames"] == ["refs"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - hard cleanup
            proc.kill()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:  # noqa: BLE001 - cleanup only
                pass
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# ── Plugin-package static contribution over both real entry points ───────────

def _stdio_env(tmp_path, profile):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(CEREBELLUM), str(PLATFORM), env.get("PYTHONPATH", "")])
    env["CEREBELLUM_EXTENSION_PROFILE"] = profile
    for name in ("CEREBELLUM_TOOL_PROFILE", "CEREBELLUM_MCP_LEGACY_TOOLS"):
        env.pop(name, None)
    env["CEREBELLUM_DATA_ROOT"] = str(tmp_path / "data")
    env["CEREBELLUM_SYSTEM0_LEGACY"] = "1"
    return env


def _start_stdio(tmp_path, profile, client_name):
    proc = subprocess.Popen(
        [sys.executable, str(PLATFORM / "platform_mcp.py"),
         "--transport", "stdio", "--no-rap-tools",
         "--url", "http://127.0.0.1:9"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1,
        env=_stdio_env(tmp_path, profile))
    lines: queue.Queue = queue.Queue()

    def read_stdout():
        for line in proc.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    _send(proc, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": client_name, "version": "1"}},
    })
    assert _wait_response(lines, 1)["result"]["serverInfo"]["name"]
    _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    return proc, lines, reader


def _close_stdio(proc, reader):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - hard cleanup
        proc.kill()
    reader.join(timeout=3)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - cleanup only
            pass


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_http_boot_assembles_demo_and_sample_together(monkeypatch):
    """The production route lazily assembles the boot registry from env."""
    _clear(monkeypatch)
    monkeypatch.setenv("CEREBELLUM_EXTENSION_PROFILE", PARALLEL_PROFILE)
    from client import runtime
    monkeypatch.setattr(runtime, "_extension_registry", None)
    monkeypatch.setattr(runtime, "_mcp_toolset_lookup", None)
    runtime._extensions_registry(refresh=True)

    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}/mcp"
    try:
        listed = _rpc(url, {"jsonrpc": "2.0", "id": 1,
                            "method": "tools/list", "params": {}})
        assert {tool["name"] for tool in listed["result"]["tools"]} == (
            CORE | TOOLSET | {DEMO_TOOL})

        demo = _rpc(url, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": DEMO_TOOL, "arguments": {}},
        })
        demo_payload = json.loads(_text(demo))
        assert demo_payload["ok"] is True
        assert demo_payload["toolset"] == DEMO_ID
        assert demo_payload["read_only"] is True

        sample = _rpc(url, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {"message": "parallel"}},
        })
        assert json.loads(_text(sample))["message"] == "parallel"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("entry", [
    {"kind": "mcp-toolset", "id": DEMO_ID, "enabled": False},
    {"kind": "mcp-toolset", "id": "demo.missing"},
])
@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_http_boot_fails_closed_for_disabled_or_unknown_demo(
        monkeypatch, entry):
    _clear(monkeypatch)
    monkeypatch.setenv("CEREBELLUM_EXTENSION_PROFILE", json.dumps({
        "schema": 1, "extensions": [entry]}))
    from client import runtime
    monkeypatch.setattr(runtime, "_extension_registry", None)
    monkeypatch.setattr(runtime, "_mcp_toolset_lookup", None)
    runtime._extensions_registry(refresh=True)

    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}/mcp"
    try:
        listed = _rpc(url, {"jsonrpc": "2.0", "id": 1,
                            "method": "tools/list", "params": {}})
        assert {tool["name"] for tool in listed["result"]["tools"]} == CORE
        called = _rpc(url, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": DEMO_TOOL, "arguments": {}},
        })
        assert called["result"]["isError"] is True
        assert "toolset_not_enabled" in _text(called)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_stdio_lists_and_calls_demo_and_sample_together(tmp_path):
    proc, lines, reader = _start_stdio(
        tmp_path, PARALLEL_PROFILE, "static-demo-qa")
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 2,
                     "method": "tools/list", "params": {}})
        names = {tool["name"]
                 for tool in _wait_response(lines, 2)["result"]["tools"]}
        assert names == CORE | TOOLSET | {DEMO_TOOL}

        _send(proc, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": DEMO_TOOL, "arguments": {}},
        })
        demo = json.loads(_text(_wait_response(lines, 3)))
        assert demo["ok"] is True and demo["toolset"] == DEMO_ID

        _send(proc, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "toolset_sample_readonly_echo",
                       "arguments": {"message": "stdio-parallel"}},
        })
        sample = json.loads(_text(_wait_response(lines, 4)))
        assert sample["message"] == "stdio-parallel"
    finally:
        _close_stdio(proc, reader)


@pytest.mark.parametrize("entry", [
    {"kind": "mcp-toolset", "id": DEMO_ID, "enabled": False},
    {"kind": "mcp-toolset", "id": "demo.missing"},
])
@pytest.mark.skipif(server is None, reason="platform runtime dependencies missing")
def test_real_stdio_fails_closed_for_disabled_or_unknown_demo(tmp_path, entry):
    profile = json.dumps({"schema": 1, "extensions": [entry]})
    proc, lines, reader = _start_stdio(
        tmp_path, profile, "static-demo-closed-qa")
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 2,
                     "method": "tools/list", "params": {}})
        names = {tool["name"]
                 for tool in _wait_response(lines, 2)["result"]["tools"]}
        assert names == CORE
        _send(proc, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": DEMO_TOOL, "arguments": {}},
        })
        called = _wait_response(lines, 3)
        assert called["result"]["isError"] is True
        # A disabled/unknown toolset is not registered at all on stdio, so
        # FastMCP reports the same fixed "unknown tool" as any absent name.
        assert "unknown tool" in _text(called).lower()
    finally:
        _close_stdio(proc, reader)
