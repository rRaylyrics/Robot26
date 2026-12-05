"""平台默认设置（cerebellum_settings.json）的加载 / 清洗 / 保存链。

职责边界（Step 3/4 从 server.py 平移拆出，行为零变化、wire 协议零变化）：
- 本模块是「平台持久默认」的唯一主人：文件路径常量、启动加载（含旧 Hz 键
  一次性迁移与已移除键的幽灵值清扫）、POST /settings 的请求清洗（_sanitize_settings
  只放行安全、非机密的默认键）、内存态 _settings 与快照读、原子落盘，以及
  POST /settings 处理器本体 _post_settings（含 manual ↔ run_mode=watcher 的
  「按最终生效对」保存时校验），全部在这里。
- server.py 只保留 HTTP 分发（/settings、/config、/master_follow 等端点里对
  快照/写盘函数的调用）与遥操主从跟随的立即下发副作用（_master_follow_payload
  留在 server：它要调 motion，但读写默认仍走本模块的锁与状态）。
- /run 的三态合并（saved → 摘键 → explicit → update）入口也读本模块的快照与
  摘键规则（saved_cadence_keys_to_drop）：显式请求值永远赢，null/"" 视同未发。

迁移来源（server.py 2026-08 拆分盘点，符号 → 本模块，历史名全部原样保留，
tests 的隔离补丁请改指 settings_store.<符号>）：
- SETTINGS_PATH / SETTINGS_LOCK / SETTINGS_KEYS → 同名常量与锁；
- RUN_MODES / EXECUTION_SCHEMES / RUN_MODE_DEFAULT → 同名常量（settings 保存侧
  校验与 /run 请求侧校验共用一份，run_request.py 经 import 复用，避免两处漂移）；
- _load_settings / _settings / _settings_snapshot / _sanitize_settings /
  _write_settings / _post_settings → 同名函数与模块状态（函数体逐字平移）；
- watcher_registry.CADENCE_FAMILIES / watcher_registry.saved_cadence_keys_to_drop
  → 同名常量与函数（「保存的间隔默认何时被显式旧 Hz 键摘掉」是 settings 域的
  规则，随本模块下沉；watcher_registry 不再持有）。

依赖纪律：仅依赖 stdlib + 同级 json_store（原子读写）/ asr_bridge（URL 与
FunASR 参数清洗）/ watcher_registry（watcher 枚举校验）/ vla_registry
（vla_backend 白名单校验）/ motion_judge（无运动判定时长带单一源，纯逻辑
叶子模块）；严禁 import server（循环依赖禁令）。运行态对
task/锁的唯一外部可见约束是 SETTINGS_LOCK 保护下的
_settings 读写，与本模块迁入前在 server 内的语义完全一致。
"""

from __future__ import annotations

import math
import os
import threading

import asr_bridge
from data_sources.data_root import data_path
import data_sources.json_store as json_store
import motion_judge
from output_language import DEFAULT_OUTPUT_LOCALE, SUPPORTED_OUTPUT_LOCALES, validate_output_locale
import param_registry
from data_sources.vla_registry import vla_backends as _vla_backends
from watcher_registry import (
    WATCHER_BACKENDS,
    WATCHER_SCHEMES,
    WATCHER_STATE_VOCAB,
    WATCHER_TYPES,
    normalize_initial_frame,
    migrate_wallbrain_scheme,
    validate_link_prompt_profile,
)

# Run modes: which half of the cerebellum actually launches. "joint" is the full
# cerebellum task (VLA loop + watcher); "vla" runs ONLY the VLA loop (no judging,
# VLA-effect testing); "watcher" runs ONLY the VLM watcher against the live scene
# (no motion, judging/memory/mail-link testing). Default keeps every historical caller
# (the brain's robot_run_task included) on joint.
RUN_MODES = ("joint", "vla", "watcher")
# 运动执行方案（execution_scheme）：model = 动作模型驱动机械臂（VLA 链路照旧）；
# manual = 人工遥操——小脑不起运动环（必须 run_mode=watcher），run 启动时同步
# 拉起厂商遥操任务（teleoperation，vendor task_type 1），操作员经主臂/摇操器
# 直接操作机械臂，平台仅观测 / 录制 / 判定；run 收尾统一 STOP 遥操任务。
# observe = Watcher/Monitor only: no VLA, teleoperation, or return-home.
EXECUTION_SCHEMES = ("model", "manual", "observe")
RUN_MODE_DEFAULT = "joint"

# Persistent defaults shared by the WebUI and brain callers. The file is placed on the
# existing replay volume so it survives container rebuilds/restarts. Secrets and per-run
# instruction/task text are deliberately excluded.
SETTINGS_PATH = os.environ.get(
    "CEREBELLUM_SETTINGS_PATH", data_path("cerebellum_settings.json")
)
SETTINGS_LOCK = threading.RLock()
# 平台持久默认白名单（批次二派生切换）：手写字面量退役，唯一事实源 =
# param_registry 里 settings=True 的键集。注册表每行的 note 就是键语义文档；
# 新参数只注册一处，SETTINGS_KEYS / /params / 卡片 groups 三处同步生成。
# 纪律不变：_sanitize_settings 仍按消费侧逐键清洗（测试冻结两边对齐）。
SETTINGS_KEYS = param_registry.settings_keys()
#: 可存为平台默认的**机密键**（2026-10-26）：只进下面这份 0600 机密侧文件，
#: 绝不进对外的 settings 快照/回执/卡片/日志；读面只回 set + 尾号。
#: 2026-10-27 增列 llm_api_key（用户定调「平台基座模型也要能填 api key」）——
#: 它原来只随 /cards/suggest-title 请求传输、不落盘；现在可存成平台默认，纪律
#: 与另两个密钥完全一致：只进机密侧文件、读面只回 set+尾号、永不导出。
SETTINGS_SECRET_KEYS = ("vlm_api_key", "monitor_vlm_api_key", "llm_api_key")
SETTINGS_SECRETS_PATH = os.environ.get(
    "CEREBELLUM_SETTINGS_SECRETS_PATH", data_path("cerebellum_settings_secrets.json")
)
SECRETS_LOCK = SETTINGS_LOCK
# Legacy Hz settings keys never enter _settings: _load_settings converts them
# once at startup and _sanitize_settings already writes only interval keys.


