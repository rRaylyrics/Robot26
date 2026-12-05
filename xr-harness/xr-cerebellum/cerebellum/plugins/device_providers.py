"""Trusted declarative data providers for the ``vla`` and ``rap`` kinds.

This is the small contribution path for the two device-data kinds reserved by
:mod:`plugins.extensions` (``vla``/``rap``).  It deliberately does **not**
introduce a second registry or environment variable:

* candidates are ordinary :class:`plugins.extensions.ExtensionSpec` rows;
* selection reuses the same ``CEREBELLUM_EXTENSION_PROFILE`` document and the
  same entry shape (``kind``/``id``/``enabled``/``protocol``/``version``);
* a provider package is a read-only JSON manifest in the trusted
  ``plugins/device_providers`` directory, never Python code;
* the real consumers are :mod:`data_sources.vla_registry` and
  :mod:`data_sources.system0_registry`, which feed the declarative ``target``
  through their existing validation/credential/discovery paths.

Manifest schema (one provider per ``*.json`` file)::

    {
      "schema": 1,
      "kind": "vla",                 # or "rap"
      "id": "lab-vla",
      "version": "1",
      "protocol": "vla-registry-v1", # or "rap-connection-v1"
      "target": { ... }              # a VLA backend entry / RAP connection
    }

``target`` is plain data.  A ``vla`` target is a registry backend entry
(``label``/``uri`` or ``env_override``/``transport``/...); a ``rap`` target is a
System0 connection (``motion_addr``/``label``/...).  Addresses therefore keep
using the existing registry fields (including ``env_override``), and VLA
credentials keep using ``data_sources.vla_secrets``.  Executable keys are not
part of the contract and are rejected by the consumer validators.

The module only *selects* candidates.  Adding a provider never grants device
write permission: the System0 host gateway remains the only writer, and the
existing ``Describe``/capability discovery still validates every RAP adapter.

Profile lifecycle and failure semantics
---------------------------------------
``CEREBELLUM_EXTENSION_PROFILE`` is evaluated by :func:`selected_providers`:

* unset/empty means the historical default: no declarative provider is
  selected and no diagnostic is produced;
* set but malformed (bad JSON, wrong shape, unreadable/oversized file) fails
  closed: no declarative provider is selected, the raw error is replaced by a
  sanitized diagnostic, and the caller keeps serving its persistent JSON/YAML
  rows.  A broken profile never raises out of a startup import.

Production assembly is single-shot: ``client.runtime`` builds the unified
registry once at process boot, before ``System0Registry`` captures its RAP
provider view, and :func:`install_registry` injects that same object into both
device consumers.  Consumers then read ``registry.selected(kind)`` only; they
never parse the profile or rescan the manifests a second time.

Device-provider selection is intentionally **not** hot-reloaded at runtime.
Editing the profile, a manifest, a provider endpoint or an ``env_override``
requires a process restart; stop/start of background services only refreshes
telemetry/shadow selection.  This avoids a reachable split where VLA already
uses a new registry while the live System0 Registry/profile/InputPool still
holds the old provider rows.  The standalone ``registry=None`` parser keeps
working for tools/tests, and now fails a whole device kind closed on any bad
entry, matching the host's per-kind block.

Credentials stay on the host-supported secret paths; manifests may not carry
``api_key``/``api_key_set``/``api_key_tail``.  A provider-owned VLA backend
cannot be written through the registry upsert endpoint (that would migrate the
provider row to disk).  Use the existing ``vla_secrets.json`` path used by
``data_sources.vla_secrets`` or the container-level ``VLA_API_KEY``.

For the central inventory/API, :func:`public_diagnostics` is the supported
sanitizer: it strips the checkout root, removes control characters, bounds the
length and de-duplicates, so provider errors and persistent-row conflicts can
be exposed without leaking installation paths.
"""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .extensions import (
    EXTENSION_ID_RE,
    KIND_PROTOCOLS,
    MAX_EXTENSIONS,
    PROFILE_ENV,
    ExtensionError,
    ExtensionRegistry,
    ExtensionSpec,
)

CEREBELLUM_ROOT = Path(__file__).resolve().parents[1]
DEVICE_PROVIDERS_ROOT = Path(__file__).resolve().parent / "device_providers"
MANIFEST_SUFFIX = ".json"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_PROVIDERS = 32
MANIFEST_SCHEMA = 1

