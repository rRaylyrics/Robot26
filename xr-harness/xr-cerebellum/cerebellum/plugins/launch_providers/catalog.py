"""Declarative watcher/monitor provider packages (data only).

The host already owns run admission, the sentinels/files/env, process
lifecycle and the actual argv builders in
:mod:`launch.providers`.  A package here can only *delegate* a watcher or
monitor id to one of those shipped builders with a closed allowlist of
non-safety tuning (judge/monitor cadence and monitor presentation; the same
``DelegatedProvider`` contract used by the in-process injection path).  Host
safety fields -- stop enforcement, motion/home judges, judge states,
confirmation thresholds and mode/device bindings -- are always read from the
admitted run context and are rejected if a manifest names them.

There is deliberately no Python entry point, callable, module path or raw
argv in a manifest.  Discovery reads JSON only; it never imports package
code, starts a worker, touches a device or reads a credential.  A package is
also inert by default: the bundled examples are registered as disabled
candidates and only the unified profile can select one.  With no unified
profile the host keeps using the shipped built-in catalog unchanged.

Manifest layout: ``<root>/<id>.json`` (default ``manifests/`` in this
package).  Unknown keys are rejected so a typo or an attempt to declare an
entry point/secret/path fails the whole manifest instead of being ignored.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

LAUNCH_PROVIDER_PACKAGE_KIND = "launch-provider-package"
LAUNCH_PROVIDER_PROTOCOL = "launch-provider-v1"
LAUNCH_PROVIDER_VERSION = "1"
MANIFEST_SCHEMA = 1
PACKAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
MAX_MANIFEST_BYTES = 32 * 1024
MAX_MANIFESTS = 32
MANIFEST_ROOT = Path(__file__).resolve().parent / "manifests"
PROFILE_EXAMPLE = "plugins/launch_providers/profiles/example.json"
LAUNCH_KINDS = frozenset({"watcher", "monitor"})
_ALLOWED_KEYS = frozenset({
    "schema", "kind", "id", "version", "protocol", "base", "overrides",
    "label", "description", "enabled",
})
# A provider package never owns a process.  ``agent``/``none`` are deliberate
# no-process modes in the shipped catalog and cannot be "wrapped".
_NO_PROCESS_BASES = frozenset({"agent", "none"})


class LaunchProviderPackageError(ValueError):
    """A package manifest that must not contribute a candidate."""


@dataclass(frozen=True)
class LaunchProviderPackage:
    """One validated, data-only provider declaration."""

    kind: str
    id: str
    version: str
    protocol: str
    base: str
    overrides: Mapping[str, Any] = field(repr=False)
    label: str = ""
    description: str = ""
    enabled: bool = False


def _text(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:  # noqa: BLE001 - discovery must isolate bad data objects
        return ""


def _safe_text(value: Any, *, limit: int = 200) -> str:
    """Diagnostic text that cannot itself abort discovery.

    Callers may pass arbitrary objects (a malformed test double, a custom
    ``__str__``); a broken conversion degrades to a type label instead of
    breaking the whole inventory.  Absolute paths are redacted because a
    caller can configure the manifest root outside the package.
    """
    if value is None:
        return "unknown error"
    try:
        raw = str(value)
    except Exception:  # noqa: BLE001 - diagnostics are best effort
        raw = "<unprintable %s>" % type(value).__name__
    try:
        text = " ".join(raw.replace("\x00", " ").split())
    except Exception:  # noqa: BLE001
        text = type(value).__name__
    text = _redact_paths(text)
    return text[:limit] or "unknown error"


_ABS_PATH_RE = re.compile(r"(?<![\w:/])/(?:[^\s/:'\"]+/)+[^\s/:'\"]+")


def _redact_paths(text: str) -> str:
    text = text.replace(str(MANIFEST_ROOT) + "/", "manifests/")
    text = text.replace(str(MANIFEST_ROOT), "manifests")
    return _ABS_PATH_RE.sub("<path>", text)


def _check_id(value: Any) -> str:
    extension_id = _text(value)
    if (not PACKAGE_ID_RE.match(extension_id)
            or extension_id in (".", "..")):
        raise LaunchProviderPackageError(
            f"unsafe launch-provider id {extension_id!r}")
    return extension_id


def _check_version(value: Any) -> str:
    version = _text(value)
    if not version or len(version) > 32:
        raise LaunchProviderPackageError("version is missing or too long")
    return version


def _check_base(value: Any) -> str:
    base = _text(value).casefold()
    if not base or len(base) > 64 or not PACKAGE_ID_RE.match(base):
        raise LaunchProviderPackageError(f"unsafe base provider {base!r}")
    if base in _NO_PROCESS_BASES:
        raise LaunchProviderPackageError(
            "a provider package cannot wrap a no-process base provider")
    return base


def _check_overrides(value: Any) -> Mapping[str, Any]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise LaunchProviderPackageError("overrides must be a JSON object")
    # Keep the mapping immutable; the host's variants module still validates
    # every key/type/range and rejects host-safety fields before this package
    # can become a candidate.
    return MappingProxyType(dict(value))


def _no_duplicate_json_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise LaunchProviderPackageError(f"duplicate JSON key {key!r}")
        data[key] = value
    return data


def parse_manifest(data: Any, *, fallback_id: str | None = None
                   ) -> LaunchProviderPackage:
    """Validate one data-only manifest object.

    This is structural validation only.  The closed override allowlist stays
    in ``launch.providers.variants`` and is applied when candidates are built,
    so both the in-process and on-disk paths share exactly one contract.
    """
    if not isinstance(data, Mapping):
        raise LaunchProviderPackageError("manifest must be a JSON object")
    extra = set(data) - _ALLOWED_KEYS
    if extra:
        raise LaunchProviderPackageError(
            f"unsupported manifest keys {sorted(extra)}")
    if type(data.get("schema")) is not int or data.get("schema") != MANIFEST_SCHEMA:
        raise LaunchProviderPackageError("unsupported manifest schema")
    kind = _text(data.get("kind")).casefold()
    if kind not in LAUNCH_KINDS:
        raise LaunchProviderPackageError(
            f"kind must be watcher or monitor (got {kind!r})")
    extension_id = _check_id(data.get("id") or fallback_id)
    if fallback_id and _text(data.get("id")) and extension_id != _check_id(fallback_id):
        raise LaunchProviderPackageError(
            "manifest id does not match its file name")
    version = (_check_version(data["version"]) if "version" in data
               else LAUNCH_PROVIDER_VERSION)
    protocol = (_text(data["protocol"]) if "protocol" in data
                else LAUNCH_PROVIDER_PROTOCOL)
    if protocol != LAUNCH_PROVIDER_PROTOCOL:
        raise LaunchProviderPackageError(
            f"incompatible protocol {protocol!r}; expected "
            f"{LAUNCH_PROVIDER_PROTOCOL!r}")
    base = _check_base(data.get("base"))
    overrides = _check_overrides(data.get("overrides"))
    label = _text(data.get("label"))[:200]
    description = _text(data.get("description"))[:500]
    enabled = data.get("enabled", False)
    if type(enabled) is not bool:
        raise LaunchProviderPackageError("enabled must be a boolean")
    return LaunchProviderPackage(
        kind=kind, id=extension_id, version=version, protocol=protocol,
        base=base, overrides=overrides, label=label,
        description=description, enabled=enabled)


def discover(root: Path | str | None = None
             ) -> tuple[tuple[LaunchProviderPackage, ...], tuple[str, ...]]:
    """Read package manifests without importing or executing anything.

    Invalid manifests are skipped wholesale and returned as diagnostics; one
    bad package never hides the other examples.
    """
    base = Path(root) if root is not None else MANIFEST_ROOT
    if not base.is_dir():
        return (), ()
    packages: list[LaunchProviderPackage] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    # Accept both the compact shipped layout (``<id>.json``) and the plugin
    # package layout used by the other families (``<id>/manifest.json``).
    paths = [path for path in base.glob("*.json") if path.is_file()]
    paths += [path for path in base.glob("*/manifest.json") if path.is_file()]
    paths.sort(key=lambda item: str(item).casefold())
    if len(paths) > MAX_MANIFESTS:
        errors.append(f"more than {MAX_MANIFESTS} launch-provider manifests")
    for path in paths[:MAX_MANIFESTS]:
        package_id = (path.stem if path.parent == base else path.parent.name)
        try:
            manifest_id = _check_id(package_id)
            size = path.stat().st_size
            if size <= 0 or size > MAX_MANIFEST_BYTES:
                raise LaunchProviderPackageError(
                    f"manifest size {size} is outside (0, {MAX_MANIFEST_BYTES}]")
            data = json.loads(
                path.read_text(encoding="utf-8"),
                object_pairs_hook=_no_duplicate_json_keys)
            package = parse_manifest(data, fallback_id=manifest_id)
        except (OSError, UnicodeError, ValueError,
                LaunchProviderPackageError) as exc:
            errors.append(f"{package_id}: {_safe_text(exc)}")
            continue
        key = (package.kind, package.id.casefold())
        if key in seen:
            errors.append(
                f"{package_id}: duplicate {package.kind}/{package.id}")
            continue
        seen.add(key)
        packages.append(package)
    return tuple(packages), tuple(errors)


def _declaration(package: LaunchProviderPackage):
    """Build the trusted declaration and validate the shared allowlist."""
    from launch.providers.variants import (
        DelegatedProvider,
        delegated_launch_provider,
    )

    declaration = DelegatedProvider(
        kind=package.kind, id=package.id, base=package.base,
        overrides=dict(package.overrides), source="launch-provider-package")
    # Reuse the exact same validation as an in-process trusted variant.  This
    # rejects path/file/env/secret fields and out-of-range values before the
    # package can be selected by a profile.
    delegated_launch_provider(declaration)
    return declaration


def candidates(root: Path | str | None = None):
    """Return ``(ExtensionSpec tuple, error tuple)`` for the generic catalog.

    Candidates are always ``enabled=False``: bundled declarations are inert
    until the unified profile explicitly selects them.  That keeps the default
    path on the shipped ``BUILTIN_PROVIDER_CATALOG`` and prevents an example
    from silently becoming an alternate implementation.
    """
    from ..extensions import ExtensionSpec

    packages, discovered_errors = discover(root)
    errors = list(discovered_errors)
    specs: list[ExtensionSpec] = []
    for package in packages:
        try:
            declaration = _declaration(package)
        except Exception as exc:  # noqa: BLE001 - one package must not hide others
            errors.append(f"{package.id}: {_safe_text(exc)}")
            continue
        specs.append(ExtensionSpec(
            kind=package.kind,
            id=package.id,
            version=package.version,
            protocol=package.protocol,
            enabled=False,
            source="launch-provider-package",
            target=declaration,
        ))
    return tuple(specs), tuple(errors)


__all__ = [
    "LAUNCH_PROVIDER_PACKAGE_KIND",
    "LAUNCH_PROVIDER_PROTOCOL",
    "LAUNCH_PROVIDER_VERSION",
    "MANIFEST_ROOT",
    "MAX_MANIFESTS",
    "MAX_MANIFEST_BYTES",
    "PROFILE_EXAMPLE",
    "LaunchProviderPackage",
    "LaunchProviderPackageError",
    "candidates",
    "discover",
    "parse_manifest",
]
