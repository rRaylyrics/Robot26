"""Seed a deployment template before the Client imports persistent settings.

Templates contain connection/configuration data only. Loading one never imports
the runtime or calls a robot, model, scene switch, or task endpoint. Existing
files always win, including explicit empty registries and custom path overrides.
"""
from __future__ import annotations

import file_lock
import json
import os
from pathlib import Path
import tempfile

from data_sources.data_root import data_root as _default_data_root


TARGETS = {
    "system0-connections.json": "CEREBELLUM_SYSTEM0_REGISTRY",
    "system0.json": "CEREBELLUM_SYSTEM0_PATH",
    "vla_backends.json": "VLA_BACKENDS_PATH",
    "cerebellum_settings.json": "CEREBELLUM_SETTINGS_PATH",
}


def load_template(path):
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(document, dict)
            or document.get("kind") != "xr-cerebellum-config-template"
            or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1):
        raise ValueError("Unsupported configuration template")
    files = document.get("files")
    if not isinstance(files, dict) or set(files) != set(TARGETS):
        raise ValueError("Configuration template must contain the four configuration files")
    if not all(isinstance(value, dict) for value in files.values()):
        raise ValueError("Configuration file contents must be JSON objects")

    # Reuse the consumers' connection/profile validators without starting any
    # service. Staging is temporary; invalid templates never touch persistent data.
    from data_sources.system0_registry import Registry
    from data_sources.vla_registry import sanitize_vla_backend_entry
    with tempfile.TemporaryDirectory(prefix="cerebellum-template-check-") as folder:
        registry_path = Path(folder) / "connections.json"
        registry_path.write_text(json.dumps(files["system0-connections.json"]))
        registry = Registry(registry_path)
    selected = files["system0.json"].get("system0")
    if selected not in registry.connections:
        raise ValueError("Default System0 is absent from the template registry")
    vla = files["vla_backends.json"]
    if vla.get("version") != 2 or not isinstance(vla.get("backends"), list):
        raise ValueError("Invalid VLA registry in configuration template")
    ids = set()
    for entry in vla["backends"]:
        normalized = sanitize_vla_backend_entry(entry, existing=None)
        if normalized["id"] in ids:
            raise ValueError("Duplicate VLA backend in configuration template")
        ids.add(normalized["id"])
    if vla.get("default") not in ids:
        raise ValueError("Default VLA is absent from the template registry")
    if files["cerebellum_settings.json"].get("vla_backend") not in ids:
        raise ValueError("Saved VLA is absent from the template registry")
    return document


def seed_template(path, *, data_dir=None, environ=None):
    """Publish missing files atomically; never replace an operator's settings."""
    env = os.environ if environ is None else environ
    document = load_template(path)
    # data_dir 缺省走统一数据根（容器 /data/cerebellum，裸机仓库 var/）。
    data = Path(data_dir) if data_dir is not None else Path(_default_data_root())
    targets = {
        name: Path(env.get(variable, "").strip() or data / name)
        for name, variable in TARGETS.items()
    }
    if len({str(path.resolve()) for path in targets.values()}) != len(targets):
        raise ValueError("Configuration file paths must be distinct")
    data.mkdir(parents=True, exist_ok=True)
    created = []
    with (data / ".config-template.lock").open("a") as lock:
        file_lock.flock(lock, file_lock.LOCK_EX)
        files = dict(document["files"])
        address = env.get("CEREBELLUM_MOTION_ADDR", "").strip()
        if address:
            selected = files["system0.json"]["system0"]
            for connection in files["system0-connections.json"]["connections"]:
                if connection["id"] == selected:
                    connection["motion_addr"] = address
        # A partly configured machine may deliberately use different/empty
        # registries. Do not introduce defaults naming absent dependencies.
        for registry_name, list_key, dependent, selected_key in (
            ("system0-connections.json", "connections", "system0.json", "system0"),
            ("vla_backends.json", "backends", "cerebellum_settings.json", "vla_backend"),
        ):
            target = targets[registry_name]
            if os.path.lexists(target):
                try:
                    existing = json.loads(target.read_text(encoding="utf-8"))
                    ids = {entry["id"] for entry in existing[list_key]}
                except (OSError, ValueError, KeyError, TypeError):
                    ids = set()
                if files[dependent][selected_key] not in ids:
                    files.pop(dependent)
        for name, target in targets.items():
            # Preserve even a broken symlink or malformed/empty existing file:
            # repairing operator data is separate from first-boot initialization.
            if os.path.lexists(target) or name not in files:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".config-init-", dir=target.parent) as folder:
                staged = Path(folder) / name
                staged.write_text(json.dumps(files[name], ensure_ascii=False,
                                             indent=2, allow_nan=False) + "\n", encoding="utf-8")
                staged.chmod(0o640)
                try:
                    os.link(staged, target)
                except FileExistsError:
                    continue
            created.append(name)
    return created


def initialize_default_config():
    path = os.environ.get("CEREBELLUM_CONFIG_TEMPLATE", "").strip()
    if not path:
        return []
    created = seed_template(path)
    print(f"[cerebellum-config] Template loaded; created {len(created)} files; existing settings preserved.", flush=True)
    return created
