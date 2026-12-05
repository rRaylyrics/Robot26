"""Protocol-level regressions for MCP lock, write-CAS and actor trust.

These tests deliberately start the real platform ``Handler`` on a random
loopback port and drive the platform-owned ``/mcp`` JSON-RPC endpoint.  They
therefore exercise the same two-hop path a host uses (MCP -> loopback REST ->
control plane) instead of calling domain helpers directly.

Scope (2026-11-09 MCP control QA):
* ``platform_control(domain="lock")`` honours scoped domains/TTL, returns a
  usable token only to the private acquire/renew caller, and public reads never
  expose it;
* ``platform_write(expected_revision=...)`` is a real compare-and-swap under the
  write lease, including per-change settings tokens and stale multi-change
  requests (no partial mutation, no revision bump);
* an MCP caller cannot self-assert ``actor=operator`` via tool arguments or the
  ``X-Control-Actor`` HTTP header, while REST/UI operator policy administration
  keeps working.
"""
from __future__ import annotations

import json
import pathlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402,F401  (must precede server)
from client.http_api import create_server
import server  # noqa: E402
import platform_mcp  # noqa: E402
import agent_mcp  # noqa: E402
import control_mcp  # noqa: E402
from domains import agent_surface  # noqa: E402


@pytest.fixture()
def live_server(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MCP_ACTOR", "agent")
    with mock.patch.object(server.Handler, "log_message", lambda *args: None):
        httpd = create_server("127.0.0.1", 0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


@pytest.fixture(autouse=True)
def clean_policy_and_lock():
    old = control_plane.get_policy()
    control_plane.set_policy(False, updated_by="mcp-control-qa")
    yield
    state = control_plane.lock_snapshot()
    token = state.get("token")
    if token:
        try:
            control_plane.release_lock(token, force=True)
        except Exception:  # noqa: BLE001 - teardown must not mask failures
            pass
    control_plane.set_policy(bool(old.get("agent_mutations_locked")),
                             updated_by="mcp-control-qa-restore")


def _post_json(url: str, body: dict, headers: dict | None = None) -> tuple[dict, int]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response), response.status
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8") or "{}"), exc.code


def _get_json(url: str, headers: dict | None = None) -> tuple[dict, int]:
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response), response.status


def _mcp_tool(base: str, name: str, arguments: dict, *,
              actor_header: str = "") -> tuple[dict, bool]:
    headers = {"X-Control-Actor": actor_header} if actor_header else None
    response, status = _post_json(f"{base}/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, headers)
    assert status == 200, response
    result = response["result"]
    text = result["content"][0]["text"]
    return json.loads(text), bool(result.get("isError"))


def test_lock_scoped_ttl_private_token_and_public_reads(live_server):
    payload, is_error = _mcp_tool(live_server, "platform_control", {
        "domain": "lock", "operation": "acquire", "owner": "qa-owner",
        "payload": {"domains": ["settings"], "ttl_s": 15},
    })
    assert not is_error and payload["ok"], payload
    lock = payload["lock"]
    token = lock["token"]
    assert lock["owner"] == "qa-owner"
    assert token and token != "***", lock
    assert lock["domains"] == ["settings"], lock
    assert 0 < lock["ttl_s"] <= 15, lock

    # Public reads (REST GET and the MCP lock section) never disclose it.
    public_rest, _ = _get_json(f"{live_server}/control-plane/lock")
    assert public_rest["lock"]["token"] is None
    public_mcp, _ = _mcp_tool(live_server, "platform_read", {"sections": "lock"})
    assert public_mcp["sections"]["lock"]["token"] in (None, "")

    # The caller can take the token back through either the top-level or the
    # nested payload spelling and actually renew/release the same lease.
    renewed, is_error = _mcp_tool(live_server, "platform_control", {
        "domain": "lock", "operation": "renew", "lock_token": token,
        "payload": {"ttl_s": 15},
    })
    assert not is_error and renewed["ok"], renewed
    assert renewed["lock"]["token"] == token
    released, is_error = _mcp_tool(live_server, "platform_control", {
        "domain": "lock", "operation": "release",
        "payload": {"lock_token": token},
    })
    assert not is_error and released["ok"], released
    expired, is_error = _mcp_tool(live_server, "platform_control", {
        "domain": "lock", "operation": "renew", "lock_token": token,
        "payload": {"ttl_s": 15},
    })
    assert is_error and expired["status"] == 409, expired
    assert expired["details"]["code"] == "invalid_lock_token", expired


def test_expected_revision_is_a_real_cas_and_stale_is_atomic(live_server):
    read, _ = _mcp_tool(live_server, "platform_read", {"sections": "settings"})
    revision = read["revisions"]["settings"]
    values = read["sections"]["settings"]["values"]
    before = values["judge_interval_s"]["value"]
    target = 0.35 if before != 0.35 else 0.45

    written, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "expected_revision": revision,
    })
    assert not is_error and written["ok"], written
    new_revision = written["revision"]
    assert new_revision == revision + 1, (revision, new_revision)

    # A stale top-level token must not mutate anything, nor bump the revision,
    # even when the transaction contains multiple otherwise-valid changes.
    stale, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [
            {"path": "settings.judge_interval_s", "value": before},
            {"path": "settings.enforce_stop", "value": True},
        ],
        "expected_revision": new_revision - 1,
    })
    assert is_error and stale["details"]["code"] == "revision_conflict", stale
    assert stale["details"]["revision"] == new_revision, stale

    after, _ = _mcp_tool(live_server, "platform_read", {"sections": "settings"})
    assert after["revisions"]["settings"] == new_revision
    assert after["sections"]["settings"]["values"]["judge_interval_s"]["value"] == target

    # A stale per-change settings token is checked before the first mutation.
    per_change, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [
            {"path": "settings.judge_interval_s", "value": before},
            {"path": "settings.enforce_stop", "value": True,
             "expected_revision": new_revision + 5},
        ],
    })
    assert is_error and per_change["details"]["code"] == "revision_conflict", per_change
    unchanged, _ = _mcp_tool(live_server, "platform_read", {"sections": "settings"})
    assert unchanged["revisions"]["settings"] == new_revision
    assert unchanged["sections"]["settings"]["values"]["judge_interval_s"]["value"] == target

    # Restore the seed value with the current token so this test file does not
    # leak a setting into the rest of the isolated suite.
    restored, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": before}],
        "expected_revision": new_revision,
    })
    assert not is_error and restored["ok"], restored