DEVICE_KINDS = ("vla", "rap")
# One source of truth: extensions.KIND_PROTOCOLS declares the wired kinds and
# its catalog validates every candidate against the same mapping.
DEVICE_PROTOCOLS = {kind: KIND_PROTOCOLS[kind] for kind in DEVICE_KINDS}
BUILTIN_IDS = {
    "vla": "vla.builtin",
    "rap": "rap.builtin",
}
# Keep in sync with data_sources.vla_registry.VLA_BACKEND_ID_RE.  Extension ids
# may contain ".", but the VLA registry intentionally does not: a dotted id
# would be silently filtered by _apply_env_overrides.  Validate it here so the
# operator sees the real cause instead of a bogus "missing uri" diagnostic.
VLA_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,63}$")
DIAGNOSTIC_TEXT_MAX = 240
_MANIFEST_KEYS = frozenset({
    "schema", "kind", "id", "version", "protocol", "target", "detail",
})
_ENTRY_KEYS = frozenset({
    "kind", "id", "enabled", "protocol", "version",
})
_EXECUTABLE_KEYS = frozenset({
    "api_key", "api_key_set", "api_key_tail", "entry", "module", "python",
    "factory", "command", "exec", "callable",
})


class DeviceProviderError(ValueError):
    """A provider manifest/selection that must not be consumed."""


@dataclass(frozen=True)
class DeclarativeTarget:
    """``ExtensionSpec.target`` for a trusted manifest provider."""

    kind: str
    id: str
    data: dict
    manifest: str = ""

    def public(self) -> dict:
        return {"kind": self.kind, "id": self.id, "data": copy.deepcopy(self.data)}


@dataclass(frozen=True)
class BuiltinTarget:
    """Marker for the historical JSON/YAML/builtin source (no plugin data)."""

    kind: str


def _check_kind(kind: str) -> str:
    if kind not in DEVICE_KINDS:
        raise DeviceProviderError(f"unknown device provider kind {kind!r}")
    return kind


def _check_id(extension_id: str) -> str:
    value = str(extension_id or "").strip()
    if (not EXTENSION_ID_RE.match(value)
            or value in (".", "..")):
        raise DeviceProviderError(f"unsafe provider id {value!r}")
    return value


def _check_version(version: Any) -> str:
    value = str(version or "").strip()
    if not value or len(value) > 32:
        raise DeviceProviderError("provider version is missing or too long")
    return value


def _clean_text(value: Any, *, limit: int) -> str:
    text = " ".join(str(value or "").replace("\x00", " ").split())
    root = str(CEREBELLUM_ROOT)
    text = text.replace(root + os.sep, "")
    text = text.replace(root, ".")
    return text[:limit]


def sanitize_diagnostic(value: Any, *,
                        limit: int = DIAGNOSTIC_TEXT_MAX) -> str:
    """Return one safe, operator-facing diagnostic string.

    This is the single sanitizer used by this module and its two consumers.  It
    deliberately mirrors ``plugins.extensions._safe_text`` (checkout-root
    stripping, control-character collapse, bounded length) so central inventory
    can publish provider diagnostics without leaking absolute install paths.
    """
    return _clean_text(value, limit=limit) or "unknown error"


def public_diagnostics(values) -> tuple[str, ...]:
    """Sanitize, bound and de-duplicate diagnostics for central integration."""
    cleaned: list[str] = []
    seen: set[str] = set()
    if isinstance(values, (str, bytes)):
        values = (values,)
    for value in values or ():
        if not str(value or "").strip():
            continue
        text = sanitize_diagnostic(value)
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return tuple(cleaned)


def _provider_root(root):
    configured = os.environ.get("CEREBELLUM_DEVICE_PROVIDERS_DIR")
    if root is not None:
        return Path(root)
    return Path(configured).expanduser() if configured else DEVICE_PROVIDERS_ROOT