def _load_settings():
    # 读原语平移 json_store.read_dict：缺文件/坏 JSON/顶层非 dict 一律归 None
    # 落到 {}，与旧 try/except + isinstance 双分支的返回值完全等价。
    value = json_store.read_dict(SETTINGS_PATH)
    if value is None:
        return {}
    if "output_locale" in value and value["output_locale"] not in SUPPORTED_OUTPUT_LOCALES:
        value["output_locale"] = DEFAULT_OUTPUT_LOCALE
    # 双扳机自动接管已整链移除（2026-08 死链清理）。旧部署的 settings.json 里
    # 可能还残留 quick_takeover=true：这里直接 pop 掉，防止它作为 UI 已看不见
    # 的幽灵键混进快照或被写回磁盘。
    value.pop("quick_takeover", None)
    # run_mode 字段已下线（链路档位由 execution_scheme 在 /run 时派生）。旧部署
    # 的 settings.json 可能还保存着 run_mode=joint/vla/watcher——不在加载处剥除
    # 的话，每次保存都会原样又把它写回磁盘、出现在设置响应里。
    value.pop("run_mode", None)
    if value.get("watcher_scheme") == "retriever_pipeline":
        value.pop("watcher_scheme")
    migrate_wallbrain_scheme(value)
    value.pop("watcher_params", None)
    # brain_url/brain_id 从平台默认迁出：回邮目标由调用方（大脑）在每次 /run
    # 中自动附带。清掉旧版本落盘的幽灵值，避免它们继续出现在设置响应或被误合并。
    value.pop("brain_url", None)
    value.pop("brain_id", None)
    # 接管期间 AI 判定已整链移除（接管系相位恒只认人工判断）：旧 settings.json
    # 里可能落着 judge_during_takeover——剥掉幽灵值，SETTINGS_KEYS 已不含，
    # 不剥也不会被合并进 /run，但会随每次保存写回磁盘并出现在设置响应里。
    value.pop("judge_during_takeover", None)
    # 升级前 settings.json 里的旧 Hz 键一次性迁移到「间隔（秒）」：合法值换算，
    # 非法/空值丢弃，旧键一律移除——否则它会作为新 UI 看不见的幽灵默认，永久
    # 混进每个未显式带间隔的 /run。
    for legacy, modern, band in (
        ("judge_hz", "judge_interval_s", (0.1, 10.0)),
    ):
        if legacy not in value:
            continue
        if modern not in value and value[legacy] not in (None, ""):
            try:
                hz = float(value[legacy])
            except (TypeError, ValueError):
                hz = float("nan")
            if math.isfinite(hz) and band[0] <= hz <= band[1]:
                value[modern] = 1.0 / hz
        del value[legacy]
    # Guard V4/Shadow 已整链移除：四个 Guard 专属键（guard_uri/guard_confirm_n/
    # input_interval_s/input_hz）随之退役。旧 settings.json 里可能还落着它们——
    # 清掉幽灵值，避免继续出现在设置响应（SETTINGS_KEYS 已不含，本就不会再被
    # 合并进 /run）。
    for removed in ("guard_uri", "guard_confirm_n", "input_interval_s", "input_hz"):
        value.pop(removed, None)
    # home 基准 v6（关节度扁平表）在合入前被 v7 位姿球取代——旧 settings.json
    # 可能落着 home_judge_ref_joints：剥掉幽灵值，避免继续出现在设置响应
    # 或被写回磁盘（语义已整体换轨，无迁移价值）。
    value.pop("home_judge_ref_joints", None)
    return value


def _load_secrets():
    """读取机密侧默认（缺文件/坏 JSON → {}）。"""
    value = json_store.read_dict(SETTINGS_SECRETS_PATH)
    if not isinstance(value, dict):
        return {}
    return {key: str(value[key]) for key in SETTINGS_SECRET_KEYS
            if isinstance(value.get(key), str) and value[key].strip()}


def _write_secrets(values):
    """原子写机密侧文件并收紧到 0600（同目录 tmp + os.replace，保留 json_store 语义）。"""
    os.makedirs(os.path.dirname(SETTINGS_SECRETS_PATH) or ".", exist_ok=True)
    json_store.write_json(SETTINGS_SECRETS_PATH, dict(values), fsync=True)
    try:
        os.chmod(SETTINGS_SECRETS_PATH, 0o600)
    except OSError:  # noqa: BLE001 - 非 POSIX/权限受限时尽力而为
        pass


_settings = _load_settings()
_settings_secrets = _load_secrets()
# 启动时就把机密侧并进合并视图（2026-10-27 修）：以前只有 _post_settings 保存
# 那一刻才合并，于是**平台重启后密钥虽然还在文件里，合并视图却空了**——
# /run 发车链路拿不到平台默认密钥（重启一次就静默回到 401→watcher_unhealthy），
# 对外读面也误报「未设置」。这里启动即合并，与保存后的内存状态严格同构。
_settings.update(_settings_secrets)
_settings_revision = 0


def _settings_snapshot():
    with SETTINGS_LOCK:
        # 机密键与普通默认同构进快照（/run 合并要用），但**只在进程内**——
        # 对外回执由 _post_settings 与各读面负责剔除/打码
        # （对外一律走 _settings_public_snapshot）。
        return {key: value for key, value in _settings.items() if key in SETTINGS_KEYS}


def camera_preview_fps() -> int:
    """Read the current WebRTC preview rate without copying all settings."""
    with SETTINGS_LOCK:
        value = _settings.get("camera_preview_fps")
    low, high = param_registry.CAMERA_PREVIEW_FPS_RANGE
    if type(value) is int and low <= value <= high:
        return value
    return param_registry.DEFAULT_CAMERA_PREVIEW_FPS


def _settings_public_snapshot():
    """对外回执用：机密键只留「已设置」标记，永不回明文。

    密钥的存在性以**机密侧视图**为准（`_settings_secrets`）：合并视图
    `_settings` 只是启动/保存时刻的缓存，直接问它会被缓存时序骗。
    """
    with SETTINGS_LOCK:
        out = {key: _settings[key] for key in SETTINGS_KEYS
               if key in _settings and key not in SETTINGS_SECRET_KEYS}
        for key in SETTINGS_SECRET_KEYS:
            value = str(_settings_secrets.get(key) or "")
            out[key + "_set"] = bool(value)
            out[key + "_tail"] = (f"***{value[-4:]}" if len(value) >= 8 else None)
        return out


def settings_revision() -> int:
    with SETTINGS_LOCK:
        return _settings_revision


def _sanitize_trajectory_overlay(value):
    """画面轨迹标定（显示偏好，非运行参数）的清洗：手眼 4×4 行主序矩阵
    （camera_from_neutral：机械臂基座系末端点 → face 相机系）+ face 相机内参
    + 标定时间/备注。缺任一项整块拒单——半成品标定上线会在画面上画出错位
    轨迹，比「未标定」更糟。"""
    if not isinstance(value, dict):
        raise ValueError("trajectory_overlay 必须是一个对象（null = 清除标定）")
    transform = value.get("camera_from_neutral")
    if not (isinstance(transform, list) and len(transform) == 16):
        raise ValueError(
            "trajectory_overlay.camera_from_neutral 必须是 16 元素数组"
            "（行主序 4×4：基座系 → face 相机系）")
    try:
        matrix = [float(v) for v in transform]
    except (TypeError, ValueError):
        raise ValueError("trajectory_overlay.camera_from_neutral 必须是 16 个数字")
    if not all(math.isfinite(v) for v in matrix):
        raise ValueError("trajectory_overlay.camera_from_neutral 含非有限数字")
    intr = {}
    for name in ("fx", "fy"):
        try:
            v = float(value.get(name))
        except (TypeError, ValueError):
            raise ValueError(f"trajectory_overlay.{name} 必须是正数")
        if not math.isfinite(v) or v <= 0:
            raise ValueError(f"trajectory_overlay.{name} 必须是正数")
        intr[name] = v
    for name in ("cx", "cy"):
        try:
            v = float(value.get(name))
        except (TypeError, ValueError):
            raise ValueError(f"trajectory_overlay.{name} 必须是数字")
        if not math.isfinite(v):
            raise ValueError(f"trajectory_overlay.{name} 必须是数字")
        intr[name] = v
    for name in ("width", "height"):
        try:
            v = int(value.get(name))
        except (TypeError, ValueError):
            raise ValueError(f"trajectory_overlay.{name} 必须是整数像素")
        if not 16 <= v <= 8192:
            raise ValueError(f"trajectory_overlay.{name} 需在 [16, 8192] 像素")
        intr[name] = v
    return {
        "camera_from_neutral": matrix,
        **intr,
        "calibrated_at": str(value.get("calibrated_at") or "")[:48] or None,
        "note": str(value.get("note") or "")[:200] or None,
    }