def test_failed_multi_change_rolls_back_without_revision_bump(live_server, monkeypatch):
    read, _ = _mcp_tool(live_server, "platform_read", {"sections": "settings"})
    baseline = read["revisions"]["settings"]
    before = read["sections"]["settings"]["values"]["judge_interval_s"]["value"]
    target = 0.35 if before != 0.35 else 0.45

    def failing_ui(change):
        raise agent_surface._SurfaceError("模拟第二项失败", code="simulated_failure")

    monkeypatch.setitem(agent_surface.__dict__, "_write_ui", failing_ui)
    failed, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [
            {"path": "settings.judge_interval_s", "value": target},
            {"path": "ui.prefs.asr_enabled", "value": True},
        ],
        "expected_revision": baseline,
    })
    assert is_error and failed["details"]["rolled_back"] is True, failed
    after, _ = _mcp_tool(live_server, "platform_read", {"sections": "settings"})
    assert after["revisions"]["settings"] == baseline, after["revisions"]
    assert after["sections"]["settings"]["values"]["judge_interval_s"]["value"] == before


def test_mcp_cannot_self_assert_operator_but_rest_operator_can(live_server):
    # Tool argument and HTTP header both claim operator; neither may change the
    # operator policy.  The MCP role is bound once by the transport entry.
    denied, is_error = _mcp_tool(live_server, "platform_control", {
        "domain": "policy", "operation": "set",
        "payload": {"agent_mutations_locked": True},
        "actor": "operator",
    }, actor_header="operator")
    assert is_error and denied["status"] == 403, denied
    assert denied["details"]["code"] == "operator_required", denied
    assert control_plane.get_policy()["agent_mutations_locked"] is False

    # REST/UI operator administration keeps its existing behavior.
    allowed, status = _post_json(
        f"{live_server}/control-plane/policy",
        {"operation": "set", "agent_mutations_locked": True},
        {"X-Control-Actor": "operator"},
    )
    assert status == 200 and allowed["policy"]["agent_mutations_locked"] is True
    reset, status = _post_json(
        f"{live_server}/control-plane/policy",
        {"operation": "set", "agent_mutations_locked": False},
        {"X-Control-Actor": "operator"},
    )
    assert status == 200 and reset["policy"]["agent_mutations_locked"] is False


