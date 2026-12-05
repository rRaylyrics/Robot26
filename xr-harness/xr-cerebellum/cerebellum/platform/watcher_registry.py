# -*- coding: utf-8 -*-
"""Watcher registry — the SINGLE source of truth for every judge the platform
can launch (contract: docs/reference/WATCHER_CONTRACT.md).

One entry per judge implementation. The runner entrypoint, legacy wire mapping,
owned parameter names and capabilities all live here; server validation, argv
construction, /watcher-schemes and /config derive from this table, so adding a
new watcher form is ONE registry entry + one runner entrypoint.

Runner fields (2026-09 split): "runner" is the source identifier that the
source-lock tests resolve (a single module file, or a package directory), and
"runner_entrypoint" is the exact script the platform launches. Link and the
rules head share one watcher package (watcher/__main__.py = python3 -m watcher)
whose implementation is split by concern; the human head stays a single module.

Two legacy wire facets stay stable for brain/Agent callers:
  watcher_type    = "vlm" | "human" | "rules"   (WHO judges)
  watcher_backend = "kimi"                      (WHICH process runs the vlm head)
watcher_scheme is the registry id. "link"（模型判定）、"human"、"rules"（规则判定：不调模型、启用规则逐拍核对——
归位判完成投 complete 票、无运动判失败投 error 票）是列给 WebUI 的产品方案——
新增方案 = 一条注册表项。Guard V4 / Guard Shadow（guard_v4_watcher.py 桥接进程与
guard_v4/guard_shadow 两个引擎变体）已整链移除——watcher_backend 只剩 kimi，
guard_uri / guard_confirm_n / input_interval_s / input_hz 四个 Guard 参数随之一并
退役（/run 显式带键 → REMOVED_RUN_FIELDS 400，settings 静默忽略）。

This module is deliberately dependency-free (no grpc / motion protos) so the
registry and the request resolver are unit-testable outside the container.
"""
from __future__ import annotations

import json
import math
import os

# 判定状态词表：方案/预设可声明「可产出的判定状态」上限（ongoing 是恒定中间态，
# 不属于词表）。/run 的 watcher_states 在此上限内圈选本次启用哪些状态；未启用的
# 状态由判定头降级为 ongoing（Link 自动判定）或被服务端 400 拒绝（人工点击）。
WATCHER_STATE_VOCAB = ("complete", "mistake", "error")
LINK_PROMPT_PROFILES = ("evidence_review", "goal_check", "p12a_choice")
DEFAULT_LINK_PROMPT_PROFILE = LINK_PROMPT_PROFILES[0]


def migrate_wallbrain_scheme(settings):
    """Map the retired model scheme to the shared P12a prompt."""
    if str(settings.get("watcher_scheme") or "").strip().lower() == "wallbrain_choice":
        settings.update(watcher_scheme="link", link_prompt_profile="p12a_choice")


def is_link_p12a(settings):
    return ((getattr(settings, "watcher_scheme", None) or "link") == "link"
            and getattr(settings, "link_prompt_profile", None) == "p12a_choice")


def validate_link_prompt_profile(value):
    if value not in LINK_PROMPT_PROFILES:
        raise ValueError(f"link_prompt_profile 必须是 {', '.join(LINK_PROMPT_PROFILES)}")
    return value

