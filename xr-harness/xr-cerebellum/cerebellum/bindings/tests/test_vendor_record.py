"""bindings/vendor_record.py 契约测试（M3：厂商录制服务族进通道层）。

`motion/record_backend.py` 曾把厂商 RecorderAct 的 **6 个服务名 + 1 个状态话题**
写死在客户端表里。录像是任务包的一部分，换机器就该只改档案。本文件钉：

1. 解析出的接口与迁移前写死的**逐条一致**；
2. 源码级不变量：`record_backend.py` 里不再有厂商服务名/状态话题字面量；
3. 兜底表只许住在通道层；
4. 服务族形式门：不是 service_family、缺前缀、缺服务键都要报错；
5. 本机没有录像能力（mock / 演练机）⇒ 空表，调用方据此不建客户端。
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
from bindings import vendor_record  # noqa: E402

# 迁移前 motion/record_backend.py 里写死的接口（只读对照）。
MIGRATION_SERVICES = {
    "act": "/bag_recorder/recorder_act",
    "upload": "/bag_recorder/recorder_upload",
    "upload_batch": "/bag_recorder/upload_bags_batch",
    "inventory": "/bag_recorder/recorder_bag_inventory",
    "check": "/bag_recorder/recorder_bag_check",
    "delete": "/bag_recorder/recorder_bag_delete",
}
MIGRATION_STATUS_TOPIC = "/recorder/bag_record_status"


def test_recorder_interface_matches_migration_baseline():
    interface = vendor_record.recorder_interface("desktop")
    assert interface["services"] == MIGRATION_SERVICES
    assert interface["status_topic"] == MIGRATION_STATUS_TOPIC
    assert interface["prefix"] == "/bag_recorder"


def test_service_keys_are_stable():
    assert vendor_record.RECORDER_SERVICE_KEYS == (
        "act", "upload", "upload_batch", "inventory", "check", "delete")


def test_fallback_table_matches_the_deployment_values():
    fallback = vendor_record._BUILTIN_FALLBACK
    assert fallback["services"] == MIGRATION_SERVICES
    assert fallback["status_topic"] == MIGRATION_STATUS_TOPIC


def test_machine_without_recorder_yields_empty_interface():
    """mock / 演练机没有录像能力 ⇒ 空表（调用方不建客户端）。"""
    assert vendor_record.recorder_interface("mock") == {}
    assert vendor_record.recorder_interface("gateway-http") == {}


def test_registry_failure_falls_back_and_warns(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(vendor_record, "registry_mod", None)
    interface = vendor_record.recorder_interface(warn=warnings.append)
    assert interface["services"] == MIGRATION_SERVICES
    assert warnings and "[channel-layer]" in warnings[0]


def test_fallback_is_a_deep_copy(monkeypatch):
    """兜底表不许被调用方改到（下一次调用还得是干净的值）。"""
    monkeypatch.setattr(vendor_record, "registry_mod", None)
    interface = vendor_record.recorder_interface(warn=lambda _m: None)
    interface["services"]["act"] = "/tampered"
    assert vendor_record._BUILTIN_FALLBACK["services"]["act"] == \
        MIGRATION_SERVICES["act"]


# ── 源码级不变量 ───────────────────────────────────────────────────────────

def test_motion_record_backend_carries_no_vendor_names():
    """判据与扫描器一致：引号包起来的才算字面量（注释/文档字符串写历史可以）。"""
    source = (CEREBELLUM_ROOT / "motion" / "record_backend.py"
              ).read_text(encoding="utf-8")
    names = [*MIGRATION_SERVICES.values(), MIGRATION_STATUS_TOPIC]
    for name in names:
        pattern = re.compile(r"['\"]%s['\"]" % re.escape(name))
        for lineno, line in enumerate(source.splitlines(), 1):
            assert pattern.search(line) is None, (
                f"record_backend.py:{lineno} 出现厂商名字面量 {name}：{line.strip()}")


def test_binding_layer_owns_the_vendor_names():
    source = (CEREBELLUM_ROOT / "bindings" / "vendor_record.py"
              ).read_text(encoding="utf-8")
    for name in [*MIGRATION_SERVICES.values(), MIGRATION_STATUS_TOPIC]:
        assert name in source, name


# ── 纪律门 ─────────────────────────────────────────────────────────────────

def _table_with(profile: dict, binding):
    registry = registry_mod.load_registry()
    profile = dict(profile)
    channels = dict(profile["bindings_channels"])
    channels["record.bag"] = binding
    profile["bindings_channels"] = channels
    return registry_mod.resolve_channels(profile, registry)


def test_plain_service_binding_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    table = _table_with(profile, {"owner": "vendor", "service": "/bag_recorder/x"})
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_record.validate_record_bindings(profile, table)
    assert "service_family" in str(excinfo.value)


def test_missing_prefix_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    table = _table_with(profile, {"owner": "vendor",
                                  "services": {"act": "recorder_act"}})
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_record.validate_record_bindings(profile, table)
    assert "service_prefix" in str(excinfo.value)


def test_missing_service_key_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    table = _table_with(profile, {
        "owner": "vendor", "service_prefix": "/bag_recorder",
        "services": {"act": "recorder_act"}})
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_record.validate_record_bindings(profile, table)
    assert "缺键" in str(excinfo.value)


def test_binding_form_recognises_service_family():
    assert registry_mod.binding_form(
        {"service_prefix": "/bag_recorder", "services": {"act": "x"}}) == \
        "service_family"
    assert registry_mod.binding_target(
        {"service_prefix": "/bag_recorder", "services": {"act": "x"}}) == \
        "/bag_recorder"


def test_full_service_names_pass_through_unchanged():
    """services 里已经写了全名（以 / 开头）就不再加前缀。"""
    profile = registry_mod.load_machine_profile("desktop")
    table = _table_with(profile, {
        "owner": "vendor", "service_prefix": "/bag_recorder",
        "services": {key: value for key, value in MIGRATION_SERVICES.items()}})
    vendor_record.validate_record_bindings(profile, table)  # 不抛即通过
    spec = table["record.bag"]["binding"]
    assert spec["services"]["act"].startswith("/")
