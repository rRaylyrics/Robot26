#!/usr/bin/env python3
"""Watcher 主体：四线程编排的常驻 VLM 判定者（Kimi VLM / 规则判定）。

实现按关注点拆到同级 mixin 模块（2026-09 拆分），本文件只做三件事：组合 MRO、__init__ 建立会话状态、run() 按契约启动线程。行为与拆分前的单体 watcher.py 逐行一致；核心线程语义（采集/判定派发/有序收集/总结）见各 mixin 模块头。
"""

import math  # 2026-09-10 补：拆分漏搬的模块级 import（home_judge 容差度转弧度用）
import os
import threading
import time
from collections import deque
from pathlib import Path

from . import core
from .core import JUDGE_STATES, DEFAULT_STATE_ACTIONS
from .judge_pool import _DaemonJudgePool
from .assist_mixin import AssistMixin
from .capture_mixin import CaptureMixin
from .correction_mixin import CorrectionMixin
from .dispatch_mixin import DispatchMixin
from .finalize_mixin import FinalizeMixin
from .judge_home_mixin import JudgeHomeMixin
from .judge_motion_mixin import JudgeMotionMixin
from .judge_one_mixin import JudgeOneMixin
from .judge_rules_mixin import JudgeRulesMixin
from .judge_text_mixin import JudgeTextMixin
from .loop_mixin import LoopMixin
from .plan_mixin import PlanMixin
from .runtime_mixin import RuntimeMixin
from .step_mixin import StepMixin
from .verdict_mixin import VerdictMixin
from .wallbrain_mixin import WallbrainMixin, WALLBRAIN_HISTORY_MAXLEN
from human_assist import AssistCtx  # noqa: F401  兼容旧调用点
from mail import Mailer
from vla_status import VlaStatus

