#!/usr/bin/env python3
"""Human watcher — the 人工判定 watcher head (watcher_type=human).

Same process contract as watcher.py (the VLM judge), but the judge is a person at
the console: the run proceeds until someone clicks 完成 / 失败 on the Web UI, which
POSTs /verdict and drops a verdict file. Like every other judge head, clicks go
through a consecutive-N debounce first: --confirm-n same-state clicks in a row
confirm the verdict (default 1 = 点击即确认; a different state resets the streak —
防误触). This process only waits for that confirmation (or the stop sentinel, i.e.
/terminate / budget reap), then performs the watcher terminal duties every watcher
head owns:

  - the event log vocabulary (watcher_start / watcher_judge / watcher_stop /
    watcher_mail / watcher_exit) so the console lanes, /tasks verdict and the
    replay package all read exactly like a VLM-watcher run;
  - the task_result mail (spooled always, POSTed when --brain-url is set) with
    stopped_by="human" — the Agent/brain caller gets the same guaranteed reply;
  - the result marker, so the cerebellum's fallback mail keeps exactly-once.

A human verdict is the judge lane's "判定成立" — and by the unified 停机权 (enforced
stop) contract it stops the run ONLY when enforcement is on (--enforce-stop, the
default): the stop sentinel is empty-touched, exactly like the VLM watcher's
enforced stop. With --no-enforce-stop (影子模式) the click is recorded and logged
but the sentinel is never touched — the run continues on budget / terminate, and
the terminal mail carries the human's verdict with a physical stopped_by, mirroring
watcher.py's judge-only path. Whatever arrives second decides the physical end.
"""
import argparse
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mail import Mailer  # noqa: E402  cerebellum->brain mail protocol
from vla_status import VlaStatus  # noqa: E402  shared VLA-activity reader (watcher.py too)
from watcher_contract import (  # noqa: E402  契约收尾共享实现（§1/§4）+ env 解析助手
    attribute_stopped_by,
    env_flag as _env_flag,
    env_int as _env_int,
    send_task_result,
    shadow_reason,
    stop_sentinel_reason,
    watcher_judge_id,
)
import plan as instruction_plan  # noqa: E402  指令清单（§4.2；本进程单写者推进子步）
import watcher.step_consume as step_consume  # noqa: E402  三 watcher 统一消费契约（§4.2 台账补事件构造）
import human_interaction  # noqa: E402  shared streak window/target semantics
try:  # noqa: E402
    import runtime_overrides  # run-local VLA/Watcher hot-configuration channel
except Exception:  # pragma: no cover - minimal human-watcher image
    runtime_overrides = None  # type: ignore[assignment]
# 人工辅助五动作（解析器 + 状态机骨架）与 watcher.py 共用一份（human_assist）。
from human_assist import (  # noqa: E402
    ADVANCE_PENDING, AssistCtx, apply_assist_action, read_assist,
)


def _human_poll_interval_s():
    """Bound the human-input poll so action files are observed quickly.

    The old 200ms cadence made a confirmed click feel sluggish even though the
    browser had already updated locally.  50ms keeps the normal path responsive
    while retaining a small, configurable upper bound for low-power machines.
    """
    try:
        value = float(os.environ.get("CEREBELLUM_HUMAN_WATCH_INTERVAL_S", "0.05"))
    except (TypeError, ValueError):
        value = 0.05
    return max(0.02, min(0.5, value))


def log(event):
    print(json.dumps({"ts": round(time.time(), 3), **event}, ensure_ascii=False), flush=True)


def _send_step_mail(mailer, args, start_time, completed, nxt, total, steps):
    """逐步复核通道：把「这一步确认完成、下步已推进」寄给大脑 —— **非终局、非阻塞**
    （daemon 线程投递；失败的代价只是一条 log）。与 watcher.py 的同名通道同构。"""
    mail = {
        "in_reply_to": args.task_id,
        "from": f"cerebellum:{args.instance_id}",
        "to": args.brain_id,
        "subject": f"step {completed['id']}/{total} done: {completed['instruction'][:50]}",
        "event": "task_step",
        "task_id": args.task_id,
        "instruction": args.instruction,
        "completed_step": completed["id"],
        "completed_instruction": completed["instruction"],
        "next_step": nxt["id"],
        "next_instruction": nxt["instruction"],
        "total": total,
        "steps": steps,
        "elapsed_s": round(time.time() - start_time, 1),
        "watcher_type": "human",
        "watcher_scheme": args.watcher_scheme,
    }

    def _deliver():
        mailed = mailer.send(mail)
        log({"phase": "watcher_step_mail", "completed_step": mail["completed_step"],
             "step": mail["next_step"], "total": mail["total"],
             "status": mailed["status"], "judge": "human"})

    threading.Thread(target=_deliver, daemon=True,
                     name=f"step-mail-{completed['id']}").start()


