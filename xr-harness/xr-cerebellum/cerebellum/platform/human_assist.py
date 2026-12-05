#!/usr/bin/env python3
"""人工辅助动作状态机 —— watcher.py（AI 判定头）与 human_watcher.py（人工判定头）
共用的一份五动作实现。

操作员在网页/手柄上的每一次覆盖动作，都由 server 落成一份 assist drop
（--human-assist-file 指向的 JSON 文件；两个判定头按 `at` 去重轮询它）并做出
物理反应。历史上两头各抄了一份解析器 + 一份状态机（2026-08-29 同一提交复制），
本模块把它收敛成：read_assist（唯一解析器）+ apply_assist_action（唯一骨架）。

五动作语义（与 server /human/assist 的权威语义一致）:
  complete    确认当前子步/纠偏完成：纠偏 overlay 激活时先收口纠偏（回原步，
              不推进）；否则非最后一步推进 plan 子步；最后一步（或无 plan）=
              终局成功。
  error       确认失败：连击达阈值即终局失败——除非注入层开了失败转接管
              （divert_error 回调，Link/Guard 的 --takeover-on-error）：此时与
              模型直判确认 error 同等待遇，不停机、转人工接管、判定继续。
              确认后理由尚未提交（pending_reason）时只是「先停再输理由」的
              悬停等待，绝不提前终局/分流。
  mistake     确认做错（目标仍可达）：进入纠偏等待期——悬停 + 注入 pending
              纠偏 overlay，等 correction 提交新指令。绝不直接终局。
  correction  纠偏指令提交：解除悬停、把指令填进 pending overlay。
  cancel      取消等待（弹窗放弃）：解除等待状态、清掉未提交的纠偏 overlay。

连击与确认门（防误触）: server 按 confirm_n 累计同向点击；连击未满的 drop 只是
候选（confirmed=False）——候选只计数、只记日志，绝不悬停、绝不注入、绝不停机。
drop 自带 streak/need 时以 server 记账为唯一事实源，本地计数仅作手写 drop 兜底。

哨兵规则（悬停语义统一到 hold 哨兵）:
  - 物理悬停（motion_loop 取消在飞 chunk、原地保持不烧 cycle）只看
    /tmp/vla_hold_<task_id>。判定头侧写它的门 = 动作已确认 AND enforce_stop
    （影子模式=纯观察者，不停机）AND 来源非接管（source != "takeover"，
    接管有自己的悬停哨兵）。server 在确认 error/mistake 时也会落同名文件——
    判定头的 touch 只是手写 drop 场景的兜底，幂等。
  - pause 哨兵（/tmp/vla_pause_<task_id>）归 server 独占（/pause、/resume、
    弹窗、接管交接）——判定头不再 touch/unlink 它；server 写下的 pause 也不会
    被判定头误清（不再出现「纠偏提交把操作员的手动暂停一并删掉」）。
  - single-cleaner 不变量: 判定头侧 hold 的解除只走 correction 提交通路（以及
    注入门未开的记录-only 回退）；complete/cancel 的 hold 清理由 server 负责。
    AI 头严格遵守该不变量；人工头保留其历史行为（complete 推进/收口、cancel 时
    顺带解除 hold），差异全部收在注入层。

本模块只做两头同构的部分（分支结构 / 连击读数 / pending_reason 门 / 事件词汇）；
后端差异（AI 头 plan 单写者 + 陈票标签、注入门还需纠错开关；人工头 server
advance 同步、注入门只看 enforce_stop）通过 AssistCtx 的回调注入。
"""
import json
import os
import time
from collections import namedtuple

# 五动作词表：server /human/assist 只落这五种；其余动作一律视为「没有新 drop」。
ASSIST_ACTIONS = ("complete", "mistake", "error", "correction", "cancel")

# 单次辅助动作的处理结果（纯数据，由调用方消费）:
#   events       待打的 log 事件列表（保持先后顺序，由调用方逐条 log）
#   reset_streak 连击记忆清零（骨架已同步清零 ctx.streak_state/streak_count）
#   reset_votes  同时清判定投票道（AI 头消费：滑窗/已报锁存/mistake 锁存）
#   verdict      终局判定 (state, reason)；None = run 继续
AssistResult = namedtuple("AssistResult", "events reset_streak reset_votes verdict")