def selection_token(env=None, root: Path | str | None = None) -> tuple:
    """Cheap fingerprint of profile/manifest inputs for consumer caches.

    It never parses the JSON documents; it records the profile identity plus
    the mtime/size of a profile file and the trusted manifest files.  A VLA
    consumer can therefore notice an in-process profile/manifest edit and
    rebuild its merged view instead of serving a stale cache entry.
    """
    env = os.environ if env is None else env
    root_path = _provider_root(root)
    raw = str(env.get(PROFILE_ENV) or "").strip()
    if raw.startswith("{"):
        profile: tuple = ("inline", raw)
    elif raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = CEREBELLUM_ROOT / path
        try:
            stat = path.resolve().stat()
        except OSError:
            profile = ("path", raw, None)
        else:
            profile = ("path", raw, stat.st_mtime_ns, stat.st_size)
    else:
        profile = ("default",)
    manifests: list[tuple] = []
    try:
        if root_path.is_dir():
            files = sorted(
                path for path in root_path.iterdir()
                if path.is_file() and path.suffix == MANIFEST_SUFFIX
                and not path.name.startswith((".", "_")))
            for path in files[:MAX_PROVIDERS]:
                try:
                    stat = path.stat()
                except OSError:
                    manifests.append((path.name, None))
                else:
                    manifests.append((
                        path.name, stat.st_mtime_ns, stat.st_size))
    except OSError:
        pass
    return (str(root_path), profile, tuple(manifests))


def _check_vla_backend_id(extension_id: str, *, where: str = "") -> str:
    if not VLA_PROVIDER_ID_RE.match(extension_id):
        prefix = f"{where}: " if where else ""
        raise DeviceProviderError(
            f"{prefix}VLA provider id {extension_id!r} must match "
            "^[a-z0-9][a-z0-9_-]{0,63}$: the VLA registry only accepts "
            "lowercase letters, digits, '_' and '-' (no '.')")
    return extension_id


def _safe_detail(value: Any, *, limit: int = 240) -> str:
    return _clean_text(value, limit=limit)


def builtin_spec(kind: str) -> ExtensionSpec:
    """The built-in/legacy source as a same-shaped candidate.

    It is always enabled so consumers can treat "no selected plugin" and
    "legacy JSON/YAML" as one flow, but it is **not** returned by
    :func:`selected_providers` (the consumer keeps its historical read path).
    """
    kind = _check_kind(kind)
    return ExtensionSpec(
        kind=kind,
        id=BUILTIN_IDS[kind],
        version="1",
        protocol=DEVICE_PROTOCOLS[kind],
        enabled=True,
        source="builtin",
        target=BuiltinTarget(kind),
        detail="existing JSON/YAML/builtin configuration",
    )


def trusted_candidate(kind: str, *, extension_id: str, version: str,
                      target: Any, detail: str = "",
                      manifest: str = "") -> ExtensionSpec:
    """Build a registry-ready spec from declarative data (tests/trusted host)."""
    kind = _check_kind(kind)
    extension_id = _check_id(extension_id)
    if kind == "vla":
        _check_vla_backend_id(extension_id)
    if not isinstance(target, dict):
        raise DeviceProviderError("provider target must be a JSON object")
    _reject_executable_target(target)
    return ExtensionSpec(
        kind=kind,
        id=extension_id,
        version=_check_version(version),
        protocol=DEVICE_PROTOCOLS[kind],
        enabled=True,
        source="trusted-provider",
        target=DeclarativeTarget(
            kind, extension_id, copy.deepcopy(target), str(manifest or "")),
        detail=_safe_detail(detail),
    )


def target_data(spec: ExtensionSpec) -> dict:
    """Return a copy of one selected spec's declarative target data."""
    target = spec.target
    if isinstance(target, DeclarativeTarget):
        return copy.deepcopy(target.data)
    # A fake registry in tests (or a future central registry adapter) may carry
    # the same plain mapping directly.  Never accept callables/objects.
    if isinstance(target, dict):
        _reject_executable_target(target)
        return copy.deepcopy(target)
    raise DeviceProviderError(
        f"{spec.kind}/{spec.id}: target must be declarative data")


def vla_backend(spec: ExtensionSpec) -> dict:
    """The VLA backend entry contributed by ``spec`` (not yet validated)."""
    if spec.kind != "vla":
        raise DeviceProviderError("not a VLA provider")
    # Built-in specs use the historical dotted marker and never reach merge
    # code, but every declarative VLA provider must fit the VLA registry's id
    # grammar.  Report that here rather than letting the URI filter disguise it
    # as "no effective ws:// endpoint".
    if spec.source != "builtin":
        _check_vla_backend_id(spec.id, where=f"vla/{spec.id}")
    entry = target_data(spec)
    entry_id = str(entry.get("id") or spec.id).strip().lower()
    if entry_id != spec.id.casefold():
        raise DeviceProviderError(
            f"vla/{spec.id}: target id {entry_id!r} does not match provider id")
    entry["id"] = spec.id
    return entry


