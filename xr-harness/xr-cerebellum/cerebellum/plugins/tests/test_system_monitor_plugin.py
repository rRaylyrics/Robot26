"""system_monitor 插件：厂商消息 -> 规范通道 的纯函数与状态机。"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.system_monitor import plugin as sm  # noqa: E402


def _report():
    return NS(
        cpu_load_percent=42.5,
        gpu_load_percent=0.0,
        memory_usage_mb=8192,
        core_temp_celsius=61.25,
        cpu_freq_mhz=[2800.0, 2799.5],
        disk_io=[NS(device="nvme0n1", read_bytes_per_sec=1024.0,
                     write_bytes_per_sec=2048.0, io_util_percent=3.5)],
        network_io=[NS(interface="eth0", rx_bytes_per_sec=1.5,
                       tx_bytes_per_sec=2.5, rx_dropped=1, tx_dropped=2,
                       rx_errors=3, tx_errors=4)],
        tcp_connection_count=120,
        udp_connection_count=7,
    )


def test_normalize_system_report_maps_every_vendor_field():
    out = sm.normalize_system_report(_report(), t_ms=1700000000000,
                                     mem_total_mb=16384.0)
    assert out["t_ms"] == 1700000000000
    assert out["source"] == sm.SOURCE
    assert out["cpu_load_pct"] == 42.5
    assert out["mem_used_mb"] == 8192
    assert out["mem_total_mb"] == 16384.0
    assert out["mem_used_pct"] == 50.0
    assert out["core_temp_c"] == 61.25
    assert out["cpu_freq_mhz"] == [2800.0, 2799.5]
    assert out["disk_io"] == [{"device": "nvme0n1", "read_bps": 1024.0,
                               "write_bps": 2048.0, "util_pct": 3.5}]
    assert out["network_io"][0]["interface"] == "eth0"
    assert out["network_io"][0]["rx_dropped"] == 1
    assert out["network_io"][0]["tx_errors"] == 4
    assert out["tcp_connections"] == 120
    assert out["udp_connections"] == 7


def test_normalize_system_report_tolerates_garbage():
    out = sm.normalize_system_report(NS(), t_ms=1, mem_total_mb=None)
    assert out["cpu_load_pct"] is None
    assert out["mem_used_mb"] is None
    assert out["mem_used_pct"] is None
    assert out["disk_io"] == []
    assert out["network_io"] == []
    assert out["tcp_connections"] == 0


def test_normalize_process_load_truncates_cmdline():
    msg = NS(
        top_cpu_processes=[NS(pid=9, cmdline="x" * 300, cpu_percent=180.0,
                              memory_percent=5.0, memory_rss_mb=2048)],
        top_memory_processes=[])
    out = sm.normalize_process_load(msg, t_ms=5)
    assert out["t_ms"] == 5
    assert out["top_cpu"][0]["cpu_pct"] == 180.0
    assert len(out["top_cpu"][0]["cmdline"]) == 160
    assert out["top_memory"] == []


def test_normalize_storage():
    out = sm.normalize_storage(
        NS(path="/", total_gib=100.0, used_gib=86.0, free_gib=14.0), t_ms=9)
    assert out["path"] == "/"
    assert out["free_gib"] == 14.0


def test_plugin_ingests_into_channels_and_reports_health():
    instance = sm.create(None)
    assert instance.health()["status"] == "init"
    now_ms = time.time() * 1000.0
    instance.ingest_report(_report(), t_ms=now_ms)
    instance.ingest_storage(NS(path="/", total_gib=100.0, used_gib=86.0,
                              free_gib=14.0), t_ms=now_ms)
    instance._set("running", "订阅测试")
    snap = instance.snapshot()
    assert snap["status"] == "running"
    assert snap["report"]["cpu_load_pct"] == 42.5
    assert snap["storage"]["/"]["free_gib"] == 14.0
    assert snap["process"] is None


def test_plugin_health_goes_stale_when_report_ages():
    instance = sm.SystemMonitorPlugin(None, stale_after_s=0.0)
    instance.ingest_report(_report(), t_ms=1000.0)   # 1970 年，必然超期
    instance._set("running", "ok")
    assert instance.health()["status"] == "stale"


def test_create_reads_runtime_stale_window():
    manifest = NS(runtime={"stale_after_s": 12.5}, channels=("telemetry.host",))
    instance = sm.create(manifest)
    assert instance.stale_after_s == 12.5
    assert instance.snapshot()["channels"] == ["telemetry.host"]


def test_mem_total_is_cached_from_proc_meminfo(tmp_path):
    fake = tmp_path / "meminfo"
    fake.write_text("MemTotal:       16384000 kB\nMemFree: 1 kB\n", encoding="utf-8")
    sm._MEM_TOTAL_MB = None
    assert sm.read_mem_total_mb(str(fake)) == 16000.0
    # 第二次走缓存（文件删了也返回）
    fake.unlink()
    assert sm.read_mem_total_mb(str(fake)) == 16000.0


# ── 遥测话题来自机器档案（M3 2026-09-17）─────────────────────────────────
# 本插件曾把三条话题写死在常量里；现在由 bindings/vendor_telemetry.py 从档案解析。
# 钉：desktop 解析结果与原字面量一致、源码无话题字面量、没有监控节点的机器
# （HTTP 演练机）明确报 unavailable 且**不去订空话题**。

MIGRATION_TOPICS = {
    "TOPIC_REPORT": "/system_monitor/system_report",
    "TOPIC_PROCESS": "/system_monitor/process_load",
    "TOPIC_STORAGE": "/system_monitor/storage_capacity",
}


def test_telemetry_topics_follow_the_machine_declaration():
    """这台机器的档案声明 process/storage 为 absent（厂商 build 不发）⇒ 插件只订 host。

    迁移前的三条话题值仍在 `MIGRATION_TOPICS` 里作对照；关键是**不再去订两条死话题**。
    """
    assert sm.TOPIC_REPORT == MIGRATION_TOPICS["TOPIC_REPORT"]
    assert sm.TOPIC_PROCESS == ""
    assert sm.TOPIC_STORAGE == ""


def test_plugin_still_knows_the_full_vendor_contract():
    """兜底表（厂商契约）仍保留三条——换 build 后只需删掉 profile 的 absent 声明。"""
    from bindings import vendor_telemetry

    assert vendor_telemetry._BUILTIN_FALLBACK["process"] == \
        MIGRATION_TOPICS["TOPIC_PROCESS"]
    assert vendor_telemetry._BUILTIN_FALLBACK["storage"] == \
        MIGRATION_TOPICS["TOPIC_STORAGE"]


def test_plugin_source_carries_no_topic_literals():
    source = Path(sm.__file__).read_text(encoding="utf-8")
    for topic in MIGRATION_TOPICS.values():
        assert '"%s"' % topic not in source, topic
        assert "'%s'" % topic not in source, topic


def test_machine_without_monitor_reports_unavailable(monkeypatch):
    import importlib

    monkeypatch.setenv("XR_HARNESS_MACHINE", "gateway-http")
    reloaded = importlib.reload(sm)
    try:
        assert reloaded.TOPIC_REPORT == ""
        assert reloaded.TOPIC_PROCESS == ""
        assert reloaded.TOPIC_STORAGE == ""
        plugin = reloaded.SystemMonitorPlugin(node_name="test-probe")
        assert plugin.start() is False          # 不去订空话题
        health = plugin.health()
        assert health["status"] == "unavailable"
        assert "遥测话题" in health["detail"]
    finally:
        importlib.reload(sm)


def test_health_reports_per_channel_liveness():
    """逐话题存活：只报一个总的 running 会把死通道藏起来（真机实测：
    process_load / storage_capacity 两条在这台机器的图上不存在）。"""
    plugin = sm.SystemMonitorPlugin(node_name="liveness-probe")
    liveness = plugin.channel_liveness()
    assert set(liveness) == {"host", "process", "storage"}
    for row in liveness.values():
        assert set(row) == {"topic", "subscribed", "seen"}
        # 还没收到任何消息 ⇒ seen 全 False（不冒充有数据）
        assert row["seen"] is False

    health = plugin.health()
    assert "channels" in health and health["channels"] == liveness
    assert health["silent_channels"] == []      # 还没订阅（status=init）时不算"沉默"
    assert health["status"] == "init"


def test_snapshot_keeps_declared_channels_and_adds_liveness():
    manifest = NS(channels=["telemetry.host"])
    plugin = sm.SystemMonitorPlugin(manifest, node_name="snapshot-probe")
    snapshot = plugin.snapshot()
    assert snapshot["channels"] == ["telemetry.host"]      # 既有语义不变
    assert "liveness" in snapshot and "silent_channels" in snapshot
