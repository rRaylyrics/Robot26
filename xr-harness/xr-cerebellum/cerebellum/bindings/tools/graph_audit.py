#!/usr/bin/env python3
"""真机审计：**声明的通道/服务 × 真机 ROS2 图上实际存在的接口**。

    python3 bindings/tools/graph_audit.py                  # 全部族
    python3 bindings/tools/graph_audit.py --family camera  # 只看一族
    python3 bindings/tools/graph_audit.py --json

为什么需要它：绑定表里写错一个字母，消费者就永远"没有数据"，而且**不会有任何报错**
（订阅一个不存在的话题在 DDS 里是合法的）。新机器接入时最该先跑的就是这条：
先声明能力，再看声明与实测对不对得上。

判定：

- 声明的 in 通道话题在图上存在 ⇒ OK；
- 不存在 ⇒ `MISSING`（退出码非 0）——要么改绑定，要么承认这台机器没有它；
- 声明为 `planned` 的通道缺失 ⇒ `planned`（不算问题，是已知占位）。

注意：它只查**图**（话题/服务名是否存在），不查数据质量——那是 `/system0/selftest`
与 shadow 比对的事。两者互补。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(_CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(_CEREBELLUM_ROOT))

from bindings import (  # noqa: E402
    registry as registry_mod,
    vendor_camera,
    vendor_input,
    vendor_record,
    vendor_state,
    vendor_task,
    vendor_telemetry,
)

FAMILIES = ("state", "input", "telemetry", "camera", "task", "record")


def live_graph() -> "tuple[set[str], set[str]]":
    """真机 ROS2 图上的话题与服务名集合。"""
    import rclpy
    from rclpy.node import Node

    owns = not rclpy.ok()
    if owns:
        rclpy.init(args=None)
    node = Node("xr_graph_audit")
    try:
        topics = {name for name, _types in node.get_topic_names_and_types()}
        services = {name for name, _types in node.get_service_names_and_types()}
    finally:
        node.destroy_node()
        if owns:
            rclpy.shutdown()
    return topics, services


def declared(profile: dict, family: str) -> "list[tuple[str, str, str, str]]":
    """`[(族内键名, 规范通道, 接口名, "topic"|"service")]`。

    带**规范通道名**是为了让审计能对上 `planned` / `absent_channels` 两种"已知没有"
    的声明——只拿接口名判不出来。
    """
    if family == "state":
        # 审计按**全量**状态通道（含主臂 4 条遥操输入镜像）对真机图：主臂话题
        # 真机当前不发布，正是这份审计要如实记成 `missing` 的东西——不能因为
        # 控制环读口不看它们（`state_reader_keys()` 只有 8 条）就把声明漏掉。
        table = vendor_state.state_table(profile)
        return [(key[0] + "." + key[1], entry["channel"],
                 str(entry["topic"]), "topic")
                for key, entry in table.items()]
    if family == "input":
        return [(key, vendor_input.INPUT_KEYS[key], topic, "topic")
                for key, topic in vendor_input.input_topics(profile).items()]
    if family == "telemetry":
        return [(key, vendor_telemetry.TELEMETRY_CHANNELS[key], topic, "topic")
                for key, topic in vendor_telemetry.telemetry_topics(profile).items()]
    if family == "camera":
        channels = vendor_camera.camera_stream_keys()
        return [(stream, channels[stream], topic, "topic")
                for stream, topic in vendor_camera.camera_topics(profile).items()]
    if family == "task":
        return [(key, vendor_task.TASK_SERVICES[key], name, "service")
                for key, name in vendor_task.task_services(profile).items()]
    if family == "record":
        interface = vendor_record.recorder_interface(profile)
        rows = [(key, vendor_record.RECORDER_CHANNEL, name, "service")
                for key, name in (interface.get("services") or {}).items()]
        if interface.get("status_topic"):
            rows.append(("status_topic", vendor_record.RECORDER_CHANNEL,
                         interface["status_topic"], "topic"))
        return rows
    raise ValueError(f"未知族: {family}")


def run(*, families: "tuple[str, ...]" = FAMILIES,
        profile_id: str | None = None) -> dict:
    profile = registry_mod.load_machine_profile(profile_id)
    topics, services = live_graph()
    registry = registry_mod.load_registry()
    table = registry_mod.resolve_channels(profile, registry)
    planned = {name for name, spec in table.items()
               if str(spec.get("status") or "") == "planned"}
    absent = registry_mod.absent_channels(profile, registry)
    report = {"machine": profile.get("id"), "families": {}, "missing": [],
              "absent": sorted(absent)}
    for family in families:
        rows = []
        for key, channel, name, kind in declared(profile, family):
            live = name in (topics if kind == "topic" else services)
            if live:
                status = "ok"
            elif channel in absent or key in absent:
                status = "absent"          # 本机已如实声明"没有"——不算问题
            elif channel in planned or key in planned:
                status = "planned"         # 以后会有——也不算问题
            else:
                status = "missing"
                report["missing"].append({"family": family, "key": key,
                                          "channel": channel,
                                          "target": name, "kind": kind})
            rows.append({"key": key, "channel": channel, "target": name,
                         "kind": kind, "status": status})
        report["families"][family] = sorted(rows, key=lambda row: row["key"])
    report["graph"] = {"topics": len(topics), "services": len(services)}
    return report


def _print_text(report: dict) -> None:
    print(f"机器 {report['machine']}；真机图 {report['graph']['topics']} 话题 / "
          f"{report['graph']['services']} 服务")
    for family, rows in report["families"].items():
        print(f"\n[{family}]")
        for row in rows:
            mark = {"ok": "OK     ", "planned": "planned", "absent": "absent ",
                    "missing": "MISSING"}[row["status"]]
            print(f"  {mark}  {row['key']:<30} {row['target']}")
    if report["missing"]:
        print(f"\n!! {len(report['missing'])} 条声明在真机图上不存在：")
        for row in report["missing"]:
            print(f"   - {row['family']}/{row['key']} → {row['target']}（{row['kind']}）")
        print("   要么改绑定，要么把这台机器确实没有的通道登记为 planned。")
    else:
        print("\nOK  声明与真机图完全对得上")


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--family", action="append", choices=FAMILIES,
                        help="只看某一族（可重复）")
    parser.add_argument("--machine", help="机器档案 id（缺省 XR_HARNESS_MACHINE）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    families = tuple(args.family) if args.family else FAMILIES
    try:
        report = run(families=families, profile_id=args.machine)
    except registry_mod.ProfileError as exc:
        print(f"!! 档案/规范载入失败: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 没 ROS2 环境时给一句人话
        print(f"!! 读不到 ROS2 图（{type(exc).__name__}: {exc}）——"
              f"请在机器人容器里、source 过 ROS2 环境后运行", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        _print_text(report)
    return 1 if report["missing"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