def display_settings():
    """回放显示偏好透出（仅 GET /settings 展示层读取）：画面轨迹标定。
    刻意不进 _settings_snapshot——它不是运行参数，不能随 settings 合并进
    /run（run.json/卡片导出都没有它的位置）。"""
    with SETTINGS_LOCK:
        overlay = _settings.get("trajectory_overlay")
        return ({"trajectory_overlay": overlay}
                if isinstance(overlay, dict) else {})


def _normalize_asr_url_setting(raw):
    """Normalize an instance root, demo URL, or typed-v1 websocket URL."""
    trimmed = raw.strip()[:2048]
    if not trimmed:
        return ""
    normalized = asr_bridge.normalize_instance_url(trimmed)
    if not normalized:
        raise ValueError(
            "asr_url 不是合法 FunASRNano 实例地址：请填写实例根、Demo 或 /v1/ws 地址"
        )
    return normalized


def _is_valid_upload_prefix(prefix):
    """OSS 对象 key 前缀的输入卫生：[A-Za-z0-9._-] 段以单 / 分隔、≤100 字符，
    无空段、无 ..、无纯点段。它守卫的是「用户在设置页敲出的目录」而非安全
    边界——桶与凭证在上传配置侧，这里只挡对象 key 的无意义/高危形态。"""
    if len(prefix) > 100 or "//" in prefix or ".." in prefix:
        return False
    segments = prefix.split("/")
    for segment in segments:
        if not segment or set(segment) <= {"."}:
            return False
        for char in segment:
            if not (char.isascii()
                    and (char.isalnum() or char in "._-")):
                return False
    return True


def normalize_home_duration(value):
    """Normalize the optional trajectory duration used by settings and /run."""
    if value in (None, ""):
        return None
    try:
        duration = float(value) if not isinstance(value, bool) else float("nan")
    except (TypeError, ValueError, OverflowError):
        duration = float("nan")
    if not math.isfinite(duration) or not 1.0 <= duration <= 4.0:
        raise ValueError("home_duration_s must be in [1.0, 4.0] seconds")
    return round(duration, 1)


