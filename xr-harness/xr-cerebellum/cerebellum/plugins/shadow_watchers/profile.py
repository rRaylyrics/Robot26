"""Explicit deployment profile for the shadow-watcher plugin family.

This is deliberately *not* another directory scanner.  A profile must name each
trusted evaluator package explicitly; the package id is also the directory name
under :mod:`plugins.shadow_watchers`.  Nothing is imported or executed until a
profile opts in, so an unset ``CEREBELLUM_SHADOW_WATCHER_PROFILE`` has no
background cost and changes no existing watcher/run behaviour.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

PROFILE_ENV = "CEREBELLUM_SHADOW_WATCHER_PROFILE"
PROFILE_SCHEMA = 1
MANIFEST_SCHEMA = 1
MANIFEST_KIND = "shadow-watcher-evaluator"
EVALUATOR_PROTOCOL = "stdin-json-v1"
PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
PLUGIN_ROOT = Path(__file__).resolve().parent
# plugins/shadow_watchers -> plugins -> cerebellum (the image install root).
CEREBELLUM_ROOT = PLUGIN_ROOT.parents[1]
MAX_PROFILE_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_PLUGINS = 16
DEFAULT_SAMPLE_INTERVAL_S = 10.0
MIN_SAMPLE_INTERVAL_S = 5.0
MAX_SAMPLE_INTERVAL_S = 300.0
DEFAULT_TIMEOUT_MS = 1000
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 5000


class ProfileError(ValueError):
    """A profile/manifest that must be rejected with a readable diagnostic."""


@dataclass(frozen=True)
class ShadowPluginSpec:
    id: str
    label: str
    version: str
    package: Path
    entry: Path
    timeout_ms: int


@dataclass(frozen=True)
class LoadedProfile:
    enabled: bool
    plugins: tuple[ShadowPluginSpec, ...] = ()
    errors: tuple[str, ...] = ()
    sample_interval_s: float = DEFAULT_SAMPLE_INTERVAL_S
    source: str | None = None

    @property
    def profile_error(self) -> str | None:
        return "; ".join(self.errors) if self.errors else None


def sanitize_message(value, *, limit: int = 240) -> str:
    """Readable, bounded diagnostic with install-root paths made relative."""
    text = " ".join(str(value or "").replace("\x00", " ").split())
    for prefix, replacement in (
        (str(PLUGIN_ROOT), "plugins/shadow_watchers"),
        (str(CEREBELLUM_ROOT), "."),
    ):
        if prefix:
            text = text.replace(prefix + os.sep, replacement + "/")
            text = text.replace(prefix, replacement)
    return text[:limit] or "unknown error"


def resolve_profile_path(raw, *, base: Path | None = None) -> Path:
    value = str(raw or "").strip()
    if not value:
        raise ProfileError("profile path is empty")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (base or CEREBELLUM_ROOT) / path
    return path.resolve()


def _read_json(path: Path, *, limit: int, what: str) -> dict:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ProfileError(f"{what} is not readable: {exc}") from exc
    if size <= 0 or size > limit:
        raise ProfileError(f"{what} size {size} is outside (0, {limit}]")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ProfileError(f"{what} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{what} top level must be a JSON object")
    return data


def _manifest(spec_id: str, label: str | None, root: Path) -> ShadowPluginSpec:
    package = (root / spec_id).resolve()
    if package.name != spec_id or not package.is_relative_to(root.resolve()):
        raise ProfileError("plugin path escapes the shadow-watcher namespace")
    if not package.is_dir():
        raise ProfileError("plugin package is missing")
    manifest_path = package / "manifest.json"
    data = _read_json(manifest_path, limit=MAX_MANIFEST_BYTES, what="manifest.json")

    schema = data.get("schema")
    if type(schema) is not int or schema != MANIFEST_SCHEMA:
        raise ProfileError(f"unsupported manifest schema {schema!r}")
    manifest_id = str(data.get("id") or "").strip()
    if manifest_id != spec_id:
        raise ProfileError(
            f"manifest id {manifest_id!r} does not match profile id {spec_id!r}")
    if str(data.get("kind") or "") != MANIFEST_KIND:
        raise ProfileError(f"incompatible manifest kind {data.get('kind')!r}")
    if str(data.get("protocol") or "") != EVALUATOR_PROTOCOL:
        raise ProfileError(f"incompatible evaluator protocol {data.get('protocol')!r}")
    version = str(data.get("version") or "").strip()
    if not version or len(version) > 32:
        raise ProfileError("manifest version is missing or too long")

    entry_name = str(data.get("entry") or "evaluator.py").strip()
    entry_rel = Path(entry_name)
    if (entry_rel.is_absolute() or not entry_name.endswith(".py")
            or ".." in entry_rel.parts or len(entry_rel.parts) != 1):
        raise ProfileError("manifest entry must be one relative .py file")
    entry = (package / entry_rel).resolve()
    if not entry.is_relative_to(package) or not entry.is_file():
        raise ProfileError("manifest entry is missing or escapes its package")

    timeout = data.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if type(timeout) is not int or not MIN_TIMEOUT_MS <= timeout <= MAX_TIMEOUT_MS:
        raise ProfileError(
            f"timeout_ms must be an integer in [{MIN_TIMEOUT_MS}, {MAX_TIMEOUT_MS}]")
    manifest_label = str(data.get("label") or "").strip()
    final_label = (str(label or "").strip() or manifest_label or spec_id)[:80]
    return ShadowPluginSpec(id=spec_id, label=final_label, version=version,
                            package=package, entry=entry, timeout_ms=timeout)


def discover_manifests(plugin_root: Path | None = None):
    """Read-only discovery of trusted evaluator packages.

    Returns ``(specs, errors)``.  This is the same manifest boundary used by
    ``load_profile_file``; nothing is imported or executed here.  The unified
    extension profile uses it to reject an unknown evaluator id before any
    consumer starts a sampler.
    """
    root = Path(plugin_root or PLUGIN_ROOT).resolve()
    specs: list[ShadowPluginSpec] = []
    errors: list[str] = []
    seen: set[str] = set()
    if not root.is_dir():
        return (), ()
    for child in sorted(root.iterdir()):
        if (not child.is_dir() or child.name.startswith((".", "_"))
                or not (child / "manifest.json").is_file()):
            continue
        if not PLUGIN_ID_RE.match(child.name) or child.name in (".", ".."):
            errors.append(f"{child.name}: unsafe plugin id")
            continue
        if child.name.casefold() in seen:
            errors.append(f"{child.name}: duplicate plugin id")
            continue
        seen.add(child.name.casefold())
        try:
            specs.append(_manifest(child.name, None, root))
        except ProfileError as exc:
            errors.append(f"{child.name}: {sanitize_message(exc)}")
    return tuple(specs), tuple(errors)


def load_profile_file(path: Path, *, plugin_root: Path | None = None) -> LoadedProfile:
    """Load one profile; individual bad entries are rejected, good ones remain."""
    root = Path(plugin_root or PLUGIN_ROOT).resolve()
    try:
        data = _read_json(Path(path), limit=MAX_PROFILE_BYTES, what="profile")
    except ProfileError as exc:
        return LoadedProfile(True, (), (sanitize_message(exc),), source=str(path))

    errors: list[str] = []
    schema = data.get("schema")
    if type(schema) is not int or schema != PROFILE_SCHEMA:
        return LoadedProfile(
            True, (), (f"unsupported profile schema {schema!r}",), source=str(path))

    interval = data.get("sample_interval_s", DEFAULT_SAMPLE_INTERVAL_S)
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = float("nan")
    if not math.isfinite(interval) or not MIN_SAMPLE_INTERVAL_S <= interval <= MAX_SAMPLE_INTERVAL_S:
        errors.append(
            "sample_interval_s must be in "
            f"[{MIN_SAMPLE_INTERVAL_S:g}, {MAX_SAMPLE_INTERVAL_S:g}]")
        interval = DEFAULT_SAMPLE_INTERVAL_S

    entries = data.get("plugins")
    if not isinstance(entries, list):
        return LoadedProfile(True, (), tuple(errors + ["profile plugins must be a list"]),
                             interval, source=str(path))
    if len(entries) > MAX_PLUGINS:
        errors.append(f"profile has more than {MAX_PLUGINS} plugins")
        entries = entries[:MAX_PLUGINS]

    specs: list[ShadowPluginSpec] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"plugins[{index}]: entry must be an object")
            continue
        extra = set(entry) - {"id", "label"}
        if extra:
            errors.append(
                f"plugins[{index}]: unsupported keys {sorted(extra)}; "
                "packages are selected by id only")
            continue
        plugin_id = str(entry.get("id") or "").strip()
        if not PLUGIN_ID_RE.match(plugin_id) or plugin_id in (".", ".."):
            errors.append(f"plugins[{index}]: unsafe plugin id {plugin_id!r}")
            continue
        if plugin_id.casefold() in seen:
            errors.append(f"{plugin_id}: duplicate plugin id")
            continue
        seen.add(plugin_id.casefold())
        # The telemetry loader owns direct children of plugins/; reusing a name
        # there would make two unrelated lifecycle owners collide.
        if (root.parent / plugin_id / "plugin.yaml").is_file():
            errors.append(f"{plugin_id}: id collides with a telemetry plugin")
            continue
        try:
            specs.append(_manifest(plugin_id, entry.get("label"), root))
        except ProfileError as exc:
            errors.append(f"{plugin_id}: {sanitize_message(exc)}")
    return LoadedProfile(True, tuple(specs), tuple(errors), interval,
                         source=str(path))


def load_profile(env=None, *, plugin_root: Path | None = None) -> LoadedProfile:
    """Load from ``CEREBELLUM_SHADOW_WATCHER_PROFILE``; unset means disabled."""
    env = os.environ if env is None else env
    raw = str(env.get(PROFILE_ENV) or "").strip()
    if not raw:
        return LoadedProfile(False)
    try:
        path = resolve_profile_path(raw)
    except ProfileError as exc:
        return LoadedProfile(True, (), (sanitize_message(exc),))
    return load_profile_file(path, plugin_root=plugin_root)
