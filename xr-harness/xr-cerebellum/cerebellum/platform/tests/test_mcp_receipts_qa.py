"""Focused regressions for the MaaS-1017 MCP usability receipts.

Covers four isolated fixes from the 2026-11-09 baseline:

* ``rap(op="obs")`` honors ``return_mode`` and never puts raw pixels in text for
  ``refs`` / ``none``; ``inline`` uses native image blocks (or the platform's
  neutral carrier when the optional SDK is unavailable) and strips duplicate
  base64 from the JSON payload;
* ``platform_read(budget_bytes=...)`` compacts oversized registries/sections with
  an accurate warning instead of returning a 100 KB descriptor;
* ``GET /mcp`` is 405 JSON, not the SPA HTML fallback; malformed POST JSON keeps
  its JSON-RPC error shape;
* malformed/missing tool arguments get concise schema errors, and a missing card
  is a clear tool error rather than ``ok:true`` with a nested error.
"""
from __future__ import annotations

import base64
import copy
import json
import pathlib
import sys
import threading
import urllib.error
import urllib.request

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402,F401  (must precede server: see test_agent_surface)
from client.http_api import create_server
import server  # noqa: E402
import agent_mcp  # noqa: E402
import platform_mcp  # noqa: E402
from domains import agent_surface  # noqa: E402


def _obs_payload() -> dict:
    return {
        "ok": True,
        "op": "obs",
        "runtime": "desk",
        "request": {"targets": []},
        "frame": {
            "sequence": 7,
            "emitted_at_unix_ns": 1700000000000000000,
            "samples": [
                {"target": {"instance_id": "camera.front", "capability": "rgb"},
                 "frame_id": "front-7", "timestamp_unix_ns": 1700000000000000000,
                 "encoding": "png", "data": base64.b64encode(b"PNG-PIXELS").decode()},
                {"target": {"instance_id": "camera.left_wrist", "capability": "rgb"},
                 "frame_id": "left-7", "timestamp_unix_ns": 1700000000000000000,
                 "encoding": "jpeg", "data": base64.b64encode(b"JPEG-PIXELS").decode()},
                {"target": {"instance_id": "left", "capability": "state"},
                 "timestamp_unix_ns": 1700000000000000000,
                 "values": {"position": 0.5}},
            ],
        },
    }


def test_rap_obs_refs_and_none_never_put_raw_pixels_in_json():
    raw_pixels = (base64.b64encode(b"PNG-PIXELS").decode(),
                  base64.b64encode(b"JPEG-PIXELS").decode())
    for mode in ("refs", "none"):
        shaped = platform_mcp._shape_rap_observation(copy.deepcopy(_obs_payload()), mode)
        text = json.dumps(shaped, ensure_ascii=False)
        assert '"data"' not in text
        assert all(raw not in text for raw in raw_pixels)
        samples = shaped["frame"]["samples"]
        assert samples[0]["media_type"] == "image/png"
        assert samples[0]["byte_length"] == len(b"PNG-PIXELS")
        if mode == "refs":
            assert samples[0]["ref"].startswith("attachment://rap-observation/")
            assert samples[1]["ref"].startswith("attachment://rap-observation/")
            assert "frame/camera_front" not in samples[0]["ref"]
            assert samples[0]["ref_kind"] == "rap_observation"
        else:
            assert "ref" not in samples[0]
            assert samples[0]["pixels_omitted"] is True