def _sanitize_settings(body):
    """Validate only safe, non-secret persistent run defaults."""
    if not isinstance(body, dict):
        raise ValueError("settings must be a JSON object")
    body = dict(body)
    migrate_wallbrain_scheme(body)
    out = {}
    if body.get("output_locale") not in (None, ""):
        out["output_locale"] = validate_output_locale(body["output_locale"])
    if body.get("link_prompt_profile") not in (None, ""):
        out["link_prompt_profile"] = validate_link_prompt_profile(body["link_prompt_profile"])
    if "cycles" in body and body["cycles"] is not None:
        cycles = int(body["cycles"])
        if not 1 <= cycles <= 2000:
            raise ValueError("cycles must be in [1, 2000]")
        out["cycles"] = cycles
    if "vla_backend" in body and body["vla_backend"] is not None:
        backend = str(body["vla_backend"]).strip().lower()
        if backend not in _vla_backends()["by_id"]:
            raise ValueError("unknown vla_backend: " + backend)
        out["vla_backend"] = backend
    if "vla_timeout_s" in body and body["vla_timeout_s"] not in (None, ""):
        try:
            vla_timeout_s = float(body["vla_timeout_s"])
        except (TypeError, ValueError):
            raise ValueError("vla_timeout_s must be a number in [1, 600] seconds")
        if not math.isfinite(vla_timeout_s) or not 1.0 <= vla_timeout_s <= 600.0:
            raise ValueError("vla_timeout_s must be in [1, 600] seconds")
        out["vla_timeout_s"] = round(vla_timeout_s, 1)
    # run_mode 字段下线:链路档位由 execution_scheme 派生(见 run_request),
    # 不再接受保存(旧 web 发来的 run_mode 静默丢弃,不报错——window.ls 残留
    # 老草稿不至于把「保存默认」打 400)。
    if "agent_tools" in body:
        import agent_tool_profiles
        # Old Harness-era selections are translated here.  DSH-only payloads
        # deliberately become None (the ordinary unprofiled MCP default)
        # instead of preserving System 2 tool names.
        out["agent_tools"] = agent_tool_profiles.normalize(body["agent_tools"])
    if "execution_scheme" in body and body["execution_scheme"] is not None:
        execution_scheme = str(body["execution_scheme"]).strip().lower()
        if execution_scheme not in EXECUTION_SCHEMES:
            raise ValueError("unknown execution_scheme: " + execution_scheme)
        out["execution_scheme"] = execution_scheme
    if "watcher_type" in body and body["watcher_type"] is not None:
        watcher_type = str(body["watcher_type"]).strip().lower()
        if watcher_type not in WATCHER_TYPES:
            raise ValueError("unknown watcher_type: " + watcher_type)
        out["watcher_type"] = watcher_type
    if "watcher_scheme" in body and body["watcher_scheme"] is not None:
        watcher_scheme = str(body["watcher_scheme"]).strip().lower()
        if watcher_scheme not in WATCHER_SCHEMES:
            raise ValueError("unknown watcher_scheme: " + watcher_scheme)
        out["watcher_scheme"] = watcher_scheme
    if "watcher_backend" in body and body["watcher_backend"] is not None:
        watcher_backend = str(body["watcher_backend"]).strip().lower()
        if watcher_backend not in WATCHER_BACKENDS:
            raise ValueError("unknown watcher_backend: " + watcher_backend)
        out["watcher_backend"] = watcher_backend
    if "watcher_states" in body and body["watcher_states"] is not None:
        states = body["watcher_states"]
        if (not isinstance(states, list) or not states
                or not all(isinstance(s, str) for s in states)):
            raise ValueError(
                "watcher_states 需为判定状态的非空数组（词表："
                + "/".join(WATCHER_STATE_VOCAB) + "）")
        bad_states = sorted(set(states) - set(WATCHER_STATE_VOCAB))
        if bad_states:
            raise ValueError(
                "watcher_states 含未知判定状态：" + "、".join(bad_states)
                + "；词表：" + "/".join(WATCHER_STATE_VOCAB))
        out["watcher_states"] = list(dict.fromkeys(states))
    # memory_vlm_* 已随进程内记忆车道退役删除（2026-10）：老客户端 POST 这两个
    # 键 = 静默丢弃（SETTINGS_KEYS 已不含它们）。
    # 长期记忆（2026-10 重设计）：两个独立开关（通讯/内置，可并存）+ 旧三档键
    # 兼容收下。新旧两组同一次保存里都出现 = 400（/run 合并层的优先序：显式
    # 新键 > 显式旧键 > 保存的新键 > 保存的旧键 > 缺省 bridge）。
    _has_new_long_keys = any(
        key in body and body[key] is not None
        for key in ("long_memory_bridge", "long_memory_builtin"))
    if "long_memory_mode" in body and body["long_memory_mode"] is not None:
        mode = str(body["long_memory_mode"]).strip().lower()
        if mode and mode not in ("bridge", "builtin", "off"):
            raise ValueError(
                "long_memory_mode 需为 bridge/builtin/off：bridge=大脑权威副本通讯，"
                "builtin=Monitor 定期压缩叙述，off=两者都关")
        if mode:
            if _has_new_long_keys:
                raise ValueError(
                    "long_memory_mode 与 long_memory_bridge/long_memory_builtin "
                    "不能同时保存（长期记忆新旧开关二选一）")
            out["long_memory_mode"] = mode
    if "long_memory_bridge" in body and body["long_memory_bridge"] is not None:
        out["long_memory_bridge"] = bool(body["long_memory_bridge"])
    if "long_memory_builtin" in body and body["long_memory_builtin"] is not None:
        out["long_memory_builtin"] = bool(body["long_memory_builtin"])
    # Monitor 方案平台默认（param_registry settings=True；前端 buildRunSettings
    # 发 monitor + monitor_params 信封）。曾与 2026-09-16 的 auto_upload 同款
    # 漏登：注册进了 SETTINGS_KEYS 却无清洗分支，保存静默 no-op、刷新即回关。
    # monitor 枚举与 /run 同词表；信封取值带校验在 /run 解析层（这里只挡
    # 形态与密钥走私——坏值不落盘成平台默认）。
    if "monitor" in body and body["monitor"] is not None:
        monitor = str(body["monitor"]).strip().lower()
        if monitor not in ("none", "mid_term"):
            raise ValueError(
                f"monitor 需为 none/mid_term（收到 {body['monitor']!r}）；"
                "mid_term = 独立监视进程的中期观察")
        out["monitor"] = monitor
    if "monitor_params" in body and body["monitor_params"] is not None:
        mp = body["monitor_params"]
        if not isinstance(mp, dict):
            raise ValueError("monitor_params 必须是 JSON 对象")
        if "vlm_api_key" in mp:
            raise ValueError(
                "monitor_params.vlm_api_key 不在此——监视模型密钥走顶层 "
                "monitor_vlm_api_key（不落 run.json/settings，随卡交付）")
        out["monitor_params"] = dict(mp)
    if "recording" in body and body["recording"] is not None:
        out["recording"] = bool(body["recording"])
    if body.get("recording_mode") is not None:
        from recording_profile import valid_recording_mode
        mode = body["recording_mode"]
        if not valid_recording_mode(mode):
            raise ValueError("recording_mode must be collection or log")
        out["recording_mode"] = mode
    # 自动上传（2026-09-16 建制时漏登清洗分支——注册进了 SETTINGS_KEYS 却在
    # 这里被静默丢弃，开关刷新即回关；补上才真正持久）。
    if "auto_upload" in body and body["auto_upload"] is not None:
        out["auto_upload"] = bool(body["auto_upload"])
    # 录制空窗口四类开关（2026-09，auto_upload 同款事故预防：注册即清洗）。
    for skip_key in ("record_skip_replay_adjust", "record_skip_reason_input",
                     "record_skip_pause", "record_skip_vla_wait"):
        if skip_key in body and body[skip_key] is not None:
            out[skip_key] = bool(body[skip_key])
    # 上传目标目录（OSS 对象 key 前缀的持久默认）：空串 = 清除（上传时回落
    # 部署上传配置的 prefix）。存储形态去首尾斜杠、段内 [A-Za-z0-9._-]、
    # 段间单 /；拒绝 .. 段与点段（对象 key 高危/无意义形态），末尾斜杠由
    # 上传侧（standard_bag_upload）补齐。
    if "upload_prefix" in body and body["upload_prefix"] is not None:
        prefix = str(body["upload_prefix"]).strip().strip("/")
        if not prefix:
            out["upload_prefix"] = ""
        elif not _is_valid_upload_prefix(prefix):
            raise ValueError(
                "upload_prefix 需为桶内目录前缀：字母/数字/._- 段以 / 分隔、"
                "≤100 字符，不含 .. / 空段 / 纯点段")
        else:
            out["upload_prefix"] = prefix
    if "home_on_stop" in body and body["home_on_stop"] is not None:
        out["home_on_stop"] = bool(body["home_on_stop"])
    if "home_on_stop_triggers" in body and body["home_on_stop_triggers"] is not None:
        triggers = body["home_on_stop_triggers"]
        if not isinstance(triggers, list):
            raise ValueError("home_on_stop_triggers 必须是数组")
        allowed = ("complete", "error", "terminate")
        normalized = []
        for trigger in triggers:
            if not isinstance(trigger, str) or trigger not in allowed:
                raise ValueError(
                    "home_on_stop_triggers 只能包含 complete、error、terminate")
            if trigger not in normalized:
                normalized.append(trigger)
        out["home_on_stop_triggers"] = normalized
    # 人工辅助判定（逐 run 开关提升为可保存的平台默认）：保存它对「大脑派发 /
    # 执行台不带键卡片」这类不发 human_assist 的发车入口三态合并铺底——此前
    # 非 settings 键，这类 run 恒落 false，表现为运行时人工判定操作台消失。
    if "human_assist" in body and body["human_assist"] is not None:
        out["human_assist"] = bool(body["human_assist"])
    # 失败转接管（逐 run 开关的平台默认）：与 human_assist 同款三态合并铺底。
    if "takeover_on_error" in body and body["takeover_on_error"] is not None:
        out["takeover_on_error"] = bool(body["takeover_on_error"])
    # 画面轨迹标定（显示偏好：回放里把末端轨迹投影到 face 画面所需的手眼
    # 矩阵 + 内参）。null = 清除（回到未标定态，回放开关禁用）。
    if "trajectory_overlay" in body:
        if body["trajectory_overlay"] is None:
            out["trajectory_overlay"] = None
        else:
            out["trajectory_overlay"] = _sanitize_trajectory_overlay(
                body["trajectory_overlay"])
    # quick_takeover（双扳机快速接管）已整链移除：不再接受该键，POST /settings
    # 带它会被静默忽略（不清洗入库、不落盘）；/run 带它则显式 400（见
    # run_request.REMOVED_RUN_FIELDS）。
    if "takeover_replay" in body and body["takeover_replay"] is not None:
        out["takeover_replay"] = bool(body["takeover_replay"])
    # 以遥操启动（模型 run 发车即接管）：与 takeover_replay 同款三态合并铺底。
    if "start_teleop" in body and body["start_teleop"] is not None:
        out["start_teleop"] = bool(body["start_teleop"])
    for reason_key in ("takeover_reason_required", "error_reason_required",
                       "complete_reason_required", "correction_reason_required",
                       "takeover_judge_equivalent"):
        if reason_key in body and body[reason_key] is not None:
            out[reason_key] = bool(body[reason_key])
    # 接管等效目标（complete/mistake/error 词表，校验以 run_request 为准——
    # 这里只把守「非合法词不入库」）。
    _equiv = body.get("takeover_judge_equivalent_state")
    if _equiv is not None:
        _equiv = str(_equiv).strip().lower()
        if _equiv in ("complete", "mistake", "error"):
            out["takeover_judge_equivalent_state"] = _equiv
    # 弹窗展示 / 语音交互偏好键（纯 WebUI 偏好：布尔化托管，服务端不消费）：
    # 人工判定弹窗的吐司 / 自动识别 / 自动发送三键（judge_*，只影响人工
    # Watcher 操作），与接管弹窗的解耦三键（takeover_dialog_* /
    # takeover_voice_*，takeoverPrefs）。takeover_reason_toast /
    # takeover_reason_auto_send 是并入 judge 组时代的历史键，继续清洗兼容。
    for name in ("judge_dialog_toast", "judge_voice_auto_begin",
                 "judge_voice_auto_send",
                 "takeover_dialog_toast", "takeover_voice_auto_begin",
                 "takeover_voice_auto_send",
                 "takeover_reason_toast", "takeover_reason_auto_send"):
        if name in body and body[name] is not None:
            out[name] = bool(body[name])
    if "takeover_replay_speed_ratio" in body and body["takeover_replay_speed_ratio"] not in (None, ""):
        try:
            speed_ratio = float(body["takeover_replay_speed_ratio"])
        except (TypeError, ValueError):
            raise ValueError("takeover_replay_speed_ratio must be a number in [0.2, 8.0]")
        if not math.isfinite(speed_ratio) or not 0.2 <= speed_ratio <= 8.0:
            raise ValueError("takeover_replay_speed_ratio must be in [0.2, 8.0]")
        out["takeover_replay_speed_ratio"] = round(speed_ratio, 1)
    home_duration_s = normalize_home_duration(body.get("home_duration_s"))
    if home_duration_s is not None:
        out["home_duration_s"] = home_duration_s
    # 归位判断（数采/调试快线）：与 human_assist 同款三态合并铺底。
    if "home_judge" in body and body["home_judge"] is not None:
        out["home_judge"] = bool(body["home_judge"])
    # 关节归零自动标定（2026-09）：平台行为开关，只在归零现场读现行值
    # （不随 run 发车快照）——settings 层落盘即生效。
    if "home_judge_auto_calibrate" in body and body["home_judge_auto_calibrate"] is not None:
        out["home_judge_auto_calibrate"] = bool(body["home_judge_auto_calibrate"])
    if "home_judge_tolerance_deg" in body and body["home_judge_tolerance_deg"] not in (None, ""):
        tol = float(body["home_judge_tolerance_deg"])
        if not math.isfinite(tol) or not 0.5 <= tol <= 45.0:
            raise ValueError("home_judge_tolerance_deg must be in [0.5, 45.0] degrees")
        out["home_judge_tolerance_deg"] = round(tol, 1)
    # 标定的 home 球心（位姿 v7：米扁平表 双臂末端 xyz，恒 6 元）。显式 null
    # 清除（回到按关节编码器零位判定）——/home-judge/calibrate 端点直接写仓，
    # 同一口径也在 /settings 收，保证 API 用户可推。
    if "home_judge_ref_pos" in body:
        raw_ref = body["home_judge_ref_pos"]
        if raw_ref is None:
            out["home_judge_ref_pos"] = None
        else:
            if not isinstance(raw_ref, (list, tuple)) or len(raw_ref) != 6:
                raise ValueError(
                    "home_judge_ref_pos must be an array of exactly 6 values (meters, left+right end xyz)")
            ref_m = [float(v) for v in raw_ref]
            if any(not math.isfinite(v) for v in ref_m) \
                    or any(abs(v) > 3.0 for v in ref_m):
                raise ValueError(
                    "home_judge_ref_pos values must be finite meters within ±3.0")
            out["home_judge_ref_pos"] = [round(v, 4) for v in ref_m]
    # home 球半径（米；仅位姿模式生效——标定存在时关节容差不进判定）。
    if "home_judge_pos_tol_m" in body and body["home_judge_pos_tol_m"] not in (None, ""):
        pos_tol = float(body["home_judge_pos_tol_m"])
        if not math.isfinite(pos_tol) or not 0.005 <= pos_tol <= 0.5:
            raise ValueError("home_judge_pos_tol_m must be in [0.005, 0.5] meters")
        # 0.1mm 粒度：默认半径 6.66cm（=0.0666m）需要第 4 位小数，mm 取整会改成 6.7cm。
        out["home_judge_pos_tol_m"] = round(pos_tol, 4)
    # 归位停留判定时长（秒，2026-09 建制旋钮——归位判断自己的判断逻辑）。
    if "home_judge_settle_s" in body and body["home_judge_settle_s"] not in (None, ""):
        settle_s = float(body["home_judge_settle_s"])
        if not math.isfinite(settle_s) or not 0.2 <= settle_s <= 10.0:
            raise ValueError("home_judge_settle_s must be in [0.2, 10.0] seconds")
        out["home_judge_settle_s"] = round(settle_s, 2)
    # 无运动判失败（2026-10 建制）：规则方案的失败判定规则——与 home_judge
    # 同款三态合并铺底；非规则方案的真值由 /run 合并层静默丢弃（平台默认
    # 不挡发车）。
    if "motion_judge" in body and body["motion_judge"] is not None:
        out["motion_judge"] = bool(body["motion_judge"])
    if "motion_judge_timeout_s" in body and body["motion_judge_timeout_s"] not in (None, ""):
        motion_timeout = float(body["motion_judge_timeout_s"])
        # 判定时长带单一源 = motion_judge.TIMEOUT_BAND_S（与 /run 侧 run_request
        # 同一份常量，两处不再各自写字面量漂移）。
        lo, hi = motion_judge.TIMEOUT_BAND_S
        if not math.isfinite(motion_timeout) or not lo <= motion_timeout <= hi:
            raise ValueError(f"motion_judge_timeout_s must be in [{lo}, {hi}] seconds")
        out["motion_judge_timeout_s"] = round(motion_timeout, 2)
    if "memory" in body and body["memory"] is not None:
        out["memory"] = bool(body["memory"])
    for name in ("mid_lane", "long_lane"):
        if name in body and body[name] is not None:
            out[name] = bool(body[name])
    if "mid_term_s" in body and body["mid_term_s"] not in (None, ""):
        mid_term_s = float(body["mid_term_s"])
        if not math.isfinite(mid_term_s) or not 1.0 <= mid_term_s <= 300.0:
            raise ValueError("mid_term_s must be in [1, 300] seconds")
        out["mid_term_s"] = mid_term_s
    if "long_term_midterms" in body and body["long_term_midterms"] not in (None, ""):
        long_term_midterms = int(body["long_term_midterms"])
        if not 1 <= long_term_midterms <= 60:
            raise ValueError("long_term_midterms must be in [1, 60]")
        out["long_term_midterms"] = long_term_midterms
    # judge_frames（判定帧落盘）已整链移除：不再入库（解析 prompt 逐判落盘 +
    # 帧绑定恒开即可溯源；原图取证仅留 CEREBELLUM_JUDGE_FRAME_DUMP env）。
    # thinking_mid/thinking_long 已随进程内车道退役删除（2026-10）。
    for name in ("thinking", "thinking_judge", "enforce_stop",
                 "rtc", "master_follow"):
        if name in body and body[name] is not None:
            out[name] = bool(body[name])
    # 控制台行为：草稿是否实时跟随平台默认（2026-10-27）。默认开——Agent 改了
    # 平台设置，页面表单应当立刻同步；关掉就是「本机草稿优先」的老行为。
    if "settings_follow_live" in body and body["settings_follow_live"] is not None:
        out["settings_follow_live"] = bool(body["settings_follow_live"])
    # 消息通知（2026-10-27）：按类型可关 + 吐司皮肤。**注册即清洗**——这是
    # auto_upload/monitor/frame_ring_* 三次「漏登清洗分支 → 保存静默 no-op」
    # 事故之后立的规矩，新键不许重蹈。
    for flag in ("notify_mcp",):
        if flag in body and body[flag] is not None:
            out[flag] = bool(body[flag])
    if body.get("notify_style") not in (None, ""):
        style = str(body["notify_style"]).strip().lower()
        if style not in ("follow", "light", "dark"):
            raise ValueError("notify_style 需为 follow/light/dark"
                             "（follow=跟随平台主题，当前平台只有亮色）")
        out["notify_style"] = style
    # 判定首帧来源：三档枚举（旧布尔 true/false 继续接受并归一）。
    if body.get("judge_initial_frame") not in (None, ""):
        out["judge_initial_frame"] = normalize_initial_frame(body["judge_initial_frame"])
    if "camera_preview_fps" in body:
        fps = body["camera_preview_fps"]
        low, high = param_registry.CAMERA_PREVIEW_FPS_RANGE
        if type(fps) is not int or not low <= fps <= high:
            raise ValueError(f"camera_preview_fps must be an integer in [{low}, {high}]")
        out["camera_preview_fps"] = fps
    # 回看缓存（2026-10-27 补漏——auto_upload / monitor 同款事故的第三次复发：
    # frame_ring_* 三个键注册进了 SETTINGS_KEYS，却漏了这里的清洗分支，于是
    # POST /settings 静默 no-op、刷新即回默认，「加大缓存窗口」这类调参永远存
    # 不下去。容量/时长都是消费侧（h264_ring.configure / frame_ring.configure）
    # 的硬边界，这里前移到落盘口就挡掉荒唐值：
    #   * 窗口带宽 = h264_ring 的 [30s, 3600s]（消费侧同带，钳位不再是唯一防线）；
    #   * 字节上限带 = [64, 8192] MB（与 get_h264_ring 的 env 钳位同带，1G 默认）；
    #   * hz 只影响没有 H.264 时的 JPEG 回退池采样节拍，带宽 0.2~30。
    for key, low, high in (("frame_ring_window_s", 30.0, 3600.0),
                           ("frame_ring_max_mb", 64.0, 8192.0),
                           ("frame_ring_hz", 0.2, 30.0)):
        raw = body.get(key)
        if raw in (None, ""):
            continue
        try:
            parsed = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number in [{low}, {high}]")
        if not math.isfinite(parsed) or not low <= parsed <= high:
            raise ValueError(f"{key} must be in [{low}, {high}]")
        out[key] = round(parsed, 2)
    # 时间统一走"间隔（秒）"。旧 Hz 键换算后落同一规范键——跨版本 UI/调用都看得见。
    if "judge_interval_s" in body and body["judge_interval_s"] not in (None, ""):
        iv = float(body["judge_interval_s"])
        if not math.isfinite(iv) or not 0.1 <= iv <= 10.0:
            raise ValueError("judge_interval_s must be in [0.1, 10] seconds")
        out["judge_interval_s"] = iv
    elif "judge_hz" in body and body["judge_hz"] not in (None, ""):
        hz = float(body["judge_hz"])
        if not math.isfinite(hz) or not 0.1 <= hz <= 10.0:
            raise ValueError("judge_hz must be in [0.1, 10]")
        out["judge_interval_s"] = 1.0 / hz
    # 连判/投票确认：分方案成建制（用户定调）——confirm_n 是兼容兜底键
    # （所有头未填方案键时回落），human_confirm_n 管人工/人工辅助连击，
    # Link 滑窗「最近窗判内触发 n 次」。
    # （Guard 已整链移除：guard_confirm_n/input_interval_s/input_hz/guard_uri
    # 不再入库；旧文件里的幽灵值由启动加载链清扫。）
    for key, lo, hi in (("confirm_n", 1, 10),
                        ("human_confirm_n", 1, 10),
                        ("link_confirm_n", 1, 10),
                        ("link_confirm_window", 1, 20)):
        if body.get(key) not in (None, ""):
            raw = body[key]
            try:
                parsed = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be an integer in [{lo}, {hi}]")
            if isinstance(raw, bool) or (isinstance(raw, float) and raw != parsed) \
                    or not lo <= parsed <= hi:
                raise ValueError(f"{key} must be an integer in [{lo}, {hi}]")
            out[key] = parsed
    # §4.2 纠错（Link 专属）：布尔开关 + 三档整数带。
    if body.get("correction") is not None:
        out["correction"] = bool(body["correction"])
    for key, band in (("mistake_confirm_n", (1, 5)),
                      ("correction_cycles", (1, 30)),
                      ("max_corrections_per_step", (1, 10))):
        if body.get(key) not in (None, ""):
            raw = body[key]
            try:
                parsed = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be an integer in [{band[0]}, {band[1]}]")
            if isinstance(raw, bool) or (isinstance(raw, float) and raw != parsed) \
                    or not band[0] <= parsed <= band[1]:
                raise ValueError(f"{key} must be an integer in [{band[0]}, {band[1]}]")
            out[key] = parsed
    for name in ("vlm_source", "monitor_vlm_source"):
        if body.get(name) not in (None, ""):
            if body[name] not in ("brain", "independent"):
                raise ValueError(f"{name} 需为 brain 或 independent")
            out[name] = body[name]
    for name in ("vlm_base_url", "vlm_model", "llm_base_url", "llm_model",
                 "monitor_vlm_base_url", "monitor_vlm_model"):
        if name in body and body[name] is not None:
            out[name] = str(body[name]).strip()[:2048]
    # 判定/监视模型密钥（2026-10-26）：允许存成平台默认（否则 MCP 自主发车每次
    # 都得在 overrides 里传密钥——现场实测缺密钥时 link 判定连续 401 →
    # watcher_unhealthy → 第 18 拍安全停）。纪律：
    #   * 只进**机密侧**文件（CEREBELLUM_SETTINGS_SECRETS_PATH，权限 0600），
    #     不进对外设置快照/卡片/回执；读面只回 set + 尾号；
    #   * 显式 null/"" 视同未发（三态合并），要清除用 "" 也在下一行单独处理；
    #   * 值做基本形态校验（长度、无空白），避免把整段 JSON 误贴进来。
    if body.get("clear_secrets") is True:
        out["clear_secrets"] = True
    for secret_name in ("vlm_api_key", "monitor_vlm_api_key", "llm_api_key"):
        if secret_name not in body:
            continue
        raw = body[secret_name]
        if raw in (None, ""):
            continue
        text = str(raw).strip()
        if len(text) < 8 or len(text) > 4096 or any(ch.isspace() for ch in text):
            raise ValueError(
                f"{secret_name} 形态不合法（应为 8~4096 个无空白的密钥字符）")
        out[secret_name] = text  # 由 _post_settings 转存机密侧文件
    # ASR 语音识别持久默认（系统设置，§4.2）：地址服务端侧按 asr.ts normalizeAsrUrl
    # 同一规则再洗一遍（不落坏地址成平台默认）；enabled/streaming 纯 WebUI 偏好键，
    # 直接布尔化托管。
    if "asr_url" in body and body["asr_url"] is not None:
        out["asr_url"] = _normalize_asr_url_setting(str(body["asr_url"]))
    if "asr_enabled" in body and body["asr_enabled"] is not None:
        out["asr_enabled"] = bool(body["asr_enabled"])
    if "asr_recognize" in body and body["asr_recognize"] is not None:
        out["asr_recognize"] = bool(body["asr_recognize"])
    if "asr_streaming" in body and body["asr_streaming"] is not None:
        out["asr_streaming"] = bool(body["asr_streaming"])
    # FunASRNano typed-v1 会话参数。只复制本次显式提交的键，未发字段继续保持
    # settings 三态合并语义；normalize_asr_config 负责枚举和数值带校验。
    provided_asr_config = {
        key: body[key]
        for key in asr_bridge.ASR_CONFIG_KEYS
        if key in body and body[key] is not None and body[key] != ""
    }
    if provided_asr_config:
        try:
            normalized_asr_config = asr_bridge.normalize_asr_config(
                provided_asr_config
            )
        except asr_bridge.AsrConfigError as exc:
            raise ValueError(str(exc)) from exc
        for key in provided_asr_config:
            out[key] = normalized_asr_config[key]
    # 语音自动收尾三参数：int×2（毫秒，带范围校验）+ float 阈值（钳到带内）。
    for key, band in (("asr_auto_stop_silence_ms", (300, 10000)),
                      ("asr_auto_stop_min_ms", (1000, 30000))):
        if body.get(key) not in (None, ""):
            raw = body[key]
            try:
                parsed = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be an integer in [{band[0]}, {band[1]}]")
            if isinstance(raw, bool) or (isinstance(raw, float) and raw != parsed) \
                    or not band[0] <= parsed <= band[1]:
                raise ValueError(f"{key} must be an integer in [{band[0]}, {band[1]}]")
            out[key] = parsed
    if "asr_auto_stop_rms_threshold" in body and body["asr_auto_stop_rms_threshold"] not in (None, ""):
        try:
            rms_threshold = float(body["asr_auto_stop_rms_threshold"])
        except (TypeError, ValueError):
            raise ValueError("asr_auto_stop_rms_threshold must be a number in [0.005, 0.5]")
        if not math.isfinite(rms_threshold) or not 0.005 <= rms_threshold <= 0.5:
            raise ValueError("asr_auto_stop_rms_threshold must be in [0.005, 0.5]")
        out["asr_auto_stop_rms_threshold"] = round(rms_threshold, 4)
    # 六个「登记了 settings=True、但清洗侧从来没有分支」的键（2026-10-27 由
    # 未知键兜底扫出来）：param_registry 声明它们可存平台默认，settings_ui 也
    # 确实读 saved.get(...)，但 _sanitize_settings 里没有任何分支把它们写进
    # out——于是保存永远 no-op，重启后读回的还是空。与 auto_upload /
    # monitor_* / frame_ring_* 同源事故的第 4 次复发。这里补上分支。
    for name in ("grounding_prompt", "mail_identity_addr", "mail_identity_name"):
        if name in body and body[name] not in (None, ""):
            text = str(body[name]).strip()
            if name == "grounding_prompt" and len(text) > 1000:
                raise ValueError("grounding_prompt 不能超过 1000 字")
            if name.startswith("mail_identity") and len(text) > 512:
                raise ValueError(f"{name} 不能超过 512 字")
            out[name] = text
    if "grounding_threshold" in body and body["grounding_threshold"] not in (None, ""):
        try:
            threshold = float(body["grounding_threshold"])
        except (TypeError, ValueError):
            raise ValueError("grounding_threshold must be a number in [0, 1]")
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError("grounding_threshold must be in [0, 1]")
        out["grounding_threshold"] = round(threshold, 4)
    for name in ("takeover_parallel_reason", "window_s"):
        if name in body and body[name] is not None:
            if name == "window_s":
                try:
                    window_s = float(body[name])
                except (TypeError, ValueError):
                    raise ValueError("window_s must be a number in [1, 300] seconds")
                if not math.isfinite(window_s) or not 1.0 <= window_s <= 300.0:
                    raise ValueError("window_s must be in [1, 300] seconds")
                out[name] = round(window_s, 1)
            else:
                out[name] = bool(body[name])
    remaining = _unconsumed_settings_keys(body, out)
    if remaining:
        raise ValueError(_unknown_settings_message(remaining))
    return out


