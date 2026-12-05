"""cerebellum 插件包装载器。

约定（详见 plugins/README.md）：

    plugins/<name>/plugin.yaml   清单 —— discovery 只读它，不 import 插件代码
    plugins/<name>/plugin.py     入口 —— 暴露 create(manifest) -> 实例

生命周期：discover()（只读）→ load()（import + create）→ start()（后台线程）。

纪律：**任何插件失败只写日志、降级为 status，绝不许拖垮平台控制面**。
插件启动一律放 daemon 线程，server 启动路径永不阻塞。
"""
from __future__ import annotations

import importlib.util
import logging
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("xr.plugins")

PLUGINS_ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = "plugin.yaml"

_INSTANCES: dict[str, Any] = {}
_STATUS: dict[str, str] = {}
_CONTEXT: dict[str, dict] = {}
_LOCK = threading.RLock()


@dataclass(frozen=True)
class PluginManifest:
    """插件清单（plugin.yaml）的内存形态。"""

    name: str
    path: Path
    version: str = "0"
    kind: str = ""
    enabled: bool = False
    entry: str = "plugin:create"
    description: str = ""
    channels: tuple = ()
    vendor: dict = field(default_factory=dict)
    runtime: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def module_name(self) -> str:
        return self.entry.split(":", 1)[0]

    @property
    def factory_name(self) -> str:
        return self.entry.split(":", 1)[1] if ":" in self.entry else "create"


def _load_yaml(path: Path) -> dict:
    try:
        import yaml
    except Exception as exc:  # pragma: no cover - 镜像内 PyYAML 必装
        raise RuntimeError("插件清单需要 PyYAML: %s" % exc) from exc
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("%s 顶层必须是 mapping" % path)
    return data


def manifest_from(path: Path, data: dict | None = None) -> PluginManifest:
    """把 plugin.yaml 读成 PluginManifest（data 传入时跳过读盘，便于测试）。"""
    if data is None:
        data = _load_yaml(path / MANIFEST_NAME)
    name = str(data.get("name") or path.name)
    channels = data.get("channels") or ()
    if isinstance(channels, str):
        channels = (channels,)
    vendor = data.get("vendor") or {}
    runtime = data.get("runtime") or {}
    return PluginManifest(
        name=name,
        path=Path(path),
        version=str(data.get("version") or "0"),
        kind=str(data.get("kind") or ""),
        enabled=bool(data.get("enabled", False)),
        entry=str(data.get("entry") or "plugin:create"),
        description=str(data.get("description") or ""),
        channels=tuple(str(c) for c in channels),
        vendor=dict(vendor) if isinstance(vendor, dict) else {},
        runtime=dict(runtime) if isinstance(runtime, dict) else {},
        raw=dict(data),
    )


def discover(root: Path | str | None = None) -> list[PluginManifest]:
    """扫描 plugins/ 下的清单。只读 YAML，不 import 任何插件代码。"""
    root_path = Path(root) if root else PLUGINS_ROOT
    out: list[PluginManifest] = []
    if not root_path.is_dir():
        return out
    for child in sorted(root_path.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if not (child / MANIFEST_NAME).is_file():
            continue
        try:
            out.append(manifest_from(child))
        except Exception as exc:  # noqa: BLE001 - 坏清单只跳过
            log.warning("插件清单无效: %s: %s", child / MANIFEST_NAME, exc)
    return out


def load(manifest: PluginManifest) -> Any:
    """import 入口模块并调用 create(manifest)，返回插件实例。"""
    entry = manifest.path / (manifest.module_name + ".py")
    if not entry.is_file():
        pkg = manifest.path / manifest.module_name / "__init__.py"
        if pkg.is_file():
            entry = pkg
        else:
            raise ImportError("插件入口不存在: %s" % entry)
    mod_name = "xr_plugin_%s" % manifest.name
    spec = importlib.util.spec_from_file_location(
        mod_name, entry, submodule_search_locations=[str(manifest.path)])
    if spec is None or spec.loader is None:
        raise ImportError("插件入口不可加载: %s" % entry)
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    factory = getattr(module, manifest.factory_name, None)
    if factory is None:
        raise AttributeError(
            "插件 %s 未暴露 %s()" % (manifest.name, manifest.factory_name))
    return factory(manifest)


def _status_of(instance: Any, fallback: str = "started") -> str:
    health = getattr(instance, "health", None)
    if callable(health):
        try:
            got = health() or {}
            if isinstance(got, dict) and got.get("status"):
                return str(got["status"])
        except Exception:  # noqa: BLE001
            pass
    return fallback


def start_enabled(root: Path | str | None = None, *, background: bool = True,
                  manifests: list[PluginManifest] | None = None) -> dict:
    """启动清单里 enabled: true 的插件。

    返回 name -> 状态（'disabled' | 'starting' | 'error' | health 状态）。
    background=True（生产路径）时每个插件一条 daemon 线程，调用方立刻返回。
    """
    result: dict[str, str] = {}
    items = manifests if manifests is not None else discover(root)
    for manifest in items:
        if not manifest.enabled:
            result[manifest.name] = "disabled"
            continue

        def _run(m=manifest):
            global _STATUS
            try:
                with _LOCK:
                    instance = _INSTANCES.get(m.name)
                if instance is None:
                    instance = load(m)
                    with _LOCK:
                        _INSTANCES[m.name] = instance
                starter = getattr(instance, "start", None)
                if callable(starter):
                    starter()
                with _LOCK:
                    _STATUS[m.name] = _status_of(instance)
            except Exception as exc:  # noqa: BLE001 - 插件失败绝不外溢
                with _LOCK:
                    _STATUS[m.name] = "error"
                log.warning("插件 %s 启动失败: %s: %s",
                            m.name, type(exc).__name__, exc)

        if background:
            threading.Thread(target=_run, name="plugin-%s" % manifest.name,
                             daemon=True).start()
            result[manifest.name] = "starting"
        else:
            _run()
            result[manifest.name] = _STATUS.get(manifest.name, "unknown")
    return result


def set_context(name: str, **kwargs: Any) -> None:
    """平台 -> 插件 的运行时注入（如 host_monitor 需要平台的 probe 回调）。

    必须在 start_enabled() 之前调用：插件工厂 create() 时通过 context() 读取。
    """
    with _LOCK:
        bucket = _CONTEXT.setdefault(name, {})
        bucket.update(kwargs)


def context(name: str) -> dict:
    with _LOCK:
        return dict(_CONTEXT.get(name, {}))


def instances() -> dict:
    with _LOCK:
        return dict(_INSTANCES)


def statuses() -> dict:
    with _LOCK:
        return dict(_STATUS)


def snapshots() -> dict:
    """所有已装载插件的快照；坏插件降级成 status=error 一条，不抛。"""
    out: dict[str, dict] = {}
    for name, instance in instances().items():
        try:
            snap = getattr(instance, "snapshot", None)
            if callable(snap):
                out[name] = snap()
            else:
                out[name] = {"status": _status_of(instance, "unknown")}
        except Exception as exc:  # noqa: BLE001
            out[name] = {"status": "error",
                         "detail": "%s: %s" % (type(exc).__name__, exc)}
    return out


def stop_all() -> None:
    for name, instance in instances().items():
        stopper = getattr(instance, "stop", None)
        if not callable(stopper):
            continue
        try:
            stopper()
        except Exception as exc:  # noqa: BLE001
            log.warning("插件 %s 停止失败: %s", name, exc)


def reset() -> None:
    """测试用：清空装载表（不调用 stop）。"""
    with _LOCK:
        _INSTANCES.clear()
        _STATUS.clear()
        _CONTEXT.clear()
