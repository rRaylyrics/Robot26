#!/usr/bin/env python3
"""换机器演练：把"切换 system0 = 切换桥接器"打成一条能跑的命令。

    python3 bindings/tools/profile_drill.py                # 演练全部 profile
    python3 bindings/tools/profile_drill.py --machine mock # 只看一台
    python3 bindings/tools/profile_drill.py --json         # 机器可读

它回答四个问题（任一不成立即退出码非 0）：

1. **每台机器都能载入**：档案 + 绑定通过通道层的全部纪律门（拼写门、服务形式门、
   唯一写者门、能力覆盖门、族门）；
2. **内部名字与机器无关**：所有 profile 共享同一份规范通道表——换机器不需要改
   内部实现的名字集合；
3. **内部实现与机器无关**：L2–L5（motion/platform/plugins/robot）里不许出现
   "按机器 id 分支/查表"或直接读 `XR_HARNESS_MACHINE`——否则"切换 system0 = 切换
   桥接配置"就只是口号（`bindings/profile_purity.py`，AST 判定不是 grep）；
4. **只有"接法"不同**：逐通道打印 `形式:地址`，一眼能看出 desktop 走 ROS2 话题、
   gateway-http 走 HTTP、mock 走进程内。

这不是机器体检（那是 `deploy/preflight.sh`），而是**桥接配置演练**——新机器接入时
先在本地把它跑绿，再上机。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(_CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(_CEREBELLUM_ROOT))

from bindings import profile_purity  # noqa: E402
from bindings import registry as registry_mod  # noqa: E402


def _machine_report(profile_id: str, registry: dict, catalog: dict) -> dict:
    profile = registry_mod.load_machine_profile(profile_id)
    table = registry_mod.resolve_channels(profile, registry)
    capabilities = registry_mod.resolve_capabilities(profile, registry, catalog)
    channels = {}
    for name, spec in sorted(table.items()):
        binding = spec.get("binding")
        channels[name] = {
            "direction": spec.get("direction"),
            "kind": spec.get("kind"),
            "status": spec.get("status"),
            "form": registry_mod.binding_form(binding) if binding else None,
            "target": registry_mod.binding_target(binding) if binding else "",
            "binding": registry_mod.describe_binding(binding) if binding else "",
        }
    return {
        "id": profile_id,
        "label": profile.get("label"),
        "actuator": (profile.get("actuator") or {}).get("adapter"),
        "actuator_status": (profile.get("actuator") or {}).get(
            "adapter_status") or "implemented",
        "takeover_actuator": (profile.get("actuator") or {}).get("takeover_actuator"),
        "capabilities": {
            cap_id: {
                "channels": len(body["channels"]),
                "degraded": list(body["degraded_channels"]),
            }
            for cap_id, body in sorted(capabilities.items())
        },
        "channels_total": len(table),
        "channels_bound": sum(1 for spec in table.values()
                              if spec.get("binding") is not None),
        "channels_planned": sum(1 for spec in table.values()
                                if spec.get("status") == "planned"),
        "channels": channels,
    }


def run(*, machine: str | None = None) -> tuple[int, dict]:
    registry = registry_mod.load_registry()
    catalog = registry_mod.load_capability_catalog(registry=registry)
    profile_ids = [machine] if machine else registry_mod.list_machine_profiles()
    reports = [_machine_report(pid, registry, catalog) for pid in profile_ids]

    problems: list[str] = []
    # 1) 内部名字与机器无关
    channel_universes = {report["id"]: set(report["channels"]) for report in reports}
    if len(reports) > 1:
        reference_id, reference = next(iter(channel_universes.items()))
        for profile_id, universe in channel_universes.items():
            if universe != reference:
                problems.append(
                    f"{profile_id} 的规范通道集合与 {reference_id} 不一致"
                    f"（差 {sorted(universe ^ reference)[:5]}）")
    # 2) 声明的能力不许有降级通道（planned 通道会让能力"看起来有、其实没有"）
    for report in reports:
        for cap_id, body in report["capabilities"].items():
            if body["degraded"]:
                problems.append(
                    f"{report['id']} 的能力 {cap_id} 有未接通通道: {body['degraded']}")
    # 3) 层纯度：L2–L5 里不许有"按机器 id 分支"的实现（换机器 = 只换配置）
    purity_problems = profile_purity.scan_layer_purity()
    problems.extend(purity_problems)
    return (0 if not problems else 1), {
        "profiles": reports,
        "problems": problems,
        "layer_purity": {
            "dirs": list(profile_purity.LAYER_DIRS),
            "problems": purity_problems,
        },
    }


def _print_text(result: dict) -> None:
    for report in result["profiles"]:
        print(f"\n=== {report['id']}  {report['label']}")
        status = report.get("actuator_status", "implemented")
        flag = "" if status == "implemented" else f"（{status}：运动适配器尚未实现）"
        print(f"    actuator={report['actuator']}{flag}  "
              f"takeover={report['takeover_actuator']}  "
              f"通道 绑定 {report['channels_bound']}/{report['channels_total']}"
              f"（planned {report['channels_planned']}）")
        print(f"    能力 {len(report['capabilities'])}: "
              + ", ".join(report["capabilities"]))
        forms: dict[str, int] = {}
        for spec in report["channels"].values():
            key = spec["form"] or "未绑定"
            forms[key] = forms.get(key, 0) + 1
        print("    服务形式: " + ", ".join(f"{k}×{v}" for k, v in sorted(forms.items())))
        for name, spec in report["channels"].items():
            if not spec["binding"]:
                continue
            print(f"      {name:<28} {spec['kind'] or '-':<16} {spec['binding']}")
    purity = result.get("layer_purity") or {}
    print(f"\n=== 层纯度（{'/'.join(purity.get('dirs', ()))}）")
    if purity.get("problems"):
        print(f"    {len(purity['problems'])} 处按机器 id 分支（换机器就要改内部实现）")
    else:
        print("    0 处——L2–L5 里没有按机器 id 分支/查表，也没人抢读 XR_HARNESS_MACHINE")
    if result["problems"]:
        print("\n!! 有问题：")
        for problem in result["problems"]:
            print(f"   - {problem}")
    else:
        print("\nOK  换机器演练通过（内部名字一致；每台机器只差接法）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--machine", help="只看一台机器（缺省：全部）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--verbose", action="store_true", help="打印逐通道表")
    args = parser.parse_args(argv)

    try:
        code, result = run(machine=args.machine)
    except registry_mod.ProfileError as exc:
        print(f"!! 档案载入失败: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    elif args.verbose:
        _print_text(result)
    else:
        for report in result["profiles"]:
            status = report.get("actuator_status", "implemented")
            flag = "" if status == "implemented" else f"（{status}）"
            print(f"{report['id']:<14} 能力 {len(report['capabilities'])}  "
                  f"绑定 {report['channels_bound']}/{report['channels_total']}  "
                  f"actuator={report['actuator']}{flag}")
        purity = result.get("layer_purity") or {}
        print(f"层纯度 {'/'.join(purity.get('dirs', ()))}: "
              f"{len(purity.get('problems', ()))} 处按机器 id 分支")
        for problem in result["problems"]:
            print(f"!! {problem}")
        print("OK" if not result["problems"] else "FAIL")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
