"""Focused queue-budget regressions for the compact wire and /run receipt.

The natural DSH trace submits ``motion(op="run", params={"mode":"queue",
"rounds":2,...})``.  Queue mode used to ignore that explicit budget (and had
no canonical ``cycles`` field), so the platform silently ran its saved default.
These tests pin the normalization rules, the no-dispatch guarantee on bad
budgets, and the one visible ``effective.cycles`` receipt.
"""
from __future__ import annotations

import json

import pytest

import agent_mcp
import mcp_wire
import platform_mcp


class _QueueClient:
    def __init__(self):
        self.calls = []

    def queue_run(self, request, **kwargs):
        self.calls.append((dict(request), dict(kwargs)))
        return {"ok": True, "accepted": True, "started": True,
                "task_id": "run-queue", "cycles": request.get("cycles")}

    def motion_run(self, body, **kwargs):
        self.calls.append((dict(body), dict(kwargs)))
        return {"ok": True, "mode": body.get("mode")}


class _QueueTransport:
    """Minimal ControlPlaneClient surface used by _client_queue_run."""

    def __init__(self, payload):
        self.payload = dict(payload)
        self.posted = None

    def _control_headers(self, **kwargs):
        return {}

    def request(self, method, path, *, body=None, headers=None, query=None,
                timeout_s=None):
        if method == "POST" and path == "/run":
            self.posted = dict(body or {})
            return dict(self.payload)
        if method == "GET" and path == "/mails":
            return {}
        raise AssertionError((method, path))

    def read(self, params, **kwargs):
        return {"sections": {"runtime": {"runtime": {"phase": "running"}}}}


def _queue(**kwargs):
    client = _QueueClient()
    with platform_mcp.request_client(client):
        result = platform_mcp.motion_run(
            mode="queue", instruction="把仿真积木放进盒子",
            confirm=True, **kwargs)
    return result, client


def test_compact_route_moves_queue_fields_into_legacy_overrides():
    target, params = mcp_wire.route("motion", {
        "op": "run",
        "params": {"mode": "queue", "instruction": "x", "cycles": 2,
                   "watcher_scheme": "agent", "confirm": True},
    })
    assert target == "motion_run"
    assert params["mode"] == "queue"
    # The frozen legacy motion_run schema has no top-level cycles; the same
    # value reaches the unchanged implementation through its overrides object.
    assert "cycles" not in params and "watcher_scheme" not in params
    assert params["overrides"] == {"cycles": 2, "watcher_scheme": "agent"}


def test_compact_route_rejects_conflicting_queue_overrides():
    for params in (
            {"mode": "queue", "cycles": 2, "overrides": {"cycles": 3}},
            {"mode": "queue", "vla_backend": "new-model", "overrides": {"vla_backend": "old-model"}},
            {"mode": "queue", "watcher_scheme": "agent",
             "overrides": {"watcher_scheme": "none"}}):
        with pytest.raises(ValueError, match="冲突"):
            mcp_wire.route("motion", {"op": "run", "params": params})


@pytest.mark.parametrize("override", [2.0, True, "2", ""])
def test_compact_route_does_not_replace_invalid_equal_looking_override(override):
    with pytest.raises(ValueError, match="冲突"):
        mcp_wire.route("motion", {
            "op": "run",
            "params": {"mode": "queue", "cycles": 2,
                       "overrides": {"cycles": override}},
        })


def test_compact_route_replaces_only_absent_or_none_queue_override():
    _target, params = mcp_wire.route("motion", {
        "op": "run",
        "params": {"mode": "queue", "cycles": 2,
                   "overrides": {"cycles": None}},
    })
    assert params["overrides"]["cycles"] == 2


def test_compact_route_accepts_equal_queue_overrides_without_duplication():
    _target, params = mcp_wire.route("motion", {
        "op": "run",
        "params": {"mode": "queue", "cycles": 2,
                   "overrides": {"cycles": 2, "watcher_scheme": "agent"},
                   "watcher_scheme": "agent"},
    })
    assert params["overrides"] == {"cycles": 2, "watcher_scheme": "agent"}


