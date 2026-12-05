"""host_watchdog 观察面插件：纯文件解析 + 健康状态。"""
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[3]  # tests -> host_watchdog -> plugins -> cerebellum
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import plugins  # noqa: E402
from plugins.host_watchdog import plugin as hw  # noqa: E402


def _sample(wall_ms, *, seq=1):
    return {
        "wall_ms": wall_ms, "iso": "2026-09-15T12:38:00", "seq": seq,
        "load1": 595.3, "load5": 400.0, "load15": 200.0, "cores": 12,
        "mem": {"MemAvailable_mb": 218.0, "swap_used_pct": 100.0,
                "Committed_AS_mb": 40000.0, "Dirty_mb": 12.0},
        "psi": {"mem_full10": 72.9},
        "disk": {"/": {"free_pct": 14.0}},
        "thermal": [{"zone": "x86_pkg_temp", "temp_c": 95.0}],
        "procs_running": 30, "procs_blocked": 5,
        "finalize": {"count": 19},
        "top_cpu": [{"pid": i, "comm": "python"} for i in range(8)],
        "top_rss": [{"pid": i, "comm": "chrome"} for i in range(8)],
    }


def _state_dir(tmp_path, *, wall_ms=None, incident=True, freeze=True, crash=True):
    state = tmp_path / "xr-harness"
    (state / "watchdog").mkdir(parents=True)
    (state / "incident").mkdir()
    (state / "crash").mkdir()
    now_ms = int(time.time() * 1000) if wall_ms is None else wall_ms
    lines = [json.dumps(_sample(now_ms - 1000, seq=1), ensure_ascii=False),
             json.dumps(_sample(now_ms, seq=2), ensure_ascii=False)]
    (state / "watchdog" / "watchdog-20260915.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    if incident:
        (state / "incident" / "incident-20260915T123800.json").write_text(
            json.dumps({
                "kind": "host_pressure", "created_ms": now_ms,
                "hits": ["MemAvailable", "swap", "psi_mem_full"],
                "samples": [_sample(now_ms - 2000), _sample(now_ms - 1000)],
                "dmesg_tail": ["line1", "line2"],
                "d_state_stacks": {"1234": "stack..."},
            }, ensure_ascii=False), encoding="utf-8")
    if freeze:
        (state / "incident" / "freeze-20260915T130000.json").write_text(
            json.dumps({"kind": "machine_freeze_or_power_loss",
                        "last_heartbeat_iso": "2026-09-15T12:38:00",
                        "gap_s": 1555.0, "note": "unresponsive"},
                       ensure_ascii=False), encoding="utf-8")
    if crash:
        (state / "crash" / "chrome.1000.meta.json").write_text(
            json.dumps({"kind": "apport_crash", "SignalName": "SIGTRAP",
                        "ExecutablePath": "/opt/google/chrome/chrome"},
                       ensure_ascii=False), encoding="utf-8")
        (state / "crash" / "crash-events.jsonl").write_text(
            json.dumps({"ts": 1, "kind": "apport_crash",
                        "signal": "SIGTRAP"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        (state / "crash" / "journald-state.json").write_text(
            json.dumps({"healthy": True}, ensure_ascii=False), encoding="utf-8")
    return str(state)


def test_latest_sample_reads_last_line_and_age(tmp_path):
    state = _state_dir(tmp_path)
    now_ms = int(time.time() * 1000)
    latest = hw.latest_sample(state, now_ms=now_ms)
    assert latest["sample"]["seq"] == 2
    assert latest["sample"]["load1"] == 595.3
    assert latest["age_s"] is not None and latest["age_s"] < 5


def test_slim_sample_trims_top_lists_and_flattens():
    slim = hw.slim_sample(_sample(1))
    assert len(slim["top_cpu"]) == 5 and len(slim["top_rss"]) == 5
    assert slim["mem_available_mb"] == 218.0
    assert slim["swap_used_pct"] == 100.0
    assert slim["disk_free_pct"] == 14.0
    assert slim["finalize"] == {"count": 19}
    assert "mem" not in slim and "disk" not in slim


def test_latest_incident_summarizes_without_dumping_samples(tmp_path):
    incident = hw.latest_incident(_state_dir(tmp_path))
    assert incident["kind"] == "host_pressure"
    assert incident["sample_count"] == 2
    assert "MemAvailable" in incident["hits"]
    assert incident["d_state_pids"] == ["1234"]
    assert "samples" not in incident


def test_list_freezes(tmp_path):
    freezes = hw.list_freezes(_state_dir(tmp_path))
    assert len(freezes) == 1
    assert freezes[0]["gap_s"] == 1555.0


def test_crash_summary(tmp_path):
    crash = hw.crash_summary(_state_dir(tmp_path))
    assert crash["crash_files"] == 1
    assert crash["recent"][0]["signal"] == "SIGTRAP"
    assert crash["events"][0]["kind"] == "apport_crash"
    assert crash["journald"] == {"healthy": True}


def test_crash_summary_never_reads_past_the_tail_window(tmp_path):
    """事件文件无界增长时：每次 snapshot 只摸尾部窗口，且只回最近 limit 条。"""
    state = _state_dir(tmp_path)
    events_path = Path(state) / "crash" / "crash-events.jsonl"
    lines = [json.dumps({"ts": i, "kind": "kernel", "line": "x" * 600})
             for i in range(120)]  # ~80KB，超过 TAIL_BYTES
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    started = time.monotonic()
    for _ in range(20):  # 连发 20 次模拟仪表盘轮询
        crash = hw.crash_summary(state)
    assert time.monotonic() - started < 2.0
    assert [e["ts"] for e in crash["events"]] == [115, 116, 117, 118, 119]


def test_crash_summary_recent_metas_ordered_by_mtime_not_name(tmp_path):
    state = _state_dir(tmp_path)
    crash_dir = Path(state) / "crash"
    older = crash_dir / "zzz.meta.json"
    older.write_text(json.dumps({"kind": "apport_crash", "SignalName": "SIGOLD",
                                 "ExecutablePath": "/bin/old"}), encoding="utf-8")
    now = time.time()
    os.utime(crash_dir / "chrome.1000.meta.json", (now - 10, now - 10))
    os.utime(older, (now - 9999, now - 9999))
    crash = hw.crash_summary(state)
    # zzz 名字排在字母表最后，但它更早；最新必须是 chrome
    assert crash["recent"][0]["executable"] == "/opt/google/chrome/chrome"
    assert crash["recent"][-1]["executable"] == "/bin/old"


def test_latest_incident_oversized_pack_is_truncated_not_parsed(tmp_path):
    """>8MB 的事故包绝不整解析，给截断摘要（头窗抠 kind/hits）。"""
    state = _state_dir(tmp_path)
    payload = {"kind": "host_pressure", "created_ms": 42,
               "hits": ["swap 100% > 85%"],
               "samples": [{"mem": {"x": "y" * (9 * 1024 * 1024)}}],
               "dmesg_tail": []}
    path = Path(state) / "incident" / "incident-20990101T000000-000.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    incident = hw.latest_incident(state)
    assert incident["truncated"] is True
    assert incident["kind"] == "host_pressure"
    assert incident["hits"] == ["swap 100% > 85%"]
    assert incident["size_mb"] > 8
    assert "samples" not in incident


def test_latest_incident_cache_invalidation(tmp_path):
    """同一事故文件被覆写（size/mtime 变化）后缓存必须失效。"""
    state = _state_dir(tmp_path)
    first = hw.latest_incident(state)
    assert first["kind"] == "host_pressure"
    newest = Path(state) / "incident" / "incident-20260915T123800.json"
    newest.write_text(json.dumps({"kind": "disk_pressure", "created_ms": 9,
                                  "hits": ["disk"], "samples": [],
                                  "dmesg_tail": [], "d_state_stacks": {}}),
                      encoding="utf-8")
    second = hw.latest_incident(state)
    assert second["kind"] == "disk_pressure"
    assert second["sample_count"] == 0


def test_sample_path_falls_back_to_rotated_segment(tmp_path):
    """活跃文件不存在（或新段还没写第一拍）时，最新证据来自容量切段的段落。"""
    state = _state_dir(tmp_path)
    active = Path(state) / "watchdog" / "watchdog-20260915.jsonl"
    rotated = Path(state) / "watchdog" / "watchdog-20260915.jsonl.130005"
    rotated.write_text(active.read_text(encoding="utf-8"), encoding="utf-8")
    active.unlink()
    latest = hw.latest_sample(state)
    assert latest["sample"] is not None
    assert latest["path"].endswith(".130005")


def test_plugin_health_running(tmp_path):
    manifest = NS(runtime={"state_dir": _state_dir(tmp_path)},
                  channels=("telemetry.host.guard",))
    instance = hw.HostWatchdogPlugin(manifest)
    assert instance.start() is True
    state = instance.health()
    assert state["status"] == "running"
    snap = instance.snapshot()
    assert snap["name"] == "host_watchdog"
    assert snap["sample"]["load1"] == 595.3
    assert snap["last_incident"]["kind"] == "host_pressure"
    assert snap["freezes"][0]["gap_s"] == 1555.0
    assert snap["crash"]["crash_files"] == 1
    assert "telemetry.host.guard" in snap["channels"]


def test_plugin_health_stale(tmp_path):
    old_ms = int((time.time() - 120) * 1000)
    manifest = NS(runtime={"state_dir": _state_dir(tmp_path, wall_ms=old_ms)},
                  channels=())
    state = hw.HostWatchdogPlugin(manifest).health()
    assert state["status"] == "stale"
    assert state["age_s"] > 6


def test_plugin_health_unavailable(tmp_path):
    missing = str(tmp_path / "nope")
    assert hw.HostWatchdogPlugin(NS(runtime={"state_dir": missing})).health()[
        "status"] == "unavailable"
    empty = tmp_path / "empty"
    empty.mkdir()
    state = hw.HostWatchdogPlugin(NS(runtime={"state_dir": str(empty)})).health()
    assert state["status"] == "unavailable"


def test_loader_discovers_host_watchdog():
    manifest = next(m for m in plugins.discover() if m.name == "host_watchdog")
    assert manifest.enabled is True
    assert manifest.kind == "host-agent-observer"
    assert "telemetry.host.guard" in manifest.channels
    assert manifest.raw["host_agent"]["must_outlive_container"] is True
    instance = plugins.load(manifest)
    assert instance.name == "host_watchdog"