def test_rap_obs_ref_roundtrips_exact_bytes_not_camera_latest(monkeypatch):
    class _Client:
        def rap(self, op, params, **kwargs):
            return copy.deepcopy(_obs_payload())

    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", _Client())
    shaped = platform_mcp.rap(op="obs", return_mode="refs")
    ref = shaped["frame"]["samples"][0]["ref"]
    assert ref.startswith("attachment://rap-observation/")

    calls = []
    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:9")

    def _never_http(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("RAP exact ref must resolve locally, not via /frames/latest")

    client.request = _never_http
    fetched = platform_mcp._client_attachment(client, ref, format="jpeg")
    assert calls == []
    assert fetched["ok"] is True and fetched["exact"] is True
    assert base64.b64decode(fetched["base64"]) == b"PNG-PIXELS"
    assert fetched["byte_length"] == len(b"PNG-PIXELS")
    # A different camera latest frame cannot satisfy or alter this ref.
    assert fetched["kind"] == "rap_observation"

    # Native/stdio path: the same local resolver feeds the MCP Image wrapper.
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", client)
    native = platform_mcp._core_attachment(ref, format="jpeg")
    if isinstance(native, list):
        content = native[0].to_image_content()
        encoded = content.data
        raw = encoded if isinstance(encoded, (bytes, bytearray)) else base64.b64decode(encoded)
        assert bytes(raw) == b"PNG-PIXELS"
        assert agent_mcp._content(native)[0]["type"] == "image"
    else:
        assert base64.b64decode(native["base64"]) == b"PNG-PIXELS"

    # Platform HTTP /mcp path: the in-process encoder resolves the same cache.
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": client)
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 31, "method": "tools/call",
        "params": {"name": "attachment", "arguments": {"ref": ref, "format": "jpeg"}}})
    assert status == 200 and response["result"]["isError"] is False
    image = next(block for block in response["result"]["content"]
                 if block["type"] == "image")
    assert base64.b64decode(image["data"]) == b"PNG-PIXELS"


def test_rap_obs_ref_reports_expired_and_not_found(monkeypatch):
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", type("C", (), {
        "rap": lambda self, op, params, **kwargs: copy.deepcopy(_obs_payload())})())
    shaped = platform_mcp.rap(op="obs", return_mode="refs")
    sample = shaped["frame"]["samples"][0]
    token = sample["ref"].rsplit("/", 1)[-1]
    entry, state = platform_mcp._rap_obs_cache_lookup(token)
    assert state == "ok" and entry is not None
    entry["expires_at"] = 0
    expired = platform_mcp._rap_observation_attachment(sample["ref"], "meta")
    assert expired["ok"] is False and expired["status"] == 410
    assert expired["code"] == "rap_observation_expired"
    missing = platform_mcp._rap_observation_attachment(
        "attachment://rap-observation/never-existed", "meta")
    assert missing["ok"] is False and missing["status"] == 404
    assert missing["code"] == "rap_observation_not_found"


def test_rap_obs_cache_count_limit_evicts_oldest(monkeypatch):
    monkeypatch.setattr(platform_mcp, "RAP_OBS_CACHE_MAX_ITEMS", 1)
    first, _, _ = platform_mcp._rap_obs_cache_store(
        base64.b64encode(b"FIRST").decode(), "image/png", frame_id="first")
    second, _, _ = platform_mcp._rap_obs_cache_store(
        base64.b64encode(b"SECOND").decode(), "image/png", frame_id="second")
    assert first and second and first != second
    assert platform_mcp._rap_obs_cache_lookup(first)[1] == "expired"
    entry, state = platform_mcp._rap_obs_cache_lookup(second)
    assert state == "ok" and entry["data"] == b"SECOND"


def test_rap_obs_over_budget_or_unsupported_media_has_actionable_reason(monkeypatch):
    monkeypatch.setattr(platform_mcp, "RAP_OBS_CACHE_MAX_SAMPLE_BYTES", 1)
    shaped = platform_mcp._shape_rap_observation(copy.deepcopy(_obs_payload()), "refs")
    sample = shaped["frame"]["samples"][0]
    assert sample["ref"] is None
    assert "超过单样本上限" in sample["ref_unavailable"]

    payload = copy.deepcopy(_obs_payload())
    payload["frame"]["samples"][0]["encoding"] = "raw"
    payload["frame"]["samples"][0]["data"] = base64.b64encode(b"RAW").decode()
    shaped = platform_mcp._shape_rap_observation(payload, "refs")
    sample = shaped["frame"]["samples"][0]
    assert sample["ref"] is None
    assert "不支持的媒体类型" in sample["ref_unavailable"]


