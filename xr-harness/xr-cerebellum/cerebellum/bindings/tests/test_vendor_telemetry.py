"""bindings/vendor_telemetry.py 契约测试（M3 2026-09-17：遥测族进通道层）。

`plugins/system_monitor/plugin.py` 曾把厂商 `system_monitor` 的三条遥测话题写死
（`/system_monitor/system_report|process_load|storage_capacity`）。插件目录虽被门禁
视作"允许放厂商名"，但写死意味着换机器/换监控版本要改插件代码——而规范里这三条
通道本来就登记着。本文件钉：

1. 解析出的三条话题与迁移前逐字一致；
2. 源码级不变量：插件里不再有话题字面量；
3. 兜底表只许住在通道层；
4. 本机没有监控节点（HTTP 演练机）⇒ 空表，插件按 unavailable 处理；
5. 规范里这三条通道都已登记（否则"接了档案"等于没接）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings import vendor_telemetry  # noqa: E402

# 迁移前插件里写死的话题（只读对照）。
MIGRATION_BASELINE = {
    "host": "/system_monitor/system_report",
    "process": "/system_monitor/process_load",
    "storage": "/system_monitor/storage_capacity",
}

PLUGIN = CEREBELLUM_ROOT / "plugins" / "system_monitor" / "plugin.py"


def test_telemetry_topics_respect_the_machines_absent_declaration():
    """desktop 如实声明 process/storage 为 absent（厂商当前 build 不发）⇒ 只解析出 host。

    兜底表仍保留三条（那是厂商契约），但**解析结果**必须尊重本机声明。
    """
    assert vendor_telemetry.telemetry_topics("desktop") == {
        "host": MIGRATION_BASELINE["host"]}
    assert vendor_telemetry._BUILTIN_FALLBACK == MIGRATION_BASELINE


def test_keys_and_channels_are_stable():
    assert vendor_telemetry.TELEMETRY_CHANNELS == {
        "host": "telemetry.host",
        "process": "telemetry.host.process",
        "storage": "telemetry.host.storage",
    }


def test_fallback_table_matches_the_deployment_values():
    assert vendor_telemetry._BUILTIN_FALLBACK == MIGRATION_BASELINE


def test_registry_declares_all_three_channels():
    """规范里必须登记这三条（M3 补齐了 process/storage，此前只有 host）。"""
    registry = registry_mod.load_registry()
    for channel in vendor_telemetry.TELEMETRY_CHANNELS.values():
        assert channel in registry["channels"], channel


def test_machine_without_monitor_yields_empty_table():
    """HTTP 演练机没有厂商监控节点 ⇒ 空表（插件据此报 unavailable）。"""
    assert vendor_telemetry.telemetry_topics("gateway-http") == {}


def test_registry_failure_falls_back_and_warns(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(vendor_telemetry, "registry_mod", None)
    assert vendor_telemetry.telemetry_topics(warn=warnings.append) == \
        MIGRATION_BASELINE
    assert warnings and "[channel-layer]" in warnings[0]


def test_plugin_carries_no_topic_literals():
    """判据与扫描器一致：引号包起来的才算字面量（docstring 里写历史可以）。"""
    source = PLUGIN.read_text(encoding="utf-8")
    for topic in MIGRATION_BASELINE.values():
        pattern = re.compile(r"['\"]%s['\"]" % re.escape(topic))
        for lineno, line in enumerate(source.splitlines(), 1):
            assert pattern.search(line) is None, (
                f"plugin.py:{lineno} 出现话题字面量 {topic}：{line.strip()}")


def test_binding_layer_owns_the_vendor_topics():
    source = (CEREBELLUM_ROOT / "bindings" / "vendor_telemetry.py"
              ).read_text(encoding="utf-8")
    for topic in MIGRATION_BASELINE.values():
        assert topic in source, topic


# ── 纪律门 ─────────────────────────────────────────────────────────────────

def _table_with(profile: dict, channel: str, binding):
    registry = registry_mod.load_registry()
    profile = dict(profile)
    channels = dict(profile["bindings_channels"])
    channels[channel] = binding
    profile["bindings_channels"] = channels
    return registry_mod.resolve_channels(profile, registry)


def test_kind_mismatch_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["telemetry.host"]["kind"] = "pose"
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_telemetry.validate_telemetry_bindings(profile, table)
    assert "kind" in str(excinfo.value)


def test_direction_mismatch_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["telemetry.host"]["direction"] = "out"
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_telemetry.validate_telemetry_bindings(profile, table)
    assert "direction" in str(excinfo.value)


def test_service_form_on_a_telemetry_channel_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    table = _table_with(profile, "telemetry.host",
                        {"owner": "vendor", "service": "/metrics"})
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_telemetry.validate_telemetry_bindings(profile, table)
    assert "不接受 service" in str(excinfo.value)


def test_fallback_is_a_copy(monkeypatch):
    """兜底表不许被调用方改到（下一次调用还得是干净的值）。"""
    monkeypatch.setattr(vendor_telemetry, "registry_mod", None)
    topics = vendor_telemetry.telemetry_topics(warn=lambda _m: None)
    topics["host"] = "/tampered"
    assert vendor_telemetry._BUILTIN_FALLBACK["host"] == \
        MIGRATION_BASELINE["host"]


# ── 三态声明：absent（本机如实声明"没有"）────────────────────────────────────

def test_absent_channels_are_skipped_by_the_resolver():
    """profile 声明 absent 的通道不再返回话题（消费者不会去订死话题）。"""
    profile = registry_mod.load_machine_profile("desktop")
    absent = registry_mod.absent_channels(profile)
    assert "telemetry.host.process" in absent
    assert "telemetry.host.storage" in absent
    topics = vendor_telemetry.telemetry_topics(profile)
    assert "process" not in topics and "storage" not in topics
    assert topics["host"] == MIGRATION_BASELINE["host"]


def test_absent_channels_must_be_registered_and_unbound():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    broken = dict(profile)

    broken["absent_channels"] = {"no.such.channel": "x"}
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        registry_mod.absent_channels(broken, registry)
    assert "不在规范里" in str(excinfo.value)

    broken["absent_channels"] = {"telemetry.host": "x"}
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        registry_mod.absent_channels(broken, registry)
    assert "二选一" in str(excinfo.value)


def test_absent_channels_empty_by_default():
    """没写 absent_channels 的机器（mock / gateway-http）返回空映射。"""
    for profile_id in ("mock", "gateway-http"):
        profile = registry_mod.load_machine_profile(profile_id)
        assert registry_mod.absent_channels(profile) == {}


def test_graph_audit_marks_declared_absent_channels_as_absent(monkeypatch):
    """审计把"本机已声明没有"的通道记成 absent，而不是制造 MISSING 假告警。"""
    import bindings.tools.graph_audit as audit

    monkeypatch.setattr(audit, "live_graph",
                        lambda: ({"__live__"}, {"__live__"}))
    report = audit.run(families=("telemetry",))
    statuses = {row["key"]: row["status"] for row in report["families"]["telemetry"]}
    assert statuses == {"host": "missing"}      # 真机图被替换成空集 ⇒ host 也是 missing
    assert report["missing"] and report["missing"][0]["key"] == "host"
    assert all(row["key"] != "process" for row in report["families"]["telemetry"])