WATCHER_REGISTRY = {
    "link": {
        "id": "link",
        "label": "模型判定",
        "description": "VLM 结合画面、任务记忆和 VLA 状态判断任务终态。",
        "mode": "automatic",
        "runner": "watcher",
        "runner_entrypoint": "watcher/__main__.py",
        # 泳道模型（2026-10 车道退役后）：只剩判定 lane——观察/压缩归独立
        # Monitor 进程（memory_lane.py 单机模式），不在判定泳道模型里。
        "lanes": {"judge": "builtin"},
        # 判定状态能力上限：Link 本方案支持全三态（预设层已取消，没有第二层
        # 收窄；运行期唯一的收窄来自 /run 的 watcher_states 圈选）。
        "supported_states": list(WATCHER_STATE_VOCAB),
        # The legacy wire value for this scheme: the judge process is the
        # resident Kimi VLM (watcher package)，entry fixes only watcher_type.
        "wire": {"watcher_type": "vlm"},
        "surface": "link-lanes",
        "verdicts": ["complete", "error"],
        "parameters": [
            "watcher_states",
            "judge_interval_s", "confirm_n", "mid_term_s",
            "link_prompt_profile", "wallbrain_timeout_s",
            "long_term_midterms", "thinking_judge",
            "enforce_stop",
            "vlm_base_url", "vlm_model", "vlm_api_key",
            # 长期记忆独立开关（2026-10 重设计：通讯/内置可多选；旧
            # long_memory_mode 三档键仍收，作旧载荷映射）。mid_term_s /
            # long_term_midterms 是 Monitor 旋钮的 legacy 喂源（老卡
            # watcher_params 提升链）；memory_vlm_* 已随车道退役删除。
            "long_memory_bridge", "long_memory_builtin", "long_memory_mode",
            # judge_frames（判定帧落盘开关）已整链移除：prompt 逐判落盘 + 帧绑定
            # 恒开即可溯源，原图取证仅保留 CEREBELLUM_JUDGE_FRAME_DUMP env。
            # 纠错（mistake 触发、K3 生成纠偏指令注入指令计划；contract §4.2）
            "correction", "mistake_confirm_n", "correction_cycles",
            "max_corrections_per_step",
        ],
        "capabilities": {
            "progress": False, "human_verdict": False, "memory": True, "early_stop": True,
        },
    },
    "human": {
        "id": "human",
        "label": "人工判定",
        "description": "人看画面并点击成功/失败；停机权开 = 点击软停任务，影子模式 = 只记录判定。",
        "mode": "manual",
        "runner": "human_watcher.py",
        "runner_entrypoint": "human_watcher.py",
        "lanes": {"judge": "builtin"},
        "wire": {"watcher_type": "human"},
        "surface": "human-judge",
        "supported_states": list(WATCHER_STATE_VOCAB),
        "verdicts": ["complete", "error"],
        # 连判确认（防误触）：连续 N 次同向点击才确认。
        "parameters": ["watcher_states", "confirm_n",
                       "long_memory_bridge", "long_memory_builtin",
                       "long_memory_mode"],
        "capabilities": {
            "progress": False, "human_verdict": True, "memory": False, "early_stop": True,
        },
    },
    # 规则判定（用户定调 2026-09：判定方式的第三档）：不调任何模型——watcher 包
    # 以 watcher_type=rules 复用同一判定管道，每个判定轮把「启用规则」的触发
    # 采样成本轮票（归位判断 home_judge：触发 = complete 票；无运动判失败
    # motion_judge（2026-10 建制）：双臂持续无运动达到判定时长 = error 票；
    # 均未触发 = ongoing 票），滑窗 confirm_n/子步推进/终局桥/接管抑制全部照
    # Link 本道走。采样节奏不是面板参数（2026-09 v3 定调）：规则头未显式给
    # 间隔时内部固定 0.2s/拍——「进区 + 停留判定时长」「无运动判定时长」是
    # 用户语义。VLM 三件套不需要、记忆车道恒关（中期/长期总结是模型概念）；
    # 判定状态上限 = 全三态（2026-10 用户定调：完成/失败/纠错均可圈选——
    # 完成票/失败票各自由对应规则产出，纠错态留给人工辅助点击与后续规则槽位；
    # 无运动判失败依赖 error 圈选，未圈选时显式开启 → 400 教学）。人工判定头
    # 不提供规则兜底（用户定调：人判的就是终局，不需要自动票抢判）。
    "rules": {
        "id": "rules",
        "label": "规则判定",
        "description": "不调模型：启用规则（归位判完成 / 无运动判失败）逐拍核对，"
                       "触发即投 complete / error 票，走本道滑窗确认。",
        "mode": "automatic",
        "runner": "watcher",
        "runner_entrypoint": "watcher/__main__.py",
        "lanes": {"judge": "builtin"},
        "supported_states": list(WATCHER_STATE_VOCAB),
        "wire": {"watcher_type": "rules"},
        # 泳道面与 Link 同一套：判定行（合成票/规则触发替换票）走同一事件
        # 协议，看板/回放按判定流原样呈现——只是票的来源不是模型。
        "surface": "link-lanes",
        "verdicts": ["complete", "error"],
        "parameters": [
            "watcher_states", "enforce_stop",
            # 无运动判失败（2026-10）：规则方案的失败判定规则。
            "motion_judge", "motion_judge_timeout_s",
            # 连判确认沿用 Link 滑窗建制键（确认次数按方案各自设定：规则头没有
            # 连击概念，票是逐判定轮合成的，防抖即滑窗）。
            "confirm_n", "link_confirm_n", "link_confirm_window",
        ],
        "capabilities": {
            "progress": False, "human_verdict": False, "memory": False,
            "early_stop": True,
        },
    },
    # 异步 Agent 判定（2026-11）：平台不拉起任何判定进程；run 受理时签发
    # run-scoped 凭据，由调用方在任意时刻经 platform(op="control",
    # params={"domain":"watcher", ...}) 观察/提交。判定仍走同一 RuntimeCoordinator
    # 与同一个 effect reducer——Agent 是 AI 权威下的一个来源，不是第二个状态机。
    # listed=False：不改变既有 WebUI 的 4 个产品方案；MCP/API 仍用
    # watcher_scheme="agent" 显式选择。
    "agent": {
        "id": "agent",
        "label": "Agent 异步判定",
        "description": "平台不拉起判定子进程；由获得该 run 凭据的 Agent 异步"
                       "观察并提交 ongoing/complete/error/mistake。",
        "mode": "external",
        "runner": None,
        "runner_entrypoint": None,
        "lanes": {},
        "supported_states": list(WATCHER_STATE_VOCAB),
        "wire": {"watcher_type": "agent", "watcher_backend": "none"},
        "surface": "external",
        "verdicts": ["complete", "mistake", "error"],
        "parameters": ["watcher_states"],
        "capabilities": {
            "progress": False, "human_verdict": False, "memory": False,
            "early_stop": True, "external_agent": True, "async": True,
        },
        "listed": False,
    },
    # 被动执行（2026-11）：只跑运动环/录制/邮件事件，不拉起判定，也不伪造
    # 任何 verdict。没有判定权威可以改变 outcome；结果只反映执行链自身退出。
    "none": {
        "id": "none",
        "label": "被动执行（无判定）",
        "description": "只执行任务；不起 watcher、不产生 complete/error 判定。"
                       "结果邮件只报告执行链自身结束状态。",
        "mode": "passive",
        "runner": None,
        "runner_entrypoint": None,
        "lanes": {},
        "supported_states": [],
        "wire": {"watcher_type": "none", "watcher_backend": "none"},
        "surface": "passive",
        "verdicts": [],
        "parameters": [],
        "capabilities": {
            "progress": False, "human_verdict": False, "memory": False,
            "early_stop": False, "passive": True,
        },
        "listed": False,
    },
}