def test_rap_obs_inline_uses_image_blocks_and_strips_duplicate_base64(monkeypatch):
    monkeypatch.setattr(platform_mcp, "_image_block",
                        lambda payload: {"type": "image",
                                         "data": payload["base64"],
                                         "mimeType": payload["content_type"]})
    shaped = platform_mcp._shape_rap_observation(copy.deepcopy(_obs_payload()), "inline")
    assert isinstance(shaped, list)
    assert [block["type"] for block in shaped[:-1]] == ["image", "image"]
    text = json.dumps(shaped[-1], ensure_ascii=False)
    assert all(raw not in text for raw in (
        base64.b64encode(b"PNG-PIXELS").decode(),
        base64.b64encode(b"JPEG-PIXELS").decode()))
    assert shaped[-1]["frame"]["samples"][0]["image_block"] is True


def test_rap_obs_inline_neutral_fallback_for_platform_encoder(monkeypatch):
    """Without the optional ``mcp`` SDK, /mcp still emits native image blocks."""
    monkeypatch.setattr(platform_mcp, "_image_block", lambda payload: None)
    shaped = platform_mcp._shape_rap_observation(copy.deepcopy(_obs_payload()), "inline")
    assert shaped["_rap_payload"]["frame"]["samples"][0]["image_block"] is True
    content = agent_mcp._content(shaped)
    assert [block["type"] for block in content] == ["image", "image", "text"]
    text = content[-1]["text"]
    assert "PNG-PIXELS" not in text and "JPEG-PIXELS" not in text
    assert '"data"' not in text


def test_rap_tool_wires_return_mode_and_rejects_unknown_mode(monkeypatch):
    class _Client:
        def __init__(self):
            self.calls = []

        def rap(self, op, params, **kwargs):
            self.calls.append((op, dict(params)))
            return copy.deepcopy(_obs_payload())

    client = _Client()
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", client)
    refs = platform_mcp.rap(op="obs", return_mode="refs")
    assert client.calls[-1][1]["return_mode"] == "refs"
    assert '"data"' not in json.dumps(refs, ensure_ascii=False)
    invalid = platform_mcp.rap(op="obs", return_mode="bogus")
    assert invalid["ok"] is False and invalid["code"] == "invalid_arguments"
    assert len(client.calls) == 1, "invalid return_mode must fail before any RPC"


def test_platform_control_rap_obs_alias_also_honors_return_mode(monkeypatch):
    class _Client:
        def call(self, domain, operation, payload, **kwargs):
            return copy.deepcopy(_obs_payload())

    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", _Client())
    shaped = platform_mcp.platform_control(
        "rap", operation="obs", payload={"return_mode": "none"})
    text = json.dumps(shaped, ensure_ascii=False)
    assert '"data"' not in text
    assert shaped["frame"]["samples"][0]["pixels_omitted"] is True


def _large_registries() -> dict:
    return {
        "system0": {
            "ok": True,
            "selected": "desk",
            "machine": {"ok": True, "id": "desk"},
            "machines": [{"id": f"m{i}", "payload": "x" * 200} for i in range(300)],
            "options": [{"id": f"o{i}", "payload": "y" * 200} for i in range(300)],
            "camera_streams": [{"id": "camera_front"}] * 3,
        },
        "action_backends": {
            "default": "a",
            "options": [{"id": f"b{i}", "uri": "w" * 100} for i in range(20)],
        },
        "watcher_schemes": [{"id": f"w{i}", "defaults": {"x": "z" * 200}}
                            for i in range(10)],
        "monitor_schemes": {"options": ["none", "mid_term"]},
        "xr_harness": {"auto_launch": False},
    }


def test_registry_budget_uses_summary_and_reports_accurate_warning(monkeypatch):
    big = _large_registries()
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "registries",
                        lambda section, ctx: (copy.deepcopy(big), []))
    payload, code = agent_surface.platform_read_payload(
        {"sections": "registries", "budget_bytes": 2000})
    assert code == 200
    assert payload["truncated"] is True
    section = payload["sections"]["registries"]
    assert section["system0"]["slim"] is True
    assert section["system0"]["machines"] == 300
    assert not isinstance(section["system0"]["machines"], list)
    assert len(json.dumps(payload["sections"], ensure_ascii=False).encode()) <= 2000
    warning = " ".join(payload["warnings"])
    assert "budget_bytes=2000" in warning
    assert "registries" in warning
    assert "压缩后" in warning


