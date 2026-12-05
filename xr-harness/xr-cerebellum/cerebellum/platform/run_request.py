#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""POST /run 的纯验证段：settings 三态合并 + 全字段校验，产出冻结 RunSpec。

职责边界（Step 3/4 从 server.py 平移拆出，行为零变化、wire 协议零变化）：
- parse_run_request(req, settings_snapshot) 只做「不碰机器人、不拿锁、不落盘」的
  请求级验证：平台默认三态合并（saved 快照 → 旧 Hz 摘键 → explicit 覆盖 →
  update）、REMOVED_RUN_FIELDS 400、各字段带外/类型 400 早退、长程组 group_closed
  409、watcher 判定头解析与参数提升（resolve_watcher_judge）、VLA 后端白名单、
  grounding 就绪检查。验证通过返回冻结 RunSpec（字段名与 server handler 旧局部名
  一一对应，发射侧零猜测）；任一失败返回 RequestError(status, body)——handler 直接
  self._send(err.status, err.body)，状态码与响应体与拆分前逐字一致。
- 带锁/带副作用的段全部留在 server.py 的 /run handler：_run_lock 409 busy、
  机器人预检 503、遥操/录制启动、_launch_run、group attach、
  startup 等待与响应组装（拆分后 handler 仍约 150-200 行，属预期）。
- 本模块不 import server（严禁循环依赖）。依赖自带：settings_store（快照摘键
  规则 + RUN_MODES 等枚举）、watcher_registry（判定头解析）、vla_registry（后端
  白名单）、grounding（grounding 就绪读视图）、plan（指令清单校验）。

迁移来源（server.py 2026-08 拆分盘点，符号 → 本模块，历史名原样保留）：
- REMOVED_RUN_FIELDS / VLM_BASE_URL_DEFAULT / VLM_MODEL_DEFAULT → 同名常量
  （server 经 import 别名继续用于 /config 与发射命令行）；
- _tri_bool / _TASK_ID_RE / _valid_task_id / _valid_group_id / _MEMORY_SCOPE_RE /
  _valid_memory_scope / GROUP_NAME_MAX → 同名（/run 请求字段白名单校验器，
  server 的 /logs /groups /memory 端点经别名复用同一份规则）；
- _resolve_takeover_run_options / _TAKEOVER_REPLAY_SPEED_DEFAULT /
  _resolve_takeover_replay_speed → 同名，签名追加 settings_snapshot 参数（原实现
  各自再取一次设置快照，拆分后并入 parse_run_request 收到的同一份快照——单请求
  内语义不变，只是并发保存窗口下从「可能读到更新的默认」收紧为「整段验证同一
  快照」；rtc 回退读法同理）；
- GROUPS_ROOT / _group_path / _load_group → 同名（长程组注册表只读取视图：/run
  409 group_closed 判定要用，读取路径与 server 的写侧 _group_attach/_group_close
  共用；RUNS_ROOT 为本模块独立读取的同一 env，与 vla_registry._PLATFORM_DIR 同款
  「两侧 import 时求值、运行期无人重绑」约定）；
- do_POST /run 验证段 452 行 → parse_run_request 主体（逐字平移，仅
  self._send(s, b)+return 机械改写为 return RequestError(s, b)）。

