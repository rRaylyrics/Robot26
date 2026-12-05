"""Trusted, data-only panel contribution manifests.

This module is the backend half of the frontend panel registry: it reads the
JSON files that ship in this package, validates their stable ``id``/``slot`` and
hands :class:`PanelManifest` rows to the unified extension registry.  It never
imports frontend code, downloads a contribution, or executes a string from a
server response.  Adding a trusted panel therefore means adding one bundled Vue
contribution plus one JSON manifest here; no selection branch is edited.

The manifest schema is intentionally small and closed: unknown keys are errors
so a typo cannot silently change panel behaviour.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

PANEL_PROTOCOL = "panel-manifest-v1"
PANEL_SCHEMA = 1
PANEL_SLOTS = ("sysmon.after-header",)
PANEL_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
PANEL_ROOT = Path(__file__).resolve().parent / "manifests"
MAX_PANEL_BYTES = 16 * 1024
MAX_PANELS = 64
_MANIFEST_KEYS = frozenset({
    "schema", "id", "slot", "version", "protocol", "enabled",
})


class PanelManifestError(ValueError):
    """A trusted panel manifest that must not be advertised."""


@dataclass(frozen=True)
class PanelManifest:
    """One bundled panel contribution (data only; never a module path)."""

    id: str
    slot: str
    version: str
    protocol: str
    enabled: bool


_ABS_PATH_RE = re.compile(r"(?<![\w:/])/(?:[^\s/:'\"]+/)+[^\s/:'\"]+")


def _safe_text(value, *, limit: int = 200, fallback: str = "unknown error") -> str:
    """Diagnostic text that cannot abort discovery and never leaks a path.

    The manifest root is configurable (``panel_root=``), so redact both the
    shipped package root and any other absolute path present in an OSError or
    a malformed field.  A hostile/broken object degrades to its type name.
    """
    if value is None:
        return fallback
    try:
        raw = str(value)
    except Exception:  # noqa: BLE001 - diagnostics are best effort
        raw = "<unprintable %s>" % type(value).__name__
    try:
        text = " ".join(raw.replace("\x00", " ").split())
    except Exception:  # noqa: BLE001
        text = type(value).__name__
    text = text.replace(str(PANEL_ROOT) + "/", "panels/")
    text = text.replace(str(PANEL_ROOT), "panels")
    text = _ABS_PATH_RE.sub("<path>", text)
    return text[:limit] or fallback


def _read_manifest(path: Path, *, expected_id: str) -> PanelManifest:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise PanelManifestError(f"manifest is not readable: {exc}") from exc
    if size <= 0 or size > MAX_PANEL_BYTES:
        raise PanelManifestError(
            f"manifest size {size} is outside (0, {MAX_PANEL_BYTES}]")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PanelManifestError(f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PanelManifestError("manifest top level must be an object")
    extra = set(data) - _MANIFEST_KEYS
    if extra:
        raise PanelManifestError(f"unsupported manifest keys {sorted(extra)}")
    if type(data.get("schema")) is not int or data.get("schema") != PANEL_SCHEMA:
        raise PanelManifestError(f"unsupported manifest schema {data.get('schema')!r}")
    panel_id = str(data.get("id") or "").strip()
    if not PANEL_ID_RE.match(panel_id) or panel_id in (".", ".."):
        raise PanelManifestError(f"unsafe panel id {panel_id!r}")
    if panel_id != expected_id:
        raise PanelManifestError(
            f"manifest id {panel_id!r} does not match file name {expected_id!r}")
    slot = str(data.get("slot") or "").strip()
    if slot not in PANEL_SLOTS:
        raise PanelManifestError(f"unknown panel slot {slot!r}")
    version = str(data.get("version") or "").strip()
    if not version or len(version) > 32:
        raise PanelManifestError("manifest version is missing or too long")
    protocol = str(data.get("protocol") or "").strip()
    if protocol != PANEL_PROTOCOL:
        raise PanelManifestError(f"incompatible panel protocol {protocol!r}")
    enabled = data.get("enabled", True)
    if type(enabled) is not bool:
        raise PanelManifestError("enabled must be a boolean")
    return PanelManifest(id=panel_id, slot=slot, version=version,
                         protocol=protocol, enabled=enabled)


def discover_manifests(root: Path | str | None = None):
    """Return ``(manifests, errors)``; malformed rows are skipped, never fatal."""
    base = Path(root or PANEL_ROOT).resolve()
    manifests: list[PanelManifest] = []
    errors: list[str] = []
    seen: set[str] = set()
    if not base.is_dir():
        return (), ()
    for path in sorted(base.glob("*.json")):
        panel_id = path.stem
        if not PANEL_ID_RE.match(panel_id) or panel_id in (".", ".."):
            errors.append(f"{path.name}: unsafe panel id")
            continue
        folded = panel_id.casefold()
        if folded in seen:
            errors.append(f"{panel_id}: duplicate panel id")
            continue
        seen.add(folded)
        if len(manifests) >= MAX_PANELS:
            errors.append(f"more than {MAX_PANELS} panel manifests")
            break
        try:
            manifests.append(_read_manifest(path, expected_id=panel_id))
        except PanelManifestError as exc:
            errors.append(f"{panel_id}: {_safe_text(exc)}")
    return tuple(manifests), tuple(errors)