#: 不启动平台判定进程的 run-scoped 模式（Agent 异步 / 被动执行）。
EXTERNAL_WATCHER_SCHEMES = ("agent", "none")
PASSIVE_WATCHER_SCHEME = "none"

# Product schemes listed to the WebUI (/watcher-schemes), registry order.
WATCHER_SCHEME_ORDER = tuple(
    entry["id"] for entry in WATCHER_REGISTRY.values() if entry.get("listed", True)
)

# Backward-compatible alias: existing server code reads WATCHER_SCHEMES.
WATCHER_SCHEMES = WATCHER_REGISTRY

# Legacy wire facets (stable for brain/Agent callers).
WATCHER_TYPES = tuple(
    dict.fromkeys(entry["wire"]["watcher_type"] for entry in WATCHER_REGISTRY.values())
)
WATCHER_TYPE_DEFAULT = "vlm"
# Legacy backend is still only "kimi": agent/none are not selectable VLM
# backends, they are run modes.  Keeping them out of this tuple preserves the
# existing explicit-backend validation surface.
WATCHER_BACKENDS = ("kimi",) + tuple(
    entry["wire"]["watcher_backend"]
    for entry in WATCHER_REGISTRY.values()
    if entry["wire"].get("watcher_backend") not in (None, "", "none")
)
WATCHER_BACKEND_DEFAULT = os.environ.get("CEREBELLUM_WATCHER_BACKEND", "kimi").strip().lower()
if WATCHER_BACKEND_DEFAULT not in WATCHER_BACKENDS:
    WATCHER_BACKEND_DEFAULT = "kimi"