def test_budget_100_terminates_and_reports_metadata_floor(monkeypatch):
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "registries",
                        lambda section, ctx: (copy.deepcopy(_large_registries()), []))
    payload, _ = agent_surface.platform_read_payload(
        {"sections": "registries", "budget_bytes": 100})
    assert payload["truncated"] is True
    section = payload["sections"]["registries"]
    assert section["section"] == "registries" and section["truncated"] is True
    warning = " ".join(payload["warnings"])
    assert "budget_bytes=100" in warning
    assert "metadata 下限" in warning


def test_budget_100_multiple_sections_terminates_and_preserves_usable(monkeypatch):
    tasks = {"page": {"offset": 0, "limit": 50},
             "tasks": {"tasks": [{"task_id": f"run-{i}", "pad": "x" * 200}
                                 for i in range(50)]}}
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "registries",
                        lambda section, ctx: (copy.deepcopy(_large_registries()), []))
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "tasks",
                        lambda section, ctx: (copy.deepcopy(tasks), []))
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "lock",
                        lambda section, ctx: ({"ok": True, "locked": False}, []))
    payload, _ = agent_surface.platform_read_payload(
        {"sections": "registries,tasks,lock", "budget_bytes": 100})
    assert payload["truncated"] is True
    # The tiny section is still usable rather than being needlessly stubbed.
    assert payload["sections"]["lock"] == {"ok": True, "locked": False}
    # Once the metadata floor cannot fit, at least one remaining section keeps
    # its compacted data instead of every section being destroyed.
    registries_stub = payload["sections"]["registries"].get("section") == "registries"
    tasks_stub = payload["sections"]["tasks"].get("section") == "tasks"
    assert not (registries_stub and tasks_stub)
    warning = " ".join(payload["warnings"])
    assert "budget_bytes=100" in warning
    assert "metadata 下限" in warning


def test_budget_compacts_tasks_and_events_without_silent_drops(monkeypatch):
    tasks = {"page": {"offset": 0, "limit": 50},
             "tasks": {"tasks": [{"task_id": f"run-{i}", "pad": "x" * 200}
                                 for i in range(50)]}}
    events = {"events": {"events": [{"type": "tick", "pad": "y" * 200}
                                    for _ in range(200)]}}
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "tasks",
                        lambda section, ctx: (copy.deepcopy(tasks), []))
    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "events",
                        lambda section, ctx: (copy.deepcopy(events), []))
    payload, _ = agent_surface.platform_read_payload(
        {"sections": "tasks,events", "budget_bytes": 2000})
    assert payload["truncated"] is True
    assert len(payload["sections"]["tasks"]["tasks"]["tasks"]) <= 10
    events_section = payload["sections"]["events"]
    if "events" in events_section:
        assert len(events_section["events"]["events"]) <= 100
    else:
        # For a very small budget the explicit structure-only stub is allowed;
        # it must say what happened rather than silently returning everything.
        assert events_section["section"] == "events"
        assert events_section["truncated"] is True
    warning = " ".join(payload["warnings"])
    assert "tasks" in warning and "events" in warning


def test_get_mcp_is_405_json_not_spa_html():
    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/mcp")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=3)
        response = excinfo.value
        assert response.code == 405
        assert "application/json" in (response.headers.get("Content-Type") or "")
        body = json.loads(response.read())
        assert body["ok"] is False and body["method"] == "POST"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def test_post_mcp_malformed_json_keeps_jsonrpc_error_shape():
    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_port}/mcp", data=b"{not-json",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=3) as response:
            assert response.status == 200
            body = json.load(response)
        assert body["jsonrpc"] == "2.0"
        assert body["id"] is None
        assert body["error"]["code"] == -32000
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def test_missing_tool_argument_gets_concise_schema_error(monkeypatch):
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": object())
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 10, "method": "tools/call",
        "params": {"name": "motion_action", "arguments": {}}})
    assert status == 200
    result = response["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "invalid_arguments" in text
    assert "action" in text and "required" in text
    assert "TypeError" not in text


def test_wrong_tool_argument_type_and_non_object_arguments_are_concise(monkeypatch):
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": object())
    response, _ = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 11, "method": "tools/call",
        "params": {"name": "motion_action", "arguments": {"action": 5}}})
    assert response["result"]["isError"] is True
    assert "$.action" in response["result"]["content"][0]["text"]

    response, _ = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 12, "method": "tools/call",
        "params": {"name": "platform_read", "arguments": ["not", "an", "object"]}})
    assert response["result"]["isError"] is True
    assert "arguments" in response["result"]["content"][0]["text"]