class Watcher(WallbrainMixin, CaptureMixin, RuntimeMixin, PlanMixin, JudgeTextMixin, CorrectionMixin, StepMixin, AssistMixin, JudgeRulesMixin, JudgeOneMixin, JudgeHomeMixin, JudgeMotionMixin, DispatchMixin, VerdictMixin, FinalizeMixin, LoopMixin):

    def __init__(self, args, task_def):
        self.args = args
        self.task = task_def
        # The server passes a run-local override file to every child.  Keep a
        # last-known-good snapshot and only apply whitelisted fields at cycle /
        # judge boundaries; a malformed or half-written file must never blank a
        # working endpoint.  ``parse_known_args`` keeps this compatible with
        # older launchers, while the explicit parser option below documents the
        # channel for newer ones.
        self.runtime_file = getattr(args, "runtime_file", "") or None
        self._runtime_lock = threading.RLock()
        self._runtime_doc = None
        self._runtime_disk_key = None
        self._runtime_baseline = {
            key: getattr(args, key, None)
            for key in (
                "vlm_base_url", "vlm_model", "judge_interval_s", "judge_hz",
                "confirm_n", "confirm_window", "thinking", "thinking_judge",
                "enforce_stop", "watcher_states",
            )
        }
        self.mailer = Mailer(outbox=args.mail_outbox, brain_url=args.brain_url)
        self.stop_file = Path(args.stop_file)
        # 判定状态圈选（--watcher-states / VLM_WATCHER_STATES）：None = 全量
        # （旧语义）；圈选后模型给出未启用状态在判定点降级 ongoing——确认滑窗、
        # 子步推进、纠错触发自然全部关闭，无需逐点特判。
        raw_states = str(getattr(args, "watcher_states", "") or "").strip()
        self.active_states = (
            {s.strip().lower() for s in raw_states.split(",") if s.strip()}
            if raw_states else None)
        # Apply the launch snapshot before constructing MemoryLane so its first
        # summary call uses the same endpoint/model selected by the server.
        self._refresh_runtime_overrides(force=True)
        # Mirror of the stop sentinel for "hold, don't stop" (set by /pause, cleared by
        # /resume; the VLA loop holds at the next cycle boundary on the same file).
        self.pause_file = Path(args.pause_file) if args.pause_file else None
        # 人工辅助悬停哨兵（与 server _sentinel_file("hold") / motion_loop 的
        # --hold-file 同一文件）：「先停再输理由 / 纠偏等待」的物理悬停统一走它。
        # pause 哨兵归 server 独占（/pause、/resume、弹窗、接管交接）——本进程
        # 的 assist 路径不再 touch/unlink pause（悬停语义统一到 hold 的显式决策）。
        self.hold_file = Path(f"/tmp/vla_hold_{args.task_id}")
        # 失败转接管（--takeover-on-error / --takeover-request-file）：确认 error
        # 时不停机、不落停止哨兵，改 touch 接管请求哨兵通知 server 按接管设定
        # 转人工接管（回放开着先等回放操作）。空路径 = 功能未启用。
        self.takeover_request_file = (
            Path(args.takeover_request_file)
            if getattr(args, "takeover_request_file", "") else None)
        # Log-latch so each pause episode logs watcher_paused/_resumed exactly once,
        # from whichever loop notices the change first.
        self._pause_logged = False
        # 归位判断（--home-judge，数采/调试快线）：墙钟拍粒度（RULE_TICK_S，
        # 与判定节拍解耦：判定轮的规则方法只补到期墙钟拍 + 读触发锁存，采样
        # 节拍与共享探测见 judge_home_mixin 头注释）归位状态机——触发锁存置
        # 位时 judge_loop 把该轮 VLM 判定替换为 complete（滑窗 confirm_n 等
        # 本道防抖原样，不开第二套闸）。tolerance 由 server 下发。
        self._home_monitor = None
        if bool(getattr(args, "home_judge", False)):
            try:
                tol_deg = float(getattr(args, "home_judge_tolerance_deg",
                                        core.home_judge.DEFAULT_TOLERANCE_DEG))
            except (TypeError, ValueError):
                tol_deg = core.home_judge.DEFAULT_TOLERANCE_DEG
            # 标定的 home 球心（米，逗号分隔扁平表 双臂末端 xyz 恒 6 元；
            # 空 = 未标定，按关节编码器零位判定）。存在即 v7 位姿球模式——
            # IK 关节散射在位姿空间不可见，关节容差不参与判定。
            pos_ref = None
            raw_ref = str(getattr(args, "home_judge_ref_pos", "") or "").strip()
            if raw_ref:
                try:
                    pos_ref = tuple(float(v) for v in raw_ref.split(","))
                except (TypeError, ValueError):
                    core.log({"phase": "watcher_home_judge_ref_ignored",
                         "raw": raw_ref,
                         "error": "球心解析失败，回落按关节零位判定"})
                    pos_ref = None
            try:
                pos_tol_m = float(getattr(args, "home_judge_pos_tol_m", "") or
                                  core.home_judge.DEFAULT_POS_TOLERANCE_M)
            except (TypeError, ValueError):
                pos_tol_m = core.home_judge.DEFAULT_POS_TOLERANCE_M
            # 停留判定时长（秒）：归位判断自己的判断逻辑旋钮；非法/≤0 回默认。
            try:
                settle_s = float(getattr(args, "home_judge_settle_s", "") or 0.0)
            except (TypeError, ValueError):
                settle_s = 0.0
            if not (core.home_judge.SETTLE_BAND_S[0]
                    <= settle_s <= core.home_judge.SETTLE_BAND_S[1]):
                settle_s = core.home_judge.SETTLE_S
            try:
                self._home_monitor = core.home_judge.HomeJudgeMonitor(
                    math.radians(tol_deg), settle_s=settle_s,
                    tick_interval_s=core.home_judge.RULE_TICK_S,
                    pos_ref=pos_ref, pos_tol_m=pos_tol_m)
            except ValueError as exc:
                # 球心形状错 = 配置错：回落按关节零位判，醒目落行——静默按位姿
                # 跑会全拍失联、整功能看起来在跑实际不触发。
                core.log({"phase": "watcher_home_judge_ref_ignored",
                     "raw": raw_ref,
                     "error": f"球心形状不符（{exc}），回落按关节零位判定"})
                self._home_monitor = core.home_judge.HomeJudgeMonitor(
                    math.radians(tol_deg), settle_s=settle_s,
                    tick_interval_s=core.home_judge.RULE_TICK_S)
        # 无运动判失败（--motion-judge，2026-10：规则方案的失败判定规则）：
        # 墙钟拍粒度双臂运动监测（与归位判断同一套采样节拍与共享探测——见
        # judge_home_mixin 头注释）——持续无运动达到判定时长置触发锁存，判
        # 定轮读取锁存把该轮判定替换为 error（滑窗 confirm_n 等本道防抖原
        # 样）。timeout 由 server 下发；error 未圈选时整个功能就地无效。
        self._motion_monitor = None
        if bool(getattr(args, "motion_judge", False)):
            try:
                motion_timeout_s = float(
                    getattr(args, "motion_judge_timeout_s", "") or 0.0)
            except (TypeError, ValueError):
                motion_timeout_s = 0.0
            if not (core.motion_judge.TIMEOUT_BAND_S[0]
                    <= motion_timeout_s <= core.motion_judge.TIMEOUT_BAND_S[1]):
                motion_timeout_s = core.motion_judge.DEFAULT_TIMEOUT_S
            self._motion_monitor = core.motion_judge.MotionJudgeMonitor(
                timeout_s=motion_timeout_s,
                tick_interval_s=core.home_judge.RULE_TICK_S)
        # 人工辅助哨兵的 mtime 短路缓存：judge_loop 每 50ms 一圈都要读一次 assist
        # JSON（~20 次读盘/秒），绝大多数圈文件没变——mtime 未变直接复用上次解析
        # 结果。键为文件路径（见 _read_assist_cached）。
        self._assist_cache = {}
        self.start_time = time.time()
        self.buffer = deque(maxlen=30)
        self.buf_lock = threading.Lock()
        # wallbrain_choice 十图取帧：只读 capture 已取得的共享快照，保留约
        # 4 秒（12.5 Hz）的内存短历史；不新建观测连接。客户端懒创建并串行化
        # （vLLM 服务按单序列配置）。
        self._link_choice_probe_lock = threading.Lock()
        self._link_choice_confirmed = False
        self._link_choice_transport = "literal"
        self._link_choice_retry_at = 0.0
        self._link_previous_dispatch = None
        self._wallbrain_history = deque(maxlen=WALLBRAIN_HISTORY_MAXLEN)
        self._wallbrain_client_obj = None
        self._wallbrain_client_key = None
        self._wallbrain_client_lock = threading.Lock()
        # 夹爪时间线（2026-09 判定复核）：判定需要知道「这个夹爪这段有没有松过手」，
        # 而画面答不了这个问题（实测 complete 票里 53% 发生在夹爪第一次张开之前）。
        # 采集循环在 1 Hz 缓冲档顺带读一次 GetState，这里只留最近约 24 秒的样本；
        # 读失败不补样、不影响帧。判定把它渲染成一小段「机械测量」附进 prompt。
        self._state_samples = deque(maxlen=24)
        # 进程内 mid/long 总结车道已整链退役（2026-10 解耦）：MemoryLane 只保留
        # 长期记忆桥（§分层模型，server 随 /run 下发 scope+目录时，长记忆走
        # scope=L2/L3 task 的大脑权威只读副本）的读取面——mid/long 车道参数
        # 全部置死（long_term_midterms=0 关压缩、thinking 恒 False），观察/
        # 压缩由独立 Monitor 进程负责（memory_lane.py 单机模式）。
        long_memory_file = long_meta_file = None
        _lm_scope = getattr(args, "long_memory_scope", "") or ""
        _lm_dir = getattr(args, "long_memory_dir", "") or ""
        if _lm_scope and _lm_dir:
            long_memory_file = Path(_lm_dir) / f"{_lm_scope}.txt"
            long_meta_file = Path(_lm_dir) / f"{_lm_scope}.meta.json"
        self.memory = core.MemoryLane(
            instruction=args.instruction,
            long_term_midterms=0,
            vlm_base_url=args.vlm_base_url,
            vlm_model=args.vlm_model,
            vlm_api_key=args.vlm_api_key, thinking=lambda lane: False,
            robot_address=args.robot_address, stop_file=args.stop_file,
            pause_file=args.pause_file, frame_provider=self._last_snapshots,
            hold_file=str(self.hold_file),
            mailer=self.mailer, task_id=args.task_id, brain_id=args.brain_id,
            instance_id=args.instance_id, started_at=self.start_time,
            long_memory_file=long_memory_file, long_meta_file=long_meta_file,
        )
        # Monitor 方案（2026-09）：--monitor-inbox 给定时中期证据改读监视进程
        # 的抄送自留信箱（进程内 mid/long 总结线程随之不启动——中期唯一来源
        # 是邮件，避免双写半份上下文互相稀释）。长期记忆桥（大脑权威副本）
        # 不受 Monitor 影响，仍经 self.memory.long_term_snapshot 读桥文件。
        self._monitor_inbox = (
            str(getattr(args, "monitor_inbox", "") or "").strip() or None)
        self.history = []
        self._hist_lock = threading.Lock()
        self._latest_snapshot = None
        # Target-scoped reference frames.  A Link judge must compare against the
        # beginning of the *effective target*, not the beginning of the process:
        # each Plan step has its own first frame and a correction overlay gets a
        # temporary first frame of its own.  ``_initial_snapshot`` remains as a
        # compatibility mirror for older tests/callers; authoritative data lives in
        # ``_initial_by_target`` below and is latched by capture_loop.
        self._initial_snapshot = None
        # Whole-run first frame (judge_initial_frame=task): latched once by the
        # capture loop and never re-armed, unlike the per-target frames above.
        self._task_start_snapshot = None
        self._initial_by_target = {}
        self._initial_active_key = None
        self._initial_capture_pending = None
        # 上一判定帧（PREVIOUS，2026-09-19）：dispatch_loop 每次派发前把上一次
        # 派发的快照递给下一次判定，首判为 None（见 dispatch_mixin 注释）。
        self._prev_judge_snap = None
        # VLA activity view (log tail + cerebellum exit JSON) — quoted into every judge
        # prompt and folded into the task_result mail; no-op when flags aren't passed.
        self.vla = VlaStatus(getattr(args, "vla_log", "") or "", getattr(args, "vla_exit_file", "") or "")
        # judge pipeline: fixed-rate dispatcher -> bounded in-flight pool -> ordered collector
        # 池线程 daemon 化(_DaemonJudgePool):默认池线程非 daemon,进程退出时会等
        # 在飞 VLM 判定 HTTPS 调用自然结束,把 mail→槽位释放窗口拖长 1.4~4s(实测)。
        # 判定已确认后这些在飞调用纯属冗余,进程退出其 socket 即被系统回收,无损;
        # 线程不注册进 concurrent.futures 的全局 _threads_queues,解释器退出时的
        # _python_exit 不会 join 它们,配合 shutdown(wait=False) 真正零等待退出。
        self._executor = _DaemonJudgePool(
            max_workers=max(1, args.judge_concurrency), thread_name_prefix="judge")
        self._inflight = {}              # seq -> Future (send-ordered judge results)
        self._inflight_lock = threading.Lock()   # also guards _next_seq
        self._next_seq = 0
        # 人工辅助事件使用独立顺序号。它们可能在两个 VLM 派发之间到达，
        # 不能复用 _next_seq，否则多个步骤会在回放中都显示成同一个 seq。
        self._next_assist_seq = 0
        self._deferred_assist_events = []
        self._stop_dispatch = threading.Event()
        # collector -> dispatcher 补判信号:出现一个 terminal CANDIDATE(距确认
        # 还差票)时,下一判不应傻等一个完整节奏——立刻插队补一判,让确认票骑
        # 最新帧。冷却期(= 一个节奏间隔)内只补一次,场景抖动时不会把 VLM
        # 调用率打到 RTT 上限。
        self._boost_tick = threading.Event()
        self._last_boost = 0.0
        # --- 指令清单 step-sequencer（contract §4.2；--plan-file 时启用） ---
        # 本进程是 plan 文件的单写者：judge-loop 内 load → mutate → 原子 rewrite；
        # 判定 worker 只读当前步文本。_plan_lock 串行化两侧访问。
        self.plan_file = getattr(args, "plan_file", "") or None
        self._plan_lock = threading.Lock()
        self._plan = core.instruction_plan.load(self.plan_file) if self.plan_file else None
        self._plan_disk_key = self._plan_file_key()
        if self.plan_file and self._plan is None:
            core.log({"phase": "plan_unreadable", "path": self.plan_file,
                 "note": "sequencer disabled for this run — judging the launch instruction"})
        # The first successful capture after launch is the base instruction's
        # initial frame.  For a Plan this key is step-scoped; corrections and
        # subsequent steps switch it explicitly at their transition points.
        self._initial_active_key = self._target_key(
            self._plan.get("active") if self._plan else None, None)
        self._initial_capture_pending = self._initial_active_key
        # Memory is scoped to the same active sub-step as the judge. Passing the
        # whole plan made the summarizer mix future objects/actions into current
        # evidence; step advances reset the ledger below for the same reason.
        memory_instruction = self._judged_text()
        memory_step = core.instruction_plan.active_step(self._plan) if self._plan else {}
        self.memory.set_instruction(
            memory_instruction, instruction_context={
                "step_id": (memory_step or {}).get("id"),
                "goal_id": (memory_step or {}).get("goal_id"),
                "correction_episode": ((self._plan or {}).get("correction") or {}).get("episode")})
        # 已确认 mistake 的 crossing 锁存（同 voted_state 模式：一次穿越记一行，
        # 回落再穿越再记）；纠错 episode 的分辨追踪状态在注入时建立。
        self._mistake_latched = False
        self._episode = None  # {"start_cycles","start_ts","budget_cycles","depth",...}
        # 纠偏轮回抑制（re-arm 门）：episode 收口后计数此后连判的非 mistake 次数，
        # 未达 --correction-rearm-n 时新一次 mistake 确认只记录、不再注入；None = 已解锁。
        self._rearm_streak = None
        # 逐步台账（进终局邮件 steps 块）：{id, instruction, verdict, reason, elapsed_s, corrections}
        self._step_history = []
        self._step_started_at = self.start_time