def watcher_schemes_payload():
    """/watcher-schemes response: listed product schemes only, registry order.

    ``run_modes`` additively advertises the run-scoped Agent/passive modes for
    API/MCP callers; WebUI keeps reading ``schemes`` and is unchanged.
    """
    return {
        "schemes": [WATCHER_REGISTRY[name] for name in WATCHER_SCHEME_ORDER],
        "run_modes": [WATCHER_REGISTRY[name]
                      for name in EXTERNAL_WATCHER_SCHEMES
                      if name in WATCHER_REGISTRY],
    }


def state_capability(watcher_type, watcher_backend, watcher_scheme=None):
    """本次 run 的判定状态能力上限（WATCHER_STATE_VOCAB 的子集，顺序同词表）。

    能力上限只有一个来源：注册表 entries 的 supported_states（2026-10 起
    三方案全三态——规则方案的失败票由「无运动判失败」规则产出、纠错态留给
    人工辅助点击与后续规则槽位）。2026-09 取消 watcher_tasks 预设层后，原先
    叠加在上面的「task 预设声明」一层随之消失——判据不再是一份可配置的数据。
    """
    del watcher_backend  # 能力上限与后端无关（签名保留：调用面稳定）
    explicit = str(watcher_scheme or "").strip().lower()
    scheme = explicit if explicit in WATCHER_REGISTRY else {
        "human": "human", "rules": "rules",
        "agent": "agent", "none": "none"}.get(watcher_type, "link")
    ceiling = WATCHER_REGISTRY[scheme].get("supported_states") or ()
    order = list(WATCHER_STATE_VOCAB) + [s for s in ceiling if s not in WATCHER_STATE_VOCAB]
    return [s for s in order if s in ceiling]


def validate_watcher_states(raw, capability):
    """校验 /run 的 watcher_states 圈选：None = 未圈选（= 能力上限全量，旧调用
    行为不变）；给了则必须是非空列表、元素 ⊆ 能力上限。返回 (states 或 None,
    错误文案或 None)——调用方把错误文案包进 400。"""
    if raw is None:
        return None, None
    if not isinstance(raw, list) or not raw or not all(isinstance(s, str) for s in raw):
        return None, ("watcher_states 需为判定状态的非空数组（词表："
                      + "/".join(WATCHER_STATE_VOCAB) + "）")
    states = [s.strip().lower() for s in raw]
    bad = sorted(set(states) - set(capability))
    if bad:
        return None, ("watcher_states 含未知判定状态（不支持）：" + "、".join(bad)
                      + "；本方案能力：" + "/".join(capability))
    return list(dict.fromkeys(states)), None


# 判定首帧来源（/run 的 judge_initial_frame）。历史 wire 是布尔（true = 带首帧），
# 等价于 "instruction"；枚举化是为了区分「指令开始帧」与「整个任务开始帧」——
# 多步清单里两者完全不同：前者随子步边界重锁，后者是整条 run 唯一的那一帧。
INITIAL_FRAME_MODES = ("off", "instruction", "task")
INITIAL_FRAME_DEFAULT = "instruction"
INITIAL_FRAME_LABELS = {
    "off": "不带首帧",
    "instruction": "指令开始帧（每个子步开始时重锁）",
    "task": "任务开始帧（整条 run 的第一帧）",
}
_INITIAL_FRAME_ALIASES = {
    "off": "off", "none": "off", "no": "off", "false": "off", "0": "off",
    "instruction": "instruction", "step": "instruction", "substep": "instruction",
    "true": "instruction", "on": "instruction", "yes": "instruction", "1": "instruction",
    "task": "task", "run": "task", "session": "task", "job": "task",
}