单测：tests/test_run_request.py（tests/ 从不真正 POST /run，验证段此前零覆盖，
拆分前先补直接单测再搬代码——见该文件头注释）。
"""

from __future__ import annotations

import math
import os
import re
import uuid
from dataclasses import dataclass
from output_language import DEFAULT_OUTPUT_LOCALE, validate_output_locale

import brain_vision
import home_judge as home_judge_module
import data_sources.json_store as json_store
import motion_judge as motion_judge_module
import plan as instruction_plan
from param_registry import DEFAULT_HUMAN_ASSIST
from grounding import (
    GroundingError,
    grounding_prompt as _grounding_prompt_text,
    ready_grounding as _ready_grounding,
)
from data_sources.settings_store import (
    EXECUTION_SCHEMES,
    RUN_MODE_DEFAULT,
    normalize_home_duration,
    saved_cadence_keys_to_drop,
)
from data_sources.vla_registry import vla_backends as _vla_backends
from watcher_registry import (
    DEFAULT_LINK_PROMPT_PROFILE,
    migrate_wallbrain_scheme,
    validate_link_prompt_profile,
    EXTERNAL_WATCHER_SCHEMES,
    WATCHER_STATE_VOCAB,
    normalize_initial_frame,
    resolve_watcher_judge,
    state_capability,
    validate_watcher_states,
)
# 数采溯源对（任务卡片 × 执行人）：ID 白名单与卡片域同源，卡片 ID 形状则直接
# 复用 task_cards.CARD_ID_RE——两个模块的规则永不漂移。task_cards 不依赖本模块
# （imports 仅 json_store/plan/watcher_contract/vla_registry），无环。
from data_sources.data_root import data_path  # noqa: E402
import data_sources.task_cards as task_cards  # noqa: E402

REMOVED_RUN_FIELDS = frozenset({
    "pipeline_mode",
    "control_dt_s",
    "exec_backend",
    "interpolation",
    "lin_prefix_steps",
    "pose_cmd_multiplier",
    # takeover_confirmations（原 Guard 接管连判）整链移除：它本质就是「确认次数」
    # 的重复；Guard 方案本身随后也已整链删除（见下）。
    "takeover_confirmations",
    # quick_takeover（双扳机快速接管）2026-08 整链移除：列入移除清单是为了让
    # 仍发该字段的旧客户端收到显式 400，而不是被静默吞掉后误以为已生效。
    "quick_takeover",
    # judge_frames（判定帧落盘用户开关）已整链移除：判定 prompt 逐判落盘 +
    # 帧绑定恒开即可溯源，原图取证仅保留 CEREBELLUM_JUDGE_FRAME_DUMP env。
    "judge_frames",
    # judge_during_takeover（接管期间 AI 判定）已整链移除：接管就是接管——
    # watcher 接管系相位恒抑制模型判定，接管期只认人工判断，开关不再需要。
    # 显式带键 → 400，settings 静默忽略（旧卡片 watcher_params 里的残留仅作
    # metadata 保留、不再提升）。
    "judge_during_takeover",
    "rtc_pipeline",
    "rtc_trigger_rows",
    "vla_uri",
    # Guard V4 / Guard Shadow 判定方案已整链移除（guard_v4_watcher.py 桥接进程
    # 与 guard_v4/guard_shadow 注册表项一并删除；watcher_backend 只剩 kimi）。
    # 四个 Guard 专属参数随之退役：显式带键 → 400，settings 静默忽略。
    "guard_uri",
    "guard_confirm_n",
    "input_interval_s",
    "input_hz",
})

# Explicit judge deployment defaults, also reported by GET /config.
VLM_BASE_URL_DEFAULT = (
    os.environ.get("VLM_WATCHER_BASE_URL")
    or os.environ.get("CEREBELLUM_VLM_BASE_URL")
    or ""
).strip()
VLM_MODEL_DEFAULT = os.environ.get("VLM_WATCHER_MODEL", "").strip()


def _tri_bool(req, name):
    """JSON body tri-state boolean: true/false as given; absent or explicit null -> None,
    so a lane flag only reaches the watcher when the caller actually picked one."""
    v = req.get(name)
    return None if v is None else bool(v)


def _resolve_takeover_run_options(req, execution_scheme: str,
                                  run_mode: str,
                                  settings_snapshot: dict) -> tuple[bool, bool | None, bool]:
    """解析模型 run 的主从跟随选项。

    返回 (legacy_quick_takeover=False, master_follow, takeover_replay)。
    双扳机自动入口已停用；轨迹回放是按钮接管前的可选准备阶段。
    settings_snapshot：/run 合并层用的同一份设置快照（原实现各自再取一次
    _settings_snapshot()，拆分后并入调用方传入的同快照，见模块头注释）。
    """
    quick_takeover = False
    motion_model = execution_scheme == "model" and run_mode != "watcher"
    master_follow = None
    if motion_model:
        raw_follow = req.get("master_follow")
        if raw_follow is not None and not isinstance(raw_follow, bool):
            raise ValueError(
                f"master_follow 需为布尔（收到 {raw_follow!r}）")
        master_follow = (
            bool(raw_follow) if raw_follow is not None
            else bool(settings_snapshot.get("master_follow", False))
        )
    replay = bool(req.get("takeover_replay", settings_snapshot.get(
        "takeover_replay", False))) if motion_model else False
    return quick_takeover, master_follow, replay


_TAKEOVER_REPLAY_SPEED_DEFAULT = 3.0


def _resolve_takeover_replay_speed(req, settings_snapshot: dict) -> float:
    """Resolve and validate the per-run replay speed cap.

    The WebUI persists this as a platform setting, while older callers omit the
    field. Keep the compatibility fallback in one place so an omitted field
    consistently means the new 3x default and never an accidental zero.
    """
    raw = req.get("takeover_replay_speed_ratio")
    if raw in (None, ""):
        raw = settings_snapshot.get("takeover_replay_speed_ratio",
                                    _TAKEOVER_REPLAY_SPEED_DEFAULT)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(
            "takeover_replay_speed_ratio must be a number in [0.2, 8.0]")
    if not math.isfinite(value) or not 0.2 <= value <= 8.0:
        raise ValueError("takeover_replay_speed_ratio must be in [0.2, 8.0]")
    return round(value, 1)


# task_id becomes a filename component — whitelist the charset so the /logs?task_id= hooks
# can't walk out of /tmp. task_ids minted here (run-<hex>) and the brain's already match.
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _valid_task_id(task_id):
    return bool(_TASK_ID_RE.fullmatch(task_id)) and ".." not in task_id


def _valid_group_id(group_id):
    # Same whitelist as task_id — the id becomes a registry filename component.
    return _valid_task_id(group_id)


# 长期记忆 scope 白名单（scope 会成为文件名组件）：与 task_id/groups 同一字符集。
_MEMORY_SCOPE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}")


def _valid_memory_scope(scope):
    # scope 会成为文件名组件——白名单字符集（同 task_id/groups 约定）。
    return bool(_MEMORY_SCOPE_RE.fullmatch(scope))


# ─── 长程任务组注册表：只读取视图 ────────────────────────────────────────────
# RUNS_ROOT 与 server.py 同读 CEREBELLUM_RUNS_ROOT env（vla_registry._PLATFORM_DIR
# 同款约定：两侧各自 import 时求值、运行期无人重绑，取值恒一致）；组注册表
# GROUPS_ROOT = <RUNS_ROOT>/_groups。写侧（_group_attach/_group_close/_groups_payload）
# 留在 server.py，经 import 别名复用这里的路径/读取函数，读写共用一份路径规则。
RUNS_ROOT = os.environ.get(
    "CEREBELLUM_RUNS_ROOT", data_path("cerebellum_runs")
)
GROUPS_ROOT = os.path.join(RUNS_ROOT, "_groups")
GROUP_NAME_MAX = 80


def _group_path(group_id):
    if not _valid_group_id(group_id):
        raise ValueError("invalid group_id")
    return os.path.join(GROUPS_ROOT, f"{group_id}.json")


def _load_group(group_id):
    try:
        return json_store.read_dict(_group_path(group_id))
    except ValueError:
        return None


@dataclass(frozen=True)
class RequestError:
    """验证失败的早退应答：handler 直接 self._send(status, body)，逐字复刻拆分前
    的状态码与响应体（含 409 group_closed 的 group_id/group_closed 字段）。"""

    status: int
    body: dict


@dataclass(frozen=True)
class RunSpec:
    """/run 验证通过的产物：字段名与 server handler 旧局部名一一对应（发射侧
    _launch_run/_recording_start 的实参直接读同名字段，机械替换、零猜测）。
    req = 三态合并后的 effective 请求（含 resolve_watcher_judge 的参数提升），
    发射侧的 cycles/vlm_*/thinking* 等按请求原语义的字段仍从 req 读。"""

    source: str                      # 归因：小脑测试平台 / 大脑/接口
    req: dict                        # 合并后 effective 请求（可变 dict，冻结仅限字段槽）
    output_locale: str
    link_prompt_profile: str
    instruction: str
    task: str
    detail: str
    instructions: list | None        # §4.2 指令清单（与 instruction/detail 互斥）
    step_meta: list | None           # 与清单等长的逐步声明（expected_container / scene_notes / completion_conditions）
    step_mail: bool
    effective_instruction: str       # detail or instruction or task
    grounding_id: str
    grounding_path: str | None       # grounding manifest 落盘路径（无 grounding 为 None）
    memory_scope: str
    group_id: str                    # 长程组（空 = 零散任务）
    group_name: str
    card_id: str | None              # 数采溯源：按哪张任务卡片跑（None = 无卡）
    operator_id: str | None          # 数采溯源：执行人（None = 未署名）
    run_mode: str
    execution_scheme: str
    human_assist: bool
    takeover_on_error: bool           # 失败转接管：模型确认 error 不停机改走接管
    home_on_stop: bool
    home_on_stop_triggers: tuple[str, ...]
    home_duration_s: float | None
    quick_takeover: bool             # 恒 False（双扳机已移除，保留槽位防签名漂移）
    master_follow: bool | None       # tri-state：None = 不下发
    takeover_replay: bool
    takeover_replay_speed_ratio: float
    start_teleop: bool                # 以遥操启动：模型 run 发车即受理接管
    takeover_parallel_reason: bool
    takeover_reason_required: bool
    takeover_judge_equivalent: bool        # 接管等效判定主开关（缺省 False=接管只是接管）
    takeover_judge_equivalent_state: str  # 等效目标 complete/mistake/error（缺省 mistake）
    error_reason_required: bool
    complete_reason_required: bool
    correction_reason_required: bool
    watcher_scheme: str
    watcher_type: str
    watcher_backend: str
    watcher_descriptor: dict
    watcher_params: dict
    watcher_states: list | None       # None = 未圈选（能力全量）；list ⊆ 能力上限
    watcher_capability: list          # 本 run 的判定状态能力上限（圈选天花板）
    judge_initial_frame: str | None   # 首帧来源 off|instruction|task；None = 不下发（watcher env 链）
    mid_lane_on: bool | None         # 车道已退役：恒 False（台账展示键）
    long_lane_on: bool | None        # = bridge or builtin（台账展示：本 run 有长期来源）
    monitor: str                     # Monitor 方案（none|mid_term）；mid_term=独立监视进程
    monitor_params: dict             # Monitor 参数信封（节奏/规则/等级/专用端点/思考）
    monitor_vlm_base_url: str     # 独立监视模型地址或 Brain 默认模型
    monitor_vlm_model: str
    monitor_vlm_api_key: str      # 密钥不落盘不记默认；仅随 /run 传输（卡交付通道）
    long_memory_bridge: bool      # 长期记忆·通讯：大脑权威桥副本（watcher 只读）
    long_memory_builtin: bool     # 长期记忆·内置：Monitor tier=long 压缩邮件（需 Monitor）
    correction: bool | None
    mistake_confirm_n: int
    correction_cycles: int
    max_corrections_per_step: int
    vla_backend: str
    vla_timeout_s: float              # VLA 单拍推理硬超时（0 = 不下发，走 motion_loop env 链）
    judge_interval_s: float
    mid_term_s: float
    long_term_midterms: int
    confirm_n: int
    human_confirm_n: int              # 人工/人工辅助连击确认次数（0 = confirm_n 兜底）
    link_confirm_n: int               # Link 滑窗内触发次数（0 = confirm_n 兜底）
    link_confirm_window: int          # Link 判定滑窗长度（0 = 判定头默认 5）
    grounding_prompt: str
    grounding_threshold: float
    rtc: bool
    home_judge: bool                   # 归位判断（触发时把该轮判定替换为 complete）
    home_judge_tolerance_deg: float   # 每关节容差（度；关节零位模式）
    home_judge_ref_pos: tuple | None   # 标定的 home 球心（米，双臂末端 xyz 扁平表 6 元；None=关节零位模式）
    home_judge_pos_tol_m: float        # home 球半径（米；仅位姿模式生效）
    home_judge_settle_s: float         # 停留判定时长（秒）：连续归位带内 X 秒判 complete——归位判断自己的判断逻辑，不跟随宿主方案
    motion_judge: bool                 # 无运动判失败（持续无运动达判定时长的轮替换为 error；仅规则方案）
    motion_judge_timeout_s: float     # 无运动判定时长（秒，默认 10）——无运动判失败规则自己的判断逻辑


def parse_run_request(req, settings_snapshot):
    """校验并归一化一个 POST /run 请求（纯函数式：无锁、无机器人、无落盘）。

    req：HTTP body 解出的 JSON dict（可能被合并层改写为 effective 请求）。
    settings_snapshot：_settings_snapshot() 的调用方快照（三态合并的 saved 层）。
    返回 RunSpec（全部校验通过）或 RequestError（首个不通过的早退应答）。
    """

    from recording_profile import valid_brain_session_id, valid_recording_mode
    if not valid_recording_mode(req.get("recording_mode")):
        return RequestError(400, {"ok": False, "error": "recording_mode must be collection or log"})
    if not valid_brain_session_id(req.get("brain_session_id")):
        return RequestError(400, {"ok": False, "error": "invalid brain_session_id"})
    if req.get("recording_mode") is not None and req.get("recording") is None:
        req = {**req, "recording": True}

    # The persistent small-brain defaults are PLATFORM-level defaults: they merge
    # into EVERY /run (brain/接口 and 测试台 alike) for the fields the request did
    # not send — saving 默认设置 in the console means "the cerebellum runs with this
    # configuration from now on". Explicit request values always win, including
    # false, so a brain call that specifies its own parameters is never retuned.
    source = "小脑测试平台" if str(req.get("source", "")).strip().lower() in {
        "webui", "cerebellum-web", "小脑测试平台"
    } else "大脑/接口"
    effective_req = dict(settings_snapshot)
    migrate_wallbrain_scheme(effective_req)
    if effective_req.get("watcher_scheme") == "retriever_pipeline":
        effective_req.pop("watcher_scheme")
        effective_req.pop("watcher_params", None)
    # 显式请求值永远赢——旧 Hz 形态也不例外：请求只带 judge_hz（有值）
    # 时，不能让保存过的 judge_interval_s 默认顶掉它（否则换算
    # 分支永远走不到，请求被静默改调 1/N 倍速）。null/"" 视同未发，保存的默认
    # 照常生效（settings_store.saved_cadence_keys_to_drop 按值判断）。
    for modern_key in saved_cadence_keys_to_drop(req):
        effective_req.pop(modern_key, None)
    # null/"" 视同未发 —— 这条按值约定必须落在整个合并层，而不止旧 Hz 姊妹键：
    # 大脑 JSON 客户端常把没指定的可选字段序列化成显式 null，若原样 update 进
    # 快照，保存的平台默认就被无声抹掉了（cycles:null 覆盖保存的 500 → 回落到
    # 内建缺省 50；run_mode:null 覆盖保存的模式 → 回落 joint）。带值的显式请求
    # 不受影响，仍然永远赢。
    explicit_req = {k: v for k, v in req.items() if v is not None and v != ""}
    # An explicitly cleared endpoint pair bypasses saved overrides for this run.
    for prefix in ("vlm_", "monitor_vlm_"):
        url_key, model_key = prefix + "base_url", prefix + "model"
        if req.get(url_key) == "" and req.get(model_key) == "":
            explicit_req.update({url_key: "", model_key: ""})
            params_key = "watcher_params" if prefix == "vlm_" else "monitor_params"
            if params_key not in explicit_req and isinstance(effective_req.get(params_key), dict):
                effective_req[params_key] = {
                    key: value for key, value in effective_req[params_key].items()
                    if key not in {"vlm_base_url", "vlm_model"}
                }
    migrate_wallbrain_scheme(explicit_req)
    effective_req.update(explicit_req)
    if not effective_req.get("recording"):
        effective_req.pop("recording_mode", None)
    raw_keys = frozenset(explicit_req)
    req = effective_req
    for field, prefix, envelope in (
        ("vlm_source", "vlm_", "watcher_params"),
        ("monitor_vlm_source", "monitor_vlm_", "monitor_params"),
    ):
        choice = req.get(field)
        if choice not in (None, "", "brain", "independent"):
            return RequestError(400, {"error": f"{field} 需为 brain 或 independent"})
        nested = explicit_req.get(envelope)
        explicit_endpoint = (any(explicit_req.get(prefix + key) for key in ("base_url", "model"))
                             or (isinstance(nested, dict)
                                 and any(nested.get("vlm_" + key) for key in ("base_url", "model"))))
        if field not in raw_keys and explicit_endpoint:
            req.pop(field, None)
    try:
        output_locale = validate_output_locale(req.get("output_locale", DEFAULT_OUTPUT_LOCALE))
    except ValueError as exc:
        return RequestError(400, {"error": str(exc)})
    removed_fields = sorted(REMOVED_RUN_FIELDS.intersection(req))
    if removed_fields:
        # 通用文案：键从 wire 协议整链退役（历史各自的迁移原因见 REMOVED_RUN_FIELDS
        # 注释——quick_takeover/rtc 系走 cerebellum_robot 配置，judge_frames 恒开
        # 溯源机制已取代）。逐键拼专用文案对老调用方反而是噪音。
        return RequestError(400, {
            "error": "以下参数已移除（不再属于 /run 协议，请勿再发送）："
                     + ", ".join(removed_fields),
        })
    instruction = str(req.get("instruction", "")).strip()
    task = str(req.get("task", "")).strip()
    detail = str(req.get("detail", "")).strip()
    # 指令清单（contract §4.2）：大脑一次下发整段 L1 子步序列，小脑本地逐步
    # 推进（watcher 确认 complete → 下一步），不再逐步往返大脑。与单指令字段
    # 互斥——清单的每步就是 detail 的角色；null/"" 视同未发（合并层约定）。
    instructions = None
    if req.get("instructions") not in (None, ""):
        try:
            instructions = instruction_plan.validate_instructions(req.get("instructions"))
        except ValueError as exc:
            return RequestError(400, {"error": str(exc)})
        if instruction or detail:
            return RequestError(400, {
                "error": "instructions 与 instruction/detail 互斥：清单的每条就是子步本身",
            })
    # 逐步声明：与 instructions 等长；单指令 run（instruction/task/detail）是一步
    # 的 Plan，因此允许恰好一项，落到那一步上。
    step_meta = None
    if req.get("step_meta") not in (None, ""):
        try:
            step_meta = instruction_plan.validate_step_meta(
                req.get("step_meta"), len(instructions) if instructions else 1)
        except ValueError as exc:
            return RequestError(400, {"error": str(exc)})
    # 逐步复核通道（§4.2.5.1）：每确认完成一步寄一封 event=task_step 非终局
    # 邮件给大脑（大脑据此并行复核、握否决权）。默认关；仅对多步清单有意义，
    # 单指令 run 无视该开关（无逐步推进可报）。
    step_mail = bool(req.get("step_mail"))
    if not instruction and not task and not detail and not instructions:
        return RequestError(400, {"error": "provide instruction, or task[/detail], or instructions[]"})
    if instructions:
        # 展示串：衔接进 logs/mail subject/recording 的单行文本；逐步权威文本在
        # plan.json 与 run.json.instructions。
        joined = " → ".join(instructions)
        instruction = joined[:500]
    effective_instruction = detail or instruction or task
    grounding_id = str(req.get("grounding_id") or "").strip()
    try:
        grounding_document, grounding_path = _ready_grounding(grounding_id)
    except GroundingError as exc:
        return RequestError(400, {"error": str(exc)})
    if grounding_document is not None:
        adapted = effective_instruction + "\n" + _grounding_prompt_text(grounding_document)
        if len(adapted) > 1000:
            return RequestError(400, {"error": "instruction + target grounding exceeds the VLA 1000-character limit"})
    # Caller-provided task_id becomes the run-dir name under RUNS_ROOT — reject anything
    # outside the whitelist charset up front (minted run-<hex> ids always match; /logs
    # applies the same whitelist, so a bad id would be unobservable anyway).
    if str(req.get("task_id") or "").strip() and not _valid_task_id(str(req.get("task_id")).strip()):
        return RequestError(400, {"error": "invalid task_id（只允许字母数字开头 + . _ -，长度 ≤64，不含 '..'）"})
    # 长期记忆桥（§分层模型）：显式指定 long memory scope；缺省 = 本 run 的
    # task_id。逐任务数据（同 instructions），不进平台默认 settings。
    memory_scope = str(req.get("memory_scope") or "").strip()
    if memory_scope and not _valid_memory_scope(memory_scope):
        return RequestError(400, {"error": "invalid memory_scope（只允许字母数字开头 + . _ -，长度 ≤64）"})
    # Long-horizon group membership (长程任务 二级关联, optional):
    #   group_id only    -> continue that group (name comes from the registry);
    #   group_name only  -> CREATE a new group (a fresh grp-<hex> id is minted);
    #   both             -> continue group_id, adopting group_name only when the
    #                       registry lost the entry (volume wipe recovery);
    #   neither          -> 零散任务 (ungrouped). Same names are allowed — id is key.
    group_id = str(req.get("group_id") or "").strip()
    group_name = str(req.get("group_name") or "").strip()
    if group_id and not _valid_group_id(group_id):
        return RequestError(400, {"error": "invalid group_id（只允许字母数字开头 + . _ -，长度 ≤64，不含 '..'）"})
    if len(group_name) > GROUP_NAME_MAX:
        return RequestError(400, {"error": f"group_name 过长（≤{GROUP_NAME_MAX} 字符）"})
    if group_id:
        registry_entry = _load_group(group_id)
        if registry_entry is not None:
            if registry_entry.get("closed_at"):
                return RequestError(409, {
                    "error": f"长程任务「{registry_entry.get('name') or group_id}」已由操作员结束，不能继续挂靠；如需同类任务请新建",
                    "group_id": group_id,
                    "group_closed": True,
                })
            # The registry name is canonical — a stale/renamed label on the caller
            # side never forks history.
            group_name = str(registry_entry.get("name") or group_name or "未命名长程任务")
        elif not group_name:
            group_name = "未命名长程任务"
    elif group_name:
        group_id = f"grp-{uuid.uuid4().hex[:10]}"
    # 数采溯源对（任务卡片批次 3b）：card_id = 本轮按哪张任务卡片跑（回放/审计
    # 把 run 归到卡）；operator_id = 谁执行（数采员账号）。两者都逐请求数据，
    # 不进平台默认 settings；空/缺省 = None（普通 run，旧调用零变化），非法
    # 形状当场 400——溯源字段写错值比缺失更有害（回放按 ID 关联会静默失联）。
    card_id = str(req.get("card_id") or "").strip() or None
    if card_id and not task_cards.CARD_ID_RE.match(card_id):
        return RequestError(400, {
            "error": f"card_id 不合法：{card_id!r}（需 ^tc-[0-9a-f]{{16}}$，来自任务卡片导入/生成的全局 ID）",
        })
    operator_id = str(req.get("operator_id") or "").strip() or None
    if operator_id and not task_cards.OPERATOR_RE.match(operator_id):
        return RequestError(400, {
            "error": f"operator_id 不合法：{operator_id!r}（只允许字母数字开头 + . _ -，长度 ≤64）",
        })
    # run_mode has been superseded by execution_scheme. Keep the useful legacy
    # observation alias instead of silently driving a joint/motion run. Any other
    # retired mode is rejected explicitly, before admission can affect hardware.
    legacy_run_mode = str(explicit_req.get("run_mode") or "").strip().lower()
    if legacy_run_mode in {"vla", "joint"}:
        return RequestError(400, {
            "error": f"run_mode={legacy_run_mode} 已退役，不能静默映射为运动任务；请用 execution_scheme=model"
        })
    if legacy_run_mode and legacy_run_mode != "watcher":
        return RequestError(400, {"error": f"未知 run_mode：{legacy_run_mode}"})
    if (legacy_run_mode == "watcher" and explicit_req.get("execution_scheme")
            and str(explicit_req["execution_scheme"]).strip().lower() != "observe"):
        return RequestError(400, {
            "error": "run_mode=watcher 只能映射 execution_scheme=observe；不能用该旧键启动运动任务"
        })
    if legacy_run_mode == "watcher" and not explicit_req.get("execution_scheme"):
        effective_req["execution_scheme"] = "observe"
        req["execution_scheme"] = "observe"
        run_warnings = req.get("_run_warnings")
        if isinstance(run_warnings, list):
            run_warnings.append(
                "run_mode=watcher 已映射为 execution_scheme=observe：仅观察，不启动 VLA、遥操或回零。")
    # model = joint VLA+Watcher; manual = operator teleoperation plus observation;
    # observe = Watcher/Monitor only, without VLA, teleoperation or automatic home.
    run_mode = RUN_MODE_DEFAULT
    execution_scheme = str(req.get("execution_scheme") or "model").strip().lower()
    if execution_scheme not in EXECUTION_SCHEMES:
        return RequestError(400, {
            "error": f"未知 execution_scheme：{execution_scheme}；可选：" + ", ".join(EXECUTION_SCHEMES),
        })
    if execution_scheme in {"manual", "observe"}:
        run_mode = "watcher"
    # 结束连带操作（默认开）：run 以任何路径结束都自动 START 厂商关节回零
    # （机械臂归零），有无遥操接管一视同仁（遥操会话先退出再归零）。显式
    # false = 机械臂停在结束位姿。
    home_on_stop = req.get("home_on_stop")
    if home_on_stop is None:
        home_on_stop = True
    if not isinstance(home_on_stop, bool):
        return RequestError(400, {
            "error": f"home_on_stop 需为布尔（收到 {home_on_stop!r}）；缺省 true = 任务结束时自动关节回零",
        })
    home_on_stop_triggers = req.get("home_on_stop_triggers")
    if home_on_stop_triggers is None:
        home_on_stop_triggers = settings_snapshot.get(
            "home_on_stop_triggers", ["complete", "error", "terminate"])
    if not isinstance(home_on_stop_triggers, (list, tuple)):
        return RequestError(400, {
            "error": "home_on_stop_triggers 需为完成/失败/终止字符串数组",
        })
    allowed_home_triggers = ("complete", "error", "terminate")
    normalized_home_triggers = []
    for trigger in home_on_stop_triggers:
        if trigger not in allowed_home_triggers:
            return RequestError(400, {
                "error": f"home_on_stop_triggers 含未知结束类型 {trigger!r}；可选："
                          + ", ".join(allowed_home_triggers),
            })
        if trigger not in normalized_home_triggers:
            normalized_home_triggers.append(trigger)
    try:
        home_duration_s = normalize_home_duration(req.get("home_duration_s"))
        quick_takeover, master_follow, takeover_replay = _resolve_takeover_run_options(
            req, execution_scheme, run_mode, settings_snapshot)
        takeover_replay_speed_ratio = _resolve_takeover_replay_speed(req, settings_snapshot)
    except ValueError as exc:
        return RequestError(400, {"error": str(exc)})
    # 以遥操启动（start_teleop，仅模型运动 run）：发车即自动受理接管——与按
    # 「接管」按钮同一链路（运动环悬停交出机械臂、观测/判定/录制继续），操作员
    # 随时「取消接管」无缝回模型执行。manual 启动即人工遥操，语义冲突——显式
    # 给 true 走教学 400；仅保存默认开着则静默忽略（不发车到 model 语义）。
    # 「显式与否」按合并层 raw_keys 判：本处读到的 req 已被 saved 铺底，显式值
    # 与保存默认同形，原版请求只留在 raw_keys。（对照 takeover_replay 模式：
    # 它就是「显式与否不问」的静默派生，冲突报错只此一家。）
    start_teleop_raw = req.get("start_teleop")
    if start_teleop_raw is not None and not isinstance(start_teleop_raw, bool):
        return RequestError(400, {
            "error": f"start_teleop 需为布尔（收到 {start_teleop_raw!r}）；缺省 false",
        })
    motion_model = execution_scheme == "model" and run_mode != "watcher"
    if (start_teleop_raw is True and "start_teleop" in raw_keys
            and not motion_model):
        return RequestError(400, {
            "error": "start_teleop（以遥操启动）只对模型执行方案有效；人工遥操（manual）方案启动即人工，无需此开关",
        })
    start_teleop = bool(start_teleop_raw) if motion_model else False
    # 接管理由并行补录入口（缺省 true）：只决定「接管回放调整期并行理由面板」
    # 的入口（回放调整时边调边补录理由）——交权/扣门与它无关；回放关掉或非
    # 必填时本开关不产生任何弹窗。false = 彻底不要并行补录面板。
    takeover_parallel_reason = req.get("takeover_parallel_reason")
    if takeover_parallel_reason is None:
        takeover_parallel_reason = True
    if not isinstance(takeover_parallel_reason, bool):
        return RequestError(400, {
            "error": f"takeover_parallel_reason 需为布尔（收到 {takeover_parallel_reason!r}）；缺省 true = 回放调整期允许并行补录理由",
        })
    # 接管理由是否必填（缺省 false 不强制）——交权扣门的唯一驱动：true = 按
    # 接管即弹理由弹窗（等效 mistake「先停再输入」），提交非空文本理由才解除
    # 扣门交权；false = 弹窗根本不触发，点接管立即交权（理由按空存档）。
    takeover_reason_required = req.get("takeover_reason_required")
    if takeover_reason_required is None:
        takeover_reason_required = False
    if not isinstance(takeover_reason_required, bool):
        return RequestError(400, {
            "error": f"takeover_reason_required 需为布尔（收到 {takeover_reason_required!r}）；缺省 false = 理由可留空",
        })
    # 「覆盖理由必填」矩阵的失败/完成两路（缺省 false 不强制，确认击直接终局
    # 不弹窗；true = 先停再输入 pending 流程，弹窗必填说明；纠偏是矩阵第四行
    # 缺省 true，见下方独立解析块）。
    error_reason_required = req.get("error_reason_required")
    if error_reason_required is None:
        error_reason_required = False
    if not isinstance(error_reason_required, bool):
        return RequestError(400, {
            "error": f"error_reason_required 需为布尔（收到 {error_reason_required!r}）；缺省 false = 失败无需弹窗理由",
        })
    complete_reason_required = req.get("complete_reason_required")
    if complete_reason_required is None:
        complete_reason_required = False
    if not isinstance(complete_reason_required, bool):
        return RequestError(400, {
            "error": f"complete_reason_required 需为布尔（收到 {complete_reason_required!r}）；缺省 false = 完成无需弹窗理由",
        })
    # 矩阵第四行：纠偏指令必填（缺省 true——唯一默认强制的一行）。false =
    # mistake 确认后不弹窗、立即记一条空指令纠偏（下发面按「无绕行、继续
    # 判定原步」处理）；true = 现状 pending 流程，弹窗等非空指令。
    correction_reason_required = req.get("correction_reason_required")
    if correction_reason_required is None:
        correction_reason_required = True
    if not isinstance(correction_reason_required, bool):
        return RequestError(400, {
            "error": f"correction_reason_required 需为布尔（收到 {correction_reason_required!r}）；缺省 true = 纠偏指令必填",
        })
    # （原 takeover_reason_toast / takeover_reason_auto_send 已整链移除——
    # 接管理由面板的展示/发送开关先归并入 judge_dialog_*，后又按「人工判定
    # 开关只影响人工 Watcher」纪律解耦为 takeover_dialog_toast /
    # takeover_voice_auto_begin / takeover_voice_auto_send 三个纯 WebUI
    # 偏好键（settings 托管，/run 载荷一律不消费）。）
    # Watcher judge: one resolver for the new watcher_scheme + watcher_params form
    # AND the legacy watcher_type / watcher_backend pair (see watcher_registry.py).
    # It fixes scheme/type/backend consistency and promotes known scheme params
    # into the legacy runner fields so Link behaves exactly as before.
    try:
        watcher_scheme, watcher_type, watcher_backend, watcher_descriptor, watcher_params = (
            resolve_watcher_judge(req, explicit_keys=raw_keys)
        )
        # Preserve the P12a request timeout carried by old cards.
        raw_timeout = req.get("wallbrain_timeout_s")
        if watcher_scheme == "link" and raw_timeout not in (None, ""):
            try:
                timeout_s = float(raw_timeout)
            except (TypeError, ValueError):
                timeout_s = float("nan")
            if not math.isfinite(timeout_s) or not 10.0 <= timeout_s <= 600.0:
                return RequestError(400, {
                    "error": "wallbrain_timeout_s 需在 [10, 600] 秒之间"
                             f"（收到 {raw_timeout!r}）",
                })
            watcher_params["wallbrain_timeout_s"] = timeout_s
        human_assist = bool(req.get("human_assist", DEFAULT_HUMAN_ASSIST and watcher_type in ("vlm", "rules")))
        # 人工 watcher 本身也暴露同一套覆盖状态机，避免两种判定头的暂停/理由语义分叉。
        if watcher_type == "human":
            human_assist = True
        # 规则判定头（用户定调放宽）：规则是自动判定头的一档，与 Link 同款
        # 支持人工辅助——人可以在规则票节奏里覆盖/推进/终局（连击确认次数
        # 与人工辅助同门）。归位规则仍是判定来源；人工辅助只是叠加的人侧
        # 覆盖通道，不再视为矛盾请求。
        # （takeover_on_error 维持档外：规则头没有「模型失败判定」可转。）
        if watcher_type == "rules":
            # 中期/长期记忆是模型概念——规则判定头车道恒关（车道已整链退役，
            # 2026-10 起 watcher 进程内不跑总结）。保存的平台默认随本 run 并入
            # （如 Link 时代存过 long_lane=true）不再起作用，静默剥离；显式带
            # 记忆键照走下方长期记忆块的教学报错。
            for _lane_key in ("mid_lane", "long_lane"):
                if _lane_key not in raw_keys and req.get(_lane_key) is not None:
                    req.pop(_lane_key, None)
            # 采样节奏不是面板/默认参数（2026-09 v3 用户定调）：规则头内部固定
            # 0.2s/拍采样（「进区 + 停留判定时长」是唯一用户语义）——保存的 Link
            # 判定间隔默认（如 judge_interval_s=2.5）在规则方案下静默剥离，否则
            # 老 settings 复活节奏、watcher 内部默认轮不上；显式请求键照常用
            # （wire 兼容保留，非面板参数）。
            for _cadence_key in ("judge_interval_s", "judge_hz"):
                if _cadence_key not in raw_keys and req.get(_cadence_key) is not None:
                    req.pop(_cadence_key, None)
        # 记忆车道（contract §4.1，2026-10 用户定调重设计）：watcher 进程内
        # 中期/长期车道整链退役——中期唯一来源是 Monitor 邮件（--monitor-inbox），
        # 长期拆成通讯/内置两个独立开关（下方长期记忆块解析）。旧 mid_lane 键
        # 只在监视方案缺省映射里消费（旧开关 → monitor 档）；lane 本身不再
        # 起作用（resolve_lanes 对照面已随死代码删除）。
        mid_lane_on = False
        long_lane_on = False
    except ValueError as exc:
        return RequestError(400, {"error": str(exc)})
    # 失败转接管（默认 OFF）：自动判定头确认 error（模型判断失败）时不自动停机，
    # 转而按本 run 的接管设定（回放/理由门）发起人工接管——回放开着就先进 replay
    # 相位等回放操作。人工头
    # 自己决定终局与接管，规则头没有模型失败判定可转。
    takeover_on_error = bool(req.get("takeover_on_error", False))
    if takeover_on_error and watcher_type in ("human", "rules"):
        if "takeover_on_error" in raw_keys:
            return RequestError(400, {
                "error": "takeover_on_error 仅自动判定头（Link）支持；"
                         "人工 Watcher 的失败点击直接终局、规则方案没有模型失败判定"
                         "可转，两者的接管都由操作员自己决定",
            })
        takeover_on_error = False
    if takeover_on_error and watcher_scheme in EXTERNAL_WATCHER_SCHEMES:
        # Agent/none runs have no built-in judge that could own an automatic
        # error→takeover request.  Human takeover remains a separate control.
        if "takeover_on_error" in raw_keys:
            return RequestError(400, {
                "error": "takeover_on_error 需要平台内置判定头；agent/none "
                         "没有判定子进程，失败/接管由调用方或操作员显式选择",
            })
        takeover_on_error = False
    try:
        link_prompt_profile = validate_link_prompt_profile(
            req.get("link_prompt_profile", DEFAULT_LINK_PROMPT_PROFILE))
    except ValueError as exc:
        return RequestError(400, {"error": str(exc)})
    if run_mode != "vla" and watcher_type == "vlm" and watcher_backend == "kimi":
        url = str(req.get("vlm_base_url") or VLM_BASE_URL_DEFAULT).strip()
        model = str(req.get("vlm_model") or VLM_MODEL_DEFAULT).strip()
        source_choice = req.get("vlm_source")
        use_brain = source_choice == "brain" or (
            not source_choice and not url and not model and brain_vision.configured())
        if use_brain:
            req.update(vlm_base_url=brain_vision.BRAIN_VISION_URL,
                       vlm_model=brain_vision.BRAIN_VISION_MODEL, vlm_api_key="")
        elif not url or not model:
            missing = " / ".join(key for key, value in
                                 (("vlm_base_url", url), ("vlm_model", model)) if not value)
            return RequestError(400, {
                "error": f"模型判定需配置 {missing}。请成对提供模型地址和模型名称。",
            })
        elif not (str(req.get("vlm_api_key") or "").strip() or
                  os.environ.get("VLM_WATCHER_API_KEY") or os.environ.get("CEREBELLUM_VLM_API_KEY")):
            warnings = req.get("_run_warnings")
            if isinstance(warnings, list):
                warnings.append(
                    "判定模型密钥未配置。需要鉴权的独立模型请通过平台设置、请求或 VLM_WATCHER_API_KEY 提供密钥。")
    # 指令清单约束（§4.2）：多步序列必须有判定者推进（run_mode=vla 无 watcher，
    # 清单无法推进——VLA 只能盲跑单指令）。sequencer 在 Link(Kimi VLM)/人工
    # 两个判定头上均已实现：确认 non-final complete 推进 active 步、末步确认
    # 才终局。
    if instructions and len(instructions) > 1:
        if run_mode == "vla":
            return RequestError(400, {
                "error": "多指令清单必须启用 watcher（自动或人工判定）；仅 VLA 模式只能发单指令",
            })
        if watcher_scheme == "none":
            return RequestError(400, {
                "error": "多指令清单需要一个判定者推进子步；watcher_scheme=none "
                         "是被动执行，没有 complete 票，请改用 agent/自动/人工判定",
            })
    # 纠错（mistake → 临时纠偏，§4.2）：Link(Kimi VLM) 与人工交互判定实现；tri-state
    # 同停机权——null/未发 = watcher 自身 env 链（默认 OFF）。两条 400 只针对
    # 显式请求（raw_keys 带 correction）的教学报错；请求未带时 true 只能来自保存
    # 的平台默认——按 §4.2「仅 Link 方案生效」对此静默丢弃，否则在 Link 下保存过
    # 纠错默认后，人工/vla-only 的每个 /run 都会被静默合并进来的默认挡死，
    # 而表单在非 Link 方案下根本不渲染纠错开关，操作员无从得知要回去关哪个字段。
    correction = _tri_bool(req, "correction")
    if correction is True and "correction" not in raw_keys and (
            watcher_type != "vlm" or watcher_backend != "kimi" or run_mode == "vla"):
        correction = None
    correction_supported = watcher_type == "human" or (
        watcher_type == "vlm" and watcher_backend == "kimi")
    if correction is True and not correction_supported:
        return RequestError(400, {"error": "纠错仅 Link / Wall Brain（Kimi VLM）或人工判定支持"})
    if correction is True and run_mode == "vla":
        return RequestError(400, {"error": "纠错需要 watcher（run_mode=vla 无判定进程）"})
    # 判定状态圈选（watcher_states）：能力上限（注册表方案的 supported_states，
    # 见 watcher_registry.state_capability；2026-10 起三方案全三态——规则方案的
    # 失败票由「无运动判失败」规则产出）内圈选本次启用哪些判定状态；null/未发
    # = 能力全量（旧调用行为不变）。未启用的状态：自动判定头（Link）把
    # 模型给的该状态降级为 ongoing，人工点击被服务端 400 拒绝；纠错等依赖
    # mistake、无运动判失败等依赖 error 的衍生能力联动关闭。
    if run_mode == "vla" and req.get("watcher_states") not in (None, ""):
        return RequestError(400, {
            "error": "watcher_states 需要 watcher（run_mode=vla 无判定进程，无可圈选状态）",
        })
    watcher_capability = state_capability(watcher_type, watcher_backend,
                                          watcher_scheme)
    watcher_states, watcher_states_err = validate_watcher_states(
        req.get("watcher_states"), watcher_capability)
    if watcher_states_err and "watcher_states" not in raw_keys:
        # 合并层哲学（与 correction 同款）：非法值来自保存的平台默认而非本次显式
        # 请求时静默丢弃——操作员保存过与当前方案冲突的圈选，不该被每个
        # /run 挡死；显式请求则 400 教学报错。
        watcher_states, watcher_states_err = None, None
    if watcher_states_err:
        return RequestError(400, {"error": watcher_states_err})
    enabled_states = watcher_states if watcher_states is not None else watcher_capability
    # 纠错衍生自 mistake：本次未启用 mistake（方案不支持 / 预设声明 / 本次未勾选）
    # 时，显式 correction=true 是矛盾请求——400 教学报错；来自保存的默认则按上
    # 文「仅 Link 生效」同一哲学静默丢弃（表单在对应方案下根本不渲染该开关）。
    if correction is True and "mistake" not in enabled_states:
        if "correction" in raw_keys:
            return RequestError(400, {
                "error": "纠错依赖 mistake 判定状态：本次未启用 mistake（方案不支持或未勾选）",
            })
        correction = None
    # 判定首帧来源（judge_initial_frame）：off / instruction（子步开始帧，历史
    # 默认）/ task（整条 run 的第一帧）；旧布尔 wire（true/false）继续接受。
    # 合并哲学与 watcher_states 同款：显式请求带非法值 → 400 教学；非法值来自
    # 保存的平台默认 → 静默丢弃（回落到 watcher 自己的 env 链），不挡发车。
    try:
        initial_frame_mode = normalize_initial_frame(req.get("judge_initial_frame"))
    except ValueError as exc:
        if "judge_initial_frame" in raw_keys:
            return RequestError(400, {"error": str(exc)})
        initial_frame_mode = None
    req["judge_initial_frame"] = initial_frame_mode
    # 接管等效判定（系统设置 · 接管）：开 = 实体键接管成功时按选定判定状态同记
    # 一笔人工判定（等效网页按下该判定键，事件带 takeover 底稿：回放标注「接管
    # 触发」）；关（缺省）= 接管只是接管，回看标识保持「接管」，不挂判定标记。
    # 门控（与 correction 同款合并哲学）：等效目标必须已启用（方案能力上限 ∩
    # 本次圈选）——显式请求冲突 400 教学报错；保存的默认与新方案冲突则静默关
    # 等效，不挡发车。
    takeover_judge_equivalent = req.get("takeover_judge_equivalent")
    if takeover_judge_equivalent is None:
        takeover_judge_equivalent = False
    if not isinstance(takeover_judge_equivalent, bool):
        return RequestError(400, {
            "error": f"takeover_judge_equivalent 需为布尔（收到 {takeover_judge_equivalent!r}）；缺省 false = 接管不挂判定",
        })
    takeover_judge_equivalent_state = str(
        req.get("takeover_judge_equivalent_state") or "").strip().lower()
    if not takeover_judge_equivalent_state:
        takeover_judge_equivalent_state = "mistake"
    if takeover_judge_equivalent_state not in WATCHER_STATE_VOCAB:
        return RequestError(400, {
            "error": (f"takeover_judge_equivalent_state 需为判定状态之一"
                      f"（{'/'.join(WATCHER_STATE_VOCAB)}，收到 "
                      f"{takeover_judge_equivalent_state!r}）"),
        })
    if takeover_judge_equivalent:
        if takeover_judge_equivalent_state not in enabled_states:
            if ("takeover_judge_equivalent" in raw_keys
                    or "takeover_judge_equivalent_state" in raw_keys):
                return RequestError(400, {
                    "error": (f"接管等效目标「{takeover_judge_equivalent_state}」本次未启用"
                              f"（方案能力上限：{'/'.join(watcher_capability)}；本次圈选："
                              f"{'/'.join(enabled_states) if enabled_states else '（空）'}）——"
                              "先在「Watcher 方案」圈选启用对应判定状态，或关闭接管等效"),
                })
            takeover_judge_equivalent = False
    mistake_confirm_n = 0
    if req.get("mistake_confirm_n") not in (None, ""):
        try:
            mistake_confirm_n = int(req.get("mistake_confirm_n"))
        except (TypeError, ValueError):
            mistake_confirm_n = -1
        if isinstance(req.get("mistake_confirm_n"), bool) \
                or not 1 <= mistake_confirm_n <= 5:
            return RequestError(400, {
                "error": f"mistake_confirm_n 需为 [1, 5] 的整数（收到 {req.get('mistake_confirm_n')!r}）",
            })
    correction_cycles = 0
    if req.get("correction_cycles") not in (None, ""):
        try:
            correction_cycles = int(req.get("correction_cycles"))
        except (TypeError, ValueError):
            correction_cycles = -1
        if isinstance(req.get("correction_cycles"), bool) \
                or not 1 <= correction_cycles <= 30:
            return RequestError(400, {
                "error": f"correction_cycles 需为 [1, 30] 的整数（收到 {req.get('correction_cycles')!r}）",
            })
    max_corrections_per_step = 0
    if req.get("max_corrections_per_step") not in (None, ""):
        try:
            max_corrections_per_step = int(req.get("max_corrections_per_step"))
        except (TypeError, ValueError):
            max_corrections_per_step = -1
        if isinstance(req.get("max_corrections_per_step"), bool) \
                or not 1 <= max_corrections_per_step <= 10:
            return RequestError(400, {
                "error": f"max_corrections_per_step 需为 [1, 10] 的整数（收到 {req.get('max_corrections_per_step')!r}）",
            })
    # run_mode=watcher 不起 VLA 进程（launch 侧本就对 watcher 模式不解析
    # vla_option）：出厂注册表可能为空（新装未接入任何 VLA 时），不能因此
    # 挡住 watcher 判定。joint / vla 模式必须解析到已知后端。
    vla_backend = str(req.get("vla_backend") or "").strip().lower()
    if run_mode != "watcher":
        vla_backend = vla_backend or _vla_backends()["default"].strip().lower()
        vla_by_id = _vla_backends()["by_id"]
        if vla_backend not in vla_by_id:
            if not vla_by_id:
                return RequestError(400, {
                    "error": "未配置 VLA 后端，请先在 WebUI 接入 VLA 后端（POST /vla/backends）",
                })
            return RequestError(400, {
                "error": "未知 VLA：" + vla_backend
                         + "；可选：" + ", ".join(vla_by_id),
            })
    # Judge cadence override: validate BEFORE the run-lock/preflight so a typo or an
    # out-of-range value gets a clean 400 without touching the robot chain. absent /
    # null / "" = inherit the watcher's env chain; anything else must be a finite
    # number inside the watcher's own dispatch clamp [0.1, 10] Hz.
    judge_interval_s = 0.0
    if req.get("judge_interval_s") not in (None, ""):
        try:
            judge_interval_s = float(req.get("judge_interval_s"))
        except (TypeError, ValueError):
            judge_interval_s = float("nan")
        if not math.isfinite(judge_interval_s) or not 0.1 <= judge_interval_s <= 10.0:
            return RequestError(400, {
                "error": f"judge_interval_s 需在 [0.1, 10] 秒之间（收到 {req.get('judge_interval_s')!r}）；每 2 秒判定一次填 2",
            })
    elif req.get("judge_hz") not in (None, ""):
        try:
            legacy_hz = float(req.get("judge_hz"))
        except (TypeError, ValueError):
            legacy_hz = float("nan")
        if not math.isfinite(legacy_hz) or not 0.1 <= legacy_hz <= 10.0:
            return RequestError(400, {
                "error": f"judge_hz（旧字段）需在 [0.1, 10] 次/秒之间（收到 {req.get('judge_hz')!r}）",
            })
        judge_interval_s = 1.0 / legacy_hz
    # VLA 单拍推理硬超时（秒）：absent/null/"" = 不下发，motion_loop 走自己的
    # env 链（CEREBELLUM_VLA_TIMEOUT_S → 120；compose 注入默认 3）。显式值在
    # [1, 600] 早退 400（与 judge_interval_s 同款先发校验，不碰机器人链路）。
    vla_timeout_s = 0.0
    if req.get("vla_timeout_s") not in (None, ""):
        try:
            vla_timeout_s = float(req.get("vla_timeout_s"))
        except (TypeError, ValueError):
            vla_timeout_s = float("nan")
        if not math.isfinite(vla_timeout_s) or not 1.0 <= vla_timeout_s <= 600.0:
            return RequestError(400, {
                "error": f"vla_timeout_s 需在 [1, 600] 秒之间（收到 {req.get('vla_timeout_s')!r}）；自建慢推理主机建议 30～120",
            })
    # Monitor 旋钮的 legacy 外部调用路径：顶层 mid_term_s / long_term_midterms
    # 继续受理（老卡与 link 参数提升链喂的就是这对键），落到监视进程节奏/内置
    # 长期压缩段数上；新调用方走 monitor_params。
    mid_term_s = 0.0
    if req.get("mid_term_s") not in (None, ""):
        try:
            mid_term_s = float(req.get("mid_term_s"))
        except (TypeError, ValueError):
            mid_term_s = float("nan")
        if not math.isfinite(mid_term_s) or not 1.0 <= mid_term_s <= 300.0:
            return RequestError(400, {"error": f"mid_term_s 需在 [1, 300] 秒之间（收到 {req.get('mid_term_s')!r}）"})
    long_term_midterms = 0
    if req.get("long_term_midterms") not in (None, ""):
        try:
            long_term_midterms = int(req.get("long_term_midterms"))
        except (TypeError, ValueError):
            long_term_midterms = 0
        if not 1 <= long_term_midterms <= 60:
            return RequestError(400, {"error": f"long_term_midterms 需在 [1, 60] 段中期摘要之间（收到 {req.get('long_term_midterms')!r}）"})
    # 监视模型可独立覆盖 Brain 默认。
    # 密钥同判定纪律：不落 settings、不记默认，随 /run 传输（卡片为显式交付
    # 通道）；故也不允许塞进 monitor_params 信封（run.json 会整包回显、泄密钥）。
    monitor_vlm_base_url = str(req.get("monitor_vlm_base_url") or "").strip()
    monitor_vlm_model = str(req.get("monitor_vlm_model") or "").strip()
    monitor_vlm_api_key = str(req.get("monitor_vlm_api_key") or "").strip()
    if req.get("monitor_vlm_source") != "brain" and bool(monitor_vlm_base_url) != bool(monitor_vlm_model):
        return RequestError(400, {
            "error": "monitor_vlm_base_url 与 monitor_vlm_model 需成对给"
                     "（同时留空即使用 Brain 默认视觉模型）",
        })
    # ---------- Monitor 方案（2026-09，与判定方式正交的独立监视通道） ----------
    # 中期记忆的唯一棚已从判定方案迁为 Monitor：独立监视进程中期观察、产出
    # 只走邮件（阶段汇报=低等级、监视规则命中=重要件、抄送自己=watcher 判定
    # 上下文）。wire 键：monitor（none|mid_term）+ monitor_params（dict）。
    # 旧 mid_lane/memory 布尔键按映射兼容（true→mid_term、false→none）；
    # 两者显式矛盾 = 400 教学（保存的默认按映射静默落地，与 cadence 同款
    # 合并哲学）。
    monitor_raw = req.get("monitor")
    monitor = None
    if monitor_raw not in (None, ""):
        monitor = str(monitor_raw).strip().lower()
        if monitor not in ("none", "mid_term"):
            return RequestError(400, {
                "error": f"monitor 需为 none/mid_term（收到 {monitor_raw!r}）；"
                         "mid_term = 独立监视进程的中期观察（旧「中期层」迁此）",
            })
    _legacy_mid = req.get("mid_lane")
    if _legacy_mid is None:
        _legacy_mid = req.get("memory")
    if monitor is None:
        if isinstance(_legacy_mid, bool):
            monitor = "mid_term" if _legacy_mid and watcher_type == "vlm" else "none"
        else:
            monitor = "mid_term" if watcher_type == "vlm" else "none"
    elif isinstance(_legacy_mid, bool) and ("mid_lane" in raw_keys
                                            or "memory" in raw_keys):
        legacy_mapped = "mid_term" if _legacy_mid and watcher_type == "vlm" else "none"
        if legacy_mapped != monitor:
            return RequestError(400, {
                "error": "中期记忆已迁入 Monitor 方案：monitor 与旧 mid_lane/memory "
                         "开关二选一（显式矛盾：monitor="
                         f"{monitor}，旧开关={_legacy_mid}）",
            })
    if watcher_scheme in EXTERNAL_WATCHER_SCHEMES:
        # agent/none launch no observation child.  An explicit monitor request
        # is a contradiction; a saved mid_term default is dropped silently so
        # it cannot require monitor VLM credentials or spawn a hidden process.
        if "monitor" in raw_keys and monitor == "mid_term":
            return RequestError(400, {
                "error": "Monitor 需要平台内置判定/监视进程；watcher_scheme="
                         "agent/none 不启动该进程，请设 monitor=none",
            })
        monitor = "none"
    # 模型判定默认读取 Brain 副本，并在 Monitor 开启时读取它的长期摘要。
    # 旧三档模式和显式布尔开关继续覆盖缺省值。
    _bridge_raw = req.get("long_memory_bridge")
    _builtin_raw = req.get("long_memory_builtin")
    _bridge_explicit = "long_memory_bridge" in raw_keys
    _builtin_explicit = "long_memory_builtin" in raw_keys
    _mode_explicit = "long_memory_mode" in raw_keys
    _has_new = _bridge_raw is not None or _builtin_raw is not None
    if (_bridge_explicit or _builtin_explicit) and _mode_explicit:
        return RequestError(400, {
            "error": "长期记忆新开关（long_memory_bridge / long_memory_builtin）"
                     "与旧 long_memory_mode 二选一（显式矛盾请求）",
        })
    if (_bridge_explicit or _builtin_explicit or _mode_explicit) \
            and run_mode == "vla":
        return RequestError(400, {
            "error": "长期记忆需要 watcher（run_mode=vla 无判定进程）",
        })
    _builtin_explicit_req = False
    monitor_summary_default = watcher_type == "vlm" and monitor == "mid_term"
    if run_mode == "vla":
        # 无 watcher 的 run 无处消费长期记忆：保存的默认静默不起作用
        # （显式请求已在上面 400 教学）。
        long_memory_bridge = False
        long_memory_builtin = False
    elif _bridge_explicit or _builtin_explicit \
            or (not _mode_explicit and _has_new):
        for _key, _val in (("long_memory_bridge", _bridge_raw),
                           ("long_memory_builtin", _builtin_raw)):
            if _val is not None and not isinstance(_val, bool):
                return RequestError(400, {
                    "error": f"{_key} 需为布尔（收到 {_val!r}）",
                })
        long_memory_bridge = _bridge_raw if _bridge_raw is not None else True
        long_memory_builtin = _builtin_raw if _builtin_raw is not None else monitor_summary_default
        _builtin_explicit_req = _builtin_explicit
    elif req.get("long_memory_mode") not in (None, ""):
        _mm_mode = str(req.get("long_memory_mode")).strip().lower() or "bridge"
        if _mm_mode not in ("bridge", "builtin", "off"):
            return RequestError(400, {
                "error": f"long_memory_mode 需为 bridge/builtin/off"
                         f"（收到 {req.get('long_memory_mode')!r}）；"
                         "bridge=大脑权威副本通讯，builtin=Monitor 定期压缩"
                         "叙述，off=两者都关",
            })
        long_memory_bridge = _mm_mode == "bridge"
        long_memory_builtin = _mm_mode == "builtin"
        _builtin_explicit_req = _mode_explicit and _mm_mode == "builtin"
    else:
        long_memory_bridge = True
        long_memory_builtin = monitor_summary_default
    # 内置 = Monitor 叙述的定期压缩：只有 Link（vlm）判定头吃得到，且需监视
    # 进程在场。显式要内置 + 不可能有 Monitor（规则/人工头）= 400 教学；
    # 保存的默认碰上 = 静默降级关（不挡方案，与 correction 同纪律）。
    if long_memory_builtin and watcher_type != "vlm":
        if _builtin_explicit_req:
            return RequestError(400, {
                "error": "内置长期记忆 = Monitor 叙述的定期压缩（判定上下文），"
                         "仅 Link 自动判定头支持；请改用通讯档"
                         "（long_memory_bridge）或两者都关",
            })
        long_memory_builtin = False
    # 通讯档桥：仅 Link（vlm）判定头读得了桥副本——规则/人工头 argv 落地
    # 即无人消费（rules 不下发，human_watcher parse_known_args 吞掉）。显式
    # 带桥（或 legacy mode=bridge）= 400 教学（RUN_API 口径：台账不再记骗人
    # 的 long_lane=true）；保存的 Link 默认静默剥离。
    if watcher_type != "vlm" and long_memory_bridge:
        if _bridge_explicit or (_mode_explicit
                                and str(req.get("long_memory_mode") or "").strip().lower()
                                == "bridge"):
            return RequestError(400, {
                "error": "通讯档长期记忆桥 = 读大脑权威副本进判定上下文，"
                         "仅 Link 自动判定头支持；请关桥"
                         "（long_memory_bridge=false / long_memory_mode=off）"
                         "或改用 Link 判定头",
            })
        long_memory_bridge = False
    if long_memory_builtin and monitor != "mid_term":
        if "monitor" in raw_keys:
            if _builtin_explicit_req:
                return RequestError(400, {
                    "error": "内置长期记忆 = Monitor 叙述的定期压缩，需要开启 "
                             "Monitor（monitor=mid_term）；或改用通讯档"
                             "（long_memory_bridge）",
                })
            # 显式 monitor 赢过保存的内置铺底（合并哲学：显式请求键恒赢，
            # 保存的默认不挡方案）。
            long_memory_builtin = False
        else:
            # 显式/保存的内置赢过未显式的 monitor 铺底。
            monitor = "mid_term"
    if monitor == "mid_term":
        if run_mode == "vla":
            if "monitor" in raw_keys:
                return RequestError(400, {
                    "error": "Monitor 需要 watcher（run_mode=vla 无判定进程可读其上下文）",
                })
            monitor = "none"
    monitor_params: dict = {}
    if monitor == "mid_term":
        _mp_raw = req.get("monitor_params")
        if _mp_raw in (None, ""):
            _mp_raw = {}
        if not isinstance(_mp_raw, dict):
            return RequestError(400, {
                "error": f"monitor_params 需为对象（收到 {_mp_raw!r}）",
            })
        monitor_params = dict(_mp_raw)

        def _mp_float(key, lo, hi):
            if monitor_params.get(key) in (None, ""):
                return None
            try:
                value = float(monitor_params[key])
            except (TypeError, ValueError):
                value = float("nan")
            if not math.isfinite(value) or not lo <= value <= hi:
                raise ValueError(
                    f"monitor_params.{key} 需在 [{lo:g}, {hi:g}] 之间"
                    f"（收到 {monitor_params[key]!r}）")
            return value

        def _mp_int(key, lo, hi):
            if monitor_params.get(key) in (None, ""):
                return None
            try:
                value = int(monitor_params[key])
            except (TypeError, ValueError):
                value = None
            if isinstance(monitor_params[key], bool) or value is None \
                    or not lo <= value <= hi:
                raise ValueError(
                    f"monitor_params.{key} 需为 [{lo}, {hi}] 整数"
                    f"（收到 {monitor_params[key]!r}）")
            return value

        try:
            # 观察节奏（多久看一次）与观察窗口（一次看多长）各自成带：窗口可以
            # 大于节奏（重叠），所以两者不做交叉校验——重叠是特性不是错误。
            for _k in ("mid_term_s", "interval_s", "window_s"):
                cleaned = _mp_float(_k, 1.0, 300.0)
                if cleaned is not None:
                    monitor_params[_k] = cleaned
            for _k in ("alert_cooldown_s",):
                cleaned = _mp_float(_k, 0.0, 3600.0)
                if cleaned is not None:
                    monitor_params[_k] = cleaned
            # mid_frames 是更早的帧数键（1 fps 采集 ⇒ 值即秒数），保留兼容。
            for _k in ("mid_frames",):
                cleaned = _mp_int(_k, 1, 120)
                if cleaned is not None:
                    monitor_params[_k] = cleaned
            for _k in ("details",):
                cleaned = _mp_int(_k, 0, 10)
                if cleaned is not None:
                    monitor_params[_k] = cleaned
            for _k in ("report_level", "alert_level"):
                cleaned = _mp_int(_k, 1, 3)
                if cleaned is not None:
                    monitor_params[_k] = cleaned
        except ValueError as exc:
            return RequestError(400, {"error": str(exc)})
        if "history_continuity" in monitor_params \
                and monitor_params["history_continuity"] is not None \
                and not isinstance(monitor_params["history_continuity"], bool):
            return RequestError(400, {
                "error": "monitor_params.history_continuity 需为布尔"
                         f"（收到 {monitor_params['history_continuity']!r}）",
            })
        _layout = monitor_params.get("layout")
        if _layout not in (None, ""):
            _layout = str(_layout).strip().lower()
            if _layout not in ("grid", "panels"):
                return RequestError(400, {
                    "error": f"monitor_params.layout 需为 grid/panels（收到 {_layout!r}）",
                })
            monitor_params["layout"] = _layout
        # Monitor 思考自成一体（2026-10 解耦）：thinking = 叙述思考总开关，
        # thinking_mid / thinking_long 为两档细分（缺省继承总开关）；不再回看
        # 判定侧顶层键或 env。
        for _k in ("thinking", "thinking_mid", "thinking_long"):
            if _k in monitor_params and monitor_params[_k] is not None \
                    and not isinstance(monitor_params[_k], bool):
                return RequestError(400, {
                    "error": f"monitor_params.{_k} 需为布尔"
                             f"（收到 {monitor_params[_k]!r}）",
                })
        for _k, _cap in (("watch_rules", 4000), ("vlm_base_url", 300),
                         ("vlm_model", 200)):
            if monitor_params.get(_k) is not None:
                value = str(monitor_params[_k])
                if len(value) > _cap:
                    return RequestError(400, {
                        "error": f"monitor_params.{_k} 最长 {_cap} 字符",
                    })
                monitor_params[_k] = value.strip() if _k != "watch_rules" else value
        if "vlm_api_key" in monitor_params:
            return RequestError(400, {
                "error": "monitor_params.vlm_api_key 不在此——监视模型密钥走顶层 "
                         "monitor_vlm_api_key（不落 run.json/settings，随卡交付）",
            })
        url = str(monitor_params.get("vlm_base_url") or monitor_vlm_base_url).strip()
        model = str(monitor_params.get("vlm_model") or monitor_vlm_model).strip()
        monitor_source = req.get("monitor_vlm_source")
        if monitor_source == "brain" or (
                not monitor_source and not url and not model and brain_vision.configured()):
            monitor_params.pop("vlm_base_url", None)
            monitor_params.pop("vlm_model", None)
            monitor_vlm_base_url = brain_vision.BRAIN_VISION_URL
            monitor_vlm_model = brain_vision.BRAIN_VISION_MODEL
            monitor_vlm_api_key = ""
        elif not url or not model:
            missing = " / ".join(key for key, value in
                                 (("monitor_vlm_base_url", url), ("monitor_vlm_model", model)) if not value)
            return RequestError(400, {
                "error": f"Monitor 中期观察需配置 {missing}。请成对提供模型地址和模型名称。",
            })
    # watcher 进程内记忆车道已整链退役（2026-10）：中期唯一来源 = Monitor
    # 邮件；长期 = 桥副本（通讯）+ Monitor tier=long 邮件（内置），watcher
    # 进程内不再压缩。lane 字段只作 run.json 台账展示（= 本 run 有长期来源）。
    long_lane_on = long_memory_bridge or long_memory_builtin
    # 主判定连判防抖（「连续 N 次同向终局判定才算真的判定」）：0/未带 = 判定头自身
    # 默认（Link watcher.py 的 VLM_WATCHER_CONFIRM_N≈2）。人工判定没有连判概念，
    # 直接忽略。
    confirm_n = 0
    if req.get("confirm_n") not in (None, ""):
        try:
            confirm_n = int(req.get("confirm_n"))
        except (TypeError, ValueError):
            confirm_n = -1
        if isinstance(req.get("confirm_n"), bool) or not 1 <= confirm_n <= 10:
            return RequestError(400, {
                "error": f"confirm_n 需为 [1, 10] 的整数（收到 {req.get('confirm_n')!r}）；连续 3 次同向判定才终局填 3",
            })
    # 确认次数按方案各自建制（用户定调）：人工/人工辅助连击、Link 滑窗
    # （最近 N 判内触发 M 次）。0/未带 = 落 confirm_n
    # （兼容兜底）→ 判定头自带默认。/run 显式带值即覆盖 settings 铺底。
    def _int_band(key, hi, hint):
        if req.get(key) in (None, ""):
            return 0, None
        raw = req.get(key)
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            parsed = -1
        # bool/非整浮点既算不合法（与 settings 清洗同口径；int() 静默截断
        # 1.5→1 会把错误输入悄悄放行）。
        if isinstance(raw, bool) \
                or (isinstance(raw, float) and raw != parsed) \
                or not 1 <= parsed <= hi:
            return -1, {
                "error": f"{key} 需为 [1, {hi}] 的整数（收到 {raw!r}）；{hint}",
            }
        return parsed, None
    human_confirm_n, err = _int_band("human_confirm_n", 10, "连续 N 次同向点击才确认，防误触")
    if err is not None:
        return RequestError(400, err)
    link_confirm_n, err = _int_band("link_confirm_n", 10, "滑窗内同向终局满 N 判才确认")
    if err is not None:
        return RequestError(400, err)
    link_confirm_window, err = _int_band("link_confirm_window", 20, "滑窗长度（判数），自动不小于触发次数")
    if err is not None:
        return RequestError(400, err)
    # SAM3 box grounding（测试台可选观测项）：非空 prompt 即开。每次 VLA 调用前
    # 对主相机（camera_front）做一次 detect_object 框定位；检出与否都不影响
    # VLA 调用（not_found 只会写进 cycle_grounding 日志）。无需 grounding 时
    # 省略该字段（或传空串），零开销。
    grounding_prompt = str(req.get("grounding_prompt") or "").strip()
    if len(grounding_prompt) > 200:
        return RequestError(400, {
            "error": f"grounding_prompt 过长（{len(grounding_prompt)} 字符，上限 200）——SAM3 的 prompt 是短语级物体描述",
        })
    grounding_threshold = 0.5
    if req.get("grounding_threshold") not in (None, ""):
        try:
            grounding_threshold = float(req.get("grounding_threshold"))
        except (TypeError, ValueError):
            grounding_threshold = float("nan")
        if not math.isfinite(grounding_threshold) \
                or not 0.05 <= grounding_threshold <= 0.95:
            return RequestError(400, {
                "error": f"grounding_threshold 需在 [0.05, 0.95] 之间（收到 {req.get('grounding_threshold')!r}）；0.3 宽松、0.7 严格",
            })
    # RTC 重叠推理（real-time chunking）：tri-state——absent/null = settings
    # 默认。生效与否还要注册表后端声明 rtc:true（_launch_run 内裁决、run.json
    # 记录实值）；未声明 RTC 的后端开启此项不报错，只静默降级串行。
    rtc = _tri_bool(req, "rtc")
    if rtc is None:
        rtc = bool(settings_snapshot.get("rtc", False))
    # 归位判断（数采/调试快线）：双臂关节零位「离位再收回」触发时把该轮判定
    # 替换为 complete（home_judge.py 状态机；缺省关）。判定节奏与确认次数完全
    # 跟随当前判定方案（Link 判定间隔+滑窗 confirm_n），无独立调节参数；
    # 唯一旋钮 = 零位容差（度）。
    # 判定方式建制（用户定调 2026-09）：归位判断是「完成票」规则槽位——
    #   · Link 方案：勾选 = 规则兜底，辅助模型判定（触发轮替换为 complete 票）；
    #   · 人工方案：不需要规则兜底——人判的就是终局，自动票不入场（显式带
    #     home_judge=true 是矛盾请求 → 400 教学报错；保存的默认静默丢弃，
    #     与 correction 同款合并哲学。2026-09 前人工头的 0.8s 平台合成票支路
    #     已随本建制整链移除）；
    #   · 规则方案：规则即判定来源——归位判完成 / 无运动判失败（2026-10）至少
    #     启用一项，否则无票可投（400 教学报错）。
    home_judge = req.get("home_judge")
    if home_judge is None:
        home_judge = False
    if not isinstance(home_judge, bool):
        return RequestError(400, {
            "error": f"home_judge 需为布尔（收到 {home_judge!r}）；归位判断开关",
        })
    if watcher_type == "human" and home_judge:
        if "home_judge" in raw_keys:
            return RequestError(400, {
                "error": "人工判定不需要规则兜底（home_judge）：人判的就是终局，"
                         "自动归位票不入场。请关闭归位判断，或改用 Link 兜底 / 规则判定方案",
            })
        home_judge = False
    if watcher_scheme in EXTERNAL_WATCHER_SCHEMES and home_judge:
        # Agent/none runs deliberately launch no platform judge process, so a
        # home-rule ticket would never be produced.  Explicit true is a
        # contradiction; an inherited saved default is dropped like the other
        # scheme-specific defaults.
        if "home_judge" in raw_keys:
            return RequestError(400, {
                "error": "归位判断（home_judge）需要平台内置判定头；"
                         "watcher_scheme=agent/none 不启动判定进程，"
                         "请关闭该规则或改用 link/rules",
            })
        home_judge = False
    # 无运动判失败（motion_judge，2026-10 建制）：规则判定方案的失败判定规则——
    # 双臂持续无运动（任一关节累计位移超阈值记一次运动）达到判定时长的判定轮
    # 投 error 票（走本道滑窗 confirm_n 确认，与归位触发同一通道）。判定方式
    # 建制与归位判断同款：
    #   · 仅规则判定方案支持——Link 的失败判定由模型给出、人工判定人判终局，
    #     非规则方案显式带 true 是矛盾请求 → 400 教学报错；保存的默认静默丢弃
    #     （与 correction/home_judge 同款合并哲学）；
    #   · 依赖「失败」（error）判定状态：本次未启用 error 时显式 true → 400
    #     教学（表单侧「失败」未圈选时本开关置灰并回落关闭）；保存的默认静默
    #     丢弃（enabled_states 在上方 watcher_states 校验后已就绪）。
    motion_judge = req.get("motion_judge")
    if motion_judge is None:
        motion_judge = False
    if not isinstance(motion_judge, bool):
        return RequestError(400, {
            "error": f"motion_judge 需为布尔（收到 {motion_judge!r}）；无运动判失败开关",
        })
    if watcher_type != "rules" and motion_judge:
        if "motion_judge" in raw_keys:
            return RequestError(400, {
                "error": "无运动判失败（motion_judge）仅规则判定方案支持：Link 的"
                         "失败判定由模型给出、人工判定人判终局。请关闭本规则，"
                         "或改用规则判定方案",
            })
        motion_judge = False
    if motion_judge and "error" not in enabled_states:
        if "motion_judge" in raw_keys:
            return RequestError(400, {
                "error": "无运动判失败（motion_judge）依赖「失败」（error）判定状态："
                         "本次未启用 error（方案不支持或未在判定状态圈选勾选）——"
                         "先圈选「失败」，或关闭本规则",
            })
        motion_judge = False
    # 归位判完成的镜像弃权门（2026-09-19 活锁门禁）：规则方案下 home_judge 是
    # 唯一的 complete 来源——本次未启用 complete 且未启用无运动判失败时，规则
    # 头永远投不出终局票（归位弃权、合成票恒 ongoing），run 只能靠外部手段
    # 结束。显式 true → 400 教学；保存的默认静默丢弃（与 motion_judge×error
    # 同款合并哲学，丢弃后由下方「至少一项规则」门兜底）。home+motion 只圈
    # error 的组合放行——motion 超时 error 票可终结 run，不归本门禁。
    if watcher_type == "rules" and home_judge \
            and "complete" not in enabled_states and not motion_judge:
        if "home_judge" in raw_keys:
            return RequestError(400, {
                "error": "归位判完成（home_judge）依赖「完成」（complete）判定状态："
                         "本次未启用 complete（方案不支持或未在判定状态圈选勾选）——"
                         "先圈选「完成」、启用无运动判失败（motion_judge），"
                         "或关闭本规则",
            })
        home_judge = False
    if watcher_type == "rules" and not home_judge and not motion_judge:
        return RequestError(400, {
            "error": "规则判定方案需要启用至少一项规则（归位判完成 home_judge / "
                     "无运动判失败 motion_judge）：未启用任何规则的规则方案没有判定来源",
        })
    home_judge_tolerance_deg = home_judge_module.DEFAULT_TOLERANCE_DEG
    if req.get("home_judge_tolerance_deg") not in (None, ""):
        try:
            home_judge_tolerance_deg = float(req.get("home_judge_tolerance_deg"))
        except (TypeError, ValueError):
            home_judge_tolerance_deg = float("nan")
        lo, hi = home_judge_module.TOLERANCE_BAND_DEG
        if not math.isfinite(home_judge_tolerance_deg) \
                or not lo <= home_judge_tolerance_deg <= hi:
            return RequestError(400, {
                "error": f"home_judge_tolerance_deg 需在 [{lo}, {hi}] 度之间（收到 {req.get('home_judge_tolerance_deg')!r}）；每关节零位容差",
            })
    # home 球心（位姿标定 v7，米扁平表 双臂末端 xyz 恒 6 元）。合并层视图上
    # 直接摘：显式带值请求赢，缺省/null 落 settings 仓（/home-judge/calibrate
    # 端点写入）；home_judge 关 = 整链无效，强制 None。标定存在即「末端位置
    # 落球 = 归位」位姿模式，关节容差在该模式下不参与判定。
    home_judge_ref_pos = None
    raw_ref = req.get("home_judge_ref_pos")
    if raw_ref is not None:
        if not isinstance(raw_ref, (list, tuple)) \
                or len(raw_ref) != home_judge_module.POS_REF_LEN:
            return RequestError(400, {
                "error": f"home_judge_ref_pos 需为 {home_judge_module.POS_REF_LEN} 元米值数组（双臂末端 xyz 扁平表；收到 {raw_ref!r}）；归位球心",
            })
        try:
            ref_m = [float(v) for v in raw_ref]
        except (TypeError, ValueError):
            ref_m = [float("nan")]
        if any(not math.isfinite(v) for v in ref_m) \
                or any(abs(v) > home_judge_module.POS_REF_ABS_MAX_M for v in ref_m):
            return RequestError(400, {
                "error": f"home_judge_ref_pos 需为 ±{home_judge_module.POS_REF_ABS_MAX_M:g} 米内的有限数（收到 {raw_ref!r}）；归位球心",
            })
        home_judge_ref_pos = tuple(round(v, 4) for v in ref_m)
    if not home_judge:
        home_judge_ref_pos = None
    # home 球半径（米）：仅位姿模式生效；缺省落合并层（settings 默认/常量）。
    home_judge_pos_tol_m = home_judge_module.DEFAULT_POS_TOLERANCE_M
    if req.get("home_judge_pos_tol_m") not in (None, ""):
        try:
            home_judge_pos_tol_m = float(req.get("home_judge_pos_tol_m"))
        except (TypeError, ValueError):
            home_judge_pos_tol_m = float("nan")
        lo, hi = home_judge_module.POS_TOLERANCE_BAND_M
        if not math.isfinite(home_judge_pos_tol_m) \
                or not lo <= home_judge_pos_tol_m <= hi:
            return RequestError(400, {
                "error": f"home_judge_pos_tol_m 需在 [{lo}, {hi}] 米之间（收到 {req.get('home_judge_pos_tol_m')!r}）；归位球半径",
            })
        # 0.1mm 粒度：默认 6.66cm 经 mm 取整会变 6.7cm（settings_store 同规）。
        home_judge_pos_tol_m = round(home_judge_pos_tol_m, 4)
    # 停留判定时长（秒，2026-09 建制旋钮）：归位判断自己的判断逻辑——双臂连续
    # 带内达到本时长即判 complete，不再跟随宿主判定方案的参数；慢节奏判定头
    # 按 ≥2 判持续带内折算（home_judge.py）。
    home_judge_settle_s = home_judge_module.SETTLE_S
    if req.get("home_judge_settle_s") not in (None, ""):
        try:
            home_judge_settle_s = float(req.get("home_judge_settle_s"))
        except (TypeError, ValueError):
            home_judge_settle_s = float("nan")
        lo, hi = home_judge_module.SETTLE_BAND_S
        if not math.isfinite(home_judge_settle_s) \
                or not lo <= home_judge_settle_s <= hi:
            return RequestError(400, {
                "error": f"home_judge_settle_s 需在 [{lo}, {hi}] 秒之间（收到 {req.get('home_judge_settle_s')!r}）；归位停留判定时长",
            })
        home_judge_settle_s = round(home_judge_settle_s, 2)
    # 无运动判定时长（秒，2026-10 建制旋钮）：无运动判失败规则自己的判断逻辑——
    # 持续无运动达到本时长即判 error，不跟随宿主判定方案的参数；按判定节奏
    # 折算看数（规则头 0.2s/拍）且 ≥2 判（motion_judge.py）。
    motion_judge_timeout_s = motion_judge_module.DEFAULT_TIMEOUT_S
    if req.get("motion_judge_timeout_s") not in (None, ""):
        try:
            motion_judge_timeout_s = float(req.get("motion_judge_timeout_s"))
        except (TypeError, ValueError):
            motion_judge_timeout_s = float("nan")
        lo, hi = motion_judge_module.TIMEOUT_BAND_S
        if not math.isfinite(motion_judge_timeout_s) \
                or not lo <= motion_judge_timeout_s <= hi:
            return RequestError(400, {
                "error": f"motion_judge_timeout_s 需在 [{lo}, {hi}] 秒之间（收到 {req.get('motion_judge_timeout_s')!r}）；无运动判定时长",
            })
        motion_judge_timeout_s = round(motion_judge_timeout_s, 2)
    # 旋钮与容差/半径同款纪律：开关关 = 判定链无效但值照常保留（不做强制默认
    # 重置——显式值按值合并纪律本身就该存在）。

    return RunSpec(
        source=source,
        req=req,
        output_locale=output_locale,
        link_prompt_profile=link_prompt_profile,
        instruction=instruction,
        task=task,
        detail=detail,
        instructions=instructions,
        step_meta=step_meta,
        step_mail=step_mail,
        effective_instruction=effective_instruction,
        grounding_id=grounding_id,
        grounding_path=grounding_path,
        memory_scope=memory_scope,
        group_id=group_id,
        group_name=group_name,
        card_id=card_id,
        operator_id=operator_id,
        run_mode=run_mode,
        execution_scheme=execution_scheme,
        human_assist=human_assist,
        takeover_on_error=takeover_on_error,
        home_on_stop=home_on_stop,
        home_on_stop_triggers=tuple(normalized_home_triggers),
        home_duration_s=home_duration_s,
        quick_takeover=quick_takeover,
        master_follow=master_follow,
        takeover_replay=takeover_replay,
        takeover_replay_speed_ratio=takeover_replay_speed_ratio,
        start_teleop=start_teleop,
        takeover_parallel_reason=takeover_parallel_reason,
        takeover_reason_required=takeover_reason_required,
        takeover_judge_equivalent=takeover_judge_equivalent,
        takeover_judge_equivalent_state=takeover_judge_equivalent_state,
        error_reason_required=error_reason_required,
        complete_reason_required=complete_reason_required,
        correction_reason_required=correction_reason_required,
        watcher_scheme=watcher_scheme,
        watcher_type=watcher_type,
        watcher_backend=watcher_backend,
        watcher_descriptor=watcher_descriptor,
        watcher_params=watcher_params,
        mid_lane_on=mid_lane_on,
        long_lane_on=long_lane_on,
        monitor=monitor or "none",
        monitor_params=monitor_params,
        monitor_vlm_base_url=monitor_vlm_base_url,
        monitor_vlm_model=monitor_vlm_model,
        monitor_vlm_api_key=monitor_vlm_api_key,
        long_memory_bridge=long_memory_bridge,
        long_memory_builtin=long_memory_builtin,
        watcher_states=watcher_states,
        watcher_capability=watcher_capability,
        judge_initial_frame=initial_frame_mode,
        correction=correction,
        mistake_confirm_n=mistake_confirm_n,
        correction_cycles=correction_cycles,
        max_corrections_per_step=max_corrections_per_step,
        vla_backend=vla_backend,
        vla_timeout_s=vla_timeout_s,
        judge_interval_s=judge_interval_s,
        mid_term_s=mid_term_s,
        long_term_midterms=long_term_midterms,
        confirm_n=confirm_n,
        human_confirm_n=human_confirm_n,
        link_confirm_n=link_confirm_n,
        link_confirm_window=link_confirm_window,
        grounding_prompt=grounding_prompt,
        grounding_threshold=grounding_threshold,
        rtc=rtc,
        home_judge=home_judge,
        home_judge_tolerance_deg=home_judge_tolerance_deg,
        home_judge_ref_pos=home_judge_ref_pos,
        home_judge_pos_tol_m=home_judge_pos_tol_m,
        home_judge_settle_s=home_judge_settle_s,
        motion_judge=motion_judge,
        motion_judge_timeout_s=motion_judge_timeout_s,
    )
