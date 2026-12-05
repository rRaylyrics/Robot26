#!/usr/bin/env python3
"""设置与 UI 配置域（2026-09 从 server.py 平移）：

* /config 的读口 _config_payload（settings 水合 + ASR/判定 VLM 默认 + 卡片 LLM 覆盖）
* /ui-prefs 的读写：_sanitize_ui_pref(s) 清洗、_ui_prefs_snapshot 读、_post_ui_prefs 写
* _ui_config_payload：控制台首屏要的 UI 配置聚合
* _judge_interval_s_default：判定节奏默认值（settings 缺省时回落到 env）

函数体逐行未改；凡是要读 server 的模块级状态/工具/常量（UI_PREFS_PATH / _settings_snapshot /
_asr_url / _vla_backends …）一律经 _srv() 延迟取——server 会 import 本模块，模块级反向依赖
会成环；延迟取同时保住补丁语义（测试 patch server.UI_PREFS_PATH 继续生效）。"""

import json
import math
import os
import time

import data_sources.json_store as json_store
import param_registry
from watcher_registry import INITIAL_FRAME_DEFAULT, normalize_initial_frame

__all__ = [
    '_sanitize_ui_pref',
    '_sanitize_ui_prefs',
    '_ui_prefs_snapshot',
    '_post_ui_prefs',
    '_ui_config_payload',
    '_config_payload',
    '_judge_interval_s_default',
    '_vla_timeout_s_default',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _initial_frame_env_default():
    """VLM_WATCHER_JUDGE_INITIAL_FRAME → 首帧来源档位。

    旧布尔 env（1/0/true/false）继续接受并归一；未设/无法识别 = instruction
    （历史默认，也是工程上最有用的一档：每个子步开始时重锁参考帧）。
    """
    try:
        return normalize_initial_frame(
            os.environ.get("VLM_WATCHER_JUDGE_INITIAL_FRAME")) or INITIAL_FRAME_DEFAULT
    except ValueError:
        return INITIAL_FRAME_DEFAULT


def _sanitize_ui_pref(key, value):
    """单键清洗:类型/取值带直接取注册表声明(int/float 钳带)。非法(类型
    不符/非有限数/字符串超长)返回 None=丢弃。"""
    spec = param_registry.get_param(key)
    if spec is None:
        return None
    if spec.kind == "bool":
        return value if isinstance(value, bool) else None
    if spec.kind in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not (value == value) or value in (float("inf"), float("-inf")):
            return None
        num = round(value) if spec.kind == "int" else float(value)
        if spec.band:
            num = min(spec.band[1], max(spec.band[0], num))
        return num
    if isinstance(value, str):
        return value.strip()[:300]
    return None


def _sanitize_ui_prefs(req):
    """POST /ui-prefs 请求清洗:只接 {"prefs": {白名单键: 值}};键不在白名单
    /值非法一律丢弃(前向兼容,不 4xx 打扰操作员)。"""
    if not isinstance(req, dict) or not isinstance(req.get("prefs"), dict):
        raise ValueError("prefs 必须是对象")
    out = {}
    for key, value in req["prefs"].items():
        if key not in param_registry.UI_PREF_KEYS:
            continue
        cleaned = _sanitize_ui_pref(key, value)
        if cleaned is not None:
            out[key] = cleaned
    return out


def _ui_prefs_snapshot():
    with _srv().UI_PREFS_LOCK:
        return json_store.read_dict(_srv().UI_PREFS_PATH) or {
            "prefs": {}, "updated_at_unix_ms": 0}


def _post_ui_prefs(req):
    try:
        updates = _sanitize_ui_prefs(req)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400
    with _srv().UI_PREFS_LOCK:
        ledger = _ui_prefs_snapshot()
        ledger["prefs"].update(updates)
        ledger["updated_at_unix_ms"] = int(time.time() * 1000)
        try:
            json_store.write_json(_srv().UI_PREFS_PATH, ledger)
        except OSError as exc:
            return {"ok": False, "error": f"ui-prefs write failed: {exc}"}, 500
    return {"ok": True, **ledger}, 200


def _ui_config_payload():
    """一页集结:平台持久默认(settings)+ 浏览器任务提交草稿(plan_draft)+
    运行配置默认(config)+ 浏览器偏好影子(ui_prefs,纯 WebUI 偏好键的页面
    真值)。大脑/Agent 的「页面上现在是什么配置」单一读口;
    robot 实时位姿走 /state,运行回显走 /state 的 active_* 段。"""
    return {
        "ok": True,
        "settings": _srv()._settings_snapshot(),
        "plan_draft": _srv()._plan_draft_snapshot(),
        "config": _config_payload(),
        "ui_prefs": _ui_prefs_snapshot(),
    }


def _config_payload():
    """Resolved VLM picture-judge defaults (the UI shows them as /run placeholders). Mirrors
    watcher's own argparse chain; the api key is reported as a boolean, never its value.

    The per-lane thinking defaults resolve the same chain the watcher applies at launch:
    lane env flag, else the master VLM_WATCHER_THINKING. Reported resolved (never null)
    so the run form can prefill its three lane checkboxes directly. judge_hz_default
    follows the watcher's --judge-hz chain (VLM_WATCHER_JUDGE_HZ, else 0.4 Hz).
    enforce_stop_default follows the watcher's --enforce-stop chain
    (VLM_WATCHER_ENFORCE_STOP, default ON: a confirmed verdict early-stops the VLA;
    OFF = judge-only run to the cycle budget)."""
    # Reasoning is opt-in.  The UI's Off setting must remain genuinely off
    # unless an operator explicitly enables watcher thinking.
    master = bool(_srv()._env_flag("VLM_WATCHER_THINKING", False))

    def lane(var):
        flag = _srv()._env_flag(var)
        return master if flag is None else flag

    saved = _srv()._settings_snapshot()
    try:
        mid_term_s_default = float(saved.get("mid_term_s", os.environ.get("VLM_WATCHER_MID_TERM_S", "10")))
    except (TypeError, ValueError):
        mid_term_s_default = 10.0
    if not math.isfinite(mid_term_s_default):
        mid_term_s_default = 10.0
    mid_term_s_default = max(1.0, min(300.0, mid_term_s_default))
    try:
        long_term_midterms_default = int(saved.get("long_term_midterms", os.environ.get("VLM_WATCHER_LONG_TERM_MIDTERMS", "3")))
    except (TypeError, ValueError):
        long_term_midterms_default = 3
    long_term_midterms_default = max(1, min(60, long_term_midterms_default))
    judge_interval_default = _judge_interval_s_default()
    # A stale persisted ``settings.vla_backend`` must not resurrect a removed
    # endpoint in /config.  Resolve the saved selection against the current
    # registry first; an empty registry therefore advertises an empty default
    # and /run can return its actionable "未配置 VLA" error instead of the
    # historical phantom ``default-vla``.
    vla_registry = _srv()._vla_backends()
    saved_vla_backend = str(saved.get("vla_backend") or "").strip().lower()
    vla_default = _srv()._system0_vla_backend(
        requested=saved_vla_backend, registry=vla_registry, use_compatible_default=True)
    return {
        "vlm_base_url": _srv().VLM_BASE_URL_DEFAULT,
        "vlm_model": _srv().VLM_MODEL_DEFAULT,
        "vlm_api_key_set": _srv().VLM_API_KEY_SET,
        "thinking_default": master,
        "thinking_judge_default": lane("VLM_WATCHER_THINKING_JUDGE"),
        "judge_interval_s_default": judge_interval_default,
        "judge_hz_default": 1.0 / judge_interval_default,
        "enforce_stop_default": bool(_srv()._env_flag("VLM_WATCHER_ENFORCE_STOP", True)),
        # §4.2 纠错（Link）：watcher 的 --correction / mistake / episode 链默认。
        "correction_default": bool(_srv()._env_flag("VLM_WATCHER_CORRECTION", False)),
        "mistake_confirm_n_default": _srv()._env_int_default("VLM_WATCHER_MISTAKE_CONFIRM_N", 2),
        "correction_cycles_default": _srv()._env_int_default("VLM_WATCHER_CORRECTION_CYCLES", 5),
        "max_corrections_per_step_default": _srv()._env_int_default("VLM_WATCHER_MAX_CORRECTIONS_PER_STEP", 3),
        # 判定首帧来源默认（off | instruction | task）：watcher 的
        # --judge-initial-frame 链（VLM_WATCHER_JUDGE_INITIAL_FRAME；旧布尔值
        # 「1/true」= instruction，缺省也是 instruction）。
        "judge_initial_frame_default": _initial_frame_env_default(),
        # 接管期间 AI 判定已整链移除：接管就是接管——watcher 接管系相位恒
        # 抑制模型判定（只认人工判断），不再有 judge_during_takeover_default 链。
        # 判定帧落盘默认键（judge_frames_default）与用户开关一并移除：prompt 逐判
        # 落盘 + snap 帧绑定恒开即可溯源，原图取证仅留
        # CEREBELLUM_JUDGE_FRAME_DUMP env 后门。
        # SAM3 grounding 默认（空 prompt = 关）。仅 settings 持久化链，无 env 链。
        "grounding_prompt_default": str(saved.get("grounding_prompt") or ""),
        "grounding_threshold_default": _srv()._float_or(saved.get("grounding_threshold"), 0.5),
        # RTC 重叠推理默认（注册表条目未声明 rtc:true 时被忽略——run.json.rtc 记录
        # 实际生效值）。仅 settings 持久化链。
        "rtc_default": bool(saved.get("rtc", False)),
        # VLA 单拍推理硬超时默认：解析链与 motion_loop 的 --vla-timeout-s argparse
        # 完全一致（保存的平台默认 > CEREBELLUM_VLA_TIMEOUT_S → 内建 120；
        # compose 给容器注入的 env 默认是 3）。WebUI 据此预填超时输入框。
        "vla_timeout_s_default": _vla_timeout_s_default(saved),
        "mid_term_s_default": mid_term_s_default,
        "long_term_midterms_default": long_term_midterms_default,
        "watcher_backend_default": saved.get("watcher_backend", _srv().WATCHER_BACKEND_DEFAULT),
        "watcher_backend_options": list(_srv().WATCHER_BACKENDS),
        # Guard V4/Shadow 已整链移除（settings_store 会剥掉旧文件里的 guard_uri），
        # 该配置键随之退役：不再出现在 /config 里（WebUI 与测试均无消费方）。
        # 分方案确认次数的「判定头自带默认」（显式请求/保存键缺省时各头的生效值；
        # 前端据此展示占位，不写入表单——'' 语义保留）。human 头是 env 链
        # （VLM_WATCHER_HUMAN_CONFIRM_N）；Link 滑窗判定头 env 链。
        "human_confirm_n_default": _srv()._env_int_default("VLM_WATCHER_HUMAN_CONFIRM_N", 1),
        "link_confirm_n_default": _srv()._env_int_default("VLM_WATCHER_CONFIRM_N", 2),
        "link_confirm_window_default": _srv()._env_int_default("VLM_WATCHER_CONFIRM_WINDOW", 5),
        # FunASRNano 部署默认以规范化实例根水合新浏览器；本地/卡片值仍优先。
        "asr_url": _srv()._normalize_asr_url(_srv()._asr_url()) or "",
        # 主端口 TLS 状态（麦克风权限要求安全上下文）：证书在 = 控制台同端口就是
        # https，前端据此给出 https://<host>:<_srv().PORT> 的改访问提示；0 = 明文 HTTP。
        "https_port": _srv().PORT if _srv()._tls_available() else 0,
        "motion_backend": "cerebellum_robot",
        "motion_control_hz": 16,
        # Vendor RPC expands each 16 Hz model step into 10 substeps at 160 Hz,
        # keeping a 32-step chunk at roughly two seconds.
        "motion_command_hz": 160,
        "motion_action_steps": 32,
        "vla_default": vla_default,
        "recording_default": bool(_srv()._settings_snapshot().get("recording", False)),
        "vla_options": list(vla_registry.get("options") or []),
        "vla_compatible_ids": [option["id"] for option in _srv()._system0_vla_options()],
        "vla_compatibility": _srv()._system0_vla_compatibility(),
        "saved_settings": saved,
    }


def _vla_timeout_s_default(saved):
    """Same chain motion_loop's --vla-timeout-s argparse applies: 保存的平台默认
    （settings，显式覆盖）> CEREBELLUM_VLA_TIMEOUT_S env → 内建 120（compose 给
    容器注入的 env 默认是 3，自建主机可不注入走内建）。任一环为空/非数字/非正/
    非有限跳到下一环；结果夹进 /run 同一条 [1, 600] 带，/config 展示值即实际值。"""
    value = None
    raw_saved = (saved or {}).get("vla_timeout_s")
    if raw_saved not in (None, ""):
        try:
            value = float(raw_saved)
        except (TypeError, ValueError):
            value = None
    if value is None:
        try:
            value = float(os.environ.get("CEREBELLUM_VLA_TIMEOUT_S", ""))
        except (TypeError, ValueError):
            value = None
    if value is None or not math.isfinite(value) or value <= 0:
        value = 120.0
    return max(1.0, min(600.0, value))


def _judge_interval_s_default():
    """Same chain watcher argparse applies: --judge-interval-s (VLM_WATCHER_JUDGE_INTERVAL_S),
    else legacy --judge-hz (VLM_WATCHER_JUDGE_HZ ≈ 0.4 → 每 2.5 秒一次)。任一环为
    空串/非数字/非正/非有限都跳到下一环（compose 的 ${VAR:-} 空值无害，0/inf 不
    再炸除法）；结果夹进 /run 同一条 [0.1, 10] 带，与 watcher 自身的 dispatch
    clamp 对齐，保证 /config 展示值即实际值。"""
    for var in ("VLM_WATCHER_JUDGE_INTERVAL_S", "VLM_WATCHER_JUDGE_HZ"):
        try:
            value = float(os.environ.get(var, ""))
        except ValueError:
            continue
        if not (math.isfinite(value) and value > 0):
            continue
        interval = value if var.endswith("_INTERVAL_S") else 1.0 / value
        return max(0.1, min(10.0, interval))
    return 2.5