def test_cards_get_missing_card_returns_clear_error(monkeypatch):
    payload = {"ok": True, "sections": {"cards": {"picked": {
        "tc-missing": {"ok": False, "error": "card not found"}}}}}
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", object())
    monkeypatch.setattr(platform_mcp, "_core_read", lambda **kwargs: copy.deepcopy(payload))
    result = platform_mcp.cards(op="get", card_id="tc-missing")
    assert result["ok"] is False
    assert result["code"] == "card_not_found"
    assert "tc-missing" in result["error"]


class _DispatchClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def _control_headers(self, **kwargs):
        return {}

    def request(self, method, path, body=None, headers=None, timeout_s=None):
        self.calls.append((method, path, dict(body or {})))
        return copy.deepcopy(self.payload)


def test_cards_dispatch_execute_failed_nested_status_is_a_tool_error(monkeypatch):
    dispatch_id = "dispatch-abcdef1234567890"
    receipt = {
        "ok": True,
        "dispatch": {
            "dispatch_id": dispatch_id,
            "status": "failed",
            "run": {"ok": False, "error": "robot preflight failed", "started": False},
        },
        "started": False,
        "task_id": "run-failed-1",
    }
    client = _DispatchClient(receipt)
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", client)
    result = platform_mcp.cards(op="dispatch_execute", dispatch_id=dispatch_id,
                                confirm=True, operator_id="operator-1")
    assert result["ok"] is False
    assert result["code"] == "dispatch_failed"
    assert result["dispatch_status"] == "failed"
    assert result["dispatch"]["status"] == "failed"
    assert result["dispatch"]["run"]["error"] == "robot preflight failed"
    assert result["task_id"] == "run-failed-1"
    assert "robot preflight failed" in result["error"]


def test_cards_dispatch_execute_failure_surfaces_isError_through_mcp(monkeypatch):
    dispatch_id = "dispatch-abcdef1234567890"
    receipt = {
        "ok": True,
        "dispatch": {"dispatch_id": dispatch_id, "status": "failed",
                     "run": {"ok": False, "error": "start rejected"}},
        "started": False,
    }
    client = _DispatchClient(receipt)
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": client)
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 30, "method": "tools/call",
        "params": {"name": "cards", "arguments": {
            "op": "dispatch_execute", "dispatch_id": dispatch_id,
            "confirm": True, "operator_id": "operator-1"}}})
    assert status == 200
    result = response["result"]
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert payload["ok"] is False and payload["code"] == "dispatch_failed"
    assert payload["dispatch"]["status"] == "failed"
    assert payload["dispatch"]["run"]["error"] == "start rejected"


def test_cards_dispatch_execute_distinguishes_confirmation_and_pending(monkeypatch):
    dispatch_id = "dispatch-abcdef1234567890"
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", _DispatchClient({}))
    confirmation = platform_mcp.cards(
        op="dispatch_execute", dispatch_id=dispatch_id, confirm=False)
    assert confirmation["ok"] is False
    assert confirmation["code"] == "confirmation_required"
    assert confirmation["needs_confirmation"] is True
    assert confirmation["status"] == "confirmation_required"

    pending_client = _DispatchClient({
        "ok": True,
        "dispatch": {"dispatch_id": dispatch_id, "status": "pending_confirmation"},
    })
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", pending_client)
    pending = platform_mcp.cards(
        op="dispatch_execute", dispatch_id=dispatch_id,
        confirm=True, operator_id="operator-1")
    assert pending["ok"] is True and pending["pending"] is True
    assert pending["code"] == "dispatch_pending"
    assert pending["dispatch"]["status"] == "pending_confirmation"
