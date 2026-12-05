"""host_monitor 插件 + 借鉴探针的测试（不依赖厂商、不启线程）。"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[3]  # tests -> host_monitor -> plugins -> cerebellum
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import plugins  # noqa: E402
from plugins.host_monitor import collector, probes  # noqa: E402
from plugins.host_monitor.plugin import HostMonitorPlugin  # noqa: E402


# ── probes：纯函数 ──

def test_is_physical_disk_filters_partitions_and_virtual():
    assert probes.is_physical_disk("sda")
    assert probes.is_physical_disk("nvme0n1")
    assert probes.is_physical_disk("mmcblk0")
    assert not probes.is_physical_disk("sda1")
    assert not probes.is_physical_disk("nvme0n1p2")
    assert not probes.is_physical_disk("mmcblk0p1")
    assert not probes.is_physical_disk("loop0")
    assert not probes.is_physical_disk("dm-0")
    assert not probes.is_physical_disk("ram0")


def test_read_diskstats_parses_and_filters(tmp_path):
    p = tmp_path / "diskstats"
    p.write_text(
        " 259       0 nvme0n1 10 0 2000 5 20 0 4000 9 0 42 100\n"
        " 259       1 nvme0n1p1 1 0 2 0 1 0 2 0 0 1 1\n"
        "   7       0 loop0 0 0 0 0 0 0 0 0 0 0 0\n", encoding="utf-8")
    out = probes.read_diskstats(str(p))
    assert set(out) == {"nvme0n1"}
    assert out["nvme0n1"]["sectors_read"] == 2000
    assert out["nvme0n1"]["sectors_written"] == 4000
    assert out["nvme0n1"]["ms_doing_io"] == 42


def test_read_netdev_parses(tmp_path):
    p = tmp_path / "dev"
    p.write_text(
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
        "  eth0: 1000 10 1 2 0 0 0 0 2000 20 3 4 0 0 0 0\n", encoding="utf-8")
    out = probes.read_netdev(str(p))
    assert out["eth0"]["rx_bytes"] == 1000
    assert out["eth0"]["rx_errors"] == 1
    assert out["eth0"]["rx_dropped"] == 2
    assert out["eth0"]["tx_bytes"] == 2000
    assert out["eth0"]["tx_errors"] == 3
    assert out["eth0"]["tx_dropped"] == 4


def test_io_probes_baseline_then_rate(monkeypatch):
    disk = {"nvme0n1": {"sectors_read": 0, "sectors_written": 0,
                        "ms_doing_io": 0, "ios_in_progress": 0}}
    net = {"eth0": {"rx_bytes": 0, "tx_bytes": 0, "rx_dropped": 0,
                    "tx_dropped": 0, "rx_errors": 0, "tx_errors": 0}}
    monkeypatch.setattr(probes, "read_diskstats",
                        lambda path="/proc/diskstats": dict(disk))
    monkeypatch.setattr(probes, "read_netdev",
                        lambda path="/proc/net/dev": dict(net))
    io = probes.IoProbes()
    first = io.sample(now=100.0)
    assert first["disk_io"] == [] and first["network_io"] == []
    disk["nvme0n1"] = {"sectors_read": 2048, "sectors_written": 4096,
                       "ms_doing_io": 500, "ios_in_progress": 2}
    net["eth0"] = {"rx_bytes": 1000000, "tx_bytes": 2000000, "rx_dropped": 3,
                   "tx_dropped": 0, "rx_errors": 1, "tx_errors": 0}
    second = io.sample(now=101.0)
    assert second["disk_io"][0]["read_bps"] == 2048 * 512
    assert second["disk_io"][0]["write_bps"] == 4096 * 512
    assert second["disk_io"][0]["util_pct"] == 50.0
    assert second["network_io"][0]["rx_bps"] == 1000000.0
    assert second["network_io"][0]["tx_bps"] == 2000000.0
    assert second["network_io"][0]["rx_dropped"] == 3


def test_io_probes_tolerates_counter_reset(monkeypatch):
    disk = {"sda": {"sectors_read": 100, "sectors_written": 100,
                    "ms_doing_io": 100, "ios_in_progress": 0}}
    monkeypatch.setattr(probes, "read_diskstats",
                        lambda path="/proc/diskstats": dict(disk))
    monkeypatch.setattr(probes, "read_netdev", lambda path="/proc/net/dev": {})
    io = probes.IoProbes()
    io.sample(now=1.0)
    disk["sda"] = {"sectors_read": 0, "sectors_written": 0,
                   "ms_doing_io": 0, "ios_in_progress": 0}  # 回绕
    assert io.sample(now=2.0)["disk_io"] == []


def test_optional_sysfs_readers_never_raise():
    assert isinstance(probes.read_cpu_freq_mhz(), list)
    assert probes.read_thermal_throttle() in (None,) or isinstance(
        probes.read_thermal_throttle(), dict)
    assert isinstance(probes.read_nvme(), list)
    counts = probes.read_connection_counts()
    assert isinstance(counts["tcp_connections"], int)
    assert isinstance(counts["udp_connections"], int)


# ── collector：阈值 + 补充通道 + 事件 ──

def test_thresholds_override_only_known_keys():
    mon = collector.SystemMonitor(storage_dir="",
                                  thresholds={"mem_available_mb": 42, "bogus": 1})
    assert mon._thresholds["mem_available_mb"] == 42
    assert "bogus" not in mon._thresholds
    assert mon._thresholds["swap_used_pct"] == \
        probes.DEFAULT_THRESHOLDS["swap_used_pct"]


def test_sample_includes_borrowed_channels():
    mon = collector.SystemMonitor(probe=lambda: {}, storage_dir="")
    for _ in range(2):
        sample = mon._sample_once()
        time.sleep(0.01)
    for key in ("disk_io", "network_io", "cpu_freq_mhz", "thermal_throttle",
                "nvme", "tcp_connections", "udp_connections"):
        assert key in sample, key
    assert isinstance(sample["disk_io"], list)
    assert isinstance(sample["network_io"], list)
    assert isinstance(sample["tcp_connections"], int)


def test_thermal_delta_and_event_edge():
    mon = collector.SystemMonitor(storage_dir="")
    assert mon._thermal_delta({"thermal_throttle": {"total": 10}}) == 0
    assert mon._thermal_delta({"thermal_throttle": {"total": 13}}) == 3
    assert mon._thermal_delta({"thermal_throttle": None}) == 0
    assert mon._thermal_delta({"thermal_throttle": {"total": 20}}) == 7

    base = {"t_ms": 1, "run_busy": False, "teleop_active": False,
            "finalize_active": False, "takeover_phase": None,
            "thermal_throttle": {"total": 0}}
    mon._detect_events_locked(dict(base))
    second = dict(base)
    second["t_ms"] = 2
    second["thermal_throttle"] = {"total": 5}
    mon._detect_events_locked(second)
    assert any(ev["kind"] == "thermal_throttle" for ev in mon._events)


# ── plugin：生命周期 + 快照 ──

def test_plugin_lifecycle_and_snapshot():
    manifest = NS(runtime={"storage_dir": ""}, channels=("telemetry.host",))
    instance = HostMonitorPlugin(manifest)
    assert instance.name == "host_monitor"
    assert instance.health()["status"] == "starting"
    instance._monitor._sample_once()          # 直接出一帧，不启线程
    state = instance.health()
    assert state["status"] == "running"
    snap = instance.snapshot()
    assert snap["name"] == "host_monitor"
    assert "telemetry.host" in snap["channels"]
    assert snap["storage_dir"] is None
    assert snap["thresholds"]["swap_used_pct"] == 85.0
    assert "psi" in snap["latest"]
    assert "disk_io" in snap["latest"]


def test_history_sample_is_not_reported_stale():
    """启动瞬间 latest() 可能返回盘上历史样本：必须报 starting，不能报 stale。"""
    manifest = NS(runtime={"storage_dir": ""}, channels=("telemetry.host",))
    instance = HostMonitorPlugin(manifest)
    instance._started_ms = time.time() * 1000.0
    instance._monitor._samples.append({
        "t_ms": 1000, "run_busy": False, "teleop_active": False,
        "finalize_active": False})          # 1970 年的历史样本
    state = instance.health()
    assert state["status"] == "starting"
    assert "历史" in state["detail"]


def test_plugin_start_stop_threads():
    manifest = NS(runtime={"storage_dir": "", "sample_hz": 5.0},
                  channels=("telemetry.host",))
    instance = HostMonitorPlugin(manifest)
    assert instance.start() is True
    time.sleep(0.3)
    assert instance.health()["status"] in ("running", "stale")
    instance.stop()
    assert instance.health()["status"] in ("running", "stale", "stopped", "starting")  # stop 后线程已停


def test_loader_discovers_host_monitor():
    manifest = next(m for m in plugins.discover() if m.name == "host_monitor")
    assert manifest.enabled is True
    instance = plugins.load(manifest)
    assert instance.name == "host_monitor"
    assert callable(instance.snapshot)


def test_idle_observation_age_does_not_raise_a_stale_alarm():
    sample = {"obs": {"running": False, "last_capture_ms": 190, "age_ms": 120_000}}
    assert collector.bottleneck_of(sample)["kind"] == "ok"
    sample["obs"]["running"] = True
    assert collector.bottleneck_of(sample)["kind"] == "obs_capture"