def _read_verdict(verdict_file):
    """The /verdict drop: {"verdict": "complete"|"error", "note": ..., "at": ts,
    "clicks": n, "streak": n, "step": i|null}.  None when no verdict (yet), or an
    unreadable drop (treated as no verdict — never crash the watch). `at` identifies
    a click: every POST /verdict (re)writes it, so a changed `at` IS a new click
    (falls back to file mtime for hand-written drops).  streak/step are the server's
    per-step streak bookkeeping (see _verdict_payload); hand-written drops lack them
    and the watcher falls back to its own local counting."""
    try:
        with open(verdict_file, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    state = data.get("verdict")
    if state not in ("complete", "error"):
        return None
    # The server may persist an unconfirmed candidate so the next click can
    # continue the one-second streak, but candidates must not stop/advance the
    # watcher until the required count (and, for error, the reason) is present.
    if bool(data.get("candidate")):
        return None
    at = data.get("at")
    if not isinstance(at, (int, float)):
        try:
            at = os.path.getmtime(verdict_file)
        except OSError:
            at = None
    streak = data.get("streak")
    advance = data.get("advance") if isinstance(data.get("advance"), dict) else None
    # 判定目标纠偏 episode（server 按 plan 文件权威读数随 drop 落；无/无法强转
    # = 基础子步目标——消费侧据此启用陈票门：目标 episode 已消失则丢弃而非
    # 错位推进/终局，事故 run-212953592991）。
    drop_ep = data.get("correction_episode")
    try:
        drop_ep = int(drop_ep) if drop_ep is not None else None
    except (TypeError, ValueError):
        drop_ep = None
    triggered_at = data.get("triggered_at_unix_ms")
    try:
        triggered_at = int(triggered_at) if triggered_at is not None else None
    except (TypeError, ValueError, OverflowError):
        triggered_at = None
    confirmed_at = data.get("confirmed_at_unix_ms")
    try:
        confirmed_at = int(confirmed_at) if confirmed_at is not None else None
    except (TypeError, ValueError, OverflowError):
        confirmed_at = None
    return {"state": state, "note": str(data.get("note") or "").strip()[:200], "at": at,
            "streak": int(streak) if isinstance(streak, int) and streak > 0 else None,
            "step": data.get("step"), "advance": advance,
            "correction_episode": drop_ep,
            "triggered_at_unix_ms": triggered_at,
            "confirmed_at_unix_ms": confirmed_at,
            # 底稿溯源：接管等效判定（实体键接管同记）落 source=takeover。
            "source": str(data.get("source") or "").strip().lower()}


def _read_correction(correction_file):
    """The /correction drop (人工纠偏操作台, §4.2): {"action": "start"|"apply"|"clear",
    "instruction": ..., "note": ..., "at": ts}. None when absent/unreadable/invalid.
    `at` identifies one operator action (every POST rewrites the drop)."""
    try:
        with open(correction_file, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    action = str(data.get("action") or "").strip().lower()
    if action not in ("start", "apply", "clear"):
        return None
    at = data.get("at")
    if not isinstance(at, (int, float)):
        try:
            at = os.path.getmtime(correction_file)
        except OSError:
            at = None
    return {"action": action, "at": at,
            "instruction": str(data.get("instruction") or "").strip()[:200],
            "note": str(data.get("note") or "").strip()[:200]}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("instruction", nargs="?",
                    help='task instruction the human judges, e.g. "pick up the banana"')
    ap.add_argument("--task", default="",
                    help="the OVERALL task goal (context); the positional instruction is the "
                         "current L1 sub-step. Empty -> falls back to the instruction.")
    ap.add_argument("--verdict-file", required=True,
                    help="POST /verdict drop point: the human's judgment lands here as JSON.")
    ap.add_argument("--correction-file", default="",
                    help="POST /correction drop point (人工纠偏 start/apply/clear, §4.2)；"
                         "本进程据此把 pending/apply/clear 写进 plan overlay——单写者仍在这里。")
    ap.add_argument("--human-assist-file", default="", help="人工覆盖动作 drop 点")
    ap.add_argument("--stop-file", default=os.environ.get("VLA_STOP_FILE", "/tmp/vla_stop"))
    ap.add_argument("--vla-log", default=os.environ.get("VLA_LOG_FILE", ""),
                    help="this run's motion_loop stdout log; tailed for VLA activity "
                         "(phase events / cycle counts / traceback) folded into the "
                         "task_result mail — the same `vla` block as the VLM watcher. "
                         "Empty = VLA-unaware (watcher-only mode).")
    ap.add_argument("--vla-exit-file", default="",
                    help="cerebellum-written JSON {rc, exited_at}; lets the no-verdict mail "
                         "attribute an early end to the VLA/control link (stopped_by=vla_exit).")
    # --- cerebellum -> brain mail (same transport contract as watcher.py) ---
    ap.add_argument("--mail-outbox",
                    default=os.environ.get("CEREBELLUM_MAIL_OUTBOX", "/tmp/cerebellum_mail.jsonl"))
    ap.add_argument("--brain-url", default=os.environ.get("CEREBELLUM_BRAIN_URL", ""))
    ap.add_argument("--brain-id", default=os.environ.get("CEREBELLUM_BRAIN_ID", "brain"))
    ap.add_argument("--instance-id",
                    default=os.environ.get("CEREBELLUM_INSTANCE_ID", "cerebellum"))
    ap.add_argument("--task-id", default=os.environ.get("CEREBELLUM_TASK_ID", ""))
    ap.add_argument("--watcher-scheme", default="human",
                    help="scheme id recorded in the task_result envelope")
    ap.add_argument("--watcher-states", default="",
                    help="逗号分隔的本次启用判定状态；人工点击的实际权限仍由平台"
                         " /verdict 与人工辅助端点统一校验")
    ap.add_argument("--group-id", default="",
                    help="optional long-horizon task group id")
    # 数采溯源对（任务卡片 × 执行人）：server 随 /run 下发；空 = 非数采 run，
    # task_result envelope 整键省略（与 watcher.py 同一约定）。
    ap.add_argument("--card-id", default="",
                    help="任务卡片 ID（数采 run 的 card_id 归因；空 = 非卡片 run）")
    ap.add_argument("--operator-id", default="",
                    help="操作人员 ID（本轮执行人归因；空 = 未填 operator）")
    ap.add_argument("--result-marker", default=os.environ.get("VLM_WATCHER_RESULT_MARKER", ""),
                    help="written once the task_result POST truly reaches the brain, so the "
                         "cerebellum's fallback fires only when this watcher never reported.")
    ap.add_argument("--enforce-stop", action=argparse.BooleanOptionalAction,
                    default=_env_flag("VLM_WATCHER_ENFORCE_STOP", True),
                    help="统一停机权（contract §4.1）：开 = 点击即软停任务；关 = 影子模式，"
                         "点击只记录判定，任务跑到预算/手动终止")
    ap.add_argument("--confirm-n", type=int,
                    default=_env_int("VLM_WATCHER_HUMAN_CONFIRM_N", 1),
                    help="连判确认次数：连续 N 次同向点击（成功/失败）才确认判定，"
                         "换向清零重计——防误触（默认 1 = 点击即确认；"
                         "env VLM_WATCHER_HUMAN_CONFIRM_N）")
    ap.add_argument("--plan-file", default=os.environ.get("CEREBELLUM_PLAN_FILE", ""),
                    help="指令清单（§4.2）状态文件：确认「完成」点击推进子步而不是收尾"
                         "（最后一步照旧终局）；本进程为该文件的单写者。空 = 单指令")
    ap.add_argument("--runtime-file", default=os.environ.get("CEREBELLUM_RUNTIME_FILE", ""),
                    help="run-local runtime_overrides.json；在下一次人工判定边界热加载"
                         "停机权/连判阈值等安全字段")
    ap.add_argument("--step-mail", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("CEREBELLUM_STEP_MAIL", False)),
                    help="逐步复核通道（默认 OFF）：每确认完成一步（非终局推进）即向大脑邮件"
                         "一封 event=task_step 非终局信；fire-and-forget，投递失败不影响运行")
    args, _unknown = ap.parse_known_args()  # contract §2.3: tolerate unknown args
    if _unknown:
        log({"phase": "human_args_ignored", "unknown": _unknown})

    if not args.instruction:
        ap.error("instruction is required")
    if not args.task_id:
        args.task_id = uuid.uuid4().hex

    verdict_file = Path(args.verdict_file)
    stop_file = Path(args.stop_file)
    mailer = Mailer(outbox=args.mail_outbox, brain_url=args.brain_url)
    start_time = time.time()

    confirm_n = max(1, int(args.confirm_n or 1))
    runtime_file = args.runtime_file or None
    runtime_lock = threading.RLock()
    runtime_disk_key = None
    runtime_doc = None

    def _runtime_file_key():
        if not runtime_file:
            return None
        try:
            stat = os.stat(runtime_file)
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    def refresh_runtime_overrides(force=False):
        """Apply safe human-head runtime fields at a polling boundary."""
        nonlocal runtime_disk_key, runtime_doc, confirm_n
        if not runtime_file or runtime_overrides is None:
            return False
        key = _runtime_file_key()
        with runtime_lock:
            if not force and (key is None or key == runtime_disk_key):
                return False
            try:
                fresh = runtime_overrides.load(runtime_file)
            except Exception:
                fresh = None
            if fresh is None:
                return False
            runtime_doc = fresh
            runtime_disk_key = key
            changed_threshold = False
            value = fresh.get("enforce_stop")
            if isinstance(value, bool) and value != bool(args.enforce_stop):
                args.enforce_stop = value
            value = fresh.get("confirm_n")
            if value is not None:
                try:
                    value = max(1, min(int(value), 20))
                except (TypeError, ValueError, OverflowError):
                    value = None
                if value is not None and value != confirm_n:
                    confirm_n = value
                    # ``assist_ctx`` is created below; the polling loop mirrors
                    # this value onto it before consuming the next click.
                    changed_threshold = True
            return changed_threshold

    refresh_runtime_overrides(force=True)
    # 指令清单（§4.2）：人工完成点击 = 子步 complete 确认——非最后一步推进
    # sequencer（本进程单写者），最后一步照旧终局。单指令 run plan 为 None。
    plan_path = args.plan_file or None
    plan = instruction_plan.load(plan_path) if plan_path else None
    plan_disk_key = None
    if plan_path:
        try:
            _stat = os.stat(plan_path)
            plan_disk_key = (_stat.st_mtime_ns, _stat.st_size)
        except OSError:
            plan_disk_key = None

    def refresh_plan_if_changed():
        """Reload a Plan edited by the runtime queue API/another Agent."""
        nonlocal plan, plan_disk_key
        if not plan_path:
            return
        try:
            _stat = os.stat(plan_path)
            key = (_stat.st_mtime_ns, _stat.st_size)
        except OSError:
            return
        if key == plan_disk_key:
            return
        fresh = instruction_plan.load(plan_path)
        if fresh is not None:
            plan = fresh
            plan_disk_key = key

    def current_assist_step():
        """步戳围栏：本进程是 base 子步的唯一写者，refresh 后现读 plan 即权威。"""
        refresh_plan_if_changed()
        active = plan.get("active") if isinstance(plan, dict) else None
        return active if isinstance(active, int) else None

    step_history = []
    step_started_at = start_time
    log({"phase": "watcher_start", "instruction": args.instruction,
         "task": args.task or None, "judge": "human",
         "stop_states": ["complete", "error"],
         "confirm_n": confirm_n,
         "enforce_stop": args.enforce_stop,
         "plan_steps": instruction_plan.step_count(plan) if plan else None,
         "brain_url": args.brain_url or None})

    # Wait: the human's verdict clicks, or a stop sentinel (terminate / the run thread's
    # reap after the VLA loop ended on its own). Keep the human-input cadence at 50ms by
    # default so click -> stop latency is below one normal motion boundary. Like every
    # other judge head a click only COUNTS:
    # confirm_n consecutive same-state clicks (each a fresh drop — `at` moves) confirm
    # the verdict; a different state resets the streak. On confirmation an enforced
    # verdict touches the sentinel itself (the loop's exit); a shadow verdict is
    # recorded and we keep waiting for the physical end (budget / terminate / VLA exit).
    verdict = None
    verdict_reason = ""
    enforced = False
    seq = 0
    streak_state, streak_count = None, 0
    seen_at = None
    correction_file = args.correction_file or None
    corr_seen_at = None
    assist_seen_at = None
    poll_interval_s = _human_poll_interval_s()
    hold_file = Path(f"/tmp/vla_hold_{args.task_id}")

    # —— 人工辅助注入层（人工头）：五动作骨架统一在 human_assist，这里只注入后端 ——
    # 与 AI 头（watcher.py）的差异：mistake 注入门只看 enforce_stop（本头没有纠错
    # 开关）；complete 推进由本进程就地 advance（不走 server 快速连击台账）；保留
    # 本头历史行为——complete 收口/推进、cancel 时顺带解除 hold（AI 头的 hold
    # 清理严格遵守 single-cleaner：只走 correction 提交通路，差异收在各自注入层）。
    def _touch_hold():
        try:
            hold_file.touch(exist_ok=True)
        except OSError:
            pass

    def _clear_hold():
        try:
            hold_file.unlink()
        except OSError:
            pass

    def _assist_finish(seq, reason, drop_episode=None):
        # complete 收口纠偏 overlay：overlay 激活即收口并回原步（不推进子步）。
        # drop_episode 非空且与当前 overlay 不同号 = 点击目标已被先行收口/换药，
        # 绝不碰当前 overlay——返回 False 交骨架走陈票丢弃。
        refresh_plan_if_changed()
        correction = plan.get("correction") if plan is not None else None
        if not isinstance(correction, dict):
            return False
        if drop_episode is not None and correction.get("episode") != drop_episode:
            return False
        removed = instruction_plan.clear_correction(plan_path, plan)
        if removed is not None:
            log({"phase": "watcher_correction_done", "seq": seq,
                 "step": removed.get("step"), "episode": removed.get("episode"),
                 "depth": removed.get("depth", 1), "resolved": True,
                 "note": "complete", "reason": reason, "judge": "human_assist"})
        _clear_hold()
        return removed is not None

    def _assist_advance(seq, reason):
        # complete 推进子步：False 仅表示确实是最后一步/无 plan；非最后一步
        # 的并发写入竞态返回 ADVANCE_PENDING，避免把暂时无法推进误判为终局。
        nonlocal plan
        refresh_plan_if_changed()
        if not args.enforce_stop:
            return False
        if plan is None:
            if plan_path:
                return ADVANCE_PENDING
            return False
        if instruction_plan.is_last_step(plan):
            return False
        completed = nxt = None
        for _attempt in range(2):
            evidence = {"task_id": args.task_id, "judge": "human_assist",
                        "judge_id": f"human-assist:{args.task_id}:{seq}",
                        "reason": reason, "step_id": plan.get("active")}
            try:
                completed, nxt = instruction_plan.advance(
                    plan_path, plan, evidence=evidence, emit=log)
            except instruction_plan.PlanCloseConflict as exc:
                log({'phase': 'watcher_close_conflict', **exc.payload()})
                return ADVANCE_PENDING
            if completed is not None and nxt is not None:
                break
            refresh_plan_if_changed()
            plan = instruction_plan.load(plan_path)
            if plan is None:
                break
        if completed is not None:
            log({"phase": "watcher_step_advance", "seq": seq,
                 "completed_step": completed["id"], "step": nxt["id"],
                 "total": instruction_plan.step_count(plan),
                 "instruction": nxt["instruction"], "judge": "human_assist",
                 "triggered_ts_unix_ms": int(time.time() * 1000)})
        if completed is not None and nxt is not None:
            _clear_hold()
            return True
        return ADVANCE_PENDING

    def _assist_inject(reason):
        # mistake 注入门（本头差异）：plan 可写且停机权开即注入——没有 AI 头那层
        # 纠错开关（人工头本来就以人工纠偏为主通路）。
        refresh_plan_if_changed()
        if plan is None or not plan_path or not args.enforce_stop:
            return None
        return instruction_plan.inject_pending_correction(plan_path, plan, reason)

    def _assist_commit(note):
        # correction 提交：把操作员输入的纠偏指令填进 pending overlay。空指令合法
        # （correction_reason_required=false 的立即空提交路径）——fill_correction
        # 会打 empty 标记，下发面回落活动步指令。
        refresh_plan_if_changed()
        if (plan is None or not plan_path
                or not instruction_plan.correction_pending(plan)):
            return None
        return instruction_plan.fill_correction(plan_path, plan, note)

    def _assist_clear():
        # cancel：本头历史行为——无条件解除悬停（兜底手写 drop），再清 overlay。
        refresh_plan_if_changed()
        _clear_hold()
        if plan is not None and plan_path and plan.get("correction") is not None:
            return instruction_plan.clear_correction(plan_path, plan)
        return None

    def _assist_stop():
        # 终局停机（停机权开才被骨架调用）：空 touch stop 哨兵（同 VLM watcher）。
        try:
            stop_file.touch(exist_ok=True)
        except OSError:
            pass

    assist_ctx = AssistCtx(
        need=confirm_n, enforce_stop=bool(args.enforce_stop), seq=seq + 1,
        set_hold=_touch_hold, clear_hold=_clear_hold,
        finish_correction=_assist_finish, try_advance=_assist_advance,
        inject_pending=_assist_inject, commit_correction=_assist_commit,
        clear_correction=_assist_clear, stop_run=_assist_stop,
        reason_complete="手柄确认完成", reason_error="手柄确认失败",
        current_step=current_assist_step)
    while True:
        if refresh_runtime_overrides():
            # A threshold edit starts a fresh debounce window; old clicks must
            # not satisfy a newly selected safety policy.
            streak_state, streak_count = None, 0
        assist_ctx.need = confirm_n
        assist_ctx.enforce_stop = bool(args.enforce_stop)
        # Keep the human judge's target aligned with an external hot-swap before
        # consuming any click or correction drop for this polling iteration.
        refresh_plan_if_changed()
        override = read_assist(args.human_assist_file)
        if override is not None and override["at"] != assist_seen_at:
            assist_seen_at = override["at"]
            assist_ctx.seq = seq + 1
            result = apply_assist_action(override, assist_ctx)
            for event in result.events:
                log(event)
            if result.verdict:
                # 终局锁存（含停机权归因：enforced 点击的 stopped_by 必须是 human，
                # 旧内嵌版漏设 enforced 会把点击停机误归因为预算耗尽）。
                verdict, verdict_reason = result.verdict
                enforced = bool(args.enforce_stop)
        # 人工纠偏操作台（§4.2）：/correction drop → plan overlay（本进程单写者）。
        # start = 悬停（运动环取消在飞 chunk 并原地等待指令）；apply = 填入纠偏
        # 指令（下一 cycle 热切换执行）；clear = 恢复/取消（热切换回原步）。
        # 终局判定已锁存后忽略纠错操作（run 正在收尾）。
        if verdict is None and correction_file and plan is not None:
            corr_drop = _read_correction(correction_file)
            if corr_drop is not None and corr_drop["at"] != corr_seen_at:
                corr_seen_at = corr_drop["at"]
                action = corr_drop["action"]
                if action == "start" and plan.get("correction") is None:
                    episode = instruction_plan.inject_pending_correction(
                        plan_path, plan, corr_drop["note"])
                    if episode is not None:
                        log({"phase": "watcher_correction_start", "seq": seq,
                             "step": episode["step"], "episode": episode["episode"],
                             "mistake_reason": episode["reason"] or "人工触发纠偏",
                             "judge": "human"})
                elif action == "apply" \
                        and instruction_plan.correction_pending(plan) \
                        and corr_drop["instruction"]:
                    filled = instruction_plan.fill_correction(
                        plan_path, plan, corr_drop["instruction"])
                    if filled is not None:
                        log({"phase": "watcher_correction_apply", "seq": seq,
                             "step": filled["step"], "episode": filled["episode"],
                             "instruction": filled["instruction"],
                             "budget_cycles": filled.get("budget_cycles"),
                             "judge": "human"})
                elif action == "clear" and plan.get("correction") is not None:
                    was_pending = instruction_plan.correction_pending(plan)
                    removed = instruction_plan.clear_correction(plan_path, plan)
                    if removed is not None:
                        log({"phase": "watcher_correction_done", "seq": seq,
                             "step": removed["step"], "episode": removed["episode"],
                             "resolved": not was_pending,
                             "note": "human_cancelled" if was_pending
                                     else "human_back_on_track",
                             "judge": "human"})
        if verdict is None:
            drop = _read_verdict(verdict_file)
            if drop is not None and drop["at"] != seen_at:
                seen_at = drop["at"]
                seq += 1
                state, note = drop["state"], drop["note"]
                reason = note or ("人工判定完成" if state == "complete" else "人工判定失败")
                log({"phase": "watcher_judge", "seq": seq,
                     "judge_id": watcher_judge_id(getattr(args, "task_id", ""), seq, "human"),
                     "state": state,
                     "elapsed_s": round(time.time() - start_time, 1),
                     "reason": reason, "judge": "human",
                     # 接管等效判定底稿：与真人按键可分辨（回放标「接管触发」）。
                     **({"triggered_by": "takeover"}
                        if drop.get("source") == "takeover" else {}),
                     # A reason dialog may be confirmed seconds after the
                     # button press. Keep the judgment on the trigger instant.
                     "triggered_ts_unix_ms": (
                         drop.get("triggered_at_unix_ms")
                         or int(time.time() * 1000)),
                     **({"confirmed_at_unix_ms": (
                            drop.get("confirmed_at_unix_ms")
                            or int(time.time() * 1000))}
                        if drop.get("triggered_at_unix_ms") else {})})
                if drop["streak"] is not None:
                    # 服务端（/verdict）已按「同向同子步续击」记账、并随 step 推进清零
                    # （drop 带 streak 与 step）——唯一事实源，本进程直接采用，杜绝
                    # server 与 watcher 双份计数错位（前端一看「已确认」就锁按钮，
                    # watcher 却还在等连击 → Plan 不推进、面板卡死）。
                    prev_count = streak_count if streak_state == state else 0
                    new_count = int(drop["streak"])
                    if streak_state is not None and (state != streak_state or new_count < prev_count):
                        log({"phase": "watcher_streak_reset", "seq": seq,
                             "was": streak_state, "streak": prev_count,
                             "judge": "human"})
                    streak_state, streak_count = state, new_count
                elif state == streak_state:
                    streak_count += 1
                else:
                    if streak_state is not None:
                        log({"phase": "watcher_streak_reset", "seq": seq,
                             "was": streak_state, "streak": streak_count,
                             "judge": "human"})
                    streak_state, streak_count = state, 1
                if streak_count >= confirm_n:
                    correction = plan.get("correction") if plan is not None else None
                    drop_ep = drop.get("correction_episode")
                    # 临时纠偏也由同一套 complete/error 判定驱动：complete 只
                    # 收口当前 overlay，直接回到最初 active 步，不推进父步骤。
                    if state == "complete" and isinstance(correction, dict) \
                            and (drop_ep is None
                                 or correction.get("episode") == drop_ep):
                        removed = instruction_plan.clear_correction(plan_path, plan)
                        if removed is not None:
                            log({"phase": "watcher_correction_done", "seq": seq,
                                 "step": removed.get("step"),
                                 "episode": removed.get("episode"),
                                 "depth": removed.get("depth", 1),
                                 "resolved": True, "note": "complete",
                                 "reason": reason, "judge": "human"})
                        streak_state, streak_count = None, 0
                        try: hold_file.unlink()
                        except OSError: pass
                        continue
                    # 陈票门（事故 run-212953592991）：drop 判的是纠偏 episode，
                    # 但「点击 → 消费」窗口内它已被先行收口（或换药成新 episode）
                    # ——目标消失 = 本轮确认幂等丢弃，绝不推进/终局恢复的原始
                    # 步骤。连击清零：要判原步，从 1/N 重新点。
                    if state == "complete" and drop_ep is not None:
                        log({"phase": "watcher_stale_target", "seq": seq,
                             "state": "complete",
                             "correction_episode": drop_ep,
                             "note": "纠偏目标已先行收口——人工 complete 丢弃"
                                     "（不推进、不终局）",
                             "judge": "human"})
                        streak_state, streak_count = None, 0
                        continue
                    # 快速连击路径：服务端 /verdict 已就地同步推进（drop 带
                    # advance 台账）——本进程不再二次 advance，只刷新内存态到
                    # 新子步并照常补 watcher_step_advance 事件/逐步邮件台账。
                    # 快速连管齐下，相邻两次点击的中间 drop 可能被覆盖 ——
                    # 事件/邮件台账允许合并，plan 文件的逐步 status 始终完整。
                    advance_info = drop.get("advance")
                    if state == "complete" and plan is not None and args.enforce_stop \
                            and isinstance(advance_info, dict) and advance_info.get("next_id"):
                        fresh = instruction_plan.load(plan_path)
                        if fresh is not None:
                            plan = fresh
                        completed = {
                            "id": advance_info.get("completed_id"),
                            "instruction": str(advance_info.get("completed_instruction") or ""),
                            "corrections": int(advance_info.get("completed_corrections") or 0),
                        }
                        nxt = {
                            "id": advance_info.get("next_id"),
                            "instruction": str(advance_info.get("next_instruction") or ""),
                        }
                        step_history.append(
                            step_consume.ledger_to_history_entry(
                                advance_info, reason=reason,
                                elapsed_s=round(time.time() - step_started_at, 1)))
                        step_started_at = time.time()
                        total = int(advance_info.get("total")
                                    or instruction_plan.step_count(plan))
                        log({**step_consume.ledger_to_events(
                                 advance_info, seq=seq),
                             "judge": "human"})
                        if args.step_mail:
                            _send_step_mail(mailer, args, start_time, completed, nxt,
                                            total, list(step_history))
                        streak_state, streak_count = None, 0
                        continue
                    # 两段写窗口对账（事故 run-0566bb90b5aa：服务端 /verdict
                    # 的 confirmed 裸 drop 与 advance 台账覆写不是一次原子写——
                    # 50ms 轮询可插进窗口，读到「无台账」版本；恰在此时服务端已
                    # 同步推进。若按无台账分支再 advance 一次，一条指令吃两条
                    #（1→3，操作员体感「双击确认跳两指令」）。防线：plan 文件
                    # 权威步 ≠ drop.step ⇒ 服务端那次推进必然已落——本消费只补
                    # 事件/邮件台账，绝不二次 advance；权威步与判定步矛盾态
                    #（落后）幂等丢弃，终局只在两者一致时发生。
                    drop_step_raw = drop.get("step")
                    try:
                        drop_step_i = (int(drop_step_raw)
                                       if drop_step_raw is not None else None)
                    except (TypeError, ValueError):
                        drop_step_i = None
                    if state == "complete" and plan is not None and args.enforce_stop \
                            and drop_step_i is not None:
                        fresh = instruction_plan.load(plan_path)
                        fresh_active = (fresh.get("active")
                                        if isinstance(fresh, dict) else None)
                        if fresh is not None and isinstance(fresh_active, (int, float)) \
                                and not isinstance(fresh_active, bool) \
                                and int(fresh_active) != drop_step_i:
                            plan = fresh
                            if int(fresh_active) > drop_step_i:
                                steps = plan.get("steps") or []
                                completed = (steps[drop_step_i - 1]
                                             if 1 <= drop_step_i <= len(steps) else None)
                                nxt_step_id = int(fresh_active)
                                nxt = (steps[nxt_step_id - 1]
                                       if 1 <= nxt_step_id <= len(steps) else None)
                                if completed is not None and nxt is not None:
                                    step_history.append({
                                        "id": completed.get("id"),
                                        "instruction": str(completed.get("instruction") or ""),
                                        "verdict": "complete", "reason": reason,
                                        "elapsed_s": round(time.time() - step_started_at, 1),
                                        "corrections": int(completed.get("corrections") or 0),
                                    })
                                    step_started_at = time.time()
                                    total = instruction_plan.step_count(plan)
                                    log({"phase": "watcher_step_advance", "seq": seq,
                                         "completed_step": completed.get("id"),
                                         "step": nxt.get("id"), "total": total,
                                         "instruction": str(nxt.get("instruction") or ""),
                                         # 现场可统计这条防线被窗口命中的频次。
                                         "ledger_lost_recovered": True,
                                         "judge": "human"})
                                    if args.step_mail:
                                        _send_step_mail(mailer, args, start_time,
                                                        {"id": completed.get("id"),
                                                         "instruction": str(completed.get("instruction") or ""),
                                                         "corrections": int(completed.get("corrections") or 0)},
                                                        {"id": nxt.get("id"),
                                                         "instruction": str(nxt.get("instruction") or "")},
                                                        total, list(step_history))
                                streak_state, streak_count = None, 0
                                continue
                            # 权威步落后于判定步的矛盾态：陈票幂等丢弃——绝不
                            # 推进也绝不终局。2026-09-15 生产站点 16:34 的
                            # 「按键无反应」事故形态就是这条静默分支：操作员确认
                            # 的 drop 被吞却无任何日志——必须打点，操作台/回看
                            # 才能对出「按了但没生效」的账。
                            log({"phase": "watcher_stale_drop", "seq": seq,
                                 "state": "complete",
                                 "drop_step": drop_step_i,
                                 "active_step": int(fresh_active),
                                 "note": "权威步落后于判定步——陈票幂等丢弃"
                                         "（不推进、不终局）",
                                 "judge": "human"})
                            streak_state, streak_count = None, 0
                            continue
                    # 指令清单（§4.2）：确认「完成」且非最后一步 → 推进 sequencer
                    # 而不是收尾。影子模式不推进（影子=观察者，step 推进是物理影响，
                    # 语义与 Link/契约一致）。推进后连击归零，继续等下一步的点击。
                    if state == "complete" and plan is not None and args.enforce_stop \
                            and not instruction_plan.is_last_step(plan):
                        try:
                            completed, nxt = instruction_plan.advance(
                                plan_path, plan,
                                evidence={"task_id": args.task_id, "judge": "human",
                                          "judge_id": watcher_judge_id(args.task_id, seq, "human"),
                                          "reason": reason, "step_id": plan.get("active"),
                                          "triggered_at_unix_ms": drop.get("triggered_at_unix_ms"),
                                          "confirmed_at_unix_ms": drop.get("confirmed_at_unix_ms")},
                                emit=log)
                        except instruction_plan.PlanCloseConflict as exc:
                            log({'phase': 'watcher_close_conflict', **exc.payload()})
                            streak_state, streak_count = None, 0
                            continue
                        if completed is None or nxt is None:
                            # A concurrent runtime Agent edit won the Plan
                            # revision race.  Refresh and discard this stale
                            # click; do not emit a false step transition.
                            refresh_plan_if_changed()
                            streak_state, streak_count = None, 0
                            continue
                        step_history.append({
                            "id": completed["id"], "instruction": completed["instruction"],
                            "verdict": "complete", "reason": reason,
                            "elapsed_s": round(time.time() - step_started_at, 1),
                            "corrections": completed.get("corrections") or 0,
                        })
                        step_started_at = time.time()
                        total = instruction_plan.step_count(plan)
                        log({"phase": "watcher_step_advance", "seq": seq,
                             "completed_step": completed["id"], "step": nxt["id"],
                             "total": total,
                             "instruction": nxt["instruction"], "judge": "human"})
                        if args.step_mail:
                            _send_step_mail(mailer, args, start_time, completed, nxt,
                                            total, list(step_history))
                        streak_state, streak_count = None, 0
                        continue
                    verdict, verdict_reason = state, reason
                    enforced = bool(args.enforce_stop)
                    if enforced:
                        # Unified 停机权 ON: the confirmed click drives the stop —
                        # empty-touch the sentinel, same semantics as the VLM
                        # watcher's enforced stop.
                        try:
                            stop_file.touch(exist_ok=True)
                        except OSError:
                            pass
                        if plan is not None:
                            # 终局步状态与同一份 close receipt 原子落盘。
                            act = plan.get("active")
                            try:
                                closed, _ = instruction_plan.close_step(
                                    plan_path, plan, state,
                                    evidence={"task_id": args.task_id, "judge": "human",
                                              "judge_id": watcher_judge_id(args.task_id, seq, "human"),
                                              "reason": reason, "step_id": act,
                                              "triggered_at_unix_ms": drop.get("triggered_at_unix_ms"),
                                              "confirmed_at_unix_ms": drop.get("confirmed_at_unix_ms")},
                                    advance=False, emit=log)
                            except instruction_plan.PlanCloseConflict as exc:
                                log({'phase': 'watcher_close_conflict', **exc.payload()})
                                closed = None
                            steps_now = plan.get("steps") or []
                            if closed is not None and isinstance(act, int) \
                                    and 1 <= act <= len(steps_now):
                                step_history.append({
                                    "id": act, "instruction": steps_now[act - 1].get("instruction", ""),
                                    "verdict": state, "reason": reason,
                                    "elapsed_s": round(time.time() - step_started_at, 1),
                                    "corrections": steps_now[act - 1].get("corrections") or 0,
                                })
                    # Keep replay aligned to the original human trigger when a
                    # reason dialog delayed the final confirmation.  The JSONL
                    # record timestamp remains the actual send/stop time for
                    # audit purposes; the semantic event time is the trigger.
                    log({"phase": "watcher_stop", "seq": seq, "state": state,
                         "streak": streak_count, "need": confirm_n,
                         "reason": reason, "enforced": enforced, "judge": "human",
                         "triggered_ts_unix_ms": (
                             drop.get("triggered_at_unix_ms")
                             or int(time.time() * 1000)),
                         **({"confirmed_at_unix_ms": (
                                drop.get("confirmed_at_unix_ms")
                                or int(time.time() * 1000))}
                            if drop.get("triggered_at_unix_ms") else {})})
                else:
                    log({"phase": "watcher_candidate", "seq": seq, "state": state,
                         "streak": streak_count, "need": confirm_n, "judge": "human"})
        if stop_file.exists():
            break
        time.sleep(poll_interval_s)

    # 契约收尾统一走 watcher_contract（§1/§4）：与 VLM watcher 同一份 VlaStatus
    # 快照（日志尾 phase 事件/cycle 计数/traceback + 小脑写的 exit JSON，不只 rc）
    # → 终局归因级联 → 唯一一封 task_result 邮件 → 送达成功才写 result-marker。
    vla_status = VlaStatus(args.vla_log, args.vla_exit_file)
    vla = vla_status.snapshot()
    elapsed = round(time.time() - start_time, 1)
    # 哨兵文本只在人工没有自己驱动停止时才有意义（enforced 点击 = 空 touch 哨兵）。
    cancel_reason = "" if enforced else stop_sentinel_reason(stop_file)
    stopped_by = attribute_stopped_by(
        judged=verdict is not None, enforced=enforced,
        cancel_reason=cancel_reason, vla=vla, stopper="human")

    if verdict is not None and enforced:
        # 停机权开：确认点击驱动了物理停止，归因就是人工判定。
        final_verdict = verdict
        final_reason = verdict_reason
        exit_reason = "human verdict"
    elif verdict is not None:
        # 影子模式：人工已判定，但物理收尾来自他方（预算/终止/VLA 先死）——判定
        # 照常进邮件，stopped_by 归物理停止。
        final_verdict = verdict
        final_reason = shadow_reason(verdict_reason, stopped_by)
        exit_reason = "human verdict (judge-only) + physical stop"
    else:
        # 哨兵先到：run 未被人工判定（预算/终止/VLA 退出）。reason 文案是人工头
        # 自己的（中文详情），归因级联与 watcher.py 的无判定 _finalize 同构。
        final_verdict = "incomplete"
        exit_reason = "stop sentinel without a verdict"
        if cancel_reason:
            final_reason = cancel_reason
        elif stopped_by == "vla_exit":
            rc_txt = f"rc={vla.get('rc')}" if vla.get("rc") is not None else "退出码未知"
            err_txt = f"，最后错误：{vla.get('error_tail')}" if vla.get("error_tail") else ""
            final_reason = f"VLA 循环先行退出（{rc_txt}{err_txt}），人工未判定"
        else:
            final_reason = "cycle 预算跑满 / 运行结束，人工未判定"

    report = (f"判定：{final_verdict}（{final_reason}）\n"
              f"判定方式：人工（操作员在测试台点击 完成/失败）\n"
              f"VLA 循环：{vla_status.report_line()}；历时 {elapsed} s")
    send_task_result(
        mailer, log,
        task_id=args.task_id,
        instance_id=args.instance_id,
        brain_id=args.brain_id,
        instruction=args.instruction,
        verdict=final_verdict,
        reason=final_reason,
        report=report,
        started_at=start_time,
        stopped_by=stopped_by,
        watcher_type="human",
        watcher_scheme=args.watcher_scheme,
        group_id=args.group_id,
        card_id=args.card_id,
        operator_id=args.operator_id,
        result_marker=args.result_marker,
        # 人工头专有字段：总目标上下文、清单 run 的逐步台账（§4.2）、VLA 快照。
        extra={"task": args.task or None, "progress": None,
               "steps": step_history or None, "vla": vla},
    )
    log({"phase": "watcher_exit", "reason": exit_reason})


if __name__ == "__main__":
    main()
