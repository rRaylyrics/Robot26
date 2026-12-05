#!/usr/bin/env python3
"""人工判定域（2026-09 从 server.py 平移）：

* 判定状态开关：HUMAN_VERDICTS / WATCHER_STATE_LABELS / 运行态兜底（_watcher_state_enabled）
* 连击台账：同一动作连击达确认（_record_human_streak）+ 陈票/推进（_fresh_plan_target）
* 判定入口：/human-assist（手柄、按钮、HTTP 共用）与 /verdict（人工 watcher 直接判）
* 理由链：接管/错误/完成三档共用一条落盘链（_takeover_reason_record/payload）
* 保持与纠偏：/hold、/correction 的相位与哨兵

函数体逐行未改；凡是要读 server 的模块级状态/工具/常量（_active / _state_lock /
_snapshot / _sentinel_file / _human_streak_lock …）一律经 _srv() 延迟取——server 会
import 本模块，模块级反向依赖会成环；延迟取同时保住补丁语义（测试 patch
server._active / _fresh_plan_target / _sync_human_complete_plan 继续生效——后两个名字
虽然住在本模块，调用点仍写 _srv()，就是为了让补丁打得中）。"""

import os
import threading
import time
from urllib.parse import unquote

import human_interaction
import data_sources.json_store as json_store
import plan as instruction_plan