#: 传了但**故意不落盘**的键：控制指令、退役字段、由调用方每次随 /run 附带的
#: 会话数据。它们出现在 body 里属于合法请求，不能算"未知键"。
_SETTINGS_TRANSIENT_KEYS = frozenset({
    "clear_secrets",   # 指令：清空机密侧文件，本身不入 _settings
    # 乐观并发游标：_post_settings 在 SETTINGS_LOCK 内先比较再落盘，本身不是
    # 持久设置。此前漏登记导致带 CAS 的请求被当成未知键拒绝，store 级 CAS
    # 形同虚设（agent-surface 预检查无法与真正落盘原子合并）。
    "expected_revision",
    "judge_hz",        # 旧字段：换算成 judge_interval_s，自身退役
    # 2026-10-27 之前退役、但大脑/旧前端仍可能在信封里带着发的键。
    # 它们的"静默丢弃"是**有意设计**（见 _load_settings 里的幽灵值清扫），
    # 不是漏写分支，所以不参与未知键判定。
    "brain_url",       # 回邮目标改由调用方每次 /run 自带
    "brain_id",
    "run_mode",        # 档位由 execution_scheme 派生
    "path_prefix",     # 旧上传前缀别名
})


def _removed_run_fields():
    """``run_request.REMOVED_RUN_FIELDS``：run_request 已明确「settings 静默忽略」。

    同一份清单在两处生效，避免这里再手抄一遍造成漂移。import 放在函数内是因为
    run_request 模块级 import 了 settings_store（避免模块循环）。
    """
    try:
        from run_request import REMOVED_RUN_FIELDS
        return frozenset(REMOVED_RUN_FIELDS)
    except Exception:  # noqa: BLE001 — 未知键判定是增强，取不到就退化成保守
        return frozenset()




