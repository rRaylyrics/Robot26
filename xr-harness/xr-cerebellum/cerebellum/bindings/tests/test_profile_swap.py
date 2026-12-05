"""**换机器演练**：切换 system0 = 切换桥接器（M2 2026-09-17）。

目标里那句"不需要为了不同硬件额外改我们 xr-harness 的内部实现，而是通过针对每个
system0 写好桥接配置就行；切换 system0 也就是切换桥接器"——本文件把它变成**可执行的
断言**，用两台接口完全不同的机器：

| 机器 | 服务形式 | 状态位姿 | 相机 |
|---|---|---|---|
| `desktop` | ROS2/DDS 话题 | `/left_arm/end_pose` | `/camera1/usb_cam1/...` |
| `gateway-http` | HTTP JSON 网关 | `http://…/api/arm/left/state#pose` | `http://…/camera/front.jpg` |
| `mock` | 进程内实现 | `owner: internal` | —（没声明相机能力） |

断言的是**同一段内部代码**（通道名、总线读口、规范帧字段、能力声明），换档案后：

1. 通道名与能力契约**完全一致**（内部实现不需要 if/else 分支）；
2. 只有"这些通道走哪"不同（`binding.form` / `target` 变了）；
3. 用**同一个**读口读出来的东西，字段形状是同一条契约；
4. 声明了能力却接不上的通道会被门禁拒绝（不是悄悄少一路）。
"""

from __future__ import annotations