def rap_connection(spec: ExtensionSpec) -> dict:
    """The System0 connection contributed by ``spec`` (not yet validated)."""
    if spec.kind != "rap":
        raise DeviceProviderError("not a RAP provider")
    connection = target_data(spec)
    connection_id = str(connection.get("id") or spec.id).strip()
    if connection_id != spec.id:
        raise DeviceProviderError(
            f"rap/{spec.id}: target id {connection_id!r} does not match "
            "provider id")
    connection["id"] = spec.id
    return connection


def _reject_executable_target(value: dict) -> None:
    blocked = sorted(set(value) & _EXECUTABLE_KEYS)
    if blocked:
        raise DeviceProviderError(
            f"provider target may not declare {blocked}")


def _manifest_candidate(path: Path) -> ExtensionSpec:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DeviceProviderError(f"{path.name}: not readable: {exc}") from exc
    if size <= 0 or size > MAX_MANIFEST_BYTES:
        raise DeviceProviderError(
            f"{path.name}: size {size} is outside (0, {MAX_MANIFEST_BYTES}]")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise DeviceProviderError(
            f"{path.name}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise DeviceProviderError(f"{path.name}: top level must be an object")
    extra = set(data) - _MANIFEST_KEYS
    if extra:
        raise DeviceProviderError(
            f"{path.name}: unsupported keys {sorted(extra)}")
    if type(data.get("schema")) is not int or data["schema"] != MANIFEST_SCHEMA:
        raise DeviceProviderError(
            f"{path.name}: unsupported manifest schema {data.get('schema')!r}")
    kind = _check_kind(str(data.get("kind") or "").strip())
    extension_id = _check_id(str(data.get("id") or "").strip())
    version = _check_version(data.get("version"))
    protocol = str(data.get("protocol") or "").strip()
    if protocol != DEVICE_PROTOCOLS[kind]:
        raise DeviceProviderError(
            f"{path.name}: incompatible protocol {protocol!r}; "
            f"expected {DEVICE_PROTOCOLS[kind]!r}")
    target = data.get("target")
    if not isinstance(target, dict) or not target:
        raise DeviceProviderError(f"{path.name}: target must be a non-empty object")
    _reject_executable_target(target)
    return ExtensionSpec(
        kind=kind,
        id=extension_id,
        version=version,
        protocol=protocol,
        enabled=True,
        source="trusted-manifest",
        target=DeclarativeTarget(kind, extension_id, copy.deepcopy(target),
                                 path.name),
        detail=_safe_detail(data.get("detail")),
    )


def catalog(kind: str | None = None, *, root: Path | str | None = None,
            ) -> tuple[ExtensionSpec, ...]:
    """Stable trusted candidate catalog (built-ins + manifests), sorted."""
    kinds = DEVICE_KINDS if kind is None else (_check_kind(kind),)
    root_path = _provider_root(root)
    specs: dict[tuple[str, str], ExtensionSpec] = {}
    for item in kinds:
        spec = builtin_spec(item)
        specs[(item, spec.id)] = spec
    if root_path.is_dir():
        files = sorted(
            path for path in root_path.iterdir()
            if path.is_file() and path.suffix == MANIFEST_SUFFIX
            and not path.name.startswith((".", "_")))
        for path in files[:MAX_PROVIDERS]:
            try:
                spec = _manifest_candidate(path)
                if spec.kind == "vla":
                    _check_vla_backend_id(spec.id, where=path.name)
            except DeviceProviderError:
                continue
            key = (spec.kind, spec.id.casefold())
            if key in specs:
                continue
            specs[key] = spec
    return tuple(sorted(
        specs.values(), key=lambda item: (DEVICE_KINDS.index(item.kind),
                                           item.id.casefold())))


def discover(*, kind: str | None = None, root: Path | str | None = None,
             ) -> tuple[tuple[ExtensionSpec, ...], tuple[str, ...]]:
    """Read manifests without raising; return ``(candidates, errors)``."""
    kinds = DEVICE_KINDS if kind is None else (_check_kind(kind),)
    root_path = _provider_root(root)
    specs: list[ExtensionSpec] = []
    errors: list[str] = []
    seen: dict[tuple[str, str], str] = {}
    if not root_path.is_dir():
        if root is None and os.environ.get("CEREBELLUM_DEVICE_PROVIDERS_DIR"):
            errors.append("Configured device provider directory is unavailable")
        return tuple(specs), tuple(errors)
    files = sorted(
        path for path in root_path.iterdir()
        if path.is_file() and path.suffix == MANIFEST_SUFFIX
        and not path.name.startswith((".", "_")))
    if len(files) > MAX_PROVIDERS:
        errors.append(
            f"trusted provider directory has more than {MAX_PROVIDERS} manifests")
        files = files[:MAX_PROVIDERS]
    for path in files:
        try:
            spec = _manifest_candidate(path)
        except DeviceProviderError as exc:
            errors.append(str(exc))
            continue
        if spec.kind not in kinds:
            # Do not report another kind's kind-specific constraint to this
            # consumer; its own discover() call owns that diagnostic.
            continue
        if spec.kind == "vla":
            try:
                _check_vla_backend_id(spec.id, where=path.name)
            except DeviceProviderError as exc:
                errors.append(str(exc))
                continue
        key = (spec.kind, spec.id.casefold())
        if key in seen:
            errors.append(
                f"{path.name}: duplicate provider {spec.kind}/{spec.id} "
                f"(already in {seen[key]})")
            continue
        seen[key] = path.name
        specs.append(spec)
    return tuple(specs), tuple(errors)


def _load_profile(env) -> dict:
    raw = str(env.get(PROFILE_ENV) or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise DeviceProviderError(
                f"extension profile is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DeviceProviderError(
                "extension profile top level must be an object")
        return data
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = CEREBELLUM_ROOT / path
    path = path.resolve()
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DeviceProviderError(
            f"extension profile is not readable: {exc}") from exc
    if size <= 0 or size > MAX_MANIFEST_BYTES:
        raise DeviceProviderError(
            f"extension profile size {size} is outside "
            f"(0, {MAX_MANIFEST_BYTES}]")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise DeviceProviderError(
            f"extension profile is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise DeviceProviderError(
            "extension profile top level must be an object")
    return data


def _select_from_profile(kind: str, specs: tuple[ExtensionSpec, ...],
                         env) -> tuple[
        tuple[ExtensionSpec, ...], tuple[str, ...]]:
    data = _load_profile(env)
    if not data:
        return (), ()
    extra = set(data) - {"schema", "extensions", "sample_interval_s"}
    if extra:
        return (), (f"unsupported profile keys {sorted(extra)}",)
    if type(data.get("schema")) is not int or data.get("schema") != 1:
        return (), (
            f"unsupported extension profile schema {data.get('schema')!r}",)
    entries = data.get("extensions")
    if not isinstance(entries, list):
        return (), ("profile extensions must be a list",)
    if len(entries) > MAX_EXTENSIONS:
        return (), (
            f"profile has more than {MAX_EXTENSIONS} extensions",)
    by_key = {(spec.kind, spec.id.casefold()): spec for spec in specs}
    selected: list[ExtensionSpec] = []
    errors: list[str] = []
    # Match the host's unified-profile semantics: one bad entry for this kind
    # blocks the whole kind.  Silently activating the remaining entries in a
    # standalone tool would make "CLI says OK" disagree with the host boot.
    fail_closed = False
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        label = f"extensions[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{label}: entry must be an object")
            continue
        entry_kind = str(entry.get("kind") or "").strip()
        if entry_kind not in DEVICE_KINDS:
            # telemetry/shadow-watcher/... are owned by the central registry.
            continue
        if entry_kind != kind:
            # Each device consumer owns only its own kind.  Walking the other
            # device kind here produced a bogus "unknown trusted provider" on
            # every mixed vla+rap profile; its own consumer validates it.
            continue
        extra = set(entry) - _ENTRY_KEYS
        if extra:
            errors.append(f"{label}: unsupported keys {sorted(extra)}")
            fail_closed = True
            continue
        extension_id = str(entry.get("id") or "").strip()
        try:
            extension_id = _check_id(extension_id)
            if entry_kind == "vla":
                _check_vla_backend_id(extension_id)
        except DeviceProviderError as exc:
            errors.append(f"{label}: {exc}")
            fail_closed = True
            continue
        key = (entry_kind, extension_id.casefold())
        if key in seen:
            errors.append(
                f"{label}: duplicate extension {entry_kind}/{extension_id}")
            fail_closed = True
            continue
        seen.add(key)
        candidate = by_key.get(key)
        if candidate is None:
            errors.append(
                f"{entry_kind}/{extension_id}: unknown trusted provider")
            fail_closed = True
            continue
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            errors.append(f"{label}: enabled must be a boolean")
            fail_closed = True
            continue
        if not enabled:
            continue
        if "protocol" in entry and entry.get("protocol") != candidate.protocol:
            errors.append(
                f"{label}: incompatible protocol {entry.get('protocol')!r}; "
                f"expected {candidate.protocol!r}")
            fail_closed = True
            continue
        if "version" in entry and str(entry.get("version")) != candidate.version:
            errors.append(
                f"{label}: version mismatch {entry.get('version')!r}; "
                f"installed {candidate.version!r}")
            fail_closed = True
            continue
        try:
            target_data(candidate)
        except DeviceProviderError as exc:
            errors.append(f"{entry_kind}/{extension_id}: {exc}")
            fail_closed = True
            continue
        selected.append(replace(candidate, enabled=True, source="unified-profile"))
    if fail_closed:
        return (), tuple(errors)
    return tuple(selected), tuple(errors)


def selected_providers(kind: str, *, registry: ExtensionRegistry | None = None,
                       env=None, root: Path | str | None = None,
                       ) -> tuple[tuple[ExtensionSpec, ...], tuple[str, ...]]:
    """Return ``(enabled specs, diagnostics)`` for one device kind.

    ``registry`` is the production injection point.  When it is present this
    function consumes only ``registry.selected(kind)``: the host has already
    parsed the single profile and recorded manifest diagnostics, so the device
    read path must not parse the profile or rescan the manifests a second time.
    When it is ``None`` the trusted manifest catalog plus the existing unified
    profile are read directly; this keeps standalone tools/tests and the
    historical JSON/YAML path working without a host boot.
    """
    kind = _check_kind(kind)
    env = os.environ if env is None else env
    if registry is not None:
        try:
            selected = tuple(registry.selected(kind))
        except Exception as exc:  # noqa: BLE001 - broken registry fails closed
            return (), public_diagnostics((
                f"registry selection for {kind} failed: "
                f"{type(exc).__name__}: {exc}",))
        errors: list[str] = []
        checked = []
        for spec in selected:
            try:
                if spec.kind != kind:
                    raise DeviceProviderError(
                        f"{spec.id}: selected spec kind {spec.kind!r}")
                if spec.protocol != DEVICE_PROTOCOLS[kind]:
                    raise DeviceProviderError(
                        f"{kind}/{spec.id}: incompatible protocol "
                        f"{spec.protocol!r}; expected {DEVICE_PROTOCOLS[kind]!r}")
                target_data(spec)
                if kind == "vla":
                    vla_backend(spec)
            except DeviceProviderError as exc:
                errors.append(str(exc))
                continue
            checked.append(spec)
        return tuple(checked), public_diagnostics(errors)
    try:
        specs, errors = discover(kind=kind, root=root)
    except Exception as exc:  # noqa: BLE001 - catalog I/O must fail closed
        specs, errors = (), (
            f"trusted provider catalog unavailable: "
            f"{type(exc).__name__}: {exc}",)
    try:
        selected, selection_errors = _select_from_profile(kind, specs, env)
    except DeviceProviderError as exc:
        # Explicitly bad profile: fail closed (no declarative providers, no
        # exception) so a startup import and the VLA read path stay available.
        return (), public_diagnostics(tuple(errors) + (str(exc),))
    except Exception as exc:  # noqa: BLE001 - never break a consumer read path
        return (), public_diagnostics(tuple(errors) + (
            f"extension profile rejected: {type(exc).__name__}: {exc}",))
    return selected, public_diagnostics(
        tuple(errors) + tuple(selection_errors))


def install_registry(registry: ExtensionRegistry) -> None:
    """Inject one host-built registry into both production device consumers.

    The host builds the unified profile exactly once at boot, before the
    System0 Registry captures its RAP provider rows, then calls this function.
    Production never calls it again: device selection is startup-bound so VLA
    and System0 cannot drift into a split view.  The data_sources import is lazy
    so importing this module stays platform-free.
    """
    from data_sources import system0_registry, vla_registry
    system0_registry.set_device_provider_registry(registry)
    vla_registry.set_device_provider_registry(registry)