#: 「键本身合法、但值可能被**有意**清洗掉不落盘」的键。它们参与未知键判定时
#: 一律放过——因为键确实有消费分支，只是这次的值没通过校验或按方案被跳过
#: （例：旧 watcher_params 信封不保存；非法词表值
#: 直接丢弃并保持旧值，这是三态合并的既定语义，不是漏写分支）。
#: 纪律：新增这类键必须在这里登记，否则会被兜底判成未知键——这是有意的摩擦，
#: 强迫每次「接受但不落盘」都被显式承认。
_SETTINGS_PASSTHROUGH_KEYS = frozenset({
    "watcher_params",
    "takeover_judge_equivalent_state",
})


def _unconsumed_settings_keys(body, out):
    """body 里传了、但清洗后既没进 out、也不是「已知瞬态键」的那些键。

    这是「静默失败」的兜底（2026-10-27）：``_sanitize_settings`` 逐键清洗，
    一个键若**没有任何分支消费**，旧行为是安静丢弃、调用方拿到 ok=true，
    Agent 以为改了配置其实什么都没发生（auto_upload / monitor_* /
    frame_ring_* 三次同类事故的共同形态）。这里把"接受但没落地"判错。

    判定刻意保守——宁可漏报，不可误伤：
      * 值 ∈ (None, "")=「本次不覆盖」（三态合并语义，全平台统一约定），放过；
      * 瞬态键（指令/退役字段）不算未知；
      * 其余只要「传了非空值却没能落进 out」就判错。
    注意判据落在值本身而不是维护一张可空键名单：后者会随 sanitize 增删分支
    而漂移，正是本兜底要防的那类漂移。
    """
    # 每次现算：_removed_run_fields() 依赖 run_request，而 run_request 模块级
    # import 本模块，模块加载期取不到（会静默退化成空集）。放在调用期就没有
    # 时序问题，代价只是一次 frozenset 拷贝。
    consumed = (set(out) | _SETTINGS_TRANSIENT_KEYS
                | _removed_run_fields()
                | _SETTINGS_PASSTHROUGH_KEYS)
    return sorted(str(key) for key, value in body.items()
                  if key not in consumed and value is not None and value != "")