def test_fastmcp_tool_actor_argument_is_ignored():
    """The stdio/FastMCP surface binds actor at the client, not per call."""

    class _RecordingClient(platform_mcp.ControlPlaneClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:5006", actor="agent")
            self.seen = []

        def call(self, domain, operation="get", payload=None, **kwargs):
            self.seen.append((domain, operation, dict(payload or {}), kwargs))
            return {"ok": True, "domain": domain, "operation": operation}

    import asyncio

    client = _RecordingClient()
    mcp = platform_mcp.build_mcp(client, rap_tools=False)
    try:
        asyncio.run(mcp.call_tool("platform", {
            "op": "control", "params": {
                "domain": "policy", "operation": "set",
                "payload": {"agent_mutations_locked": True},
                "actor": "operator",
            },
        }))
    finally:
        platform_mcp._DEFAULT_CLIENT = None
    domain, operation, payload, kwargs = client.seen[-1]
    assert (domain, operation) == ("policy", "set")
    assert kwargs.get("actor") == ""
    assert "actor" not in payload

def _acquire_settings_lock(base: str, owner: str = "qa-owner") -> str:
    payload, is_error = _mcp_tool(base, "platform_control", {
        "domain": "lock", "operation": "acquire", "owner": owner,
        "payload": {"domains": ["settings"], "ttl_s": 30},
    })
    assert not is_error and payload["ok"], payload
    return payload["lock"]["token"]


def _release_lock(base: str, token: str) -> None:
    released, is_error = _mcp_tool(base, "platform_control", {
        "domain": "lock", "operation": "release", "lock_token": token,
    })
    assert not is_error and released["ok"], released


def _settings_state(base: str) -> tuple[int, float]:
    read, _ = _mcp_tool(base, "platform_read", {"sections": "settings"})
    return (read["revisions"]["settings"],
            read["sections"]["settings"]["values"]["judge_interval_s"]["value"])


def test_garbage_token_cannot_bypass_policy_or_lease(live_server):
    revision, before = _settings_state(live_server)
    target = 0.35 if before != 0.35 else 0.45

    # No live lease at all: a non-empty garbage token is not a transient guard.
    denied, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "lock_token": "not-a-real-token",
    })
    assert is_error and denied["status"] == 409, denied
    assert denied["details"]["code"] == "invalid_lock_token", denied
    assert _settings_state(live_server) == (revision, before)

    # A valid token does not bypass the operator's autonomous-write policy.
    token = _acquire_settings_lock(live_server)
    locked, status = _post_json(
        f"{live_server}/control-plane/policy",
        {"operation": "set", "agent_mutations_locked": True},
        {"X-Control-Actor": "operator"},
    )
    assert status == 200 and locked["policy"]["agent_mutations_locked"] is True
    denied, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "lock_token": token,
        "expected_revision": revision,
    })
    assert is_error and denied["status"] == 423, denied
    assert denied["details"]["code"] == "agent_mutation_locked", denied
    assert _settings_state(live_server) == (revision, before)

    # Same answer for garbage: policy is checked first, so a token cannot make
    # the write look authorized while the operator lock is active.
    denied, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "lock_token": "not-a-real-token",
    })
    assert is_error and denied["status"] == 423, denied
    assert _settings_state(live_server) == (revision, before)

    reset, status = _post_json(
        f"{live_server}/control-plane/policy",
        {"operation": "set", "agent_mutations_locked": False},
        {"X-Control-Actor": "operator"},
    )
    assert status == 200 and reset["policy"]["agent_mutations_locked"] is False
    _release_lock(live_server, token)


def test_wrong_scope_token_is_rejected_without_mutation(live_server):
    payload, is_error = _mcp_tool(live_server, "platform_control", {
        "domain": "lock", "operation": "acquire", "owner": "cards-owner",
        "payload": {"domains": ["cards"], "ttl_s": 30},
    })
    assert not is_error and payload["ok"], payload
    token = payload["lock"]["token"]
    revision, before = _settings_state(live_server)
    target = 0.35 if before != 0.35 else 0.45
    denied, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "lock_token": token,
        "expected_revision": revision,
    })
    assert is_error and denied["status"] == 409, denied
    assert denied["details"]["code"] == "invalid_lock_token", denied
    assert _settings_state(live_server) == (revision, before)

    # A supplied owner must match the lease owner; token possession alone is
    # enough only when the caller does not claim a different owner.
    wrong_owner, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "lock_token": token,
        "owner": "different-owner",
        "expected_revision": revision,
    })
    assert is_error and wrong_owner["status"] == 409, wrong_owner
    assert wrong_owner["details"]["code"] == "invalid_lock_token", wrong_owner
    assert _settings_state(live_server) == (revision, before)
    _release_lock(live_server, token)