# ``try_advance`` historically returned only bool, which conflated "this really
# is the last step" with "the plan write lost a concurrent revision race".  The
# latter must never terminate a physical run.  Existing bool callbacks remain
# supported: True=advanced, False=terminal/no plan.  New callbacks may return
# this sentinel for a transient/non-final failure and the run stays alive.
ADVANCE_PENDING = "pending"


def read_assist(path):
    """解析人工辅助哨兵 drop（11 字段超集版，两个判定头共用）。

    返回 None = 文件不存在/不可读/动作非法——一律等同「没有新动作」，绝不打断
    判定循环。字段: action/note/at/source/confirmed/streak/need/pending_reason/
    step/correction_episode/streak_expires_at/triggered_at_unix_ms/
    confirmed_at_unix_ms/cancelled_at_unix_ms/correction_required。`at` 标识一次
    动作（server 每次 POST 对 assist 文件原子替换写，at 变化 = 新动作；手写
    drop 缺 at 时退回 mtime）。correction_episode / streak_expires_at 是 server
    的记账字段，两个状态机目前都不消费，仅保留透传（超集解析对消费方零行为
    风险）。correction_required 是理由矩阵第四行在本次动作时刻的快照（缺省
    true = 旧 drop 语义：mistake 确认后必弹窗等指令）。
    """
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    action = str(data.get("action") or "").strip().lower()
    if action not in ASSIST_ACTIONS:
        return None
    at = data.get("at")
    if not isinstance(at, (int, float)):
        try:
            at = os.path.getmtime(path)
        except OSError:
            at = None
    correction_required = data.get("correction_required")
    triggered_at = data.get("triggered_at_unix_ms")
    try:
        triggered_at = int(triggered_at) if triggered_at is not None else None
    except (TypeError, ValueError, OverflowError):
        triggered_at = None
    cancelled_at = data.get("cancelled_at_unix_ms")
    try:
        cancelled_at = int(cancelled_at) if cancelled_at is not None else None
    except (TypeError, ValueError, OverflowError):
        cancelled_at = None
    confirmed_at = data.get("confirmed_at_unix_ms")
    try:
        confirmed_at = int(confirmed_at) if confirmed_at is not None else None
    except (TypeError, ValueError, OverflowError):
        confirmed_at = None
    return {"action": action, "note": str(data.get("note") or "").strip()[:500],
            "at": at, "source": str(data.get("source") or "button").strip().lower(),
            "confirmed": bool(data.get("confirmed")),
            "stale_step": bool(data.get("stale_step")),
            "active_step": data.get("active_step"),
            "streak": data.get("streak"), "need": data.get("need"),
            "pending_reason": bool(data.get("pending_reason")),
            "step": data.get("step"),
            # Server-side fast Link advancement ledger.  The watcher consumes
            # this as an audit/projection record and must never call advance()
            # a second time for the same human completion.
            "advance": (dict(data.get("advance"))
                        if isinstance(data.get("advance"), dict) else None),
            "correction_episode": data.get("correction_episode"),
            "streak_expires_at": data.get("streak_expires_at"),
            "triggered_at_unix_ms": triggered_at,
            "cancelled_pending_reason": bool(data.get("cancelled_pending_reason")),
            "cancelled_action": str(data.get("cancelled_action") or "").strip() or None,
            "cancelled_at_unix_ms": cancelled_at,
            "confirmed_at_unix_ms": confirmed_at,
            "correction_required": True if correction_required is None
            else bool(correction_required)}


