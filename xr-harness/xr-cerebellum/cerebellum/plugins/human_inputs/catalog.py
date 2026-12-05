"""Declarative human-input alias catalog.

The host already owns the human judgment vocabulary and every safety gate
(active task, watcher type, enabled states, reasons, step/TOCTOU, duplicate
protection, state machine).  This module only adds an *optional* vocabulary
adapter in front of those gates:

* a trusted package drops a ``manifest.json`` under
  ``plugins/human_inputs/<id>/`` declaring a bounded alias map;
* the unified extension registry selects it as ``kind=human-input`` and binds
  it to a real host-owned input channel through the trusted profile entry;
* the existing operator-handle edge path
  (``input_buttons._handle_adapter_input``) resolves the raw rising button
  through that channel, then calls the unchanged ``_human_button_action`` and
  the regular judgment gates.

There is deliberately no Python entry point and no source/identity/channel
field in the manifest.  A manifest can only map a raw button word to one of the
existing judgment enum values; it cannot create a task, actor, source, step,
force, reason, authorization, action or channel binding.  HTTP/WS/MCP judgment
payloads never pass a channel and therefore never normalize.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

HUMAN_INPUT_KIND = "human-input"
HUMAN_INPUT_PROTOCOL = "human-input-map-v1"
HUMAN_INPUT_VERSION = "1.0.0"
# Only host-owned physical/adapter edge channels may use a package.  A package
# cannot name a channel and the anonymous HTTP/WS/MCP routes never pass one.
REAL_INPUT_CHANNELS = frozenset({"operator_input"})
MAX_ALIASES = 64
MAX_MANIFEST_BYTES = 64 * 1024
MAX_MANIFESTS = 32
_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_ALLOWED_KEYS = frozenset({
    "schema", "kind", "id", "version", "protocol", "aliases",
    "label", "description",
})
# The host's existing input vocabulary.  These tokens keep their historical
# meaning no matter what a selected package declares.
RESERVED_INPUTS = frozenset({
    "complete", "error", "failure", "mistake", "correction", "cancel",
})
# The only outputs a package may produce.  These are the existing judgment
# enums (``failure`` is the historical /verdict alias for ``error``).  Dialog
# controls/actions (correction/cancel/stop/takeover/...) are deliberately not
# available to a replacement package: built-in callers may still pass them,
# but a new remote-ish channel cannot learn them through an alias table.
ALLOWED_TARGETS = frozenset({
    "complete", "error", "failure", "mistake",
})
# ``failure`` is the historical /verdict spelling of ``error``.  Normalize it at
# parse time so one manifest means the same target on /verdict and
# /human-assist; ``mistake`` stays a valid target for the assist path only.
_TARGET_ALIASES = {"failure": "error"}


class HumanInputError(ValueError):
    """A manifest or selected alias table that must not be applied."""


@dataclass(frozen=True)
class HumanInputTarget:
    """The validated, declarative target behind one ``human-input`` spec."""

    id: str
    version: str
    protocol: str
    aliases: Mapping[str, str] = field(repr=False)
    label: str = ""
    description: str = ""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _alias_key(value: Any) -> str:
    key = _text(value).casefold()
    if not key:
        raise HumanInputError("alias key is empty")
    if len(key) > 64:
        raise HumanInputError("alias key is longer than 64 characters")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise HumanInputError(f"alias key {key!r} contains whitespace/control characters")
    return key


def _alias_target(value: Any) -> str:
    target = _text(value).casefold()
    if target not in ALLOWED_TARGETS:
        raise HumanInputError(
            f"alias target {target!r} is not an existing judgment enum")
    return _TARGET_ALIASES.get(target, target)


def _check_id(value: Any) -> str:
    extension_id = _text(value)
    if not _ID_RE.match(extension_id) or extension_id in (".", ".."):
        raise HumanInputError(f"unsafe human-input id {extension_id!r}")
    return extension_id


def _check_version(value: Any) -> str:
    version = _text(value)
    if not version or len(version) > 32:
        raise HumanInputError("version is missing or too long")
    return version


def _no_duplicate_json_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise HumanInputError(f"duplicate JSON key {key!r}")
        data[key] = value
    return data


def parse_manifest(data: Any, *, fallback_id: str | None = None) -> HumanInputTarget:
    """Validate one declarative manifest object.

    Unknown keys are rejected so a package cannot smuggle in task/source/step/
    force/action fields.  Canonical host words are reserved and may never be
    remapped.  Case-insensitive duplicate aliases and non-enum targets fail the
    whole manifest instead of being partially applied.
    """
    if not isinstance(data, Mapping):
        raise HumanInputError("manifest must be a JSON object")
    extra = set(data) - _ALLOWED_KEYS
    if extra:
        raise HumanInputError(f"unsupported manifest keys {sorted(extra)}")
    if type(data.get("schema")) is not int or data.get("schema") != 1:
        raise HumanInputError("unsupported human-input manifest schema")
    kind = _text(data["kind"]) if "kind" in data else HUMAN_INPUT_KIND
    if kind != HUMAN_INPUT_KIND:
        raise HumanInputError(f"manifest kind must be {HUMAN_INPUT_KIND!r}")
    protocol = (_text(data["protocol"]) if "protocol" in data
                else HUMAN_INPUT_PROTOCOL)
    if protocol != HUMAN_INPUT_PROTOCOL:
        raise HumanInputError(
            f"incompatible protocol {protocol!r}; expected {HUMAN_INPUT_PROTOCOL!r}")
    extension_id = _check_id(data.get("id") or fallback_id)
    if fallback_id and _text(data.get("id")) and extension_id != _check_id(fallback_id):
        raise HumanInputError("manifest id does not match its directory")
    version = (_check_version(data["version"]) if "version" in data
               else HUMAN_INPUT_VERSION)
    aliases = data.get("aliases")
    if not isinstance(aliases, Mapping):
        raise HumanInputError("aliases must be a JSON object")
    if not aliases:
        raise HumanInputError("aliases must not be empty")
    if len(aliases) > MAX_ALIASES:
        raise HumanInputError(f"aliases exceed the {MAX_ALIASES} entry limit")

    clean: dict[str, str] = {}
    seen: dict[str, str] = {}
    for raw_key, raw_target in aliases.items():
        key = _alias_key(raw_key)
        target = _alias_target(raw_target)
        if key in RESERVED_INPUTS:
            raise HumanInputError(
                f"reserved canonical input {key!r} cannot be remapped")
        previous = seen.get(key)
        if previous is not None:
            raise HumanInputError(
                f"duplicate alias {key!r} ({previous!r} and {target!r})")
        seen[key] = target
        clean[key] = target
    return HumanInputTarget(
        id=extension_id,
        version=version,
        protocol=protocol,
        aliases=MappingProxyType(clean),
        label=_text(data.get("label"))[:200],
        description=_text(data.get("description"))[:500],
    )


def discover(root: Path | str | None = None
             ) -> tuple[tuple[HumanInputTarget, ...], tuple[str, ...]]:
    """Read declarative packages only (no imports, no execution).

    Layout: ``<root>/<id>/manifest.json``.  Invalid packages are returned as
    visible diagnostics and skipped wholesale; they never partially activate.
    """
    root_path = Path(root) if root is not None else Path(__file__).resolve().parent
    if not root_path.is_dir():
        return (), ()
    targets: list[HumanInputTarget] = []
    errors: list[str] = []
    seen: set[str] = set()
    children = sorted(
        (child for child in root_path.iterdir()
         if (child.is_dir() and not child.name.startswith((".", "_"))
             and (child / "manifest.json").is_file())),
        key=lambda item: item.name.casefold())
    if len(children) > MAX_MANIFESTS:
        errors.append(f"more than {MAX_MANIFESTS} human-input packages")
    for child in children[:MAX_MANIFESTS]:
        manifest = child / "manifest.json"
        try:
            size = manifest.stat().st_size
            if size <= 0 or size > MAX_MANIFEST_BYTES:
                raise HumanInputError(
                    f"manifest size {size} is outside (0, {MAX_MANIFEST_BYTES}]")
            data = json.loads(
                manifest.read_text(encoding="utf-8"),
                object_pairs_hook=_no_duplicate_json_keys)
            target = parse_manifest(data, fallback_id=child.name)
        except (OSError, UnicodeError, ValueError, HumanInputError) as exc:
            errors.append(f"{child.name}: {exc}")
            continue
        folded = target.id.casefold()
        if folded in seen:
            errors.append(f"{child.name}: duplicate human-input id {target.id!r}")
            continue
        seen.add(folded)
        targets.append(target)
    return tuple(targets), tuple(errors)


def candidates(root: Path | str | None = None):
    """Stable candidate contribution hook for the generic catalog.

    Returns ``(ExtensionSpec, ...), (error, ...)``.  The central registry only
    needs to merge the specs; candidate ids come from each manifest's stable
    ``id`` and the protocol is :data:`HUMAN_INPUT_PROTOCOL`.
    """
    from ..extensions import ExtensionSpec

    targets, errors = discover(root)
    specs = tuple(
        ExtensionSpec(
            kind=HUMAN_INPUT_KIND,
            id=target.id,
            version=target.version,
            protocol=target.protocol,
            enabled=True,
            source="manifest",
            target=target,
        )
        for target in targets
    )
    return specs, errors


def _registry_targets(registry, *, extension_id: str | None = None,
                      channel: str | None = None
                      ) -> tuple[HumanInputTarget, ...]:
    if registry is None:
        return ()
    specs: tuple[Any, ...] = ()
    if extension_id:
        resolve = getattr(registry, "resolve", None)
        if callable(resolve):
            spec = resolve(HUMAN_INPUT_KIND, extension_id)
            specs = (spec,) if spec is not None else ()
    else:
        selected = getattr(registry, "selected", None)
        if callable(selected):
            specs = tuple(selected(HUMAN_INPUT_KIND) or ())
    targets: list[HumanInputTarget] = []
    for spec in specs:
        if not getattr(spec, "enabled", True):
            continue
        if str(getattr(spec, "kind", HUMAN_INPUT_KIND)) != HUMAN_INPUT_KIND:
            continue
        if channel is not None:
            if str(getattr(spec, "channel", "") or "") != channel:
                continue
        target = getattr(spec, "target", None)
        if isinstance(target, HumanInputTarget):
            targets.append(target)
    return tuple(targets)


def _merge_channel_aliases(targets, channel: str, field: str):
    """Merge one channel's selected tables, isolating conflicting aliases.

    A conflict removes only that alias from the resolved map.  Other aliases
    stay usable instead of the whole channel turning into 400s; the conflict
    itself is returned for boot diagnostics and for a targeted rejection when
    that exact word is used.
    """
    resolved: dict[str, str] = {}
    owners: dict[str, str] = {}
    conflicts: dict[str, str] = {}
    for target in sorted(targets, key=lambda item: item.id.casefold()):
        for alias, canonical in target.aliases.items():
            if alias in conflicts:
                continue
            prior = resolved.get(alias)
            if prior is not None and prior != canonical:
                resolved.pop(alias, None)
                conflicts[alias] = (
                    f"conflicting {field} alias {alias!r} on channel "
                    f"{channel!r}: {owners[alias]!r} -> {prior!r}, "
                    f"{target.id!r} -> {canonical!r}")
                owners.pop(alias, None)
                continue
            resolved[alias] = canonical
            owners[alias] = target.id
    return resolved, conflicts


def _channel_aliases(registry, channel: str, field: str,
                     extension_id: str | None = None):
    targets = _registry_targets(registry, extension_id=extension_id,
                                channel=channel)
    if not targets:
        return {}, {}
    return _merge_channel_aliases(targets, channel, field)


def aliases_for_channel(registry, *, channel: str
                        ) -> tuple[Mapping[str, str], Mapping[str, str]]:
    """Return ``(resolved, conflicts)`` for one host-owned input channel.

    ``resolved`` is immutable and maps casefolded alias keys to canonical
    judgment targets.  ``conflicts`` maps a conflicted alias to its diagnostic;
    callers must ignore a word present there rather than failing the channel.
    """
    channel = _text(channel)
    if channel not in REAL_INPUT_CHANNELS:
        return MappingProxyType({}), MappingProxyType({
            channel or "(empty)": (
                f"unsupported human-input channel {channel!r}")})
    resolved, conflicts = _channel_aliases(registry, channel, "input")
    return MappingProxyType(resolved), MappingProxyType(conflicts)


def selection_diagnostics(registry) -> tuple[str, ...]:
    """Startup-visible diagnostics for selected human-input packages."""
    if registry is None:
        return ()
    try:
        specs = tuple(registry.selected(HUMAN_INPUT_KIND) or ())
    except Exception:  # noqa: BLE001 - inventory must stay best-effort
        return ()
    errors: list[str] = []
    channels: set[str] = set()
    for spec in specs:
        if not getattr(spec, "enabled", True):
            continue
        extension_id = str(getattr(spec, "id", "") or "?")
        channel = _text(getattr(spec, "channel", ""))
        if not channel:
            errors.append(
                f"{extension_id}: no channel binding; aliases are inert")
            continue
        if channel not in REAL_INPUT_CHANNELS:
            errors.append(
                f"{extension_id}: unsupported human-input channel {channel!r}")
            continue
        channels.add(channel)
    for channel in sorted(channels):
        _resolved, conflicts = _channel_aliases(registry, channel, "input")
        errors.extend(conflicts.values())
    return tuple(errors)


def normalize(value: Any, *, registry=None, field: str = "verdict",
              extension_id: str | None = None,
              channel: str | None = None) -> str:
    """Map one token through aliases *bound to a host-owned channel*.

    Canonical host values win before any package is consulted, so a malformed
    or hostile selected table can never redefine ``complete``/``error``/
    ``failure``/``mistake``/``correction``/``cancel``.  Without a trusted
    channel the function is the identity; anonymous HTTP/WS/MCP callers cannot
    opt in by naming a channel or source.  Unknown words pass through unchanged
    and are rejected by the normal host validation.
    """
    key = _text(value).casefold()
    if key in RESERVED_INPUTS:
        return key
    channel = _text(channel)
    if not channel or channel not in REAL_INPUT_CHANNELS:
        return key
    resolved, conflicts = _channel_aliases(
        registry, channel, field, extension_id=extension_id)
    if key in conflicts:
        raise HumanInputError(conflicts[key])
    return resolved.get(key, key)