import base64
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import frame_source as fs  # noqa: E402
from bindings import registry as registry_mod  # noqa: E402
from bindings.bus import ChannelBus, ChannelUnavailable  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0gateway-jpeg"
POSE = {"x": 0.11, "y": 0.22, "z": 0.33,
        "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0}


class _GatewayHandler(BaseHTTPRequestHandler):
    """假装一台 HTTP 网关式 System0。"""

    def log_message(self, *args):
        return

    def do_GET(self):
        if self.path.endswith("/state"):
            payload = {"pose": POSE, "joints": {"pos": [0.1, 0.2], "vel": [0.0, 0.0],
                                                "cur": [0.0, 0.0]},
                       "wrench": {"fx": 1.0, "fy": 0.0, "fz": 0.0,
                                  "tx": 0.0, "ty": 0.0, "tz": 0.0},
                       "opening": 1.25}
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        elif self.path.endswith(".jpg"):
            body = JPEG
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
        else:
            body = b"{}"
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        _GatewayHandler.posts.append(self.path)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    posts: list = []


@pytest.fixture(scope="module")
def gateway():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def _profile_with_gateway_url(profile_id: str, base: str) -> dict:
    """把档案里的网关地址换成测试服务器（档案本身写的是生产地址）。"""
    profile = registry_mod.load_machine_profile(profile_id)
    bindings = {}
    for channel, binding in profile["bindings_channels"].items():
        binding = dict(binding)
        if binding.get("url"):
            binding["url"] = str(binding["url"]).replace(
                "http://192.0.2.20:9100", base)
        bindings[channel] = binding
    merged = dict(profile)
    merged["bindings_channels"] = bindings
    return merged


def _bus(profile: dict, *, family: str = "state", internal=None) -> ChannelBus:
    return ChannelBus(profile, registry=registry_mod.load_registry(),
                      environ={f"CEREBELLUM_BUS_{family.upper()}": "on"},
                      internal=internal)


# ── 1. 通道名与能力契约与"哪台机器"无关 ────────────────────────────────────

def test_all_profiles_expose_the_same_channel_names():
    """三台机器共享同一份规范通道表——内部实现面对的名字集合完全一样。"""
    tables = {}
    for profile_id in registry_mod.list_machine_profiles():
        profile = registry_mod.load_machine_profile(profile_id)
        tables[profile_id] = registry_mod.resolve_channels(
            profile, registry_mod.load_registry())
    reference = set(tables["desktop"])
    for profile_id, table in tables.items():
        assert set(table) == reference, profile_id


def test_capabilities_are_declared_per_machine_not_hardcoded():
    declared = {
        profile_id: set(registry_mod.load_machine_profile(profile_id)["capabilities"])
        for profile_id in registry_mod.list_machine_profiles()
    }
    assert declared["desktop"] >= {"arm.motion", "gripper.motion", "video.front"}
    assert declared["gateway-http"] == {"arm.motion", "gripper.motion", "video.front"}
    assert declared["mock"] == {"arm.motion", "gripper.motion"}


# ── 2. 只有"走哪个接口"不同 ────────────────────────────────────────────────

def test_same_channel_bound_to_different_service_forms(gateway):
    desktop = registry_mod.load_machine_profile("desktop")
    gwind = _profile_with_gateway_url("gateway-http", gateway)

    desktop_table = registry_mod.resolve_channels(
        desktop, registry_mod.load_registry())
    gateway_table = registry_mod.resolve_channels(
        gwind, registry_mod.load_registry())

    # 同一条通道：desktop 走 RSO2 话题，gateway 走 HTTP —— 内部名字没变
    assert desktop_table["arm.left.pose"]["binding"]["topic"] == "/left_arm/end_pose"
    assert registry_mod.binding_form(
        desktop_table["arm.left.pose"]["binding"]) == "topic"
    assert registry_mod.binding_form(
        gateway_table["arm.left.pose"]["binding"]) == "http"
    assert gateway_table["arm.left.pose"]["binding"]["url"].endswith("/state")


def test_binding_forms_are_reported_for_every_machine():
    forms = {}
    for profile_id in registry_mod.list_machine_profiles():
        profile = registry_mod.load_machine_profile(profile_id)
        table = registry_mod.resolve_channels(profile, registry_mod.load_registry())
        for channel, spec in table.items():
            binding = spec.get("binding")
            if binding is None:
                continue
            forms.setdefault(profile_id, set()).add(
                registry_mod.binding_form(binding))
    assert forms["desktop"] >= {"topic", "service", "tool"}
    assert forms["gateway-http"] == {"http"}
    assert forms["mock"] == {"internal"}


# ── 3. 同一段内部代码读两台机器 ────────────────────────────────────────────

def test_same_read_code_works_on_ros2_and_http_machines(gateway):
    """**本文件的核心断言**：`bus.read("arm.left.pose")` 在两台机器上语义一致。

    desktop 一侧注入假传输（不连 ROS2），gateway 一侧打真的本地 HTTP 网关；
    调用点完全一样，拿到的都是同一份能力契约里声明的字段集合。
    """
    descriptor = {
        "x": 1.0, "y": 2.0, "z": 3.0, "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0,
    }

    # 机器 A：ROS2 话题（用假传输替掉 DDS）
    desktop = registry_mod.load_machine_profile("desktop")
    from bindings.transports import FakeTransport

    fake = FakeTransport(name="arm.left.pose", template=descriptor)
    bus_a = _bus(desktop, internal=None)
    bus_a._transports["arm.left.pose"] = fake

    # 机器 B：HTTP 网关（真打本地服务器）
    bus_b = _bus(_profile_with_gateway_url("gateway-http", gateway))

    reading_a = bus_a.read("arm.left.pose")
    reading_b = bus_b.read("arm.left.pose")

    # 同一段代码、同一个通道名、同一套字段
    assert reading_a.channel == reading_b.channel == "arm.left.pose"
    assert reading_a.value == descriptor
    assert reading_b.value == POSE
    assert set(reading_a.value) == set(reading_b.value)
    assert reading_a.family == reading_b.family == "state"

    bus_a.close()
    bus_b.close()


def test_http_machine_serves_canonical_frames_through_the_same_contract(gateway):
    """HTTP 网关给的 JPEG 经总线读出后，与其它链是同一套帧字段。"""
    bus = _bus(_profile_with_gateway_url("gateway-http", gateway),
               family="camera")
    reading = bus.read("camera.face.rgb")
    frame = fs.normalize_frame(reading.value, stream="camera_front")
    assert set(frame) == set(fs.FRAME_FIELDS)
    assert frame["data"] == JPEG
    bus.close()


def test_write_path_differs_but_the_call_is_identical(gateway):
    """写通道：desktop 是 ROS2 发布，gateway 是 HTTP POST——调用点仍是 `bus.write`。"""
    bus = _bus(_profile_with_gateway_url("gateway-http", gateway))
    bus.write("arm.left.pose_cmd", POSE)      # 不抛即通过（真发了 POST）
    bus.close()


# ── 4. 切换机器时的不变式 ──────────────────────────────────────────────────

def test_mock_machine_declares_neither_camera_nor_teleop():
    """mock 没有相机能力 ⇒ 相机族通道没有绑定，读它给的是**明确原因**。"""
    profile = registry_mod.load_machine_profile("mock")
    bus = _bus(profile, family="camera")
    with pytest.raises(ChannelUnavailable):
        bus.read("camera.face.rgb")
    assert bus.unavailable()["camera.face.rgb"].startswith("unbound")
    bus.close()


def test_switching_machine_does_not_change_capability_menu():
    """能力菜单（capabilities.yaml）是全局的；机器只**挑选**，不能自造。"""
    menu = set(registry_mod.load_capability_catalog()["capabilities"])
    for profile_id in registry_mod.list_machine_profiles():
        declared = set(registry_mod.load_machine_profile(profile_id)["capabilities"])
        assert declared <= menu, profile_id


def test_gateway_machine_only_declares_what_it_bound():
    """覆盖门：声明了能力 ⇒ 该能力的每条通道都有绑定（或进 planned）。"""
    profile = registry_mod.load_machine_profile("gateway-http")
    resolved = registry_mod.resolve_capabilities(profile)
    for cap_id, body in resolved.items():
        for channel, state in body["channels"].items():
            assert state["bound"] is True, f"{cap_id}/{channel} 未绑定"
        assert body["degraded_channels"] == [], cap_id
