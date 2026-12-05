"""Declarative human-input alias plugins: validation, discovery, normalization."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from plugins.extensions import PROFILE_ENV, build_registry  # noqa: E402
from plugins.human_inputs import (  # noqa: E402
    HUMAN_INPUT_PROTOCOL,
    REAL_INPUT_CHANNELS,
    HumanInputError,
    HumanInputTarget,
    aliases_for_channel,
    candidates,
    discover,
    normalize,
    parse_manifest,
    selection_diagnostics,
)

CHANNEL = "operator_input"


def _manifest(**overrides):
    data = {
        "schema": 1,
        "kind": "human-input",
        "id": "demo_aliases",
        "version": "1.0.0",
        "protocol": HUMAN_INPUT_PROTOCOL,
        "aliases": {"ok": "complete", "ng": "error"},
    }
    data.update(overrides)
    return data


def _package(root: Path, name: str, data) -> Path:
    child = root / name
    child.mkdir(parents=True)
    (child / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    return child


class _Registry:
    def __init__(self, *specs):
        self._specs = specs

    def selected(self, kind):
        return tuple(spec for spec in self._specs if spec.kind == kind)

    def resolve(self, kind, extension_id):
        for spec in self._specs:
            if spec.kind == kind and spec.id == extension_id:
                return spec
        return None


def _spec(target, *, extension_id=None, enabled=True, channel=CHANNEL):
    return SimpleNamespace(
        kind="human-input", id=extension_id or target.id,
        enabled=enabled, target=target, channel=channel)


def test_parse_and_discover_declarative_package(tmp_path):
    target = parse_manifest(_manifest())
    assert target.id == "demo_aliases"
    assert target.protocol == HUMAN_INPUT_PROTOCOL
    assert dict(target.aliases) == {"ok": "complete", "ng": "error"}

    root = tmp_path / "human"
    _package(root, "demo_aliases", _manifest())
    found, errors = discover(root)
    assert errors == ()
    assert [item.id for item in found] == ["demo_aliases"]

    specs, errors = candidates(root)
    assert errors == ()
    [spec] = specs
    assert spec.kind == "human-input"
    assert spec.id == "demo_aliases"
    assert spec.version == "1.0.0"
    assert spec.protocol == HUMAN_INPUT_PROTOCOL
    assert spec.target.id == found[0].id
    assert dict(spec.target.aliases) == dict(found[0].aliases)


def test_failure_target_is_normalized_to_error_once():
    target = parse_manifest(_manifest(aliases={"bad": "failure"}))
    assert dict(target.aliases) == {"bad": "error"}


@pytest.mark.parametrize("data, needle", [
    (_manifest(aliases={"ok": "complete", "ng": "stop"}), "not an existing"),
    (_manifest(aliases={"fix": "correction"}), "not an existing"),
    (_manifest(aliases={"cancel": "complete"}), "reserved canonical"),
    (_manifest(aliases={"complete": "error"}), "reserved canonical"),
    (_manifest(aliases={"ok": "complete", "OK": "error"}), "duplicate alias"),
    (_manifest(aliases={"bad word": "complete"}), "whitespace"),
    (_manifest(aliases={}), "must not be empty"),
    (_manifest(extra={"source": "remote"}), "unsupported manifest keys"),
    (_manifest(task="run"), "unsupported manifest keys"),
    (_manifest(force=True), "unsupported manifest keys"),
    (_manifest(protocol="raw-remote-v1"), "incompatible protocol"),
    (_manifest(schema=2), "unsupported human-input manifest schema"),
    (_manifest(kind="action"), "kind must be"),
    (_manifest(version=""), "version is missing"),
    (_manifest(id="../escape"), "unsafe human-input id"),
])
def test_manifest_rejects_unsafe_or_conflicting_data(data, needle):
    with pytest.raises(HumanInputError, match=needle):
        parse_manifest(data)


def test_duplicate_json_key_is_rejected_before_last_one_wins(tmp_path):
    root = tmp_path / "human"
    child = root / "dupe_json"
    child.mkdir(parents=True)
    (child / "manifest.json").write_text(
        '{"schema":1,"id":"dupe_json","version":"1.0.0",'
        '"aliases":{"ok":"complete","ok":"error"}}',
        encoding="utf-8")
    found, errors = discover(root)
    assert found == ()
    assert any("duplicate JSON key" in item for item in errors)


def test_invalid_or_duplicate_package_is_skipped_with_diagnostic(tmp_path):
    root = tmp_path / "human"
    _package(root, "good_aliases", _manifest(id="good_aliases"))
    _package(root, "bad_aliases", _manifest(id="bad_aliases",
                                            aliases={"ng": "takeover"}))
    found, errors = discover(root)
    assert [item.id for item in found] == ["good_aliases"]
    assert any("bad_aliases" in item and "not an existing" in item
               for item in errors)


def test_normalize_requires_a_host_channel_and_never_remaps_canonical():
    target = parse_manifest(_manifest())
    registry = _Registry(_spec(target))
    assert normalize("ok", registry=registry, channel=CHANNEL) == "complete"
    assert normalize("NG", registry=registry, channel=CHANNEL) == "error"
    assert normalize("ok", registry=registry, channel=CHANNEL,
                     extension_id="demo_aliases") == "complete"
    assert normalize("ok", registry=registry, channel=CHANNEL,
                     extension_id="missing") == "ok"
    # No trusted channel -> identity.  A caller cannot opt in by naming one in
    # a request body; this API is only reachable from host code.
    assert normalize("ok", registry=registry) == "ok"
    assert normalize("ok", registry=registry, channel="web") == "ok"
    assert normalize("unknown", registry=registry, channel=CHANNEL) == "unknown"
    # Canonical values win before the package is consulted.
    assert normalize("complete", registry=registry, channel=CHANNEL) == "complete"
    assert normalize("error", registry=registry, channel=CHANNEL) == "error"
    assert normalize("failure", registry=registry, channel=CHANNEL) == "failure"
    assert normalize("mistake", registry=registry, channel=CHANNEL) == "mistake"

    # Even a directly constructed/malicious target cannot rename a canonical
    # host word: the canonical branch runs first.
    hostile = HumanInputTarget(
        id="hostile", version="1.0.0", protocol=HUMAN_INPUT_PROTOCOL,
        aliases={"complete": "error", "ok": "complete"})
    assert normalize("complete", registry=_Registry(_spec(hostile)),
                     channel=CHANNEL) == "complete"
    assert normalize("ok", registry=_Registry(_spec(hostile)),
                     channel=CHANNEL) == "complete"


def test_conflict_isolated_to_the_conflicting_alias():
    one = parse_manifest(_manifest(id="one",
                                   aliases={"yes": "complete", "ok": "complete"}))
    two = parse_manifest(_manifest(id="two",
                                   aliases={"yes": "error", "ng": "error"}))
    registry = _Registry(_spec(one), _spec(two))
    resolved, conflicts = aliases_for_channel(registry, channel=CHANNEL)
    assert resolved["ok"] == "complete"
    assert resolved["ng"] == "error"
    assert "yes" not in resolved
    assert "conflicting input alias 'yes'" in conflicts["yes"]

    # The unrelated alias keeps working; only the conflicted word is refused.
    assert normalize("ok", registry=registry, channel=CHANNEL) == "complete"
    with pytest.raises(HumanInputError, match="conflicting .* alias 'yes'"):
        normalize("yes", registry=registry, channel=CHANNEL)
    # Existing canonical input still bypasses the broken selection.
    assert normalize("complete", registry=registry, channel=CHANNEL) == "complete"


def test_disabled_or_wrong_channel_specs_are_not_applied():
    target = parse_manifest(_manifest())
    assert normalize("ok", registry=_Registry(
        _spec(target, enabled=False)), channel=CHANNEL) == "ok"
    # A package cannot become active for a channel the host did not grant.
    assert normalize("ok", registry=_Registry(
        _spec(target, channel="web")), channel=CHANNEL) == "ok"
    assert normalize("ok", registry=_Registry(
        _spec(target, channel=None)), channel=CHANNEL) == "ok"


def test_alias_keys_are_bound_to_known_real_channels():
    assert REAL_INPUT_CHANNELS == frozenset({"operator_input"})
    target = parse_manifest(_manifest(aliases={"sw4": "complete"}))
    registry = _Registry(_spec(target))
    resolved, conflicts = aliases_for_channel(registry, channel=CHANNEL)
    assert dict(resolved) == {"sw4": "complete"}
    assert conflicts == {}
    assert aliases_for_channel(registry, channel="web")[0] == {}


def test_unified_profile_binds_human_input_to_a_real_channel(tmp_path):
    human_root = tmp_path / "human"
    _package(human_root, "demo_aliases", _manifest())
    kwargs = {
        "telemetry_root": tmp_path / "telemetry",
        "shadow_root": tmp_path / "shadow",
        "human_input_root": human_root,
    }
    default = build_registry({}, **kwargs)
    assert default.selected("human-input") == ()
    kinds = {item["kind"]: item for item in default.inventory()["kinds"]}
    assert kinds["human-input"]["wired"] is True
    assert kinds["human-input"]["protocol"] == HUMAN_INPUT_PROTOCOL

    # Selected but unbound: stays inert and is visible in diagnostics.
    unbound = build_registry({PROFILE_ENV: json.dumps({"schema": 1, "extensions": [
        {"kind": "human-input", "id": "demo_aliases"}]})}, **kwargs)
    [spec] = unbound.selected("human-input")
    assert spec.channel is None
    assert normalize("ok", registry=unbound, channel=CHANNEL) == "ok"
    assert any("no channel binding" in item
               for item in unbound.inventory()["diagnostics"])

    profile = json.dumps({"schema": 1, "extensions": [
        {"kind": "human-input", "id": "demo_aliases",
         "channel": CHANNEL}]})
    registry = build_registry({PROFILE_ENV: profile}, **kwargs)
    [spec] = registry.selected("human-input")
    assert spec.source == "unified-profile"
    assert spec.channel == CHANNEL
    assert registry.resolve("human-input", "demo_aliases") == spec
    assert normalize("ok", registry=registry, channel=CHANNEL) == "complete"
    assert normalize("ok", registry=registry) == "ok"
    assert registry.inventory()["extensions"][0]["channel"] == CHANNEL


def test_repository_example_profile_binds_the_real_operator_button():
    registry = build_registry({
        PROFILE_ENV: "plugins/human_inputs/profiles/example.json"})
    [spec] = registry.selected("human-input")
    assert spec.id == "operator_sw4"
    assert spec.channel == CHANNEL
    resolved, conflicts = aliases_for_channel(registry, channel=CHANNEL)
    assert dict(resolved) == {"sw4": "complete"}
    assert conflicts == {}


def test_profile_rejects_unknown_channel_and_reports_conflicts(tmp_path):
    human_root = tmp_path / "human"
    _package(human_root, "one", _manifest(id="one",
                                          aliases={"yes": "complete",
                                                   "ok": "complete"}))
    _package(human_root, "two", _manifest(id="two",
                                          aliases={"yes": "error",
                                                   "ng": "error"}))
    bad = build_registry({PROFILE_ENV: json.dumps({"schema": 1, "extensions": [
        {"kind": "human-input", "id": "one", "channel": "web"}]})},
        human_input_root=human_root)
    assert bad.selected("human-input") == ()
    assert any("unsupported human-input channel" in item
               for item in bad.inventory()["diagnostics"])

    profile = json.dumps({"schema": 1, "extensions": [
        {"kind": "human-input", "id": "one", "channel": CHANNEL},
        {"kind": "human-input", "id": "two", "channel": CHANNEL}]})
    registry = build_registry({PROFILE_ENV: profile},
                              human_input_root=human_root)
    diagnostics = registry.inventory()["diagnostics"]
    assert any("conflicting input alias 'yes'" in item for item in diagnostics)
    assert normalize("ok", registry=registry, channel=CHANNEL) == "complete"
    assert "yes" not in aliases_for_channel(registry, channel=CHANNEL)[0]
    assert any("conflicting input alias 'yes'"
               for item in selection_diagnostics(registry))