class AssistCtx:
    """注入层上下文：骨架统一分支结构，两头的后端差异全部经由这里的回调注入。

    need/enforce_stop/seq 是每圈只读的运行参数（seq 由调用方在处理 drop 前刷新）；
    streak_state/streak_count 是连击记忆，由骨架读写（reset_streak 时骨架清零）。
    回调约定（None 安全、幂等、不抛异常由注入方自行兜底）:
      set_hold()/clear_hold()            hold 悬停哨兵的落/清
      finish_correction(seq, reason, drop_episode)->bool
                                        纠偏 overlay 激活则收口（内部自己打事件）；
                                        drop_episode 非空且与当前 overlay 不同号 =
                                        点击目标已被先行收口/换药——绝不碰当前
                                        overlay，返回 False 交骨架走陈票丢弃
      try_advance(seq, reason)->bool|"pending"
                                        非最后一步则推进子步（内部自己打事件）；
                                        False=无 plan/最后一步（终局），
                                        "pending"=非最后一步但暂时未能提交（保持运行）
      inject_pending(reason)->episode|None 注入 pending 纠偏 overlay；门条件在注入层
      commit_correction(note)->filled|None 把提交的纠偏指令填进 pending overlay
      clear_correction()->removed|None    取消未提交的纠偏 overlay
      stop_run()                          终局停机（touch stop 哨兵；AI 头另停派发）
      current_step()->int|None            本头当前权威活动子步（步戳围栏用；可选，
                                          不注入则围栏关闭 = 旧行为）
      divert_error(reason)->bool          失败转接管分流（可选；人工头恒 None）：
                                          确认 error 时先调用，True = 已按本方案
                                          （Link/Guard --takeover-on-error）转人工
                                          接管——骨架不停机、不终局，run 与判定继续；
                                          False/None = 走正常终局停机。分流语义与
                                          各头模型直判确认 error 的分流完全同等待遇，
                                          分流与否的门（停机权/开关/接管中不吞点击）
                                          全收在注入层。
    """

    def __init__(self, *, need, enforce_stop, set_hold, clear_hold,
                 finish_correction, try_advance, inject_pending,
                 commit_correction, clear_correction, stop_run,
                 reason_complete, reason_error, divert_error=None, seq=0,
                 current_step=None):
        self.need = int(need)                 # 确认阈值（confirm_n）
        self.enforce_stop = bool(enforce_stop)  # 统一停机权（影子模式=纯观察者）
        self.seq = seq                        # 事件 seq（调用方每圈刷新）
        # AI watcher 的 seq 是 VLM 派发序号，人工 drop 可能在两个派发之间
        # 到达，不能拿它作为人工事件的唯一顺序。调用方可注入独立的
        # assist_seq；未注入时保留旧测试/旧调用方的 seq 行为。
        self.assist_seq = None
        self.set_hold = set_hold
        self.clear_hold = clear_hold
        self.finish_correction = finish_correction
        self.try_advance = try_advance
        self.inject_pending = inject_pending
        self.commit_correction = commit_correction
        self.clear_correction = clear_correction
        self.stop_run = stop_run
        self.divert_error = divert_error
        # 步戳围栏（可选）：本头读「当前权威活动子步」的回调。判定头是 base 子步
        # 的唯一写者，注入后骨架能识别「服务端写下这一击时对着的步已经走过去了」
        # ——那是连击窗口内上一次确认的迟到重复，绝不能推进下一条指令。
        self.current_step = current_step
        # complete/error 缺省文案（AI 头「人工辅助确认完成」、人工头「手柄确认完成」）
        self.reason_complete = reason_complete
        self.reason_error = reason_error
        self.streak_state = None              # 连击记忆（骨架读写）
        self.streak_count = 0


def _drop_correction_episode(override):
    """drop 自带的判定目标纠偏 episode（server 记账时随 scope 落；手写 drop 缺省 None）。
    int 强转失败按 None 处理——None = 基础子步目标，绝不误进陈票门。"""
    ep = override.get("correction_episode")
    if ep is None:
        return None
    try:
        return int(ep)
    except (TypeError, ValueError):
        return None


