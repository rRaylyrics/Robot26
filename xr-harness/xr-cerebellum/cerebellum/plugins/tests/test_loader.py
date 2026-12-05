"""插件装载器：发现 / 装载 / 失败隔离。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # plugins/tests -> plugins -> cerebellum
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import plugins  # noqa: E402


def _write_plugin(dirpath: Path, body: str) -> None:
    (dirpath / "plugin.py").write_text(body, encoding="utf-8")


def test_discover_finds_host_monitor_enabled():
    found = {m.name: m for m in plugins.discover()}
    # 我们自己的监视器：默认启用、零厂商依赖
    host = found["host_monitor"]
    assert host.enabled is True
    assert host.kind == "telemetry-source"
    assert "telemetry.host" in host.channels
    assert (host.raw.get("requires") or {}).get("ros") is False


def test_discover_finds_system_monitor_optional():
    found = {m.name: m for m in plugins.discover()}
    # 厂商方案：可选对账，默认关
    manifest = found["system_monitor"]
    assert manifest.enabled is False
    assert manifest.kind == "telemetry-source"
    assert "telemetry.host" in manifest.channels
    assert manifest.vendor["topics"]["report"] == "/system_monitor/system_report"
    assert not {"container", "machine_pin"} & manifest.vendor.keys()


def test_discover_ignores_dirs_without_manifest(tmp_path):
    (tmp_path / "not_a_plugin").mkdir()
    (tmp_path / "_private").mkdir()
    (tmp_path / "_private" / "plugin.yaml").write_text("name: nope", encoding="utf-8")
    assert plugins.discover(tmp_path) == []


def test_load_builds_instance_without_rclpy():
    manifest = next(m for m in plugins.discover() if m.name == "system_monitor")
    instance = plugins.load(manifest)
    assert instance.name == "system_monitor"
    assert callable(instance.start)
    assert callable(instance.stop)
    assert callable(instance.snapshot)
    # 未 start：不得因为缺 rclpy 而抛
    assert instance.health()["status"] == "init"


def test_disabled_plugin_is_skipped(tmp_path):
    manifest = plugins.manifest_from(
        tmp_path, {"name": "off", "enabled": False, "entry": "plugin:create"})
    assert plugins.start_enabled(
        manifests=[manifest], background=False) == {"off": "disabled"}


def test_start_enabled_runs_factory(tmp_path):
    _write_plugin(tmp_path, (
        "def create(m):\n"
        "    return _P()\n"
        "class _P:\n"
        "    def start(self):\n"
        "        self.started = True\n"
        "    def health(self):\n"
        "        return {'status': 'running'}\n"))
    manifest = plugins.manifest_from(
        tmp_path, {"name": "demo", "enabled": True, "entry": "plugin:create"})
    plugins.reset()
    assert plugins.start_enabled(
        manifests=[manifest], background=False) == {"demo": "running"}
    assert plugins.statuses()["demo"] == "running"
    assert plugins.instances()["demo"].started is True


def test_broken_plugin_is_contained(tmp_path):
    _write_plugin(tmp_path, "def create(m):\n    raise RuntimeError('boom')\n")
    manifest = plugins.manifest_from(
        tmp_path, {"name": "bad", "enabled": True, "entry": "plugin:create"})
    plugins.reset()
    # 不抛；只记 error
    assert plugins.start_enabled(
        manifests=[manifest], background=False) == {"bad": "error"}
    assert plugins.statuses()["bad"] == "error"
    assert plugins.snapshots() == {}


def test_snapshot_exception_is_contained(tmp_path):
    _write_plugin(tmp_path, (
        "def create(m):\n"
        "    return _P()\n"
        "class _P:\n"
        "    def snapshot(self):\n"
        "        raise ValueError('nope')\n"))
    manifest = plugins.manifest_from(
        tmp_path, {"name": "boom", "enabled": True, "entry": "plugin:create"})
    plugins.reset()
    plugins.start_enabled(manifests=[manifest], background=False)
    snap = plugins.snapshots()["boom"]
    assert snap["status"] == "error"
    assert "nope" in snap["detail"]


def test_invalid_manifest_is_skipped(tmp_path):
    child = tmp_path / "broken"
    child.mkdir()
    (child / "plugin.yaml").write_text("just a string", encoding="utf-8")
    assert plugins.discover(tmp_path) == []