def normalize_initial_frame(value):
    """judge_initial_frame → 'off' | 'instruction' | 'task'；None/"" = 未发。

    兼容旧布尔 wire：true → instruction（历史默认），false → off。其余非法值
    raise ValueError（调用方按「显式请求 400 / 保存默认静默丢弃」处置）。
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return "instruction" if value else "off"
    mode = _INITIAL_FRAME_ALIASES.get(str(value).strip().lower())
    if mode is None:
        raise ValueError(
            "judge_initial_frame 需为 " + "/".join(INITIAL_FRAME_MODES)
            + "（或旧的布尔 true/false；收到 " + repr(value) + "）")
    return mode


def resolve_watcher_judge(req, backend_default=None, explicit_keys=None):
    """Resolve the (possibly legacy) request watcher fields to one judge.

    Accepts the new watcher_scheme + watcher_params form and the legacy
    watcher_type / watcher_backend pair, in any compatible combination, and
    returns (scheme_id, watcher_type, watcher_backend, descriptor, params):

      - explicit watcher_scheme wins; a contradicting explicit watcher_type
        (or a scheme-pinned backend contradicting watcher_backend) is a 400;
      - the Link scheme's judge process is fixed to kimi (Guard 引擎变体已移除，
        watcher_backend 只剩 kimi 一个合法值);
      - human judging ignores the backend (normalized to kimi for metadata);
      - scheme-owned watcher_params keys are promoted into req (explicit
        top-level legacy fields keep precedence, as before).

    explicit_keys = the key set the CALLER actually sent. The server merges
    saved platform defaults into req before calling, so "key already in req"
    must not mean "caller sent it" there — pass the raw request's keys and a
    params envelope value then correctly overrides the settings-filled one.
    Direct callers omit it and keep the plain req-key convention.
    """
    migrate_wallbrain_scheme(req)
    backend_default = backend_default or WATCHER_BACKEND_DEFAULT
    raw_scheme = str(req.get("watcher_scheme") or "").strip().lower()
    raw_type = str(req.get("watcher_type") or "").strip().lower()
    raw_backend = str(req.get("watcher_backend") or "").strip().lower()
    # agent/none are run modes, not VLM backends.  A saved platform default
    # (watcher_backend=kimi) must not conflict with an explicit external
    # scheme, so drop the inherited backend before the consistency checks.
    external_mode = raw_scheme in EXTERNAL_WATCHER_SCHEMES or (
        not raw_scheme and raw_type in EXTERNAL_WATCHER_SCHEMES)
    if external_mode:
        raw_backend = ""

    if raw_backend and raw_backend not in WATCHER_BACKENDS:
        raise ValueError(
            "未知 watcher_backend：" + raw_backend + "；可选：" + ", ".join(WATCHER_BACKENDS)
        )

    if (raw_scheme and explicit_keys is not None
            and "watcher_scheme" not in explicit_keys
            and "watcher_type" in explicit_keys
            and raw_type in EXTERNAL_WATCHER_SCHEMES):
        # A flat legacy caller explicitly asked for agent/none while a saved
        # watcher_scheme (e.g. link) was merged in.  The explicit request wins
        # over the inherited scheme instead of producing a false mismatch.
        raw_scheme = ""
    if raw_scheme:
        entry = WATCHER_REGISTRY.get(raw_scheme)
        if entry is None:
            raise ValueError("未知 watcher_scheme：" + raw_scheme)
        scheme_id = raw_scheme
        wire = entry["wire"]
        if raw_type and raw_type != wire["watcher_type"]:
            # A stale saved legacy watcher_type (vlm/human/rules) follows the
            # settings merge into every run.  An explicit external scheme must
            # override that inherited facet; only a caller-sent contradicting
            # watcher_type is a 400.
            inherited_type = explicit_keys is not None and "watcher_type" not in explicit_keys
            if not inherited_type:
                raise ValueError(
                    f"watcher_scheme={raw_scheme} 与 watcher_type={raw_type} 不匹配"
                )
        pinned_backend = wire.get("watcher_backend")
        if raw_backend and pinned_backend and raw_backend != pinned_backend:
            raise ValueError(
                f"watcher_scheme={raw_scheme} 与 watcher_backend={raw_backend} 不匹配"
            )
        watcher_type = wire["watcher_type"]
        if scheme_id in ("human", "rules"):
            watcher_backend = "kimi"  # no model process behind these heads
        elif scheme_id in EXTERNAL_WATCHER_SCHEMES:
            watcher_backend = "none"  # no platform judge process at all
        elif pinned_backend:
            watcher_backend = pinned_backend
        else:
            # Link: the judge process is the caller's choice or the deploy default.
            watcher_backend = raw_backend or backend_default
    else:
        watcher_type = raw_type or WATCHER_TYPE_DEFAULT
        if watcher_type not in WATCHER_TYPES:
            raise ValueError("未知 watcher_type：" + watcher_type)
        if watcher_type == "human":
            scheme_id, watcher_backend = "human", "kimi"
        elif watcher_type in EXTERNAL_WATCHER_SCHEMES:
            scheme_id, watcher_backend = watcher_type, "none"
        else:
            watcher_backend = raw_backend or backend_default
            scheme_id = "link"
    # 旧部署还设着 Guard 系列的 backend 默认（env / 直接调用参数）：Guard 移除后
    # 兜底归一到 kimi，而不是带着幽灵 backend 起跑（显式请求的 Guard 值已在上方
    # WATCHER_BACKENDS 白名单处 400）。
    if watcher_backend not in WATCHER_BACKENDS and watcher_backend != "none":
        watcher_backend = "kimi"
    descriptor = WATCHER_REGISTRY[scheme_id]

    params = req.get("watcher_params")
    if params in (None, ""):
        params = {}
    if not isinstance(params, dict):
        raise ValueError("watcher_params 必须是 JSON 对象")
    params = dict(params)
    # Only known scheme-owned parameters are promoted to the existing runner
    # fields; unknown keys are retained in metadata for future plugin runners.
    allowed = set(descriptor.get("parameters") or ())
    # 旧 Hz 键 → 统一「间隔（秒）」键（只对本 scheme 拥有的间隔键生效；写回
    # params，让 allow-list 消解仍走同一量纲——params 里旧 Hz 键本身仅作为
    # metadata 原样保留）。None/"" 视同未发（与 /run 同一约定，统一间隔键也一样：
    # 姊妹键为 null 不压制旧键换算，对应顶层 if/elif 的 null 走 elif）；给了但
    # 非法（非数字/出带）当场报错，而不是静默吞掉后按默认间隔起跑。
    for legacy, modern, band in (
        ("judge_hz", "judge_interval_s", (0.1, 10.0)),
    ):
        if modern not in allowed:
            continue
        if (
            legacy not in params
            or params.get(modern) not in (None, "")
            or params[legacy] in (None, "")
        ):
            continue
        try:
            hz = float(params[legacy])
        except (TypeError, ValueError):
            raise ValueError(f"watcher_params.{legacy} 需为数字（收到 {params[legacy]!r}）")
        if not math.isfinite(hz) or not band[0] <= hz <= band[1]:
            raise ValueError(
                f"watcher_params.{legacy} 需在 [{band[0]:g}, {band[1]:g}] 次/秒之间"
                f"（收到 {params[legacy]!r}）"
            )
        params[modern] = 1.0 / hz
    if explicit_keys is None:
        explicit_keys = req.keys()
    for key in allowed:
        # params 与顶层同一约定：None/"" 视同未发——不当值提升（否则会把保存的
        # 平台默认抹成「未发」，悄悄落回 env 链/硬编码默认），也不因此报错。
        if key not in params or params.get(key) in (None, ""):
            continue
        # 调用方顶层显式发过且有值才压过 params 信封（顶层 null/"" 同样 = 未发）。
        if key in explicit_keys and req.get(key) not in (None, ""):
            continue
        # 显式顶层旧 Hz 键优先于 params（换算或原生）的间隔值——迁移前的同一条规则
        # （None/"" 视同未发，与 /run 同一约定：按值判断，不看键存在与否）。
        if key == "judge_interval_s" and req.get("judge_hz") not in (None, ""):
            continue
        req[key] = params[key]
    return scheme_id, watcher_type, watcher_backend, descriptor, params


# 「顶层旧 Hz 键 ↔ 统一间隔键」的 saved 默认摘键规则（CADENCE_FAMILIES /
# saved_cadence_keys_to_drop）已随 settings 域下沉到同级 settings_store.py
# （Step 3/4 拆分：它裁决的是「保存的平台默认何时被显式请求摘掉」，属 settings
# 域；本模块保留 watcher scheme 注册表与解析职责不变）。