def test_same_token_concurrent_writes_only_one_commits(live_server):
    token = _acquire_settings_lock(live_server)
    revision, before = _settings_state(live_server)
    target_a = 0.35 if before != 0.35 else 0.45
    target_b = 0.55 if before != 0.55 else 0.65
    headers = {"X-Control-Lock": token, "X-Control-Actor": "agent"}
    barrier = threading.Barrier(2)

    def write(value: float):
        barrier.wait(timeout=5)
        return _post_json(
            f"{live_server}/agent-surface/write",
            {"changes": [{"path": "settings.judge_interval_s", "value": value}],
             "expected_revision": revision},
            headers,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=15)
                   for future in (pool.submit(write, target_a),
                                  pool.submit(write, target_b))]
    assert sorted(status for _body, status in results) == [200, 409], results
    failed = next(body for body, status in results if status == 409)
    assert failed["code"] == "revision_conflict", failed
    final_revision, final_value = _settings_state(live_server)
    assert final_revision == revision + 1, (revision, final_revision)
    assert final_value in {target_a, target_b}, final_value
    _release_lock(live_server, token)


def test_rest_config_post_and_patch_share_settings_lease(live_server):
    token = _acquire_settings_lock(live_server)
    revision, before = _settings_state(live_server)
    target = 0.35 if before != 0.35 else 0.45
    post_body, post_status = _post_json(
        f"{live_server}/api/v1/config", {"judge_interval_s": target})
    # _post_json always POSTs; issue a real PATCH separately.
    import urllib.request as _urllib_request

    request = _urllib_request.Request(
        f"{live_server}/api/v1/config",
        data=json.dumps({"values": {"judge_interval_s": target}}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="PATCH",
    )
    try:
        with _urllib_request.urlopen(request, timeout=10) as response:
            patch_body, patch_status = json.load(response), response.status
    except urllib.error.HTTPError as exc:
        patch_body = json.loads(exc.read().decode("utf-8") or "{}")
        patch_status = exc.code
    assert post_status == 423 and post_body["code"] == "config_locked", post_body
    assert patch_status == 423 and patch_body["code"] == "config_locked", patch_body
    assert _settings_state(live_server) == (revision, before)
    _release_lock(live_server, token)

    # REST/UI operator behavior remains available once the lease is gone.
    allowed, status = _post_json(
        f"{live_server}/api/v1/config",
        {"judge_interval_s": before, "expected_revision": revision},
        {"X-Control-Actor": "operator"},
    )
    assert status == 200 and allowed["revision"] == revision + 1, allowed


def test_fractional_and_unsupported_per_change_revisions_are_rejected(live_server):
    revision, before = _settings_state(live_server)
    target = 0.35 if before != 0.35 else 0.45
    fractional, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target}],
        "expected_revision": revision + 0.5,
    })
    assert is_error and fractional["status"] == 400, fractional
    assert fractional["details"]["code"] == "invalid_revision", fractional
    assert _settings_state(live_server) == (revision, before)

    unsupported, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "ui.prefs.asr_enabled", "value": True,
                     "expected_revision": revision}],
    })
    assert is_error and unsupported["status"] == 400, unsupported
    assert unsupported["details"]["code"] == "unsupported_expected_revision", unsupported
    assert _settings_state(live_server) == (revision, before)

    per_change_fractional, is_error = _mcp_tool(live_server, "platform_write", {
        "changes": [{"path": "settings.judge_interval_s", "value": target,
                     "expected_revision": revision + 0.25}],
    })
    assert is_error and per_change_fractional["status"] == 400, per_change_fractional
    assert per_change_fractional["details"]["code"] == "invalid_revision", per_change_fractional
    assert _settings_state(live_server) == (revision, before)


def test_settings_store_cas_is_effective_at_mutation(live_server):
    revision, before = _settings_state(live_server)
    stale, status = _post_json(
        f"{live_server}/settings",
        {"judge_interval_s": before, "expected_revision": revision - 1},
    )
    assert status == 409 and stale["revision"] == revision, stale
    assert _settings_state(live_server) == (revision, before)
    saved, status = _post_json(
        f"{live_server}/settings",
        {"judge_interval_s": before, "expected_revision": revision},
    )
    assert status == 200 and saved["revision"] == revision + 1, saved


def test_legacy_xr_tools_receive_the_bound_mcp_actor(monkeypatch):
    seen: list[str] = []

    def fake_call_tool(name, arguments, **kwargs):
        seen.append(kwargs.get("actor") or "")
        return {"ok": True, "name": name}

    monkeypatch.setattr(agent_mcp, "_legacy_tools_enabled", lambda: True)
    monkeypatch.setattr(agent_mcp, "_rap_tools", lambda client, actor="": [])
    monkeypatch.setattr(control_mcp, "call_tool", fake_call_tool)
    result = agent_mcp._call_tool("xr.config.patch", {}, actor="agent")
    assert result["isError"] is False
    result = agent_mcp._call_tool("xr.config.patch", {}, actor="operator")
    assert result["isError"] is False
    assert seen == ["agent", "operator"], seen