def test_non_queue_motion_does_not_rewrite_cycles():
    _target, params = mcp_wire.route("motion", {
        "op": "run", "params": {"mode": "action", "cycles": 2}})
    assert params["cycles"] == 2 and "overrides" not in params


def test_compact_call_executes_the_queue_with_cycles_once():
    client = _QueueClient()
    with platform_mcp.request_client(client):
        result = mcp_wire.call("motion", {
            "op": "run",
            "params": {"mode": "queue", "instruction": "把仿真积木放进盒子",
                       "cycles": 2, "confirm": True},
        })
    assert result["ok"] is True
    assert client.calls[0][0]["cycles"] == 2


def test_queue_selects_a_registered_vla_in_one_call():
    client = _QueueClient()
    params = {"mode": "queue", "instruction": "Pick up the cup.",
              "vla_backend": "new-model", "confirm": True}
    with platform_mcp.request_client(client):
        result = mcp_wire.call("motion", {"op": "run", "params": params})
    assert result["ok"]
    assert len(client.calls) == 1
    assert client.calls[0][0]["vla_backend"] == "new-model"


@pytest.mark.parametrize("invalid", ["wss://example.test", "", None, 42])
def test_queue_vla_backend_requires_a_model_id(invalid):
    with pytest.raises(ValueError, match="模型 ID"):
        mcp_wire.route("motion", {"op": "run", "params": {"mode": "queue", "vla_backend": invalid}})


def test_compact_call_rejects_conflicting_aliases_without_dispatch():
    client = _QueueClient()
    with platform_mcp.request_client(client):
        result = mcp_wire.call("motion", {
            "op": "run",
            "params": {"mode": "queue", "instruction": "x", "cycles": 2,
                       "rounds": 3, "confirm": True},
        })
    assert result["ok"] is False
    assert result["outcome"] == "not_dispatched"
    assert client.calls == []


def test_queue_cycles_is_the_budget_passed_to_run():
    result, client = _queue(cycles=2)
    assert result["ok"] is True
    assert client.calls[0][0]["cycles"] == 2
    assert client.calls[0][1]["confirm"] is True


def test_explicit_legacy_rounds_is_normalized_to_cycles():
    _result, client = _queue(rounds=2)
    assert client.calls[0][0]["cycles"] == 2


def test_existing_overrides_cycles_channel_is_kept():
    _result, client = _queue(overrides={"cycles": 2})
    assert client.calls[0][0]["cycles"] == 2


def test_equal_explicit_budgets_collapse_to_one_cycles_value():
    _result, client = _queue(cycles=2, rounds=2,
                             overrides={"cycles": 2})
    assert client.calls[0][0]["cycles"] == 2


def test_queue_default_does_not_inject_a_budget():
    _result, client = _queue()
    assert "cycles" not in client.calls[0][0]


@pytest.mark.parametrize("kwargs", [
    {"cycles": 2, "rounds": 3},
    {"cycles": 2, "overrides": {"cycles": 3}},
    {"rounds": 2, "overrides": {"cycles": 3}},
    {"cycles": 2.5},
    {"cycles": "2"},
    {"cycles": True},
    {"cycles": 0},
    {"cycles": 2001},
    {"rounds": 2.5},
    {"rounds": 0},
    {"overrides": {"cycles": 2.5}},
])
def test_bad_or_conflicting_queue_budget_is_rejected_before_dispatch(kwargs):
    result, client = _queue(**kwargs)
    assert result["ok"] is False
    assert result["code"] == "validation_failed"
    assert result["outcome"] == "not_dispatched"
    assert result["dispatched"] is False
    assert client.calls == [], "bad queue budget must not reach /run"


