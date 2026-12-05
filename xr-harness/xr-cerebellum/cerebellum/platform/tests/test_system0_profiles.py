"""机器档案（machine_profiles）× 规范（system0_registry.yaml）× 能力菜单的载入与纪律校验。

曾由 `deploy/gate.sh` 的「profile 载入门」执行（门禁已于 2026-10-08 拆除），
现由本地 pytest 执行，必须**只依赖 pyyaml**（无 rclpy/grpc）。

守护的事情按「先声明能力、再接能力」的顺序：
  1. 机器档案与绑定表能载入并与规范合并成通道表；
  2. 拼写门：bindings.yaml 不许引用规范里没有的通道；
  3. 唯一写者门：out 通道必须声明唯一 writer；
  4. 能力门：声明的能力必须在菜单里、菜单里 planned 的能力不许声明、
     且**声明的能力的每个通道都必须已绑定**（未绑定才算能力没接上——
     一台机器不必列举自己没有的通道）；
  5. 目录完整性：菜单引用的通道必须在规范里登记（否则"声明能力"会绕过规范）；
  6. 迁移期一致性：machine_profile 与规范内联 binding 同时存在时必须逐字相同。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]  # cerebellum
sys.path.insert(0, str(ROOT))

from bindings import registry as bindings  # noqa: E402


class MachineProfileLoadTest(unittest.TestCase):
    def test_desktop_profile_loads_and_merges_registry(self):
        profile = bindings.load_machine_profile("desktop")
        self.assertEqual(profile["id"], "desktop")
        self.assertEqual(profile["system0_profile"], "dual-arm-master-slave")
        self.assertTrue(str(profile["actuator"]["adapter"]).strip())
        self.assertTrue(Path(profile["bindings_path"]).is_file())

        table = bindings.resolve_channels(profile)
        for channel in (
            "camera.left.rgb", "camera.right.rgb", "camera.face.rgb",
            "arm.left.pose", "gripper.left.opening", "master_arm.left.pose",
            "master_gripper.left.trigger", "input.joystick.right",
            "task.vendor", "teleop.session",
        ):
            self.assertIn(channel, table, channel)
        self.assertEqual(
            table["camera.left.rgb"]["binding"]["topic"],
            "/camera1/usb_cam1/image_raw/image_compressed",
        )
        # 未到接口的通道仍是 planned 且没有绑定
        for channel in ("power.voltage", "thermal.motor", "base.odom", "estop.state"):
            self.assertEqual(table[channel]["status"], "planned", channel)
            self.assertIsNone(table[channel]["binding"], channel)

    def test_every_profile_capabilities_resolve(self):
        profiles = bindings.list_machine_profiles()
        self.assertTrue(profiles, "machine_profiles/ 下至少要有一个机器档案")
        for profile_id in profiles:
            with self.subTest(profile=profile_id):
                profile = bindings.load_machine_profile(profile_id)
                caps = bindings.resolve_capabilities(profile)
                self.assertTrue(caps, profile_id)
                for cap in caps.values():
                    for channel, info in cap["channels"].items():
                        self.assertTrue(
                            info["bound"] or info["planned"],
                            f"{profile_id}/{cap['id']}/{channel} 未绑定",
                        )

    def test_desktop_declares_full_set_and_mock_declares_subset(self):
        desktop = bindings.resolve_capabilities(
            bindings.load_machine_profile("desktop"))
        available = {
            cap for cap, body in (bindings.load_capability_catalog()
                                  .get("capabilities") or {}).items()
            if str(body.get("status") or "available") == "available"
        }
        self.assertEqual(set(desktop), available,
                         "当前主从机应把菜单里所有 available 能力都声明上")
        self.assertFalse([cap for cap in desktop.values() if cap["degraded_channels"]])

        mock_caps = bindings.resolve_capabilities(
            bindings.load_machine_profile("mock"))
        self.assertEqual(set(mock_caps), {"arm.motion", "gripper.motion"})
        # 模拟机的实现是内部适配器（不是厂商 topic）——"不论服务形式"的最后一种
        mock_bindings = bindings.load_machine_profile("mock")["bindings_channels"]
        self.assertEqual(mock_bindings["arm.left.pose_cmd"]["owner"], "internal")

    def test_unknown_profile_error_lists_available(self):
        with mock.patch.dict(os.environ, {bindings.MACHINE_ENV: "no-such-machine"}):
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_machine_profile()
        message = str(ctx.exception)
        self.assertIn("no-such-machine", message)
        self.assertIn("desktop", message, "报错必须列出可用 id，避免静默回落")

    def test_env_selects_machine_and_defaults(self):
        with mock.patch.dict(os.environ, {bindings.MACHINE_ENV: "desktop"}):
            self.assertEqual(bindings.machine_id(), "desktop")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bindings.machine_id(), bindings.DEFAULT_MACHINE)
        self.assertEqual(bindings.machine_id("desktop"), "desktop")

    def test_bindings_must_reference_declared_channels(self):
        profile = bindings.load_machine_profile("desktop")
        mutated = dict(profile)
        mutated["bindings_channels"] = dict(profile["bindings_channels"])
        mutated["bindings_channels"]["camera.nonexistent"] = {"owner": "vendor",
                                                              "topic": "/typo"}
        with self.assertRaises(bindings.ProfileError) as ctx:
            bindings.resolve_channels(mutated)
        self.assertIn("camera.nonexistent", str(ctx.exception))

    def test_out_channel_requires_single_writer(self):
        profile = bindings.load_machine_profile("desktop")
        registry = bindings.load_registry()
        registry["channels"]["arm.left.pose_cmd"] = {
            "direction": "out", "kind": "pose_cmd",
            "binding": {"owner": "vendor", "topic": "/left_arm_cartesian_controller/pose_cmd"},
        }
        with self.assertRaises(bindings.ProfileError) as ctx:
            bindings.resolve_channels(profile, registry)
        self.assertIn("arm.left.pose_cmd", str(ctx.exception))
        self.assertIn("writer", str(ctx.exception))

    def test_declared_capability_requires_all_channels_bound(self):
        """能力门：声明了能力但通道没接上 = 明确的错（不是静默降级）。

        注意分层：`resolve_channels` 不管"通不通"（一台机器不必列举自己没有的通道），
        覆盖门在 `resolve_capabilities` 按声明的能力逐条判。
        """
        profile = bindings.load_machine_profile("mock")
        table_ok = bindings.resolve_channels(profile)  # 通道层不报错
        self.assertIsNone(table_ok["camera.left.rgb"]["binding"])

        mutated = dict(profile)
        channels = dict(profile["bindings_channels"])
        channels.pop("arm.left.pose_cmd")
        mutated["bindings_channels"] = channels
        with self.assertRaises(bindings.ProfileError) as ctx:
            bindings.resolve_capabilities(mutated)
        self.assertIn("arm.left.pose_cmd", str(ctx.exception))
        self.assertIn("arm.motion", str(ctx.exception))

    def test_declared_capability_channel_may_be_planned(self):
        """允许"能力已声明、个别通道还没到位"，但必须显式列入 planned（记 degraded）。"""
        profile = bindings.load_machine_profile("mock")
        mutated = dict(profile)
        channels = dict(profile["bindings_channels"])
        channels.pop("arm.left.wrench")
        mutated["bindings_channels"] = channels
        mutated["planned"] = ["arm.left.wrench"]
        caps = bindings.resolve_capabilities(mutated)
        self.assertEqual(caps["arm.motion"]["degraded_channels"], ["arm.left.wrench"])

    def test_unknown_capability_errors_with_menu(self):
        profile = bindings.load_machine_profile("desktop")
        mutated = dict(profile)
        mutated["capabilities"] = dict(profile["capabilities"])
        mutated["capabilities"]["arm.telekinesis"] = "declared"
        with self.assertRaises(bindings.ProfileError) as ctx:
            bindings.resolve_capabilities(mutated)
        message = str(ctx.exception)
        self.assertIn("arm.telekinesis", message)
        self.assertIn("arm.motion", message, "报错要列出菜单可用项")

    def test_planned_capability_cannot_be_declared(self):
        profile = bindings.load_machine_profile("desktop")
        mutated = dict(profile)
        mutated["capabilities"] = dict(profile["capabilities"])
        mutated["capabilities"]["power.battery"] = "declared"
        with self.assertRaises(bindings.ProfileError) as ctx:
            bindings.resolve_capabilities(mutated)
        self.assertIn("planned", str(ctx.exception))

    def _write_catalog(self, mutate, directory):
        """把能力规范改一处后写到临时目录，用于验证校验门真的会拦。"""
        catalog = yaml.safe_load(
            bindings.default_catalog_path().read_text(encoding="utf-8"))
        mutate(catalog)
        path = Path(directory) / "capabilities.yaml"
        path.write_text(yaml.safe_dump(catalog, allow_unicode=True), encoding="utf-8")
        return path

    def test_catalog_must_reference_registry_channels(self):
        """目录完整性：契约引用了规范里没有的通道 → 载入即失败。"""
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_catalog(
                lambda c: c["capabilities"]["arm.motion"]["provides"][0].__setitem__(
                    "channel", "arm.ghost.pose"), directory)
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_capability_catalog(path)
        self.assertIn("arm.ghost.pose", str(ctx.exception))

    def test_catalog_type_must_match_registry_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_catalog(
                lambda c: c["capabilities"]["arm.motion"]["provides"][0].__setitem__(
                    "type", "joints"), directory)
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_capability_catalog(path)
        self.assertIn("kind", str(ctx.exception))

    def test_catalog_entry_must_declare_type(self):
        with tempfile.TemporaryDirectory() as directory:
            def mutate(c):
                c["capabilities"]["arm.motion"]["provides"][0].pop("type")
            path = self._write_catalog(mutate, directory)
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_capability_catalog(path)
        self.assertIn("type", str(ctx.exception))

    def test_catalog_direction_must_match_section(self):
        """provides 必须是厂商→我们（规范 direction: in）；把指令塞进 provides 要拦。"""
        with tempfile.TemporaryDirectory() as directory:
            def mutate(c):
                # 把 requires 里的 pose_cmd（out）搬进 provides
                cmd = c["capabilities"]["arm.motion"]["requires"].pop(0)
                c["capabilities"]["arm.motion"]["provides"].append(cmd)
            path = self._write_catalog(mutate, directory)
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_capability_catalog(path)
        self.assertIn("方向不符", str(ctx.exception))

    def test_catalog_rate_cannot_exceed_channel_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_catalog(
                lambda c: c["capabilities"]["arm.motion"]["provides"][0].__setitem__(
                    "rate_hz", 500), directory)
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_capability_catalog(path)
        self.assertIn("rate_hz", str(ctx.exception))

    def test_catalog_capability_must_self_describe(self):
        with tempfile.TemporaryDirectory() as directory:
            def mutate(c):
                c["capabilities"]["arm.motion"].pop("description")
            path = self._write_catalog(mutate, directory)
            with self.assertRaises(bindings.ProfileError) as ctx:
                bindings.load_capability_catalog(path)
        self.assertIn("description", str(ctx.exception))

    def test_catalog_planned_capabilities_are_not_declarable(self):
        catalog = bindings.load_capability_catalog()
        planned = [cap for cap, body in catalog["capabilities"].items()
                   if str(body.get("status")) == "planned"]
        self.assertTrue(planned, "至少要有一个 planned 能力作为占位示例")
        for cap in planned:
            with self.subTest(cap=cap):
                self.assertTrue(catalog["capabilities"][cap].get("provides")
                                or catalog["capabilities"][cap].get("requires"))

    def test_machine_bindings_match_registry_inline_during_migration(self):
        """迁移期一致性：两边同时存在时必须逐字相同（抽取抄错的守卫）。"""
        profile = bindings.load_machine_profile("desktop")
        registry = bindings.load_registry()
        compared = 0
        for name, spec in (registry.get("channels") or {}).items():
            if not isinstance(spec, dict):
                continue
            inline = spec.get("binding")
            machine = profile["bindings_channels"].get(name)
            if inline is None or machine is None:
                continue
            with self.subTest(channel=name):
                self.assertEqual(machine, inline, name)
            compared += 1
        self.assertGreater(compared, 20, "迁移期应覆盖绝大多数通道（当前 30 条）")


if __name__ == "__main__":
    unittest.main()
