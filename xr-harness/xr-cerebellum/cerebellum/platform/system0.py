"""System 0 执行层注册表 + 连通自检。

分层模型（本平台 = System 1）：

  System 2  产生目标、计划、约束和授权，保留 robot_abort_plan 否决权；不直接写硬件。
  System 1  System 0 唯一的任务级动作意图写入者：在授权计划内负责排序、监督、纠偏
            和生命周期管理（= 本小脑控制平台）。
  System 0  唯一实时执行器写入者：动作校验、轨迹、平衡、接触、驱动通信与硬件安全。

System1 通过 Adapter Describe 发现能力，不按机器人名称启用硬件功能。
标准合同覆盖双臂末端/关节 14D 和显式声明的单手关节 20D；VLA 模型仍按
兼容 System0 过滤，不会把双臂 14D 输出发送给灵巧手。
legacy_system0 仅为明确启用旧部署兼容时提供的历史数据。

自检只发 QUERY / 只读 RPC（Health / GetState / GetObs / 任务 QUERY），绝不发运动
指令——任意时刻可点，包括 run 进行中。

能力声明来自所选 Adapter 的 Describe。沿用 main 的能力命名，但不读取 Client
本机的机器档案；声明一致性和 Health/GetState/GetObs 连通探针分别检查。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

# 通道层（L1.5 叶子包）在 cerebellum/bindings/：platform 进程的 sys.path 只有
# platform/，这里补上 cerebellum 根。缺包不算致命（自检里会明确报出来），
# 但绝不允许静默当作"没有能力声明"。
_CEREBELLUM_ROOT = Path(__file__).resolve().parent.parent
if str(_CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(_CEREBELLUM_ROOT))


# ----------------------------------------------------------------------------
# 厂商任务 manager 的可读名（live .msg 枚举为权威：TELEOPERATION=1 / SDK=5 / HOMING=6，
# RUNNING=3 / INITING=2 / IDLE=1）。
# ----------------------------------------------------------------------------

TASK_TYPE_NAMES = {
    0: "无任务",
    1: "遥操",
    5: "SDK",
    6: "回零(HOMING)",
}

TASK_STATUS_NAMES = {
    0: "无",
    1: "空闲(IDLE)",
    2: "初始化(INITING)",
    3: "运行中(RUNNING)",
    4: "停止中",
    5: "已结束",
}

TASK_STATUS_RUNNING = 3

# 从臂状态流的最大允许年龄：与 /run 的 GetState 预检同一条 fail-closed 线
# （vendor 侧 end_pose/joints 流停更 = 任何运动 run 都会在第一个 chunk 死掉）。
STATE_MAX_AGE_MS = 2000

# VLA registry entries may request interpolation for a high-rate hardware
# controller.  A System 0 is allowed to lower that request to the rate its
# command ingress can actually sustain.  In particular, simulator commands
# cross onto the Isaac/MuJoCo main thread and must not be expanded to 160 Hz:
# if they are, every nominal two-second 32-step chunk takes ~15 seconds.
DEFAULT_REQUESTED_INTERPOLATION = 10
MAX_ACTION_INTERPOLATION = 20


class System0CheckError(RuntimeError):
    """检测函数抛出即 = 该项 fail（message 进 detail）。"""


def _tname(value):
    return TASK_TYPE_NAMES.get(value, f"type={value}")


def _sname(value):
    return TASK_STATUS_NAMES.get(value, f"status={value}")


def _skip(check_id, label, reason):
    return {"id": check_id, "label": label, "status": "skip", "detail": reason}


# ----------------------------------------------------------------------------
# 主从双臂（当前部署机）的检查。deps 由 server 注入（真实 gRPC）或测试注入（fake）：
#   health()                  -> {healthy, version, backend, robot_ready, busy, error}
#   get_state()               -> {timestamp_unix_ms, backend, busy, error,
#                                 left_joints, right_joints, left_pose, right_pose}
#   get_obs()                 -> {"views": {view_name: jpeg_bytes_len}}
#   teleop_query()            -> {ok, task_type, task_status, error}
#   platform_teleop_active()  -> bool（本平台是否持有遥操会话）
# ----------------------------------------------------------------------------

def _check_motion_link(deps, ctx):
    """System1 ↔ System0 控制链路：motion gRPC 服务健康。"""
    h = deps["health"]()
    degraded = False
    if not h.get("healthy") or not h.get("robot_ready"):
        ready, missing = (False, [])
        if "feature_ready" in deps:
            ready, missing = deps["feature_ready"]()
        if not ready:
            if not h.get("healthy"):
                raise System0CheckError(f"motion 服务报不健康：{h.get('error') or '未知原因'}")
            raise System0CheckError(
                "motion 服务在线但所需执行能力未就绪："
                f"{h.get('error') or '未提供就绪诊断'}；缺 {missing}"
            )
        degraded = True
    detail = f"motion 在线 · backend={h.get('backend') or '?'} · version={h.get('version') or '?'}"
    if degraded:
        detail += " · 功能级就绪（整机降级：" + (h.get("error") or "部分能力不可用") + "）"
    if h.get("busy"):
        detail += " · 运动通道忙（有运行中的运动任务）"
    return detail


def _check_slave_arms(deps, ctx):
    """从臂（执行臂）状态流：双臂关节 + 末端位姿在线且新鲜。"""
    rs = deps["get_state"]()
    if rs.get("error"):
        raise System0CheckError(f"状态流报错：{rs['error']}")
    lj, rj = int(rs.get("left_joints") or 0), int(rs.get("right_joints") or 0)
    if lj <= 0 or rj <= 0:
        raise System0CheckError(f"从臂关节流为空（左 {lj} / 右 {rj}）——执行器未接入")
    age = max(0, ctx["now_ms"] - int(rs.get("timestamp_unix_ms") or 0))
    if age > STATE_MAX_AGE_MS:
        raise System0CheckError(f"状态流过期 {age}ms（>{STATE_MAX_AGE_MS}ms）——与 run 预检同一条 fail-closed 线")
    pose_note = ""
    if int(rs.get("left_pose") or 0) < 7 or int(rs.get("right_pose") or 0) < 7:
        pose_note = " · 末端位姿缺维"
    return f"双臂在线 · 左臂 {lj} 关节 / 右臂 {rj} 关节 · 状态年龄 {age}ms{pose_note}"


def _check_simulation_state(deps, ctx):
    """仿真执行器状态：至少一只映射臂有完整末端位姿且状态持续刷新。"""
    rs = deps["get_state"]()
    if rs.get("error"):
        raise System0CheckError(f"仿真状态流报错：{rs['error']}")
    age = max(0, ctx["now_ms"] - int(rs.get("timestamp_unix_ms") or 0))
    if age > STATE_MAX_AGE_MS:
        raise System0CheckError(
            f"仿真状态流过期 {age}ms（>{STATE_MAX_AGE_MS}ms）")
    left_pose = int(rs.get("left_pose") or 0)
    right_pose = int(rs.get("right_pose") or 0)
    if max(left_pose, right_pose) < 7:
        raise System0CheckError(
            f"仿真末端位姿缺失（左 {left_pose}D / 右 {right_pose}D）")
    return (
        f"仿真状态在线 · backend={rs.get('backend') or '?'} · "
        f"左 {left_pose}D / 右 {right_pose}D · 状态年龄 {age}ms"
    )


def _check_dexterous_hand_state(deps, ctx, *, joint_count=24, label="Shadow Hand"):
    """Validate the right-hand state shape advertised by a hand adapter."""
    rs = deps["get_state"]()
    if rs.get("error"):
        raise System0CheckError(f"灵巧手状态流报错：{rs['error']}")
    age = max(0, ctx["now_ms"] - int(rs.get("timestamp_unix_ms") or 0))
    if age > STATE_MAX_AGE_MS:
        raise System0CheckError(f"灵巧手状态流过期 {age}ms")
    joints = int(rs.get("right_joints") or 0)
    palm = int(rs.get("right_pose") or 0)
    if joints != joint_count or palm != 7:
        raise System0CheckError(
            f"{label} 状态不完整：关节 {joints}/{joint_count}、掌心位姿 {palm}/7")
    return f"{label} 在线 · {joint_count} 关节 · 掌心位姿 7D · 状态年龄 {age}ms"


def _check_wuji_hand_state(deps, ctx):
    return _check_dexterous_hand_state(
        deps, ctx, joint_count=20, label="Wuji Hand v1")


def _check_sdk_gateway(deps, ctx):
    """厂商任务管理器（System0 驱动通信口）：QUERY 遥操通道，确认 sdk_server 应答。"""
    info = deps["teleop_query"]()
    if not info.get("ok"):
        raise System0CheckError(f"厂商任务管理器无应答：{info.get('error') or '未知错误'}")
    ttype, status = int(info.get("task_type") or 0), int(info.get("task_status") or 0)
    if status == TASK_STATUS_RUNNING and ttype not in (0, 5):
        # type 5 = 平台自己的 SDK 空闲保持会话（control-grace），不算外部占用。
        return {
            "id": "sdk_gateway",
            "label": "厂商控制通道（SDK/驱动通信）",
            "status": "warn",
            "detail": f"任务管理器在线，但厂商侧正被 {_tname(ttype)} 任务占用（{_sname(status)}）——run/遥操启动前需先释放",
        }
    return f"任务管理器在线 · 当前 {_tname(ttype)} {_sname(status)}"


def _check_teleop_link(deps, ctx):
    """主臂遥操通道：QUERY 遥操任务，确认遥操通路可用（人工运动方案依赖）。"""
    info = deps["teleop_query"]()
    if not info.get("ok"):
        raise System0CheckError(f"遥操任务查询失败：{info.get('error') or '未知错误'}")
    status = int(info.get("task_status") or 0)
    if status == TASK_STATUS_RUNNING:
        if deps.get("platform_teleop_active") and deps["platform_teleop_active"]():
            return "遥操任务运行中（本平台人工运动方案 run 持有）"
        return {
            "id": "teleop_link",
            "label": "主臂遥操通道",
            "status": "warn",
            "detail": "遥操任务已在运行，但不是本平台启动的（厂商控制台/其他会话占用）——人工运动方案启动会失败",
        }
    return "遥操通道可用 · 主臂可接入"


def _check_camera_feed(deps, ctx):
    """观测链路（三路相机）：System1 监督/判定的眼睛——故障不挡执行器，记 warn。"""
    try:
        views = (deps["get_obs"]() or {}).get("views") or {}
    except Exception as exc:  # 观测降级 ≠ 执行器故障
        return {
            "id": "camera_feed",
            "label": "观测链路（三路相机）",
            "status": "warn",
            "detail": f"相机读取失败：{type(exc).__name__}: {exc}",
        }
    live = [name for name, size in views.items() if int(size or 0) > 0]
    if len(live) >= 3:
        return f"三路相机在线（{' / '.join(live)}）"
    return {
        "id": "camera_feed",
        "label": "观测链路（三路相机）",
        "status": "warn",
        "detail": f"仅 {len(live)}/3 路相机有帧（{' / '.join(live) or '无'}）——监督/判定/录制降级",
    }


# ----------------------------------------------------------------------------
# 能力声明由所选 Adapter 提供，运行时探针仍独立检查连通性。
# ----------------------------------------------------------------------------


# ----------------------------------------------------------------------------
# 注册表。新增底层 = 复制一条 profile，换掉 checks（依赖不够时同时在 server
# 的 _system0_deps 里补注入函数）。
# ----------------------------------------------------------------------------

from legacy_system0 import profiles as _legacy_profiles
PROFILES = _legacy_profiles(globals())

PROFILE_BY_ID = {profile["id"]: profile for profile in PROFILES}

DEFAULT_SYSTEM0_ID = "dual-arm-master-slave"


def dense_rtc_supported(profile):
    """Enable V3 RTC only when both execution arms declare its load contract."""
    descriptor = profile.get('descriptor') or {}
    if descriptor.get('rpc_service') != 'rap.v3.RAP':
        return True
    from cerebellum_robot.rap_arm_mapping import role_caps
    caps = role_caps(descriptor, 'slave').get(('action', 'follow_trajectory'), {})
    if not descriptor.get('rap_devices'):
        # Frozen Desktop declarations predate the native device tree.
        legacy = {c.get('instance_id'): c for c in descriptor.get('rap_capabilities', [])
                  if c.get('capability') == 'follow_trajectory'}
        caps = {side: caps.get(side) or legacy.get('slave_'+side)
                for side in ('left','right')}
    for side in ('left', 'right'):
        dense = (caps.get(side) or {}).get('definition', {}).get('semantics', {}).get('dense_rtc', {})
        if (dense.get('version') != 1 or dense.get('prefix_unit') != 'control_ticks'
                or dense.get('load_ack') != 'chunk_loaded'):
            return False
    return True


def public_profile(profile):
    """登记表 → API 可序列化的公开描述（剥离检查函数）。"""
    connection = profile.get("connection") or {}
    return {
        "descriptor_source": profile.get("descriptor_source", "legacy-static"),
        "platform_features": dict(profile.get("platform_features", {})),
        "discovery_error": profile.get("discovery_error"),
        "interfaces": list(profile.get("descriptor", {}).get("interfaces", ())),
        "robot_description": dict(profile.get("descriptor", {})),
        "rtc_available": dense_rtc_supported(profile),
        "master_follow_available": bool(profile.get("master_follow_available", profile.get("teleop_available", False))),
        "id": profile["id"],
        "label": profile["label"],
        "kind": profile["kind"],
        "status": profile["status"],
        "summary": profile["summary"],
        "actuators": list(profile["actuators"]),
        "teleop_available": bool(profile["teleop_available"]),
        "recording_available": bool(profile.get("recording_available", False)),
        "vendor_recording_available": bool(profile["vendor_recording_available"]),
        "joint_zero_available": bool(profile["joint_zero_available"]),
        "hand_eye_available": bool(profile["hand_eye_available"]),
        "takeover_replay_available": bool(profile.get("takeover_replay_available", False)),
        "reset_before_run": bool(profile["reset_before_run"]),
        "reset_available": bool(profile.get("reset_available") or profile["reset_before_run"]),
        "scene_switch_mode": str(profile.get("scene_switch_mode") or "none"),
        "scene_seed_available": bool(profile.get("scene_seed_available")),
        "scenes": [dict(scene) for scene in profile.get("scenes", ())],
        "max_action_interpolation": int(profile["max_action_interpolation"]),
        "action_chunk_alignment": bool(profile["action_chunk_alignment"]),
        "check_count": len(profile["checks"]),
        "connection": {
            "motion_addr": str(connection.get("motion_addr") or ""),
            "media_stream_base": str(connection.get("media_stream_base") or ""),
            "configured": bool(connection.get("configured")),
        },
    }


def resolve_action_interpolation(profile_id, requested=None):
    """Clamp a VLA interpolation request to the selected executor's capacity.

    ``interpolation`` means inserted points *between* model actions.  It is an
    execution concern, not a transport requirement: a backend can opt down,
    while the selected System 0 always has final authority to cap it.
    """
    profile = PROFILE_BY_ID.get(str(profile_id or "").strip())
    if profile is None:
        raise ValueError(f"unknown system0: {profile_id}")
    value = DEFAULT_REQUESTED_INTERPOLATION if requested is None else int(requested)
    if not 0 <= value <= MAX_ACTION_INTERPOLATION:
        raise ValueError(
            f"interpolation must be in [0, {MAX_ACTION_INTERPOLATION}]"
        )
    return min(value, int(profile["max_action_interpolation"]))


def resolve_action_chunk_alignment(profile_id, requested=None):
    """Return the executor-safe action-chunk alignment setting.

    The request remains a user preference, while the selected System 0 has
    final authority to opt out.  ``None`` keeps the historical request default
    (enabled); a backend that cannot align safely still resolves to ``False``.
    """
    profile = PROFILE_BY_ID.get(str(profile_id or "").strip())
    if profile is None:
        raise ValueError(f"unknown system0: {profile_id}")
    requested_value = True if requested is None else bool(requested)
    return requested_value and bool(profile["action_chunk_alignment"])


def profiles_payload():
    return [public_profile(profile) for profile in PROFILE_BY_ID.values()]


def _check_adapter_capabilities(deps, ctx):
    summary = ctx.get("machine_summary") or {}
    if not summary.get("ok"):
        raise System0CheckError(summary.get("error") or "Adapter 能力描述缺失")
    return {"status": "pass", "detail":
            f"{summary.get('id')} · {summary.get('motion_contract')} · "
            f"{len(summary.get('capabilities') or [])} 项 RPC 能力；连通状态见前序探针"}


def install_adapter_profile(profile):
    """Replace one complete snapshot. Generic self-tests use only public RPCs."""
    profile = dict(profile)
    if profile.get("kind") == "input":
        profile["checks"] = (("input_read", "RAP 输入读取", _check_input_read),)
    elif profile.get("descriptor_source") == "adapter":
        from data_sources.system0_registry import SHADOW20_CONTRACT, WUJI20_CONTRACT
        contract = (profile.get("descriptor") or {}).get("motion_contract")
        state_check = {
            SHADOW20_CONTRACT: _check_dexterous_hand_state,
            WUJI20_CONTRACT: _check_wuji_hand_state,
        }.get(contract, _check_simulation_state)
        profile["checks"] = (
            ("motion_link", "Adapter 控制链路", _check_motion_link),
            ("simulation_state", "执行器状态", state_check),
            ("camera_feed", "Adapter 观测链路", _check_camera_feed),
            ("capabilities", "Adapter 能力契约", _check_adapter_capabilities),
        )
    PROFILE_BY_ID[profile["id"]] = profile


def _check_input_read(deps, ctx):
    result = deps["input_read"]()
    return f"{result['runtime_id']} · RAP State 输入可读"


def machine_snapshot(profile_id=None) -> dict:
    """Capabilities belong to the selected remote Adapter, never the Client host."""
    profile = PROFILE_BY_ID.get(str(profile_id or "")) or {}
    descriptor = profile.get("descriptor")
    if not descriptor:
        return {"ok": False, "id": profile_id, "source": "legacy-explicit",
                "capabilities": [], "error": "Adapter 未提供能力描述"}
    from bindings.adapter_contract import machine_summary
    try:
        return machine_summary(descriptor)
    except ValueError as exc:
        return {"ok": False, "id": profile_id, "capabilities": [], "error": str(exc)}


def run_selftest(profile_id, deps):
    """对指定 System 0 做连通自检。deps 缺键或检查抛错都归一为 check 级 fail，
    绝不把异常漏出 HTTP 层。返回 {ok, overall, profile, checks, error?, duration_ms}。"""
    started = time.time()
    profile = PROFILE_BY_ID.get(str(profile_id or ""))
    if profile is None:
        raise ValueError(f"unknown system0: {profile_id}")
    base = {
        "profile": public_profile(profile),
        "started_at": started,
    }
    if profile.get("discovery_error"):
        return {**base, "ok": False, "overall": "fail", "checks": [],
                "duration_ms": 0, "error": profile["discovery_error"]}
    if profile["status"] != "deployed":
        base.update({
            "ok": False,
            "overall": "fail",
            "checks": [],
            "duration_ms": 0,
            "error": f"「{profile['label']}」尚未接入（status={profile['status']}）——目前仅「{PROFILE_BY_ID[DEFAULT_SYSTEM0_ID]['label']}」可用，新底层接入后这里自动开放",
        })
        return base

    checks = []
    ctx = {"now_ms": int(time.time() * 1000)}
    if profile.get("descriptor") and profile.get("kind") != "input":
        base["machine"] = machine_snapshot(profile_id)
        ctx["machine_summary"] = base["machine"]
    gated = False  # 首项链路检查失败 → 后续全部 skip（链路不通时其余探测只是重复噪音）
    for check_id, label, fn in profile["checks"]:
        if gated:
            checks.append(_skip(check_id, label, "前序链路检查未通过"))
            continue
        t0 = time.time()
        try:
            result = fn(deps, ctx)
            if isinstance(result, dict):  # 检查函数自带完整结论（warn 分支）
                entry = {"id": check_id, "label": label, **result}
                if "status" not in entry or entry["status"] not in ("pass", "warn", "fail", "skip"):
                    entry["status"] = "pass"
            else:  # 字符串 detail = pass
                entry = {"id": check_id, "label": label, "status": "pass", "detail": str(result)}
        except KeyError as exc:
            entry = {"id": check_id, "label": label, "status": "fail",
                     "detail": f"自检依赖缺失：{exc}（server 未注入该项探测）"}
        except System0CheckError as exc:
            entry = {"id": check_id, "label": label, "status": "fail", "detail": str(exc)}
        except Exception as exc:
            entry = {"id": check_id, "label": label, "status": "fail",
                     "detail": f"{type(exc).__name__}: {exc}"}
        entry["ms"] = int((time.time() - t0) * 1000)
        checks.append(entry)
        # 供后续检查（能力声明门）引用前序探针结论
        ctx.setdefault("results", {})[check_id] = entry["status"]
        if check_id == "motion_link" and entry["status"] == "fail":
            gated = True

    statuses = [c["status"] for c in checks]
    overall = "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
    base.update({
        "ok": overall != "fail",
        "overall": overall,
        "checks": checks,
        "duration_ms": int((time.time() - started) * 1000),
    })
    return base