def _unknown_settings_message(unknown):
    known = SETTINGS_KEYS | _SETTINGS_TRANSIENT_KEYS
    if not isinstance(known, (set, frozenset)):
        known = set(known)
    import difflib
    parts = []
    for key in unknown:
        close = difflib.get_close_matches(key, sorted(known), n=2, cutoff=0.6)
        parts.append(f"{key}（是不是 {' / '.join(close)}？）" if close else key)
    return ("未知的平台设置键：" + "、".join(parts)
            + "。这些键不会被保存——请从 GET /platform-settings 或 "
              "platform_read(sections=\"settings\") 里取合法键名。")


def _write_settings(values):
    os.makedirs(os.path.dirname(SETTINGS_PATH) or ".", exist_ok=True)
    # 原子写收敛到 json_store：序列化参数逐字一致，fsync=True 保住旧内联块
    # 的 flush+fsync 落盘强度。
    json_store.write_json(SETTINGS_PATH, values, fsync=True)


def _post_settings(req):
    """POST /settings 处理器：清洗入库 + 持久化。

    run_mode 字段已下线(无 manual↔watcher 配对拯救问题:档位由 execution_scheme
    在 /run 时派生),保存不再做任何跨键耦合校验。
    """
    global _settings_revision
    try:
        with SETTINGS_LOCK:
            expected = req.get("expected_revision") if isinstance(req, dict) else None
            if expected is not None:
                try:
                    if isinstance(expected, bool):
                        raise ValueError
                    if isinstance(expected, float) and not expected.is_integer():
                        raise ValueError
                    expected = int(expected)
                except (TypeError, ValueError):
                    return {"ok": False, "error": "expected_revision must be an integer",
                            "revision": _settings_revision}, 400
                if expected != _settings_revision:
                    return {"ok": False, "error": "settings revision conflict",
                            "revision": _settings_revision,
                            "settings": dict(_settings)}, 409
            candidate = dict(_settings)
            if req.get("reset"):
                candidate.clear()
            else:
                patch = _sanitize_settings(req)
                # 机密键（判定/监视模型密钥）单独落到机密侧文件，不进明文设置文件；
                # clear_secrets 是一次性控制键，取走后不落盘。
                secrets_patch = {key: patch.pop(key) for key in SETTINGS_SECRET_KEYS
                                 if key in patch}
                clear_secrets = bool(patch.pop("clear_secrets", False)
                                     or (isinstance(req, dict)
                                         and req.get("clear_secrets") is True))
                if clear_secrets:
                    secrets_patch.update({key: "" for key in SETTINGS_SECRET_KEYS})
                candidate.update(patch)
            # 监视模型成对纪律（与 /run 同款 XOR 门）：合并结果里的半对会把
            # 后续每次合并了平台默认的 /run 打成 400「需成对给」——毒在
            # 落盘前就拦（要清成对清，单清一边 = 半对）。
            if bool(str(candidate.get("monitor_vlm_base_url") or "").strip()) \
                    != bool(str(candidate.get("monitor_vlm_model") or "").strip()):
                return {"ok": False, "error": "monitor_vlm_base_url 与 "
                        "monitor_vlm_model 需成对给（与 /run 同款成对纪律；"
                        "半对落盘会毒化后续每次 /run）",
                        "revision": _settings_revision}, 400
            # 注意：candidate 里还带着上一轮的密钥（_settings 是合并视图），
            # 落明文前必须先剥掉，否则密钥会被写进明文 settings.json。
            candidate = {key: value for key, value in candidate.items()
                         if key not in SETTINGS_SECRET_KEYS}
            secrets_candidate = dict(_settings_secrets)
            for key, value in (locals().get("secrets_patch") or {}).items():
                if value:
                    secrets_candidate[key] = value
                else:
                    secrets_candidate.pop(key, None)
            _write_settings(candidate)
            _write_secrets(secrets_candidate)
            merged = {**candidate, **secrets_candidate}
            _settings.clear()
            _settings.update(merged)
            _settings_secrets.clear()
            _settings_secrets.update(secrets_candidate)
            _settings_revision += 1
            saved = {key: value for key, value in merged.items()
                     if key not in SETTINGS_SECRET_KEYS}
            for key in SETTINGS_SECRET_KEYS:
                value = merged.get(key) or ""
                saved[key + "_set"] = bool(value)
                saved[key + "_tail"] = (f"***{value[-4:]}" if len(value) >= 8 else None)
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}, 400
    except OSError as exc:
        return {"ok": False, "error": f"settings write failed: {exc}"}, 500
    return {"ok": True, "settings": saved, "revision": _settings_revision}, 200


# 顶层旧 Hz 键 ↔ 统一「间隔（秒）」键的节奏参数族（/run 校验 if/elif 的先后对）。
# （Guard 的 input_hz/input_interval_s 一族已随 Guard 整链移除。）
CADENCE_FAMILIES = (
    ("judge_hz", "judge_interval_s"),
)


def saved_cadence_keys_to_drop(req):
    """保存的平台默认会合并进每一个 /run（server do_POST）；显式请求值永远赢。
    /run 校验里统一间隔键排在旧 Hz 键前面（if/elif），所以「请求只带 judge_hz」
    时必须先把设置快照里的 judge_interval_s 摘掉，否则
    换算分支永远走不到，请求被静默改调 1/N 倍速。返回应从设置快照摘掉的统一键；
    None/"" 视同未发（与 /run 同一约定——按值判断，不看键存在与否）。"""
    drops = set()
    for legacy_key, modern_key in CADENCE_FAMILIES:
        if modern_key in req:
            continue
        if req.get(legacy_key) not in (None, ""):
            drops.add(modern_key)
    return drops