def test_direct_action_rounds_keep_their_existing_meaning():
    client = _QueueClient()
    with platform_mcp.request_client(client):
        platform_mcp.motion_run(mode="action", instruction="x", rounds=3,
                                confirm=True)
        platform_mcp.motion_run(mode="infer", instruction="x")
    assert client.calls[0][0]["rounds"] == 3
    assert client.calls[1][0]["rounds"] == 1


def test_queue_receipt_shows_effective_cycles_once_and_human_backend_null():
    transport = _QueueTransport({
        "ok": True, "accepted": True, "started": True,
        "task_id": "run-human", "cycles": 2, "vla_backend": "resolved-model",
        "execution_scheme": "model", "watcher_scheme": "human",
        "watcher_backend": "kimi", "watcher_backend_effective": None,
        "run_mode": "joint", "instruction": "把仿真积木放进盒子",
    })
    result = platform_mcp._client_queue_run(
        transport, {"mode": "queue", "instruction": "x", "cycles": 2},
        confirm=True)
    effective = result["effective"]
    assert effective["cycles"] == 2
    assert effective["vla_backend"] == "resolved-model"
    assert effective["watcher_backend"] is None
    assert "cycles" not in result, "budget is reported once, inside effective"
    assert transport.posted == {"mode": "queue", "instruction": "x",
                                "cycles": 2}


def test_mail_hint_cursor_is_quoted_and_copies_into_canonical_read():
    hint = platform_mcp._mail_hint("run-mail", since=1)
    assert '"since":"1"' in hint and '"since":1' not in hint
    copied = json.loads(hint.split("params=", 1)[1][:-1])
    target, params = mcp_wire.route(
        "platform", {"op": "read", "params": copied})
    assert target == "platform_read"
    assert params["since"] == "1" and isinstance(params["since"], str)


def test_subscription_hint_cursor_is_quoted_for_scope_all():
    class _Mails:
        def request(self, method, path, **kwargs):
            assert (method, path) == ("GET", "/mails")
            return {"cursor": 1}

    hint = platform_mcp._subscription_hint(_Mails(), "")
    assert hint["mode"] == "cursor"
    assert '"since":"1"' in hint["next"]
    copied = json.loads(hint["next"].split("params=", 1)[1][:-1])
    _target, params = mcp_wire.route(
        "platform", {"op": "read", "params": copied})
    assert params["since"] == "1"


@pytest.mark.parametrize("since, expected", [
    (0, "0"), (1, "1"), (17, "17"), ("1", "1"), ("017", "017"),
])
def test_canonical_mail_cursor_normalizes_integer_but_keeps_strings(since, expected):
    _target, params = mcp_wire.route("platform", {
        "op": "read", "params": {"sections": "mail", "since": since}})
    assert params["since"] == expected
    assert isinstance(params["since"], str)


def test_canonical_mail_cursor_from_an_old_receipt_reaches_the_client(monkeypatch):
    class _ReadClient:
        def __init__(self):
            self.seen = []

        def read(self, params, **kwargs):
            self.seen.append(dict(params))
            return {"ok": True, "sections": {"mail": {"rows": []}}}

    client = _ReadClient()
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": client)
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "platform", "arguments": {
            "op": "read",
            "params": {"sections": "mail", "task_id": "run-04a7294a90bc",
                       "since": 1, "wait_s": 25},
        }}})
    assert status == 200, response
    result = response["result"]
    assert result.get("isError") is not True, result
    assert client.seen[0]["since"] == "1"


@pytest.mark.parametrize("since", [True, False, 1.5, None, {"n": 1}])
def test_canonical_mail_cursor_rejects_booleans_and_other_non_integers(since):
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "platform", "arguments": {
            "op": "read", "params": {"sections": "mail", "since": since},
        }}})
    assert status == 200, response
    result = response["result"]
    assert result["isError"] is True, result
    problem = json.loads(result["content"][0]["text"])
    assert problem["code"] == "invalid_arguments"
    assert problem["path"] == "$.since"