__all__ = [
    'HUMAN_VERDICTS',
    'WATCHER_STATE_LABELS',
    '_watcher_state_enabled',
    '_human_target_context',
    '_fresh_plan_target',
    '_record_human_streak',
    '_existing_close_payload',
    '_discard_close_drop',
    '_sync_human_complete_plan',
    '_human_judgment_need',
    'HUMAN_INPUT_OPERATOR_CHANNEL',
    '_human_input_aliases',
    '_human_assist_payload',
    '_takeover_hold_payload',
    '_takeover_reason_lock',
    '_takeover_reason_record',
    '_takeover_reason_payload',
    '_verdict_payload',
    '_hold_payload',
    'CORRECTION_ACTIONS',
    '_correction_payload',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


HUMAN_VERDICTS = {"complete": "complete", "error": "error", "failure": "error"}


# The only host-owned edge channel that may consume a declarative mapping in
# this batch.  The channel name is fixed in host code: it is never read from a
# request body, and HTTP/WS/MCP judgment payloads never pass it.
HUMAN_INPUT_OPERATOR_CHANNEL = "operator_input"


def _human_input_aliases(channel):
    """Return declarative aliases bound to one host-owned input channel.

    Only accepted edge events from the existing Adapter/RAP operator-input
    client call this.  The channel is a host constant (not caller-supplied), so
    a forged ``source`` in an HTTP/WS/MCP body cannot opt into a package.  Any
    plugin/registry failure returns an empty map and leaves the existing
    physical/canonical path untouched.
    """
    if channel != HUMAN_INPUT_OPERATOR_CHANNEL:
        return {}
    try:
        from plugins import human_inputs
    except Exception:  # noqa: BLE001 - optional plugin must not break judgment
        try:
            import sys
            from pathlib import Path

            root = str(Path(__file__).resolve().parents[2])
            if root not in sys.path:
                sys.path.insert(0, root)
            from plugins import human_inputs
        except Exception:  # noqa: BLE001
            return {}
    try:
        srv = _srv()
        get_registry = getattr(srv, "_extensions_registry", None)
        registry = get_registry() if callable(get_registry) else None
        aliases, _conflicts = human_inputs.aliases_for_channel(
            registry, channel=channel)
        return dict(aliases)
    except Exception:  # noqa: BLE001 - fail open to canonical physical keys
        return {}


# 判定状态圈选的中文标签（/verdict、人工辅助 endpoint 的拒绝文案共用）。
WATCHER_STATE_LABELS = {"complete": "完成", "mistake": "犯错", "error": "失败"}


def _watcher_state_enabled(snap, state):
    """本次 run 是否启用该判定状态：active_watcher_states=None（旧 run / 未圈选）
    = 能力全量，不拦；圈选后未列出的状态一律拒绝（409）——点击方（网页按键、
    实体手柄）都经这两条 endpoint，服务端拦下即关闭能力。"""
    states = snap.get("active_watcher_states")
    if states is None:
        return True
    return state in states


def _human_target_context(snap):
    plan_view = snap.get("active_plan")
    step = plan_view.get("active") if isinstance(plan_view, dict) else None
    correction = plan_view.get("correction") if isinstance(plan_view, dict) else None
    if isinstance(correction, dict):
        episode = correction.get("episode")
        target = "correction"
    else:
        episode = None
        target = "base"
    return target, step, episode, human_interaction.target_scope(step, episode, target)


def _fresh_plan_target(snap):
    """判定目标的权威读数（点击 → 处理窗口内的 TOCTOU 护栏）：plan 文件是单写者
    真经——快照轮询视图有窗口期，纠偏 overlay 在「人看到并点击 → 服务端处理」
    之间可能已被模型判定回轨/预算兜底先行收口，快照仍指着已消失的目标
    （事故 run-212953592991）。文件不可读（单指令 run 无 plan / 瞬时读失败）
    才回落快照视图。返回 (target, step, episode, scope, correction_dict|None)。"""
    plan_path = _srv()._active.get("plan_file")
    plan_doc = instruction_plan.load(plan_path) if plan_path else None
    if plan_doc is None:
        plan_view = snap.get("active_plan")
        correction = plan_view.get("correction") if isinstance(plan_view, dict) else None
        correction = correction if isinstance(correction, dict) else None
        target, step, episode, scope = _human_target_context(snap)
        return target, step, episode, scope, correction
    correction = plan_doc.get("correction")
    if isinstance(correction, dict):
        episode = correction.get("episode")
        target = "correction"
    else:
        episode = None
        target = "base"
        correction = None
    step = plan_doc.get("active")
    return (target, step, episode,
            human_interaction.target_scope(step, episode, target), correction)


# 双击幂等护堤（2026-09-14）：同步推进落账后 400ms 窗口内，同 endpoint+同
# action 的连续点击物理上只可能是同一次双击（人双击/手柄机械连发 80~300ms），
# 绝不可能是对下一条指令的合法确认（人判下一条开始前必有读题时间）。
# Hardware callers may include a step; browser commands use the current server
# target and rely on command idempotency instead.
_DUPLICATE_CONFIRM_GUARD_MS = 400


def _duplicate_confirmed_guard(path, action, *, step=None, now_ms=None):
    """同步推进已生效（advance_at_unix_ms 落盘）后 400ms 内同 action 连击
    一律拒（手柄无步戳的双击兜底墙）。返回 True 表示应拦（endpoint 直接 409）。

    步戳豁免（2026-09-14）：**带 step 且等于上笔推进账的 next_id**的点击是对
    新步的合法新判定（浏览器 UI 翻页后对第 next_id 步的按键，物理可合法落
    在 400ms 窗口内），放行。step=None（手柄）无从对账，窗口内一律拒。"""
    drop = json_store.read_dict(path)
    if not isinstance(drop, dict):
        return False
    at_ms = drop.get("advance_at_unix_ms")
    if not at_ms:
        return False
    try:
        at_ms = int(at_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    if str(drop.get("action") or "") != str(action):
        return False
    # 步戳豁免：客户端带着新步戳（等于上笔推进的 next_id）→ 合法新判定。
    next_id = None
    adv = drop.get("advance")
    if isinstance(adv, dict):
        next_id = adv.get("next_id")
    if step is not None and next_id is not None:
        try:
            if int(step) == int(next_id):
                return False
        except (TypeError, ValueError, OverflowError):
            pass
    now = int(round(time.time() * 1000)) if now_ms is None else int(now_ms)
    # 0 含在窗内：连击与上笔推进同毫秒（HTTP 双线程/本地双击常态）；负向回拨
    #（测钟同步抽风）一律视为窗内——宁可误拦一次，不放双进一次。
    return (now - at_ms) < _DUPLICATE_CONFIRM_GUARD_MS


def _record_human_streak(path, action, scope, need, *, extra=None,
                         finalize_pending_reason=False, on_finalise=None,
                         force_confirm=False):
    # Requests from a double-click can arrive on separate HTTP worker threads.
    # Keep the read -> advance -> write transaction atomic so the second click
    # cannot observe the first click's old drop and become another 1/N.
    with _srv()._human_streak_lock:
        previous = json_store.read_dict(path)
        now = time.time()
        # A reason dialog is a delayed *confirmation* of the original button
        # press. Keep that physical trigger timestamp on the drop so finalising
        # the dialog cannot move the judgment to the send time.
        previous_trigger = None
        if isinstance(previous, dict):
            try:
                candidate = int(previous.get("triggered_at_unix_ms"))
                if candidate > 0:
                    previous_trigger = candidate
            except (TypeError, ValueError, OverflowError):
                previous_trigger = None
        # An error click can reach its confirm_n threshold before the operator
        # has finished typing the required reason. Submitting that reason is
        # not a new click and must remain valid even when the modal was open
        # for >1 second.
        pending_same_target = bool(
            finalize_pending_reason and isinstance(previous, dict)
            and previous.get("pending_reason")
            and previous.get("confirmed")
            and str(previous.get("action") or "") == str(action)
            and list(previous.get("scope") or []) == list(scope)
        )
        if pending_same_target:
            result = human_interaction.StreakResult(
                action=action,
                scope=tuple(scope),
                streak=max(int(previous.get("streak") or 0), int(need or 1)),
                need=max(1, int(need or 1)),
                confirmed=True,
                expires_at=now + _srv()._HUMAN_STREAK_WINDOW_S,
                reset=False,
            )
        elif force_confirm:
            # 双击即判（2026-10 用户定稿，与模型/规则/人工三判定解耦的红线不
            # 冲突：这只是人工侧的「确认手势」）：页面/手柄的双击经 confirm=true
            # 上到这一步，直接达成连击阈值——不再攒 1/N→N/N。换向/陈旧步戳/
            # 双推进护堤在 endpoint 入口已先拦，本击语义就是「确认」；streak
            # 记 need 让台账与正常攒满的确认不可区分（消费端只见 confirmed）。
            result = human_interaction.StreakResult(
                action=action,
                scope=tuple(scope),
                streak=max(1, int(need or 1)),
                need=max(1, int(need or 1)),
                confirmed=True,
                expires_at=now + _srv()._HUMAN_STREAK_WINDOW_S,
                reset=False,
            )
        else:
            result = human_interaction.next_streak(
                previous, action, scope, need, now=now,
                window_s=_srv()._HUMAN_STREAK_WINDOW_S)
        clicks = int(previous.get("clicks") or 0) + 1 if previous else 1
        payload = {            "action": action,
            "verdict": action if action in HUMAN_VERDICTS else None,
            "scope": list(result.scope),
            "at": now,
            "clicks": clicks,
            "streak": result.streak,
            "need": result.need,
            "confirmed": result.confirmed,
            "candidate": not result.confirmed,
            "streak_expires_at": result.expires_at,
            "triggered_at_unix_ms": (
                previous_trigger if pending_same_target
                else int(round(now * 1000.0))),
        }
        # For reason-dialog flows the first confirmed click only opens the
        # modal; the actual confirmation/send happens on finalisation.  Keep
        # that later wall-clock as audit metadata without moving the semantic
        # trigger timestamp used by replay.
        pending_reason_value = bool((extra or {}).get("pending_reason"))
        if result.confirmed and (not pending_reason_value or finalize_pending_reason):
            payload["confirmed_at_unix_ms"] = int(round(now * 1000.0))
        if extra:
            payload.update(extra)
        # 锁内推进（2026-09-14 收敛单写原子事务）：调用方提供的 on_finalise
        # 在锁内做 plan advance（其所需读数即敲定 confirmed 状态），返回的
        # patch（advance 台账/advance_at_unix_ms/stale 标记等）与 payload
        # 合并后一次落盘——消费端不可能再读到「confirmed 但台账未随」的瞬态
        #（事故 run-0566bb90b5aa：两段写被 50ms 轮询插缝，watcher 双推进）。
        # 行为红线：on_finalise 直接产出 payload 模板，失败抛错会丢掉这次
        # 判定——只容许「推进路径」本身已装在另一条 RLock 内（_sync_human_complete_plan）。
        if on_finalise is not None:
            patch = on_finalise(result, dict(extra or {}))
            if patch:
                payload.update(patch)
        _srv()._write_json(path, payload)
        task_id = _srv()._snapshot().get("active_task_id")
        if task_id:
            _srv()._set_human_interaction_state(
                task_id, target=scope[0] if scope else "base",
                step=scope[1] if len(scope) > 1 else None,
                correction_episode=scope[2] if len(scope) > 2 else None,
                action=action, streak=result.streak, need=result.need,
                expires_at=result.expires_at)
        return result, clicks, payload


def _existing_close_payload(step=None):
    """Return immutable close-receipt metadata without recording another vote."""
    path = _srv()._active.get("plan_file")
    document = instruction_plan.load(path) if path else None
    if not document or document.get("correction") is not None:
        return None
    try:
        requested = int(step) if step is not None else document.get("active")
    except (TypeError, ValueError, OverflowError):
        return None
    conflict = instruction_plan.close_conflict(document, {"step_id": requested})
    if conflict:
        return {
            **conflict.payload(),
            "stale_step": requested != document.get("active"),
            "active_step": document.get("active"),
        }
    return None


def _discard_close_drop(path):
    """Invalidate a vote that lost a concurrent plan-close race."""
    try:
        _srv()._write_json(path, {
            **(json_store.read_dict(path) or {}),
            "confirmed": False,
            "candidate": True,
            "stale_step": True,
        })
    except OSError:
        pass


def _sync_human_complete_plan(task_id, *, step=None, snap=None):
    """Synchronously advance a legacy Plan for a confirmed human-assist click.

    The AI watcher still consumes the assist drop for audit/mail side effects,
    but it is no longer on the critical path of a human judgment.  The drop's
    ``advance`` ledger tells the watcher to project the event without advancing
    the plan a second time.
    """
    snap = snap or _srv()._snapshot()
    if snap.get("active_enforce_stop") is False:
        return None
    plan_path = _srv()._active.get("plan_file")
    if not plan_path or _srv()._active.get("task_id") != task_id:
        return None
    with _srv()._human_streak_lock:
        plan_doc = instruction_plan.load(plan_path)
        if not plan_doc or plan_doc.get("correction") is not None:
            return None
        conflict = _existing_close_payload(step)
        if conflict:
            return conflict
        active_step = plan_doc.get("active")
        if step is not None:
            try:
                if int(step) != int(active_step):
                    return {"stale_step": True, "active_step": active_step}
            except (TypeError, ValueError, OverflowError):
                return None
        if instruction_plan.is_last_step(plan_doc):
            return None
        try:
            completed, nxt = instruction_plan.advance(
                plan_path,
                plan_doc,
                evidence={
                    "task_id": task_id,
                    "judge": "human_assist",
                    "judge_id": f"human-assist:{task_id}:{active_step}",
                    "reason": "人工辅助确认完成",
                    "step_id": active_step,
                },
                emit=lambda row: _srv()._append_watcher_event(task_id, row),
            )
        except instruction_plan.PlanCloseConflict as exc:
            return exc.payload()
        if completed is None or nxt is None:
            return None
        return {
            "completed_id": completed.get("id"),
            "completed_instruction": str(completed.get("instruction") or ""),
            "completed_corrections": int(completed.get("corrections") or 0),
            "next_id": nxt.get("id"),
            "next_instruction": str(nxt.get("instruction") or ""),
            "total": instruction_plan.step_count(plan_doc),
        }


def _human_judgment_need(snap, action):
    """人工辅助确认阈值统一 = 本 run 配置的 confirm_n（与人工 watcher 一致）。

    AI watcher（Link/vlm）与规则判定头（rules）开人工辅助时，操作员点击
    complete/error 也按 confirm_n 连击才确认——不再特例成单击（此前
    vlm+human_assist 被硬编码为 1，人工配置 2 次确认也一击就判）。"""
    return max(1, int(snap.get("active_confirm_n") or 1))


def _human_assist_payload(action, note, finalize_reason=False, source="",
                          target_correction_episode=None, step=None, force=False):
    snap = _srv()._snapshot(); task_id = snap.get("active_task_id")
    # 规则判定头与 Link 同款受理人工辅助（用户定调放宽：规则方案也可人工
    # 覆盖——判定来源仍是规则，辅助是叠加的人侧通道）；vlm/rules 两档都要
    # 本 run 显式开过 human_assist 才有人工辅助面。
    if not task_id or snap.get("active_watcher_type") not in ("vlm", "human", "rules"):
        return {"ok": False, "error": "当前任务没有可用的人工辅助判定"}, 409
    if snap.get("active_watcher_type") in ("vlm", "rules") \
            and not snap.get("active_human_assist"):
        return {"ok": False, "error": "当前 watcher 未开启人工辅助"}, 409
    action = str(action or "").strip().lower(); clean = str(note or "").strip()[:500]
    if action not in {"complete", "mistake", "error", "correction", "cancel"}:
        return {"ok": False, "error": "action 需为 complete/mistake/error/correction/cancel"}, 400
    # 判定状态圈选：未启用的状态按键直接关——纠错（correction）衍生自 mistake，
    # mistake 未启用时一起关。
    if action in ("complete", "mistake", "error") and not _watcher_state_enabled(snap, action):
        return {"ok": False,
                "error": f"本次运行未启用「{WATCHER_STATE_LABELS.get(action, action)}」判定状态"}, 409
    if action == "correction" and not _watcher_state_enabled(snap, "mistake"):
        return {"ok": False,
                "error": "本次运行未启用「犯错」判定状态，纠偏能力一并关闭"}, 409
    target, cur_step, episode, scope, _corr_view = _srv()._fresh_plan_target(snap)
    if target == "base" and action in ("complete", "error") \
            and target_correction_episode is None:
        conflict = _existing_close_payload(step)
        if conflict:
            return conflict, 409
    # The browser/joystick stamps the step it displayed when the click was
    # made.  A double-click is allowed to complete the configured N-click
    # streak on that same step, but any delayed extra click arriving after the
    # synchronous advance must be discarded instead of becoming the first vote
    # for the next step.  Older clients may omit the stamp and retain legacy
    # behaviour; all current UI and hardware paths provide it.
    if step is not None and target == "base" and cur_step is not None \
            and action in ("complete", "error", "mistake"):
        try:
            requested_step = int(step)
        except (TypeError, ValueError, OverflowError):
            requested_step = None
        if requested_step is not None and requested_step != int(cur_step):
            return {"ok": False, "stale_step": True,
                    "active_step": int(cur_step),
                    "error": f"该子步已推进：点击时对第 {requested_step} 步，服务端已到第 {cur_step} 步（无需重复点击）"}, 409
    # Keep the original hardware step for duplicate protection; None is the
    # normal browser path and retains the legacy behavior.
    raw_step = step
    step = cur_step
    # 纠偏目标陈旧点击门（TOCTOU 护栏，事故 run-212953592991）：操作员点的是
    # 界面上显示的纠偏目标，请求随带的 episode 与 plan 文件的权威读数对不上
    # （窗口期内 overlay 已被模型判定回轨/预算兜底/另一通道先行收口）——一律
    # 409 幂等丢弃：不记账、不写 drop。记账 = 把这次 complete 错位记到恢复后
    # 的原步上，确认那次会直接把原步推进/终局。操作员对恢复的原步重新判定。
    if target_correction_episode is not None and action in ("complete", "error"):
        try:
            want_ep = int(target_correction_episode)
        except (TypeError, ValueError):
            want_ep = None
        if want_ep is None or episode is None or want_ep != int(episode):
            return {"ok": False, "stale_correction": True,
                    "error": "该临时纠偏已先行收口——本次点击未生效；"
                             "请对恢复的原始步骤重新判定"}, 409
    assist_path = _srv()._sentinel_file("human_assist", task_id)
    # 「覆盖理由必填」矩阵四行统一读法（human_interaction.reason_required，
    # 缺省：接管/失败/完成 = false 不强制、纠偏 = true 必填）：
    # - 失败（error）：关 = 确认点击直接终局不弹窗；开 = 弹窗必填理由。
    # - 完成（complete）：关 = 从无理由流程；开 = 确认后弹窗必填理由（同 error）。
    # - 纠偏（correction）：开（缺省）= 空指令 400 拒绝；关 = 空指令照发——
    #   记空 note 的 correction drop，判定头 fill 空指令（无绕行、继续判定
    #   原步），mistake 确认路径则根本不进 pending（见 apply_assist_action）。
    error_required = human_interaction.reason_required(snap, "error")
    complete_required = human_interaction.reason_required(snap, "complete")
    correction_required = human_interaction.reason_required(snap, "correction")
    finalize_empty = (
        action == "error" and not error_required and bool(finalize_reason))
    pending_error = (
        action == "error" and not clean and error_required
        and not finalize_empty)
    pending_complete = action == "complete" and not clean and complete_required
    pending_any = pending_error or pending_complete
    if action == "correction" and not clean and correction_required:
        return {"ok": False, "error": "该操作需要输入说明"}, 400
    if action == "cancel":
        # Cancelling a dialog is a state reset, not another candidate click.
        # If this is a pending complete/error reason dialog, retain the original
        # trigger for the watcher log.  The cancellation itself is a false
        # positive, not a judgment at the later cancel/send wall clock.
        pending_drop = None
        for pending_path in (
                _srv()._sentinel_file("human_assist", task_id),
                _srv()._sentinel_file("verdict", task_id)):
            candidate_drop = json_store.read_dict(pending_path)
            if (isinstance(candidate_drop, dict)
                    and candidate_drop.get("confirmed")
                    and candidate_drop.get("pending_reason")
                    and str(candidate_drop.get("action") or "") in ("error", "complete")):
                pending_drop = candidate_drop
                break
        cancel_at_ms = int(round(time.time() * 1000.0))
        trigger_at_ms = None
        if pending_drop is not None:
            try:
                trigger_at_ms = int(pending_drop.get("triggered_at_unix_ms"))
            except (TypeError, ValueError, OverflowError):
                trigger_at_ms = None
            if not trigger_at_ms:
                try:
                    trigger_at_ms = int(round(float(pending_drop.get("at")) * 1000.0))
                except (TypeError, ValueError, OverflowError):
                    trigger_at_ms = None
        try:
            _srv()._write_json(assist_path, {
                "action": "cancel", "note": "人工取消", "at": time.time(),
                "task_id": task_id, "confirmed": True, "streak": 0,
                "need": _human_judgment_need(snap, action),
                "step": step, "correction_episode": episode,
                **({"cancelled_pending_reason": True,
                    "cancelled_action": pending_drop.get("action"),
                    "triggered_at_unix_ms": trigger_at_ms,
                    "cancelled_at_unix_ms": cancel_at_ms}
                   if pending_drop is not None and trigger_at_ms else {}),
            })
            os.remove(_srv()._sentinel_file("verdict", task_id))
        except FileNotFoundError:
            pass
        except OSError as exc:
            return {"ok": False, "error": f"人工辅助记录清理失败: {exc}"}, 500
        _srv()._set_human_interaction_state(task_id, target=target, step=step,
                                     correction_episode=episode, need=_human_judgment_need(snap, action))
        _srv()._pause_release_owner(task_id, "dialog")
        try:
            os.remove(_srv()._sentinel_file("hold", task_id))
        except OSError:
            pass
        return {"ok": True, "action": "cancel", "task_id": task_id,
                "streak": 0, "need": _human_judgment_need(snap, action),
                "confirmed": False}, 200
    if action == "correction":
        try:
            _srv()._write_json(assist_path, {
                "action": "correction", "note": clean, "at": time.time(),
                "task_id": task_id, "confirmed": True, "streak": 0,
                "need": _human_judgment_need(snap, action),
                "step": step, "correction_episode": episode,
            })
        except OSError as exc:
            return {"ok": False, "error": f"人工辅助记录失败: {exc}"}, 500
        _srv()._set_human_interaction_state(task_id, target=target, step=step,
                                     correction_episode=episode,
                                     need=_human_judgment_need(snap, action))
        return {"ok": True, "action": "correction", "task_id": task_id,
                "streak": 0,
                "need": _human_judgment_need(snap, action),
                "confirmed": True}, 200
    # 理由等待护栏（换向拦截）：上一份 drop 已确认、仍在等理由（终局判定已
    # 武装、机械臂悬停中）时，任何换向判定点击——网页/手柄同口径——一律
    # 409。已武装的终局判定绝不允许被误触或另一输入通道的反向点击静默作废；
    # 出口只有两条：随弹窗提交理由（finalize）或点「取消」。同向再按不作废
    # （维持 pending 原状）。assist/verdict 两个 drop 同看（人工头的 complete
    # 等理由在 verdict drop——本端点的 error/mistake 点击同样被挡住）。
    armed = _srv()._pending_reason_state(task_id)
    if armed and armed != action:
        return {"ok": False,
                "error": f"已有「{WATCHER_STATE_LABELS.get(armed, armed)}」判定确认后待提交理由——"
                         "请随弹窗提交理由或点「取消」，再判其他方向"}, 409
    need = _human_judgment_need(snap, action)
    # 双击幂等护堤：上一次 confirmed complete 已同步推进，400ms 内同向连击
    # 一律 no-op。它只防止真实重复提交，不把页面快照当作命令准入条件。
    if action == "complete" and _duplicate_confirmed_guard(
            assist_path, action, step=raw_step):
        return {"ok": False, "duplicate_confirmed": True,
                "error": "同一确认已生效，无需重复点击"}, 409

    def _assist_finalise(_result, _extra):
        """锁内最终化（单写原子事务，2026-09-14 收敛）：
        a) AI/规则+人工辅助 confirmed complete → 锁内同步 advance（不在
           need==1 特殊预留路径上建墙废——统一确认才推），台账随 drop 一次落盘；
        b) stale_step 判定也在锁内（原 441-506 三道补丁墙收敛为本处）；
        c) pending_reason/candidate/note 等 final 字段同次产出。"""
        stored_note_ = (f"人工 {action} 等待说明"
                        if (pending_any and _result.confirmed) else clean)
        patch = {
            "action": action,
            "note": stored_note_,
            "candidate": not _result.confirmed or pending_any,
            "pending_reason": pending_any,
        }
        if not (_result.confirmed and not pending_any and action == "complete"
                and snap.get("active_watcher_type") in ("vlm", "rules")
                and snap.get("active_enforce_stop") is not False):
            return patch
        adv = _srv()._sync_human_complete_plan(task_id, step=step, snap=snap)
        if adv and adv.get("code") == "plan_close_conflict":
            return {**patch, **adv, "confirmed": False, "candidate": True}
        if adv and adv.get("stale_step"):
            return {**patch, "stale_step": True, "confirmed": False,
                    "candidate": True,
                    "active_step": adv.get("active_step")}
        if adv:
            patch["advance"] = adv
            patch["advance_at_unix_ms"] = int(round(time.time() * 1000))
            return patch
        # 快推进 CAS 失败：权威步已离开本击对的那一步（模型判/另一路点击先行）——
        # 本击落成 stale（绝不能留 confirmed 让判定头误推下一条；原 466-493 迟到
        # 确认第二道闸，收敛到锁内同一处）。step=None（手柄）无从对账，不 stale。
        fresh_step = _srv()._fresh_plan_target(_srv()._snapshot())[1]
        try:
            moved_on = (step is not None
                        and fresh_step is not None
                        and int(fresh_step) != int(step))
        except (TypeError, ValueError, OverflowError):
            moved_on = False
        if moved_on:
            return {**patch, "stale_step": True, "confirmed": False,
                    "candidate": True, "active_step": fresh_step}
        return patch

    try:
        result, _clicks, _payload = _record_human_streak(
            assist_path, action, scope, need,
            extra={"note": clean, "task_id": task_id,
                   "pending_reason": pending_any,
                   "step": step, "correction_episode": episode,
                   # 底稿溯源：接管等效判定（实体键接管同记）落 source=takeover，
                   # 判定头据此给事件挂 triggered_by——回放/日志可分辨「接管触发」
                   # 与真人按键（旧 drop 无 source 时 read_assist 兜底 "button"）。
                   "source": source or "button",
                   # 双击即判的触发底稿（与 verdict drop 同口径）。
                   **({"trigger": "double_click"} if force else {}),
                   # 矩阵第四行随 drop 透传：判定头 mistake 确认后按它决定
                   # 进 pending 弹窗还是立即提交空指令纠偏（read_assist 解析）。
                   "correction_required": correction_required},
            finalize_pending_reason=(
                action in ("error", "complete") and not pending_any),
            on_finalise=_assist_finalise,
            force_confirm=bool(force) and action in ("complete", "error", "mistake"))
    except OSError as exc:
        return {"ok": False, "error": f"人工辅助记录失败: {exc}"}, 500
    if _payload.get("code") == "plan_close_conflict":
        _discard_close_drop(assist_path)
        return _payload, 409
    # 陈埋（on_finalise 锁内产出）：权威步已先推进——本击幂等 no-op，不响应推进。
    if _payload.get("stale_step"):
        return {"ok": False, "stale_step": True,
                "active_step": _payload.get("active_step"),
                "error": "该子步已推进，本次点击已忽略"}, 409
    advanced = _payload.get("advance")
    # 「谁判的、判了什么」进统一事件流：网页/接口的人工判定与实体按键同形。
    _srv()._emit_system_event(
        "input.judgment",
        "人工判定 " + str(action) + "（"
        + ("确认" if result.confirmed else "候选") + " "
        + str(result.streak) + "/" + str(need) + "）"
        + (("：" + clean) if clean else ""),
        action=action, confirmed=bool(result.confirmed),
        streak=int(result.streak), need=int(need), step=step,
        source_name=source or "button", pending_reason=bool(pending_any),
        note=clean or None)
    # 悬停与其他按钮同语义：只有「确认那次」点击才先停再输入——error 确认后进
    # 原因输入期、mistake 确认后进纠偏等待期、complete 必填理由时同理悬停等
    # 完成理由；连击未满的候选是纯计数，绝不停机。armed pending 期间的换向
    # 点击已被上面的护栏 409 拦掉，这里的 else 清 hold 只剩兜底（无武装
    # pending 时的残留哨兵清理）。
    try:
        write_hold = result.confirmed and snap.get("active_enforce_stop") is not False \
            and (action in ("error", "mistake")
                 or (action == "complete" and pending_any))
        if write_hold:
            _srv()._write_json(_srv()._sentinel_file("hold", task_id), {"by": "human_assist", "at": time.time()})
        else:
            try: os.remove(_srv()._sentinel_file("hold", task_id))
            except OSError: pass
    except OSError as exc:
        return {"ok": False, "error": f"人工辅助记录失败: {exc}"}, 500
    runtime_sync = None
    if result.confirmed and not pending_any:
        runtime_sync = _srv()._runtime_sync_legacy_human(
            task_id, action, step=step, reason=clean,
            required=result.need, allow_terminal=True)
    return {"ok": True, "action": "error_pending" if pending_error else action,
            "task_id": task_id, "streak": result.streak, "need": result.need,
            "confirmed": result.confirmed,
            "streak_expires_at_unix_ms": int(result.expires_at * 1000),
            "pending_reason": pending_any,
            **({"runtime": runtime_sync} if runtime_sync is not None else {}),
            **({"advanced_step": advanced["completed_id"],
                "advanced_to": advanced["next_id"],
                "instruction": advanced["next_instruction"]}
               if advanced is not None else {}),
            "note": (f"已记录 {result.streak}/{result.need} 次同向点击，继续点击以确认"
                      if not result.confirmed else (
                          "已确认，已立即推进到下一步"
                          if advanced is not None
                          else ("已确认"
                                if result.need == 1
                                else ("已确认（双击直判）"
                                      if force
                                      else f"已确认（连续 {result.streak} 次同向点击）"))))}, 200


def _takeover_hold_payload():
    """POST /takeover/hold：并行接管 + 「接管理由必填」的二次确认（WebUI 在识别
    为空 / 未录理由想收窗时调用）。

    把已在人工遥操的接管扣回 modal 门：先 STOP 厂商遥操——人工运动立即中断、
    机械臂原地悬停（接管哨兵不撤，运动环依旧交权悬停，不存在双驱动权风险），
    相位回扣 requested + awaiting_reason；前端快照随即弹出与 modal 同款强制
    弹窗（含手柄只留 SW2/SW1 的既有 human-dialog 链路）。/takeover/reason 收到
    非空理由解除扣门后，run 线程的既有 want_takeover 链路重新拉起遥操交权。

    只在「模型 run + 并行接管 active + 本 run 接管理由必填开着」时受理——
    中断人工运动是强干预，服务端按本 run 的必填配置把守；其余 409。"""
    snap = _srv()._snapshot()
    task_id = snap["active_task_id"]
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if snap.get("active_execution_scheme") != "model":
        return {"ok": False,
                "error": "当前任务不是模型驱动，无遥操接管可扣回"}, 409
    if not human_interaction.reason_required(_srv()._active, "takeover"):
        return {"ok": False,
                "error": "本 run 未开「接管理由必填」——并行补录不拦截空识别"
                         "（要强制先在系统设置打开「接管 · 接管理由必填」）"}, 409
    with _srv()._takeover_lock:
        with _srv()._state_lock:
            ok_phase = (
                _srv()._takeover["task_id"] == task_id
                and _srv()._takeover["phase"] == "active"
                and _srv()._takeover.get("reason_mode") == "parallel"
            )
            session_id = _srv()._takeover.get("session_id")
            source = _srv()._takeover.get("source")
        if not ok_phase:
            with _srv()._state_lock:
                phase = _srv()._takeover["phase"] if _srv()._takeover["task_id"] == task_id else "idle"
            return {"ok": False, "takeover": phase,
                    "error": "当前不在并行遥操接管中——仅 active 并行接管可扣回等理由"}, 409
        stopped = _srv()._teleop_stop(
            f"takeover hold for reason run {task_id}", task_id=task_id)
        if not stopped:
            # 与「取消接管」同款安全语义：厂商 STOP 未落地绝不改相位——
            # 否则机械臂所有权悬空（遥操仍活、运动环仍悬停却没了接管相位）。
            return {"ok": False, "takeover": "active",
                    "error": "厂商遥操退出失败，为避免驱动权悬空未中断运动；"
                             "请重试或走「取消接管」"}, 500
        with _srv()._state_lock:
            _srv()._takeover["phase"] = "requested"
            _srv()._takeover["awaiting_reason"] = True
            _srv()._takeover["reason"] = None
            _srv()._takeover["active_at"] = None
    _srv()._takeover_audit_event(
        task_id, "takeover_hold_for_reason",
        session_id=session_id, source=str(source or "web"))
    print(f"[takeover] run {task_id}: 理由必填 + 空识别——中断人工遥操原地悬停，"
          "弹强制弹窗等接管理由", flush=True)
    return {"ok": True, "task_id": task_id, "takeover": "requested",
            "awaiting_reason": True}, 200


_takeover_reason_lock = threading.Lock()


def _takeover_reason_record(task_id, entry: dict) -> None:
    """接管理由落 run.json：takeover_reason_latest 保留旧形状（覆盖式，零消费
    方破坏），F5.3 起同一条 append 进 takeover_reasons[]——多次接管/并行补录的
    历史不再被后一条覆盖掉。read-modify-write 与 _srv()._run_meta_patch 不原子，这里
    独立加锁串行化本写点（提交频率极低，锁不构成热点）。"""
    with _takeover_reason_lock:
        path = _srv()._run_file(task_id, "run.json")
        # run 目录通常已在 /run 发射时建好，这里兜底 mkdir（_srv()._run_meta_patch 对
        # 缺目录的 OSError 是静默吞——别让第一条理由悄悄丢档）。
        try:
            os.makedirs(_srv()._run_dir(task_id), exist_ok=True)
        except OSError:
            pass
        meta = json_store.read_dict(path) or {}
        history = list(meta.get("takeover_reasons") or [])
        history.append(entry)
        _srv()._run_meta_patch(task_id, {
            "takeover_reason_latest": entry,
            "takeover_reasons": history,
        })


# 音频容器的魔数（RIFF/WAVE、OggS、EBML/WebM、ID3/MP3 帧头、fLaC）。
_AUDIO_MAGIC = (b"RIFF", b"OggS", b"\x1a\x45\xdf\xa3", b"ID3", b"fLaC")


def _looks_like_audio(content_type, audio) -> bool:
    """请求体像不像一段真音频：魔数像，或 Content-Type 声明了音视频。

    现场教训（F13，2026-09-12）：前端提交理由只发文本时 body 是空的（历史版本
    发过 `{}`），旧实现照样按 audio 落了一个 takeover_reason_xxx.webm —— 2 字节的
    假音频文件，回放详情里那个播放器永远是死的。"""
    if not audio or len(audio) < 8:
        return False
    head = bytes(audio[:4])
    if head[:3] == b"ID3" or head[:4] in _AUDIO_MAGIC or bytes(audio[:2]) in (b"\xff\xfb", b"\xff\xf3"):
        return True
    ctype = str(content_type or "").lower()
    if ctype.startswith(("audio/", "video/")):
        return True
    return any(tag in ctype for tag in ("wav", "webm", "ogg", "opus", "mpeg", "mp4"))


def _retain_stamp_ms(name: str):
    """留存音频文件名里的平台接收钟（asr_<ms>.wav → ms）；认不出 → None。"""
    stem = os.path.basename(str(name or ""))
    if not stem.startswith("asr_") or "." not in stem:
        return None
    digits = stem[4:stem.rindex(".")]
    return int(digits) if digits.isdigit() else None


def _latest_unlinked_retained_audio(task_id, now_ms, window_ms=180_000):
    """本 run 最近一段**还没被任何接管理由引用**的留存音频（裸文件名）。

    F13：客户端提交理由时往往只发文本，真录音在 /asr 的留存里（说完即上传，随后
    才提交理由）。把最近那段还没归属的留存音频挂到这条理由上：回放详情能直接播，
    文本与音频也不再靠「按顺序猜」。只看 now 之前 window_ms 内的（理由总在说完
    之后提交），已归属的跳过——一次说话一份音频。"""
    try:
        names = _srv()._retained_audio_names(task_id)
    except Exception:  # noqa: BLE001 - 挂靠失败不影响理由落档
        return None
    if not names:
        return None
    used = set()
    try:
        meta = json_store.read_dict(_srv()._run_file(task_id, "run.json")) or {}
    except Exception:  # noqa: BLE001
        meta = {}
    for row in meta.get("takeover_reasons") or []:
        if isinstance(row, dict) and row.get("audio"):
            used.add(os.path.basename(str(row["audio"])))
    for name in names:
        stamp = _retain_stamp_ms(name)
        if stamp is None or stamp > now_ms or now_ms - stamp > window_ms:
            continue
        base = os.path.basename(name)
        if base in used:
            continue
        return base
    return None


def _takeover_reason_payload(audio, headers):
    """接管理由记录（并行补录 + modal 解锁共用）：

    - 并行模式：照旧只记录（录音文件 + ASR/手打文本进 run meta）。
    - modal 模式（awaiting_reason 扣门中）：机械臂正原地悬停等理由——提交解除
      扣门，run 线程随即拉起厂商遥操正式交权。扣门提交是否要非空文本由本 run
      的 takeover_reason_required（系统设置「接管理由必须填写」，缺省关闭）
      决定：开 = 文本必填；关 = 可留空直接提交（理由按空存档）。
      本函数的 X-Task-Id 必须命中该次接管。"""
    task_id = str(headers.get("X-Task-Id", "")).strip()
    if not task_id or not _srv()._valid_task_id(task_id):
        return {"ok": False, "error": "缺少合法 X-Task-Id"}, 400
    # 头值只许 ISO-8859-1：前端把中文理由 percent-encode 后塞 X-Asr-Text，
    # 此处 unquote 还原 UTF-8 文本（纯 ASCII 内容无 % 时不受影响）。
    text = unquote(str(headers.get("X-Asr-Text", ""))).strip()[:1000]
    # 先读本 run 的扣门状态与「理由必填」配置：必填关（缺省）时 modal 门内的
    # 空提交直接放行；并行补录仍要求至少一段录音或文本（空补录没有意义）。
    with _srv()._state_lock:
        gate_probe = (
            _srv()._takeover.get("task_id") == task_id
            and _srv()._takeover.get("awaiting_reason")
            and _srv()._takeover.get("phase") in ("requested", "replay")
        )
        required = human_interaction.reason_required(_srv()._active, "takeover")
    # 「接管理由必填」扣门内：光有录音不算理由——音频虽是档案但读不出内容，
    # 必填语义是「留下可读的理由」。语音途径必须先经 ASR 识别出非空文字
    # （或手打）才放行；录音文件随请求照常落盘留存。
    if gate_probe and required and not text:
        return {"ok": False,
                "error": "「接管理由必填」需要非空文本：语音说一遍（需 ASR 识别"
                         "出文字）或直接打字——仅录音不能当作理由提交"}, 400
    if not audio and not text and not (gate_probe and not required):
        return {"ok": False, "error": "理由为空：提交接管需要至少一段录音或文本"}, 400
    if len(audio) > 25 * 1024 * 1024:
        return {"ok": False, "error": "接管录音过大"}, 413
    run_dir = _srv()._run_dir(task_id)
    os.makedirs(run_dir, exist_ok=True)
    # F5.3（replay-alignment-audit.md 症状 3）：wav 落名与档案时刻一律 server
    # 墙钟——X-Timestamp-Ms 是浏览器钟，跨设备漂移不可信，只作 client_unix_ms
    # 留档参考（旧档的 timestamp_unix_ms 即客户端戳，读侧按有无 client_unix_ms
    # 区分新旧口径）。
    server_stamp = int(time.time() * 1000)
    try:
        client_stamp = int(float(headers.get("X-Timestamp-Ms", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        client_stamp = 0
    stamp = server_stamp
    name = None
    if _looks_like_audio(headers.get("Content-Type", ""), audio):
        ext = ".wav" if "wav" in str(headers.get("Content-Type", "")).lower() else ".webm"
        name = f"takeover_reason_{stamp}{ext}"
        try:
            with open(os.path.join(run_dir, name), "wb") as handle:
                handle.write(audio)
        except OSError as exc:
            return {"ok": False, "error": f"接管录音保存失败: {exc}"}, 500
    if name is None:
        # 只发文本的理由：真录音在 /asr 留存里，挂最近一段还没归属的那份。
        name = _latest_unlinked_retained_audio(task_id, stamp)
    _takeover_reason_record(task_id, {
        "audio": name, "text": text or None,
        "timestamp_unix_ms": stamp,
        "client_unix_ms": client_stamp or None})
    # modal 门放行：提交理由 = 「发送纠偏指令」的接管等价事件——理由落档在先、
    # 扣门解除在后，run 线程下一轮 100Hz 对账即拉起遥操。
    with _srv()._state_lock:
        gate_open = (
            _srv()._takeover.get("task_id") == task_id
            and _srv()._takeover.get("awaiting_reason")
            and _srv()._takeover.get("phase") in ("requested", "replay")
        )
        session_id = _srv()._takeover.get("session_id") if gate_open else None
        source = _srv()._takeover.get("source") if gate_open else None
        # 扣门放行：必填开 = 仅非空文本；必填关（缺省）= 空提交也放（理由记空）。
        release = gate_open and (bool(text) or not required)
        if release:
            _srv()._takeover["reason"] = text or None
            _srv()._takeover["awaiting_reason"] = False
    # 「必填扣门内仅有录音」在本函数入口已拒（副作用前置规则化——不再发生
    # 「写入档案后才 400」的半提交），此处不再有第二道检查。
    if release:
        _srv()._takeover_audit_event(
            task_id, "takeover_reason_submitted",
            session_id=session_id, source=str(source or "web"),
            reason=(text or "（留空直接接管）")[:200])
        shown = text[:50] if text else "（留空）"
        print(f"[takeover] run {task_id}: 接管理由已提交「{shown}」——"
              "解除扣门，正式交权给人工遥操", flush=True)
    return {"ok": True, "task_id": task_id, "audio": name,
            "text": text or None,
            **({"gate_released": True} if release else {})}, 200


def _verdict_payload(verdict, note, step=None, source="",
                     want_correction_episode=None, force=False):
    """POST /verdict: the HUMAN watcher judge clicks 完成/失败 on the console. Every
    click (re)writes the verdict drop with a fresh `at` and a monotonically increasing
    `clicks` counter; human_watcher watches the drops and applies the consecutive-N
    debounce (--confirm-n, default 1 = 点击即确认) — a different state resets the
    streak （防误触）, `at` moving IS the click signal. Once the streak confirms, an
    enforced run stops via the sentinel; later clicks still land but the latched
    verdict stands. Idle / wrong-watcher / bad-verdict all answer before any write.

    快速切步（快速连击路径）：中间步 complete 确认后，plan 不再等 watcher
    50ms 轮询推进——本函数就地同步 advance（原先「watcher 单写者」特例），
    响应带 advance 台账（下一步 id/instruction）；硬件调用方可以附带步号做
    重复保护，浏览器按钮不依赖页面步号。"""
    snap = _srv()._snapshot()
    task_id = snap["active_task_id"]
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if snap.get("active_watcher_type") != "human":
        return {"ok": False,
                "error": "当前任务的判定方式不是人工（watcher_type != human），无法人工判定"}, 409
    raw_verdict = str(verdict or "").strip().lower()
    state = HUMAN_VERDICTS.get(raw_verdict)
    if state is None:
        hint = ("；mistake 只能用于 /human-assist" if raw_verdict == "mistake"
                else "")
        return {"ok": False,
                "error": f"verdict 需为 complete（完成）或 error（失败）"
                         f"{hint}；收到 {verdict!r}"}, 400
    # 判定状态圈选：本次未启用的状态直接拒（与自动判定头的降级同语义的拒绝侧）。
    if not _watcher_state_enabled(snap, state):
        return {"ok": False,
                "error": f"本次运行未启用「{WATCHER_STATE_LABELS.get(state, state)}」判定状态"}, 409
    # A populated correction overlay is the current temporary target.  Its
    # complete verdict resolves the overlay; it must not advance/terminate the
    # original step.  A pending overlay still has no target to judge.
    # 目标读数用 plan 文件权威视图（_srv()._fresh_plan_target），不用快照轮询视图——
    # 「点击 → 处理」窗口内 overlay 可能已被先行收口（事故 run-212953592991）。
    target, cur_step, correction_episode, scope, correction_view = _srv()._fresh_plan_target(snap)
    correction_active = isinstance(correction_view, dict)
    if target == "base" and state in ("complete", "error") \
            and want_correction_episode is None:
        conflict = _existing_close_payload(step)
        if conflict:
            return conflict, 409
    # 与 plan.correction_pending 同谓词：显式提交过的空纠偏（pending=False +
    # empty 标记）不再算等待——判定回原步继续；仍 pending 的空 overlay 才 409。
    correction_pending = (
        correction_active
        and correction_view.get("pending") is not False
        and not str(correction_view.get("instruction") or "").strip())
    if correction_pending:
        return {"ok": False,
                "error": "纠偏指令尚未填写：先发送临时纠偏指令，再进行完成/失败判定"}, 409
    # 纠偏目标陈旧点击门（与 /human-assist 同款 TOCTOU 护栏）：请求随带的
    # episode 与权威读数对不上 = 目标已先行收口——409 幂等丢弃，不记账。
    if want_correction_episode is not None:
        try:
            want_ep = int(want_correction_episode)
        except (TypeError, ValueError):
            want_ep = None
        if want_ep is None or correction_episode is None \
                or want_ep != int(correction_episode):
            return {"ok": False, "stale_correction": True,
                    "error": "该临时纠偏已先行收口——本次点击未生效；"
                             "请对恢复的原始步骤重新判定"}, 409
    # Hardware callers may include their step number. Browser buttons omit it,
    # so a delayed page snapshot never turns a new click into a stale command.
    if step is not None and target == "base" and cur_step is not None:
        try:
            req_step = int(step)
        except (TypeError, ValueError):
            req_step = None
        if req_step is not None and req_step != int(cur_step):
            return {"ok": False, "stale_step": True,
                    "active_step": int(cur_step),
                    "error": f"该子步已推进：点击时对第 {req_step} 步，服务端已到第 {cur_step} 步（无需重复点击）"}, 409
    # 理由等待护栏（换向拦截）：上一份 drop 已确认、仍在等理由（终局判定已
    # 武装、机械臂悬停中）时，任何换向判定点击——网页/手柄同口径——一律
    # 409。已武装的终局判定绝不允许被误触或另一输入通道的反向点击静默作废；
    # 出口只有两条：随弹窗提交理由（finalize）或点「取消」。assist/verdict
    # 两个 drop 同看——人工头的 complete 等理由在本端点落 verdict drop、
    # error 等理由走 assist drop，本护栏两条都来先于记账拦截。
    armed = _srv()._pending_reason_state(task_id)
    if armed and armed != state:
        return {"ok": False,
                "error": f"已有「{WATCHER_STATE_LABELS.get(armed, armed)}」判定确认后待提交理由——"
                         "请随弹窗提交理由或点「取消」，再判其他方向"}, 409
    path = _srv()._sentinel_file("verdict", task_id)
    # 双击幂等护堤：上一次 confirmed complete 已同步推进，400ms 内同向连击
    # 一律 no-op。它只防止真实重复提交，不把页面快照当作命令准入条件。
    if state == "complete" and _duplicate_confirmed_guard(path, state, step=step):
        return {"ok": False, "duplicate_confirmed": True,
                "error": "同一确认已生效，无需重复点击"}, 409
    clicks, streak = 1, 1
    # 指令清单（§4.2）：连击按子步独立统计——plan 活动步随确认推进后，上一步攒下的
    # streak 不得带入下一步，否则第一步点满 confirm_n 后，第二步单击一次服务端就回
    # 「已确认」（watcher 的连击在 step 推进时归零、还在等下一次点击），前端锁死按钮
    # 但 plan 不推进，面板永久卡住。
    try:
        # 「覆盖理由必填」的 reason_pending 先行（决定 on_finalise 是否推进：
        # 等理由期间 complete 不推进）。
        _pending_complete_pre = (
            state == "complete"
            and human_interaction.reason_required(snap, "complete")
            and not (note or "").strip())

        def _verdict_finalise(_result, _extra):
            """锁内最终化（单写原子事务）：confirmed 决定的 final 字段（candidate/
            pending_reason）与推进台账都在锁内一次产出——watcher 任何轮询读到的
            drop 恒为最终形态，绝对不会再从裸窗口插缝。"""
            # 理由必填读数（决定推进与否 + pending_reason 字段）——与 endpoint
            # 后续引用同源，返回 patch 时写进 payload。
            _pending_reason = (
                state == "error"
                and human_interaction.reason_required(snap, "error")
                and _result.confirmed and not (note or "").strip())
            _pending_complete_reason = (
                state == "complete"
                and human_interaction.reason_required(snap, "complete")
                and _result.confirmed and not (note or "").strip())
            reason_pending_ = _pending_reason or _pending_complete_reason
            patch = {
                "verdict": state,
                "action": state,
                "candidate": not _result.confirmed or reason_pending_,
                "pending_reason": reason_pending_,
            }
            # 推进守卫（原 endpoint 两段式里的同款效劳）：confirmed complete +
            # 非纠偏目标 + 非等理由 + enforce 开 + plan 可推进。
            if (state != "complete" or not _result.confirmed
                    or correction_active or _pending_complete_reason
                    or snap.get("active_enforce_stop") is False):
                return patch
            plan_path = _srv()._active.get("plan_file")
            if not plan_path:
                return patch
            plan_doc = instruction_plan.load(plan_path)
            if plan_doc is None or plan_doc.get("correction") is not None \
                    or instruction_plan.is_last_step(plan_doc):
                return patch
            try:
                completed, nxt = instruction_plan.advance(
                    plan_path,
                    plan_doc,
                    evidence={
                        "task_id": task_id,
                        "judge": "human",
                        "judge_id": f"human:{task_id}:{cur_step}",
                        "reason": (note or "人工判定完成"),
                        "step_id": cur_step,
                    },
                    emit=lambda row: _srv()._append_watcher_event(task_id, row),
                )
            except instruction_plan.PlanCloseConflict as exc:
                return {**patch, **exc.payload(), "confirmed": False,
                        "candidate": True}
            except Exception:  # noqa: BLE001
                return {**patch, "advance_error": True}
            if completed is None or nxt is None:
                return {**patch, "stale_step": True,
                        "active_step": plan_doc.get("active")}
            patch["advance"] = {
                "completed_id": completed.get("id"),
                "completed_instruction": str(completed.get("instruction") or ""),
                "completed_corrections": int(completed.get("corrections") or 0),
                "next_id": nxt.get("id"),
                "next_instruction": str(nxt.get("instruction") or ""),
                "total": instruction_plan.step_count(plan_doc),
            }
            # 双击幂等护堤时间戳（手柄不带 step 的双击 400ms 拒墙用；锁内自产）。
            patch["advance_at_unix_ms"] = int(round(time.time() * 1000))
            return patch

        streak_result, clicks, streak_payload = _record_human_streak(
            path, state, scope, int(snap.get("active_confirm_n") or 1),
            extra={"note": (note or "").strip()[:200], "step": cur_step,
                   "correction_episode": correction_episode,
                   # 双击即判的触发底稿（回放/审计可分辨双击直判与攒满确认）；
                   # 底稿溯源（与 assist drop 同款）：接管等效判定落
                   # source=takeover，人工头判定事件挂 triggered_by 可溯源。
                   "source": source or "button",
                   **({"trigger": "double_click"} if force else {})},
            finalize_pending_reason=(state in ("error", "complete") and bool((note or "").strip())),
            on_finalise=_verdict_finalise,
            force_confirm=bool(force))
        streak = streak_result.streak
    except OSError as exc:
        return {"ok": False, "error": f"verdict 写入失败: {exc}"}, 500
    if streak_payload.get("code") == "plan_close_conflict":
        _discard_close_drop(path)
        return streak_payload, 409
    need = streak_result.need
    confirmed = streak_result.confirmed
    # 「覆盖理由必填」矩阵（统一读法 human_interaction.reason_required，缺省
    # 失败/完成均为 false）：关 = 空理由点击直接终局不弹窗。
    pending_reason = (
        state == "error"
        and human_interaction.reason_required(snap, "error")
        and confirmed and not (note or "").strip())
    pending_complete_reason = (
        state == "complete"
        and human_interaction.reason_required(snap, "complete")
        and confirmed and not (note or "").strip())
    reason_pending = pending_reason or pending_complete_reason
    # advanced 台账由 on_finalise 锁内产出（单写原子事务）——endpoint 后续只
    # 从 streak_payload 读，不再二次写 JSON。
    advanced = streak_payload.get("advance")

    # error 确认的临时悬停（与纠偏「先停再输入」同语义）：「确认那次」点击落地
    # 才写 hold 哨兵——motion_loop 取消在飞 chunk、原地保持不烧 cycle；连击未满
    # 的候选是纯计数、绝不停机（与 mistake 同语义）。确认后的失败原因输入期间
    # 机械臂已经停住，不等终局确认。换向 complete = 放弃 error 判定，删哨兵
    # 恢复运动。影子模式（停机权关）只记录、物理照旧——始终是红线，
    # 连临时悬停也不许。
    hold_file = _srv()._sentinel_file("hold", task_id)
    held = False
    if snap.get("active_enforce_stop") is not False:
        if state == "error" and confirmed:
            try:
                _srv()._write_json(hold_file, {"by": "human_verdict", "at": time.time()})
                held = True
            except OSError:
                pass
        elif state == "complete" and confirmed and pending_complete_reason:
            # 完成必填理由：等理由期间同 error 的「先停再输入」临时悬停。
            try:
                _srv()._write_json(hold_file, {"by": "human_verdict", "at": time.time()})
                held = True
            except OSError:
                pass
        elif state == "complete":
            try:
                os.remove(hold_file)
            except OSError:
                pass
    # 终局确认的停手与 mistake/error 的临时悬停共用同一条软停路径：
    # watcher 下一轮 drop 轮询（≤50ms）落停止哨兵 → 运动环 cycle 抢占门的
    # stop_sentinel 分支立刻取消在飞 chunk 并原地保持——判定链路全程不调厂商
    # SafeStop（中断在飞 chunk = 真实的物理停住；SafeStop 只留给 /stop、
    # /terminate 这类操作员/大脑显式要求硬停的入口）。中间步 complete 只推进
    # 子步、影子模式只记录——哨兵不会落、机械臂行为照旧。
    # 旧语义「换向 complete = 放弃 error 判定（静默作废 pending）」已整体移除：
    # 已武装的 pending 由本函数头部的理由等待护栏 409 拦截，换向点击根本到
    # 不了这里；complete 清 hold 的分支只剩兜底（无武装 pending 时清残留哨兵）。
    correction_resolved = bool(confirmed and correction_active and state == "complete")
    runtime_sync = None
    if confirmed and not reason_pending and not correction_resolved:
        runtime_sync = _srv()._runtime_sync_legacy_human(
            task_id, state, step=cur_step, reason=note,
            required=need, allow_terminal=True)
    return {"ok": True, "already": clicks > 1, "clicks": clicks, "streak": streak,
            "need": need, "confirmed": confirmed, "verdict": state,
            "task_id": task_id,
            "pending_reason": reason_pending,
            "streak_expires_at_unix_ms": int(streak_result.expires_at * 1000),
            **({"correction_resolved": True} if correction_resolved else {}),
            **({"held": True} if held else {}),
            **({"advanced_step": advanced["completed_id"],
                "advanced_to": advanced["next_id"],
                "instruction": advanced["next_instruction"]}
               if advanced is not None else {}),
            **({"runtime": runtime_sync} if runtime_sync is not None else {}),
            "note": ((f"判定已确认（连续 {streak} 次同向点击），watcher 将联动"
                      if confirmed else
                      f"已记录 {streak}/{need} 次同向点击（{state}），换向会清零重计")
                     + ("——机械臂已临时悬停，点「完成」可放弃判定并恢复运动"
                        if held else ""))}, 200


def _hold_payload(action):
    """POST /hold: 人工判 error 的显式临时悬停（控制台要在弹失败原因框之前
    先停机械臂时调用，不等判定记账）。与纠偏「先停再输入」同语义：
    hold 落哨兵 → motion_loop 取消在飞 chunk、原地保持不烧 cycle；
    resume 删哨兵 → 继续原指令。/verdict 的 error 记账也会兜底落哨兵、
    complete 兜底删除——本端点只是把这个时机提前到「点击发生」那一刻。
    红线同 /verdict：影子模式（停机权关）点击只记录，永不停机械臂。"""
    snap = _srv()._snapshot()
    task_id = snap["active_task_id"]
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if snap.get("active_watcher_type") != "human":
        return {"ok": False,
                "error": "当前任务的判定方式不是人工（watcher_type != human）"}, 409
    action = str(action or "").strip().lower()
    if action not in ("hold", "resume"):
        return {"ok": False, "error": f"action 需为 hold/resume；收到 {action!r}"}, 400
    if snap.get("active_enforce_stop") is False:
        return {"ok": False,
                "error": "影子模式（停机权关）：点击只记录判定，不停止机械臂"}, 409
    hold_file = _srv()._sentinel_file("hold", task_id)
    if action == "hold":
        try:
            _srv()._write_json(hold_file, {"by": "console", "at": time.time()})
        except OSError as exc:
            return {"ok": False, "error": f"悬停哨兵写入失败: {exc}"}, 500
        return {"ok": True, "action": "hold", "held": True}, 200
    try:
        os.remove(hold_file)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return {"ok": False, "error": f"悬停哨兵删除失败: {exc}"}, 500
    return {"ok": True, "action": "resume", "held": False}, 200


# 人工纠偏操作台（§4.2 指令清单）的三个动作：
#   start — 人工点了「纠偏」：进入悬停（watcher 写 pending overlay，运动环取消在飞
#           chunk、机械臂就地保持，不再推理，等待指令）；
#   apply — 弹框里的纠偏指令送达：watcher 填入 overlay，下一 cycle 热切换执行；
#   clear — 人工点「恢复」（已回轨）或弹框「取消」（不纠了）：清除 overlay 回原步。
CORRECTION_ACTIONS = ("start", "apply", "clear")


def _correction_payload(action, instruction, note):
    """POST /correction: the HUMAN correction console. Writes a drop for
    human_watcher (the plan single-writer) — the server never edits the plan
    here. State machine is validated against the live plan overlay.
    （单写者的唯一特许例外：/verdict 的中间步 complete 快速切步会就地同步
    advance——连击账本串行化在 _srv()._human_streak_lock 下，watcher 读带 advance
    台账的 drop 只事件归档、不二次推进；纠偏 overlay 仍照旧归本端点。）"""
    snap = _srv()._snapshot()
    task_id = snap["active_task_id"]
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if snap.get("active_watcher_type") != "human":
        return {"ok": False,
                "error": "当前任务的判定方式不是人工（watcher_type != human），无法人工纠偏"}, 409
    # 纠偏衍生自 mistake：本次未勾选「犯错」判定时纠偏能力一并关闭。
    if not _watcher_state_enabled(snap, "mistake"):
        return {"ok": False,
                "error": "本次运行未启用「犯错」判定状态，纠偏能力一并关闭"}, 409
    plan_file = _srv()._active.get("plan_file")
    if not plan_file:
        return {"ok": False,
                "error": "人工纠偏需要指令清单（Plan）任务；单指令 run 无 plan 可写"}, 409
    plan = instruction_plan.load(plan_file)
    corr = plan.get("correction") if plan else None
    action = str(action or "").strip().lower()
    if action not in CORRECTION_ACTIONS:
        return {"ok": False,
                "error": f"action 需为 start/apply/clear；收到 {action!r}"}, 400
    if action == "start":
        if corr is not None:
            return {"ok": False, "error": "纠偏已在进行中"}, 409
    elif action == "apply":
        if not isinstance(corr, dict) or str(corr.get("instruction") or "").strip():
            return {"ok": False, "error": "当前没有待填写指令的纠偏（先点「纠偏」进入纠偏）"}, 409
        if not str(instruction or "").strip():
            return {"ok": False, "error": "纠偏指令不能为空"}, 400
    else:  # clear
        if corr is None:
            return {"ok": False, "error": "当前没有进行中的纠偏"}, 409
    try:
        _srv()._write_json(_srv()._sentinel_file("correction", task_id), {
            "action": action, "instruction": str(instruction or "").strip()[:200],
            "note": (note or "").strip()[:200], "at": time.time()})
    except OSError as exc:
        return {"ok": False, "error": f"纠偏指令写入失败: {exc}"}, 500
    if action == "clear":
        for stale_path in (_srv()._sentinel_file("human_assist", task_id),
                           _srv()._sentinel_file("verdict", task_id)):
            try:
                os.remove(stale_path)
            except OSError:
                pass
        snap_plan = _srv()._snapshot().get("active_plan")
        base_step = snap_plan.get("active") if isinstance(snap_plan, dict) else None
        _srv()._set_human_interaction_state(task_id, target="base", step=base_step,
                                     need=max(1, int(_srv()._snapshot().get("active_confirm_n") or 1)))
        try:
            os.remove(_srv()._sentinel_file("hold", task_id))
        except OSError:
            pass
    return {"ok": True, "action": action, "task_id": task_id}, 200