def apply_assist_action(override, ctx):
    """五动作状态机骨架：输入一次新 drop（read_assist 的返回值）+ 注入层 ctx，
    输出 AssistResult。只含两头同构的逻辑；所有物理/plan 副作用都经 ctx 回调。"""
    events = []
    raw_emit = events.append
    action, note = override["action"], override["note"]
    source = override.get("source") or "button"
    assist_seq = getattr(ctx, "assist_seq", None)
    seq, need = (assist_seq if assist_seq is not None else ctx.seq), ctx.need
    now_ms = int(time.time() * 1000)

    def emit(event):
        # assist_seq 是跨 VLM 派发序号的人工决策顺序；保留 seq 字段兼容旧
        # 消费方，并额外落一个明确的关联字段，避免回放把人工动作误当成
        # 模型判定序号。
        if assist_seq is not None:
            event = {**event, "assist_seq": assist_seq}
        if source == "takeover":
            event = {**event, "triggered_by": "takeover"}
        raw_emit(event)
    # ── 步戳围栏（两个头共用；2026-09-10 用户实测「双击确认后指令跳两条」）──
    # drop 的 step 是服务端写下它时的权威活动子步。判定头是 base 子步的唯一写者：
    # 自己这边的活动步已经走过去了 ⇒ 这一击是连击窗口内上一次确认的迟到重复
    # （服务端还没看见推进，于是 scope/连击读数都还停在旧步上），绝不能拿来推进
    # 下一条指令。命中即按 stale 处理——下面的 stale 分支只记事件、无任何副作用
    # （不推进、不悬停、不终局）。纠偏 overlay 目标由 episode 陈票门管，不吃这道
    # 围栏；无戳（旧客户端/手写 drop）或未注入 current_step 保持旧行为。
    stamped_step = override.get("step")
    if (not override.get("stale_step") and stamped_step is not None
            and override.get("correction_episode") is None
            and action in ("complete", "error", "mistake")
            and callable(getattr(ctx, "current_step", None))):
        current_step = ctx.current_step()
        if current_step is not None:
            try:
                stale_target = int(stamped_step) != int(current_step)
            except (TypeError, ValueError, OverflowError):
                stale_target = False
            if stale_target:
                override = {**override, "stale_step": True,
                            "active_step": current_step}
    # A late duplicate completion can arrive after the server has synchronously
    # advanced the Plan.  It remains in the audit stream, but is a strict no-op
    # for the watcher so it cannot advance the following step.
    if override.get("stale_step"):
        emit({"phase": "watcher_stale_event", "seq": seq,
              "state": action, "reason": "stale_step",
              "active_step": override.get("active_step"),
              "judge": "human_assist", "source": source})
        return AssistResult(events, True, False, None)
    # Complete/error reason dialogs are opened by an earlier physical trigger
    # and may be submitted much later.  All judgment-side events use that
    # original trigger; the dialog's send time remains available as the JSONL
    # line's `ts` and, for cancellations, `cancelled_at_unix_ms`.
    try:
        trigger_ms = int(override.get("triggered_at_unix_ms"))
    except (TypeError, ValueError, OverflowError):
        trigger_ms = now_ms
    decision_ms = trigger_ms if action in ("complete", "error") else now_ms
    try:
        confirmed_ms = int(override.get("confirmed_at_unix_ms"))
    except (TypeError, ValueError, OverflowError):
        confirmed_ms = None
    # —— error 已确认但理由未提交：只保持悬停等弹窗输入，不终局、不落其他分支 ——
    # （连击未满的候选不在此列——候选只是计数，走下面的常规连击分支。）
    if action == "error" and override.get("pending_reason") and override.get("confirmed"):
        if ctx.enforce_stop:
            ctx.set_hold()
        emit({"phase": "watcher_candidate", "seq": seq, "state": "error",
              "reason": "等待失败原因", "count": override.get("streak", 1),
              "need": override.get("need", need), "judge": "human_assist",
              "source": "human_assist", "triggered_ts_unix_ms": decision_ms})
        return AssistResult(events, False, False, None)

    if action in ("complete", "error"):
        # 连击读数：server streak 是唯一事实源；手写 drop 无 streak 时本地续计
        # （换向清零重计）；确认的那次至少记到阈值，未确认的候选至少记 1。
        try:
            count = int(override.get("streak"))
        except (TypeError, ValueError):
            count = ctx.streak_count + 1 if action == ctx.streak_state else 1
        if override.get("confirmed"):
            count = max(count, need)
        elif count <= 0:
            count = 1
        ctx.streak_state, ctx.streak_count = action, count
        reason = note or (ctx.reason_complete if action == "complete"
                          else ctx.reason_error)
        emit({"phase": "watcher_candidate" if count < need else "watcher_judge",
              "seq": seq, "state": action, "reason": reason, "count": count,
              "need": need, "judge": "human_assist", "source": "human_assist",
              "triggered_ts_unix_ms": decision_ms,
              **({"confirmed_at_unix_ms": confirmed_ms}
                 if confirmed_ms is not None and count >= need else {})})
        if count < need:
            return AssistResult(events, False, False, None)  # 候选：只计数
        # 确认后的三个去处，顺序固定：收口纠偏 → 推进子步 → 终局。
        if action == "complete":
            drop_ep = _drop_correction_episode(override)
            if ctx.finish_correction(seq, reason, drop_ep):
                return AssistResult(events, True, True, None)
            if drop_ep is not None:
                # 陈票门（事故 run-212953592991）：drop 记录的判定目标是纠偏
                # episode，但「点击 → 消费」窗口内 overlay 已被先行收口（模型
                # 判定回轨 / 预算兜底 / 另一通道取消）——目标消失 = 本轮确认
                # 幂等丢弃，绝不落进推进/终局的去处。连击与投票道同步清零：
                # 要判恢复的原始步骤，从 1/N 重新点（与纠偏正常收口的语义一致——
                # 判断对着的是正在执行的那条指令，回轨后计数清零再判）。
                emit({"phase": "watcher_stale_target", "seq": seq,
                      "state": "complete", "reason": reason,
                      "correction_episode": drop_ep,
                      "note": "纠偏目标已先行收口——人工 complete 丢弃（不推进、不终局）",
                      "count": count, "need": need, "judge": "human_assist",
                      "source": "human_assist",
                      "triggered_ts_unix_ms": decision_ms,
                      **({"confirmed_at_unix_ms": confirmed_ms}
                         if confirmed_ms is not None else {})})
                return AssistResult(events, True, True, None)
        if action == "complete":
            advance_result = ctx.try_advance(seq, reason)
            if advance_result is True:
                # 人工确认推进了 active step。旧步骤的模型投票即使不是在途
                # 请求（在途请求另有 step fence），也不能继续参与新步骤表决。
                # 这里必须清空 AI 头的滑窗，由调用方消费 reset_votes。
                return AssistResult(events, True, True, None)
            if advance_result == ADVANCE_PENDING:
                # A concurrent queue edit, temporary I/O failure, or stale plan
                # snapshot is not a verdict.  Keep the run alive and expose a
                # visible event so the coordinator/UI can retry at the next
                # boundary instead of stopping the entire physical task.
                emit({"phase": "watcher_step_advance_pending", "seq": seq,
                      "state": "complete", "reason": reason,
                      "note": "当前步骤推进暂未完成，保持运行等待重试",
                      "judge": "human_assist", "source": "human_assist",
                      "triggered_ts_unix_ms": decision_ms,
                      **({"confirmed_at_unix_ms": confirmed_ms}
                         if confirmed_ms is not None else {})})
                return AssistResult(events, True, True, None)
        if ctx.enforce_stop:
            # 失败转接管（divert_error 注入时）：确认 error 与模型直判 error 同等
            # 待遇——不停机、不落停止哨兵，转人工接管、判定继续（server 消费接管
            # 请求哨兵按本 run 接管设定进入接管系相位，enter_only 幂等）。run 继续
            # 则 hold 必清：pending_reason「先停再输理由」的悬停到此已收口，留着
            # 会在接管结束回模型后把机械臂永久冻结。人工判定收口后清模型投票道
            # （reset_votes=True，AI 头消费：滑窗/连判清零）——人工上下文切换，
            # 旧语境的模型票不得凑成下一次确认。
            divert = getattr(ctx, "divert_error", None)
            if action == "error" and divert is not None and divert(reason):
                ctx.clear_hold()
                emit({"phase": "watcher_stop", "seq": seq, "state": "error",
                      "reason": reason, "count": count, "need": need,
                      "enforced": False, "takeover": True,
                      "judge": "human_assist", "source": "human_assist",
                      "triggered_ts_unix_ms": decision_ms,
                      **({"confirmed_at_unix_ms": confirmed_ms}
                         if confirmed_ms is not None else {})})
                return AssistResult(events, False, True, None)
            ctx.stop_run()  # 影子模式不停机：判定照记、run 跑到预算/终止
        emit({"phase": "watcher_stop", "seq": seq, "state": action,
              "reason": reason, "enforced": bool(ctx.enforce_stop),
              "judge": "human_assist", "triggered_ts_unix_ms": decision_ms,
              **({"confirmed_at_unix_ms": confirmed_ms}
                 if confirmed_ms is not None else {})})
        return AssistResult(events, False, False, (action, reason))

    if action == "mistake":
        # 候选门（红线）：连击未满只是候选——不悬停、不注入、只记一条候选日志。
        if not override.get("confirmed"):
            emit({"phase": "watcher_candidate", "seq": seq, "state": "mistake",
                  "reason": note or "人工辅助触发", "count": override.get("streak", 1),
                  "need": override.get("need", need), "judge": "human_assist",
                  "source": "human_assist", "triggered_ts_unix_ms": now_ms})
            return AssistResult(events, False, False, None)
        # 悬停门（server 权威语义）：仅「已确认 且 非影子 且 非接管来源」才落 hold。
        if ctx.enforce_stop and source != "takeover":
            ctx.set_hold()
        reason = note or "人工辅助触发"
        emit({"phase": "watcher_judge", "seq": seq, "state": "mistake",
              "reason": reason, "judge": "human_assist", "source": "human_assist",
              "triggered_ts_unix_ms": now_ms})
        emit({"phase": "watcher_mistake", "seq": seq, "reason": reason,
              "judge": "human_assist", "source": "human_assist",
              "triggered_ts_unix_ms": now_ms})
        episode = ctx.inject_pending(reason)  # 注入门条件在注入层（两头不同）
        if episode is not None:
            emit({"phase": "watcher_correction_start", "seq": seq,
                  "step": episode.get("step"), "episode": episode.get("episode"),
                  "depth": episode.get("depth", 1),
                  "mistake_reason": episode.get("reason") or reason,
                  "judge": "human_assist", "source": "human_assist",
                  "triggered_ts_unix_ms": now_ms})
            # 矩阵统一语义（correction_reason_required=false）：mistake 确认后
            # 不进 pending、不弹窗——立即提交空指令纠偏收口。overlay 保留在
            # plan 上（episode 计数已花掉），下发面按「无绕行、继续判定原步」
            # 处理（current_instruction 空指令回落活动步）。
            if not override.get("correction_required", True):
                ctx.clear_hold()
                applied = ctx.commit_correction("")
                emit({"phase": "watcher_correction_apply", "seq": seq,
                      "instruction": "",
                      "step": (applied or episode).get("step"),
                      "episode": (applied or episode).get("episode"),
                      "note": "correction_reason_required=false — 空指令照发",
                      "judge": "human_assist", "source": "human_assist",
                      "triggered_ts_unix_ms": now_ms})
                return AssistResult(events, True, True, None)
            return AssistResult(events, True, True, None)
        # 注入门未开（纠错关/影子/无 plan）：只记录，并解除本次悬停——否则没有
        # correction 提交这唯一清理通路，机械臂会被永久卡在 hold 上。
        ctx.clear_hold()
        emit({"phase": "watcher_mistake", "seq": seq, "reason": reason,
              "note": "correction off / shadow mode — record only",
              "judge": "human_assist", "source": "human_assist"})
        return AssistResult(events, False, False, None)

    if action == "correction":
        # single-cleaner：hold 的解除只走纠偏提交这一条通路（两头一致）。
        ctx.clear_hold()
        applied = ctx.commit_correction(note)
        emit({"phase": "watcher_correction_apply", "seq": seq, "instruction": note,
              "step": applied.get("step") if applied else None,
              "episode": applied.get("episode") if applied else None,
              "judge": "human_assist", "source": "human_assist",
              "triggered_ts_unix_ms": now_ms})
        return AssistResult(events, False, False, None)

    # cancel：解除等待、清掉未提交的纠偏 overlay；哨兵操作按各头注入层约定。
    removed = ctx.clear_correction()
    emit({"phase": "watcher_resumed", "reason": "human_assist_cancel",
          "judge": "human_assist", "source": "human_assist",
          "triggered_ts_unix_ms": now_ms})
    if override.get("cancelled_pending_reason"):
        # A reason dialog that was opened and then cancelled represents a false
        # positive.  Put it on the replay timeline at the original trigger,
        # while retaining the actual cancel time for audit.
        emit({"phase": "watcher_mistake", "seq": seq,
              "state": "mistake",
              "reason": "人工判定弹窗已取消（误判）",
              "note": "false_positive: pending judgment cancelled",
              "false_positive": True,
              "cancelled_action": override.get("cancelled_action"),
              "cancelled_at_unix_ms": override.get("cancelled_at_unix_ms") or now_ms,
              "judge": "human_assist", "source": "human_assist",
              "triggered_ts_unix_ms": trigger_ms})
    if removed is not None:
        emit({"phase": "watcher_correction_done", "seq": seq,
              "step": removed.get("step"), "episode": removed.get("episode"),
              "depth": removed.get("depth", 1), "resolved": False,
              "note": "human_cancelled", "judge": "human_assist"})
    return AssistResult(events, False, False, None)
