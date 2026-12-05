#!/usr/bin/env python3
'''有序消费者与终局判定（VerdictMixin）：滑窗投票、mistake 车道、停机权。

从 watcher.py（2026-09 拆分）平移。严格按 send seq 重排收集；近 confirm_window 次判定内confirm_n 张同向终局票即确认（反向/ongoing 票只占窗不归零）；影子模式只记录不停机；接管系相位内模型票只留痕不表决。终局邮件与报告统一走 _finalize。
'''

import os
import time
from collections import deque

from . import core
from human_assist import apply_assist_action
from watcher_contract import watcher_judge_id

class VerdictMixin:
    '''判定收集、滑窗确认与终局路径（原 watcher.py 2415-2945 段）。'''

    # 放置类子步的放置动词（中英双语：任务库两种语言都在用）。只有这些子步才
    # 要求"先松手再判完成"——比如"把绿色方块从篮子里拿出来"这类提取动作，
    # 完成时目标本来就在夹爪里，不能被释放门误伤。
    PLACE_VERBS = ("放到", "放入", "放进", "摆在", "置于", "移到", "放到",
                   "place", "put ", "onto", "into", "move ")
    _NOT_HELD = ("none", "uncertain", "", "无", "不确定")

    def _synthetic_inflight_result(self, seq, fut, *, reason, synthetic_origin,
                                   cancel_requested=False, cancel_accepted=None,
                                   judge_failed=None, future_error_type=None):
        """Build the collector's non-verdict result without inventing evidence.

        Only metadata already attached by the dispatcher is copied.  A missing
        value stays None/empty; no base64 image is ever retained here.
        """
        meta = getattr(fut, "_watcher_snapshot_meta", None) or {}
        result = {
            "seq": seq,
            "elapsed": time.time() - self.start_time,
            "state": "ongoing",
            "reason": reason,
            "infer_s": 0.0,
            "finish": "",
            "triggered_ts_unix_ms": getattr(fut, "_watcher_triggered_at", None),
            "target_instruction": getattr(fut, "_watcher_target_instruction", None),
            "correction_episode": getattr(fut, "_watcher_correction_episode", None),
            "judge_failed": judge_failed,
            "future_error_type": future_error_type,
            "synthetic_origin": synthetic_origin,
            "cancel_requested": bool(cancel_requested),
            "cancel_accepted": cancel_accepted,
        }
        for key in ("snap_ts", "snap_ts_source", "snap_frame_id",
                    "snap_left_frame_id", "snap_right_frame_id",
                    "snap_left_ts_unix_ms", "snap_right_ts_unix_ms",
                    "state_samples", "alignment_quality",
                    "observation_mode", "state_error"):
            if key in meta:
                result[key] = meta[key]
        if "camera_samples" in meta:
            # Keep only identifiers/timestamps; never copy an image payload even
            # if a future/legacy dispatcher supplied one.
            result["camera_samples"] = {
                name: {key: sample.get(key) for key in
                       ("frame_id", "timestamp_unix_ms", "timestamp_unix_ns",
                        "timestamp_source", "clock_id", "instance", "capability")
                       if key in sample}
                for name, sample in (meta.get("camera_samples") or {}).items()
                if isinstance(sample, dict)
            }
        return result

    def _poll_judge_future(self, next_seq, fut, collect_deadline):
        """Return (done, result) for one ordered judge future.

        - normal completion: the real result (natural verdict preserved);
        - run stop while in flight: synthetic ``run_ended_in_flight``;
        - collection deadline: synthetic ``judge_timeout``;
        - future raises: synthetic ``future_error`` with the exception type.
        No join or stop extension is added.  ``cancel_accepted`` is recorded
        exactly as returned; False never means the HTTP request was cancelled.
        """
        try:
            return True, fut.result(
                timeout=min(0.05, max(0.0, collect_deadline - time.monotonic())))
        except TimeoutError:
            # A result may have landed between the poll timeout and the stop
            # check.  Preserve that natural verdict without adding a join.
            if fut.done():
                try:
                    return True, fut.result()
                except Exception as exc:  # noqa: BLE001
                    try:
                        cancelled = bool(fut.cancel())
                    except Exception:
                        cancelled = None
                    return True, self._synthetic_inflight_result(
                        next_seq, fut, reason="future_error",
                        synthetic_origin="future_exception", cancel_requested=True,
                        cancel_accepted=cancelled, future_error_type=type(exc).__name__)
            if self.stop_file.exists():
                try:
                    cancelled = bool(fut.cancel())
                except Exception:
                    cancelled = None
                return True, self._synthetic_inflight_result(
                    next_seq, fut, reason="run_ended_in_flight",
                    synthetic_origin="run_stop", cancel_requested=True,
                    cancel_accepted=cancelled)
            if time.monotonic() >= collect_deadline:
                try:
                    cancelled = bool(fut.cancel())
                except Exception:
                    cancelled = None
                return True, self._synthetic_inflight_result(
                    next_seq, fut, reason="judge_timeout",
                    synthetic_origin="collect_deadline", cancel_requested=True,
                    cancel_accepted=cancelled, future_error_type="TimeoutError")
            return False, None
        except Exception as exc:  # noqa: BLE001 - keep the existing error diagnosis
            try:
                cancelled = bool(fut.cancel())
            except Exception:
                cancelled = None
            return True, self._synthetic_inflight_result(
                next_seq, fut, reason="future_error",
                synthetic_origin="future_exception", cancel_requested=True,
                cancel_accepted=cancelled, future_error_type=type(exc).__name__)

    def _completion_release_missing(self, res):
        """True = 这次 complete 自称完成、却同时说目标还在夹爪里（放置类子步）。"""
        instruction = str(res.get("target_instruction") or "").lower()
        if not any(v in instruction for v in self.PLACE_VERBS):
            return False
        # 生产 _judge_one 结果是顶层键（current_held_object 与 named_* 同级，
        # 不在嵌套 "output" 里——run-ffc17b99922a 实证本闸曾因此整体失灵：
        # 上线以来 0 次触发，测试夹具却全用嵌套形状而一直绿）。顶层为准，
        # 嵌套 "output" 只做老夹具兼容回退。
        held = res.get("current_held_object")
        if held is None:
            held = (res.get("output") or {}).get("current_held_object")
        if held is None:
            return False
        held = str(held).strip().lower()
        if held in self._NOT_HELD:
            return False
        # "不确定"类措辞（不确定/遮挡等）不算自称持有——那正是模型该说的话。
        if "uncertain" in held or "不确定" in held or "遮挡" in held:
            return False
        return True

    def _held_text(self, res):
        """模型自报持物的结构化文本（无 = 空串；不给 free-text reason 任何戏份）。
        生产形状 = 顶层键；嵌套 "output" 仅作老夹具兼容回退（与释放门同一教训）。"""
        held = res.get("current_held_object")
        if held is None:
            held = (res.get("output") or {}).get("current_held_object")
        return str(held or "").strip()

    @staticmethod
    def _held_is_uncertain(held):
        """uncertain/不确定/遮挡 不算「自称持有」也不算「亲眼见空」——那正是该说的话。"""
        return (not held) or ("uncertain" in held) or ("不确定" in held) or ("遮挡" in held)

    # 持物先验的有界释放上限（F5，2026-09-19 判据复核）——先验锁存年龄
    # 上限（个有效判定拍数）。推导：确认窗上限 20 拍 × 1.5 = 30 拍——既
    # 盖过最大滑窗的完整滑出周期（届时模型自己的判定证据必然翻过篇），
    # 又是默认确认窗 5 拍的 6 倍 ≈ 3×2 余量（2.5s Link 节奏 ≈ 75s /
    # 0.2s 规则节奏 ≈ 6s 的模型记忆陈旧度上限）。先验只在模型再次自报
    # 持物时续期；连 30 拍没有任何「仍持物」自报，说明那份持物证据早已
    # 滑出模型自己的判定窗口——继续拿它无限期拦截全部 complete+空报票
    # 就是自锁（complete+none 被丢票闸拦截的路径不会自证释放）。
    HELD_PRIME_MAX_TICKS = 30

    def _held_prime_expired(self):
        """持物先验的超龄检查（有界释放）：锁存超过 HELD_PRIME_MAX_TICKS
        个有效判定拍仍未被释放见证清除 → 视为陈旧证据，清先验并留痕。
        释放前语义无变：锁存/续报/释放见证清除全部原样。"""
        prime = getattr(self, "_held_prime_seen", None)
        if prime is None:
            return False
        age = getattr(self, "_held_prime_ticks", 0) - prime.get("tick", 0)
        if age <= self.HELD_PRIME_MAX_TICKS:
            return False
        self._held_prime_seen = None
        core.log({"phase": "watcher_held_prime_expired",
                  "prime_held": prime.get("held"),
                  "prime_seq": prime.get("seq"),
                  "held_ticks": age,
                  "note": "持物先验超龄过期释放：长期无释放见证、也无持物续报，"
                          "先验按陈旧证据失效"})
        return True

    def _held_prime(self):
        """当前生效的持物先验（超龄自动释放；无/过期 → None）。"""
        if self._held_prime_expired():
            return None
        return getattr(self, "_held_prime_seen", None)

    def _track_held_prime(self, res):
        """持物先验锁存（2026-09-19 判据复核，run-93d542e73413）——与释放门同族
        的第二道「同模型近邻证据」闸门：释放门拦「同一票里自相矛盾」，它拦真正
        的事故形态——模型几拍前明说「右爪夹着目标」，下一子步/下一拍却忘了，单
        帧幻觉把「看不清」说成「已释放」，complete 就这么骗进确认窗。

        规则（只读模型结构化字段 current_held_object，不看散文、不引本体感受通道）：
        ① 有效判定票自报 held=<实名词项> → 记持物先验。**跨子步不清**：步切换不换
          物理世界（事故里香蕉被模型自报带着跨过了步1→步2）。
        ② 释放见证才清先验：raw-state != complete 的票自报「空」（none/无），或
          complete 票同时自报「空 + 直接落位证据」（direct_placement_evidence=true
          ——完整看见「目标落在目的地且爪空」，香蕉入盘那类快释放的合法完成全走
          这条，否则会永远等不到「ongoing 空爪票」而死锁，run-ffc17b99922a 复盘
          补记）；complete 票里光报 none 不算（那正是被审对象，不能自备见证）。
        ③ uncertain/不确定/遮挡 不动先验。
        ④ 有界释放（F5）：锁存随拍记龄（_held_prime_ticks，每有效判定票 +1），
          超过 HELD_PRIME_MAX_TICKS 未清也未续报 → 消费点按陈旧证据自动释放
          （_held_prime_expired 留痕）——先验跨子步保持的设计不变。"""
        self._held_prime_ticks = getattr(self, "_held_prime_ticks", 0) + 1
        held = self._held_text(res).lower()
        if self._held_is_uncertain(held):
            return
        if held in ("none", "无"):
            if res.get("state") != "complete" or self._dpe(res) is True:
                self._held_prime_seen = None
            return
        self._held_prime_seen = {"held": held, "seq": res.get("seq"),
                                 "tick": self._held_prime_ticks}

    @staticmethod
    def _dpe(res):
        """直接落位证据（布尔；生产顶层键，嵌套 "output" 仅老夹具兼容）。"""
        value = res.get("direct_placement_evidence")
        if value is None:
            value = (res.get("output") or {}).get("direct_placement_evidence")
        return value if value is True else (False if value is False else None)

    def _prime_outstanding_for_current_target(self):
        """当前判定目标（放置类子步）的持物先验未清——规则道独立生效前的
        压制谓词（与判定道两闸同一口径）：早前自报持物且无释放见证时，纯
        位置证据不能单独谈完成。"""
        if getattr(self, "_held_prime_seen", None) is None:
            return False
        instruction = str(self._judged_text() or "").lower()
        return any(v in instruction for v in self.PLACE_VERBS)

    def _home_replace_vetoed(self, res):
        """归位触发欲替换当轮时的持物否决（2026-09-19 判据复核）：
        位置证据只证明「臂到了 home」，证明不了「已释放」——两道证据链：
        (a) 模型同一票自报持物（释放门谓词 _completion_release_missing，
            run-93d542e73413 seq58：held=banana 却照换 complete）；
        (b) 持物先验未清——本 run 早前自报持物且此后没有释放见证——
            当前票哪怕报 none/uncertain 也不足以让纯位置证据接管结论
            （run-ffc17b99922a seq59：held=uncertain 照样被换，步 5 误判
            推进）。非放置类子步不否决（与两闸同一口径）。"""
        if self._completion_release_missing(res):
            return True
        if self._held_prime() is None:
            return False
        # 票上没盖指令章（合成票/老日志/夹具）时回退当前判定目标——否决是
        # 安全闸，宁可用现场目标多拦，不可因缺章放行。
        instruction = str(res.get("target_instruction")
                          or self._judged_text() or "").lower()
        return any(v in instruction for v in self.PLACE_VERBS)

    def _prime_complete_blocked(self, res):
        """True = 持物先验未清、当前 complete 票却报空/不确定 → 结构拦截丢票。
        口径与释放门一致（放置类子步才生效）；complete+同票仍自报持物的组合由释
        放门先拦（在判定流里排它前面），本闸只吃「先验持物、当前翻供」。先验
        有界：超龄锁存由 _held_prime 按陈旧证据自动释放（F5）。"""
        if self._held_prime() is None:
            return False
        instruction = str(res.get("target_instruction")
                          or self._judged_text() or "").lower()
        if not any(v in instruction for v in self.PLACE_VERBS):
            return False
        held = self._held_text(res).lower()
        # 「空 + 直接落位证据」= 释放见证票，放行（且跟踪侧已同步清先验）。
        if held in ("none", "无", "") and self._dpe(res) is True:
            return False
        if self._held_is_uncertain(held):
            return True
        return held in ("none", "无", "")


    # 判定调用健康度提示：连续失败率过高时打一条 teaching 日志。容器实测
    # VLM_WATCHER_JUDGE_TIMEOUT=3 对远端网关时 18 次里 14 次失败——不报警的话，
    # 现象只是"判定永远是 ongoing"，没人知道是超时。
    JUDGE_CALL_ALERT_AFTER = 10

    def _note_judge_call(self, ok):
        """Count judge-call outcomes and speak up when failures dominate."""
        self._judge_calls = getattr(self, "_judge_calls", 0) + 1
        self._judge_call_failures = getattr(self, "_judge_call_failures", 0) + (0 if ok else 1)
        if self._judge_calls < self.JUDGE_CALL_ALERT_AFTER:
            return
        if self._judge_call_failures * 2 <= self._judge_calls:
            return
        if getattr(self, "_judge_call_alerted", 0) >= self._judge_calls // self.JUDGE_CALL_ALERT_AFTER:
            return
        self._judge_call_alerted = self._judge_calls // self.JUDGE_CALL_ALERT_AFTER
        core.log({"phase": "watcher_judge_unhealthy",
                  "calls": self._judge_calls,
                  "failures": self._judge_call_failures,
                  "timeout_s": getattr(self.args, "judge_timeout", None),
                  "note": "判定调用多数失败（多为网关超时），判定实际不在工作；"
                          "核对 VLM_WATCHER_JUDGE_TIMEOUT / 端点健康度"})

    # 缺席宽限窗（秒）：目标被同一模型定位到之后，这段时间内的"缺席"票一律不算。
    # 30 秒来自实测分布（15s→87%、30s→90%、60s→94%），再长会把真正的缺席也放进来。
    ABSENCE_GRACE_S = 30.0

    @staticmethod
    def _absence_text(res):
        """The model's own "could not locate these" list ("" when it located all).

        The field is top-level on the parsed reply and nested under "output" on
        replayed fixtures; both spellings mean the same thing.
        """
        value = res.get("named_objects_located")
        if value is None:
            value = (res.get("output") or {}).get("named_objects_located")
        if value is None:
            return ""
        text = str(value).strip()
        if not text or text.lower() == "all":
            return ""
        return text

    @staticmethod
    def _verdict_clock(res):
        """This verdict's frame clock (epoch s), or None when it has no stamp.

        The grace arithmetic runs on the same clock the snapshots use, and a
        verdict without a frame stamp simply gets no grace (the absence stands)
        - which is also why the hot path never calls time.time().
        """
        try:
            value = float(res.get("snap_ts"))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _track_named_objects(self, res):
        """Remember when the model last reported every named thing located."""
        if self._absence_text(res):
            return
        stamp = self._verdict_clock(res)
        if stamp is not None:
            self._named_seen_ts = stamp

    def _absence_age(self, res):
        seen = getattr(self, "_named_seen_ts", None)
        stamp = self._verdict_clock(res)
        if seen is None or stamp is None or not self._absence_text(res):
            return float("inf")
        return max(0.0, stamp - seen)

    def _absence_inside_grace(self, res):
        """True = this error vote claims absence, but the model saw it recently."""
        return self._absence_age(res) <= self.ABSENCE_GRACE_S

    def judge_loop(self):
        """Consumer: drains judge results STRICTLY in send (seq) order — blocking on
        each seq so out-of-order returns are reordered into send order — appends to
        history, and runs the SLIDING-WINDOW vote (NOT a strict consecutive streak):
        within the last confirm_window judgments (default 5), confirm_n IDENTICAL
        terminal verdicts {complete|error} confirm — a contrary or ongoing judgment
        only occupies a window slot, it does NOT wipe the count. On confirmation,
        --enforce-stop (default) stops the VLA loop (soft) and this collector exits
        via the fresh sentinel; --no-enforce-stop only RECORDS the verdict and keeps
        judging, re-logging the verdict whenever the count falls below the threshold
        and crosses again. The final report + brain mail run once at exit via
        _finalize (so budget-exhaustion / no-verdict also produces a report)."""
        verdict = None
        verdict_reason = ""
        self._mail_enabled = True
        window_n = max(self.args.confirm_n, min(max(self.args.confirm_window, 1), 20))
        need = min(max(self.args.confirm_n, 1), window_n)
        # mistake（§4.2）专属阈值：独立防抖，比终局更快响应；共用同一个滑窗。
        # int 强转容错：裸测试 fixture 的 Mock args 会让 getattr 取到 Mock 而非默认。
        try:
            mistake_need = min(max(int(self.args.mistake_confirm_n or 2), 1), window_n)
        except (TypeError, ValueError, AttributeError):
            mistake_need = min(2, window_n)
        window = deque(maxlen=window_n)
        voted_state = None  # latch: the state whose crossing was already reported (shadow mode)
        next_seq = 1
        assist_seen = None
        # Sequence fence for Link + human-assist: any VLM request already in
        # flight when the operator clicks is about the pre-click target.  Even
        # if the plan has advanced and its response happens to report the new
        # step, it must not immediately consume that new step as a second
        # completion.
        assist_discard_through = 0
        # 接管交回沿检测的初值：run 起跑即处于接管系相位（回放/交接）时不误触发。
        was_in_takeover = self._takeover_active()
        # 人工辅助确认阈值统一 = 本 run 的 confirm_n（与人工 watcher 一致）：
        # 操作员连击 confirm_n 次才确认，不再特例成单击（与 server 侧
        # _human_judgment_need 的记账阈值保持一致，避免两端 need 不一致）。
        human_assist_need = need
        # 人工辅助注入层上下文（连击记忆挂在 ctx 上，骨架读写）；seq 每圈刷新。
        assist_ctx = self._assist_ctx(seq=next_seq, need=human_assist_need)

        def consume_assist():
            """Consume one human-assist drop without waiting for a VLM future.

            This is deliberately callable both at the top of the collector loop
            and while an in-flight model request is being collected.  Otherwise
            a slow/blocked VLM call can delay a physical operator completion by
            the entire model timeout (and, in the old path, make the UI look
            stuck even though the button file was already written).
            """
            nonlocal assist_seen, verdict, verdict_reason, voted_state, assist_discard_through
            override = self._read_assist_cached(
                getattr(self.args, "human_assist_file", ""))
            if override is None or override["at"] == assist_seen:
                return
            assist_seen = override["at"]
            self._next_assist_seq = getattr(self, "_next_assist_seq", 0) + 1
            self._active_assist_seq = self._next_assist_seq
            assist_ctx.assist_seq = self._active_assist_seq
            assist_ctx.seq = next_seq
            # 每次消费前再次钳制，避免运行时重载/配置更新把人工判断
            # 恢复成 AI 的 confirm_n。
            assist_ctx.need = human_assist_need
            assist_discard_through = max(
                assist_discard_through, int(getattr(self, "_next_seq", next_seq)))
            self._assist_advance_ledger = override.get("advance")
            self._deferred_assist_events = []
            result = apply_assist_action(override, assist_ctx)
            for event in result.events:
                core.log(event)
            # Plan/correction side effects are deliberately deferred for human
            # actions so the human confirmation is the causal event in the
            # append-only log.
            for side_effect in getattr(self, "_deferred_assist_events", []):
                core.log(side_effect)
            self._deferred_assist_events = []
            self._assist_advance_ledger = None
            # Human decisions never mix into the VLM sliding vote lane.
            if result.reset_votes:
                voted_state = self._reset_vote_lane(window)
            if result.verdict:
                verdict, verdict_reason = result.verdict

        def consume_rule_lane():
            """规则道独立生效（2026-09-19 建制，权限序 人工 > 规则 > 模型）：
            归位触发锁存置位即按规则自己的结论走完推进/终局尾巴——不等下一个
            模型判定轮。规则的条件评估与确认（武装门+落稳墙钟时长）已在
            _rules_tick_due 的墙钟拍里完成，滑窗 confirm_n 是模型道的防抖，
            不叠加到规则道。压制序：人工在场（接管/辅助）> 持物先验未清 >
            触发。推进/终局尾巴与判定道确认段同序同语义。"""
            nonlocal verdict, verdict_reason, voted_state
            if not self._home_latch_fresh():
                return
            if self._takeover_active():
                return  # 人工在场：规则不抢方向盘
            if self._prime_outstanding_for_current_target():
                if not getattr(self, "_rule_lane_suppressed", False):
                    self._rule_lane_suppressed = True
                    prime = getattr(self, "_held_prime_seen", None) or {}
                    core.log({"phase": "home_judge_vetoed", "seq": None,
                         "note": "规则道归位触发被持物先验压制（未见证释放）",
                         "held": None,
                         "prime_held": prime.get("held"),
                         "prime_seq": prime.get("seq"),
                         "instruction": self._judged_text()})
                return
            if self._rules_now() < getattr(self, "_rule_lane_next_attempt", 0.0):
                return  # 推进落账瞬态失败后的重试节流的档位（= 一个判定间隔）
            seq = int(getattr(self, "_next_seq", 0))
            reason = core.home_judge.VOTE_NOTE
            res = {"seq": seq, "elapsed": time.time() - self.start_time,
                   "state": "complete", "reason": reason, "infer_s": 0.0,
                   "finish": "", "triggered_ts_unix_ms": None,
                   "snap_ts": None, "snap_md5": None,
                   "target_instruction": self._judged_text(),
                   "correction_episode": self._correction_episode()}
            state_actions = self._state_actions("complete")
            core.log({"phase": "watcher_judge", "seq": seq, "state": "complete",
                      "reason": reason, "elapsed_s": round(res["elapsed"], 1),
                      "infer_s": 0.0, "finish": "",
                      "judge": core.home_judge.VOTE_SOURCE,
                      "source": core.home_judge.VOTE_SOURCE,
                      "lane": "rule",
                      "instruction": res["target_instruction"],
                      "triggered_ts_unix_ms": None,
                      "snap_ts": None, "snap_md5": None})
            correction_active = self._correction_episode() is not None
            if (correction_active and "advance" in state_actions
                    and self.args.enforce_stop):
                self._finish_correction(res, reason)
                self._home_judge_confirmed("complete")
                # 纠偏结束回到父步 = 新归位周期（重新实测离带才作数）。
                self._home_judge_reset_cycle()
                window.clear()
                voted_state = None
                self._mistake_latched = False
                return
            if ("advance" in state_actions and self.args.enforce_stop
                    and getattr(self, "_plan", None) is not None):
                if self._advance_step(res, reason):
                    self._home_judge_confirmed("complete")
                    self._home_judge_reset_cycle()
                    window.clear()
                    voted_state = None
                    return
                if not core.instruction_plan.is_last_step(self._plan):
                    # 推进落账失败 = 瞬态：不消费、保留锁存，隔一个判定间隔重试。
                    self._rule_lane_next_attempt = (self._rules_now()
                                                    + self._judge_interval())
                    core.log({"phase": "watcher_step_advance_pending",
                         "seq": seq, "state": "complete", "reason": reason,
                         "note": "非最后一步推进暂未提交，保持运行等待重试",
                         "judge": core.home_judge.VOTE_SOURCE,
                         "source": core.home_judge.VOTE_SOURCE})
                    return
            if ("advance" in state_actions and self.args.enforce_stop
                    and getattr(self, "_plan", None) is None
                    and getattr(self, "plan_file", None)):
                # F2：plan 快照瞬态缺失（plan_file 已下发但暂不可读/快照空白/
                # 改签竞态）≠ 单指令 run——规则道直落 complete 终局会把还活着
                # 的多步任务判死。与模型道（下方判定循环同位置的
                # advance_pending + window.clear() + 等重试分支）同款处理：落
                # pending 行、清窗、保留锁存，按规则道已有节流档（一个判定
                # 间隔）重试——下一次生效尝试对刷新后的快照重判。
                self._rule_lane_next_attempt = (self._rules_now()
                                                + self._judge_interval())
                core.log({"phase": "watcher_step_advance_pending",
                     "seq": seq, "state": "complete", "reason": reason,
                     "note": "非最后一步推进暂未提交，保持运行等待重试",
                     "judge": core.home_judge.VOTE_SOURCE,
                     "source": core.home_judge.VOTE_SOURCE})
                window.clear()
                voted_state = None
                return
            verdict, verdict_reason = "complete", reason
            self._home_judge_confirmed("complete")
            self._mail_enabled = "mail" in state_actions
            should_end = "end" in state_actions or "stop" in state_actions
            if self.args.enforce_stop and "stop" in state_actions:
                self._stop_dispatch.set()
                self.stop_file.touch()
                core.log({"phase": "watcher_stop", "seq": seq, "state": "complete",
                     "count": 1, "need": 1, "window_n": 0,
                     "reason": reason, "enforced": True,
                     "judge": core.home_judge.VOTE_SOURCE,
                     "source": core.home_judge.VOTE_SOURCE,
                     "instruction": res["target_instruction"],
                     "triggered_ts_unix_ms": None,
                     "snap_ts": None, "snap_md5": None})
            elif should_end and voted_state != "complete":
                # 影子模式：不碰哨兵，首次穿越落一行（语义同判定道影子段）。
                self._stop_dispatch.set()
                voted_state = "complete"
                core.log({"phase": "watcher_stop", "seq": seq, "state": "complete",
                     "count": 1, "need": 1, "window_n": 0,
                     "reason": reason, "enforced": False,
                     "judge": core.home_judge.VOTE_SOURCE,
                     "source": core.home_judge.VOTE_SOURCE,
                     "instruction": res["target_instruction"],
                     "triggered_ts_unix_ms": None,
                     "snap_ts": None, "snap_md5": None})

        while not self.stop_file.exists():
            consume_assist()
            consume_rule_lane()
            # 接管交回·投票道重置：接管哨兵「在 → 撤」的下降沿 = 操作员结束/取消
            # 接管、模型重获驱动权——一次显式的新开始（server 的 resumed_model /
            # cancel 出口都走 _takeover_reset unlink 接管哨兵，无需 server 改动）。
            # 失败原因持续存在时 error 票不会跌出窗口——「跌票重新武装」那条路
            # 走不通，只能靠这里：交回后仍失败必须在 ~need 票内再次发接管请求，
            # 而不是被接管前那次确认永久锁在静默 continue 里。
            in_takeover = self._takeover_active()
            # 本圈的模型票抑制读数（每圈只算一次：复用上面的相位采样，不再
            # 二次 stat——派发线程有自己的 _takeover_judging_suppressed()）。
            suppress_model_votes = in_takeover
            if in_takeover and not was_in_takeover:
                # 接管进入沿（含操作员手动接管与失败转接管）：主判断泳道可见的
                # 阶段标记，并声明本 run 此时段的模型判定被抑制（接管恒抑制，
                # 随行落盘供回放阅读；judge_suppressed=false 只见于旧日志）。
                core.log({"phase": "watcher_takeover", "state": "enter",
                     "judge_suppressed": suppress_model_votes,
                     "instruction": self._judged_text()})
            if was_in_takeover and not in_takeover:
                voted_state = self._reset_vote_lane(window)
                core.log({"phase": "watcher_votes_reset", "reason": "takeover_released",
                     "instruction": self._judged_text()})
            was_in_takeover = in_takeover
            with self._inflight_lock:
                fut = self._inflight.get(next_seq)
                sent_max = self._next_seq
            if fut is None:
                # not submitted yet (next_seq > sent_max) OR the rare reserve race.
                # If the dispatcher is done and will never send it, drain is over.
                if self._stop_dispatch.is_set() and next_seq > sent_max:
                    break
                # shed/未派发间隙同样在喂规则状态机（墙钟拍）——出带窗口不
                # 因判定节拍缺口而漏看；规则道生效也不等下一个判定轮。
                self._rules_tick_due()
                consume_rule_lane()
                time.sleep(0.05)
                continue
            # Collect in short slices so physical human-assist drops are handled
            # immediately even when the VLM request is slow.  Stop/timeout/
            # exception are kept distinct; no join or stop extension is added.
            collect_deadline = time.monotonic() + self._collect_timeout_s()
            while True:
                done, res = self._poll_judge_future(next_seq, fut, collect_deadline)
                if done:
                    break
                consume_assist()
                # 规则状态机的墙钟拍（归位/无运动）：慢推理的收集等待正是
                # 「离带→回带」最容易被漏看的窗口（run-65d49c13e56a）。
                self._rules_tick_due()
                consume_rule_lane()
            with self._inflight_lock:
                self._inflight.pop(next_seq, None)
            next_seq += 1
            if int(res.get("seq") or 0) <= assist_discard_through:
                core.log({"phase": "watcher_judge_stale", "seq": res.get("seq"),
                     "reason": "human_assist_boundary",
                     "discard_through": assist_discard_through,
                     "state": res.get("state")})
                continue
            # 跨步陈票（§4.2）：这条判定派发时盖的是旧子步的章（dispatch_step），而
            # 收集时活动步已推进——它答的是旧问题，不进历史/滑窗/误投票道。否则旧步
            # 的 complete 票会凑成新步的确认票（step_advance 已清窗，清不干净在途票）。
            _res_step = res.get("step")
            _plan_now = self._plan_view()
            _now_step = _plan_now.get("active") if _plan_now else None
            if (_res_step is not None and _now_step is not None
                    and _res_step != _now_step):
                core.log({"phase": "watcher_step_stale", "seq": res.get("seq"),
                     "dispatched_step": _res_step, "current_step": _now_step,
                     "state": res.get("state"),
                     "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms")})
                continue
            # In-flight judge calls are also tagged with the correction episode
            # and effective instruction. A correction can be injected/replaced/
            # cleared while an older HTTPS call is still running; that answer is
            # about a different target and must not vote in the new target's
            # sliding window. Fixtures/legacy callers without the tags keep the
            # pre-existing step-only behavior.
            if "target_instruction" in res or "correction_episode" in res:
                current_target = self._judged_text()
                current_episode = self._correction_episode()
                if (res.get("target_instruction") is not None
                        and res.get("target_instruction") != current_target) \
                        or ("correction_episode" in res
                            and res.get("correction_episode") != current_episode):
                    core.log({"phase": "watcher_correction_stale", "seq": res.get("seq"),
                         "dispatched_instruction": res.get("target_instruction"),
                         "current_instruction": current_target,
                         "dispatched_episode": res.get("correction_episode"),
                         "current_episode": current_episode,
                         "state": res.get("state"),
                         "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms")})
                    continue
            with self._hist_lock:
                self.history.append(res)
                if len(self.history) > 20:
                    self.history = self.history[-20:]
            elapsed = res["elapsed"]
            state, reason = res["state"], res["reason"]
            # 归位判断（--home-judge）：双臂零位「离位再收回」落稳达成 → 把本
            # 轮 VLM 判定替换为 complete，滑窗 confirm_n/子步推进/终局桥全部照
            # 本道走；未触发 = 模型票原样。状态机采样已按墙钟拍解耦
            # （_rules_tick_due，见 judge_home_mixin 头注释）——这里只补到期的
            # 拍并读触发锁存；接管抑制车的轮照采照喂但不替换（suppress 时
            # continue 前置）。
            home_trigger = False
            if getattr(self, "_home_monitor", None) is not None:
                home_trigger = self._home_judge_tick(res["seq"])
                if home_trigger and not suppress_model_votes:
                    # 持物否决（2026-09-19 判据复核，run-93d542e73413 事故）：
                    # 模型自己在同一票里报「仍持物」（seq13: "banana in right
                    # gripper"——但was被替换、run就这么带着香蕉推进了）时，双臂
                    # 末端位置证明不了已释放——保留模型票原样，不做归位替换。
                    # 谓词与释放门同一条（_completion_release_missing，放置类子步
                    # 才生效），数据源也是同一个 current_held_object 结构化字段。
                    if self._home_replace_vetoed(res):
                        prime = getattr(self, "_held_prime_seen", None) or {}
                        core.log({"phase": "home_judge_vetoed", "seq": res["seq"],
                             "note": "归位触发被持物证据否决：模型自报仍持物/先验未清，保留模型票",
                             "held": self._held_text(res) or None,
                             "prime_held": prime.get("held"),
                             "prime_seq": prime.get("seq"),
                             "instruction": res.get("target_instruction"),
                             "snap_ts": res.get("snap_ts"),
                             "snap_md5": res.get("snap_md5")})
                    else:
                        state, reason = "complete", core.home_judge.VOTE_NOTE
            # 无运动判失败（--motion-judge，2026-10：规则方案的失败判定规则）：
            # 持续无运动达到判定时长的判定轮 → 把本轮判定替换为 error（与归位
            # 触发同一通道——滑窗 confirm_n 确认后走 error 终局/影子记录，不开
            # 第二套闸）。监测的墙钟拍喂回带运行时间相位门（F1）：暂停/悬停/
            # 弹窗/接管期不喂拍且静止计数清零——恢复后需重新连续攒满判定时长
            # 才触发（见 judge_motion_mixin._motion_tick_one；已置位的触发锁存
            # 属暂停前有效证据，相位门不清），替换仍被 suppress 压制；本轮已是
            # 终局票（模型票/归位完成票）时不覆盖——完成/失败结论同轮优先于无
            # 运动失败票。
            motion_trigger = False
            if getattr(self, "_motion_monitor", None) is not None:
                motion_trigger = self._motion_judge_tick(res["seq"])
                if motion_trigger and not suppress_model_votes \
                        and state not in ("complete", "error"):
                    state, reason = "error", core.motion_judge.VOTE_NOTE
            _judge_scheme = getattr(self.args, "watcher_scheme", "")
            if not isinstance(_judge_scheme, str):
                _judge_scheme = ""
            judge_event = {"phase": "watcher_judge", "seq": res["seq"],
                           "judge_failed": res.get("judge_failed"),
                           "judge_id": res.get("judge_id") or watcher_judge_id(
                               getattr(self.args, "task_id", ""), res["seq"]),
                           "elapsed_s": round(elapsed, 1),
                           "finish": res.get("finish", ""),
                           **({"model_usage": res["model_usage"]} if res.get("model_usage") else {}),
                           "infer_s": res["infer_s"], "state": state, "reason": reason,
                           "states": res.get("states") or [state],
                           "judge_protocol": ("link_p12a" if "link_choice" in res else "wallbrain_choice"
                                              if isinstance(res.get("wallbrain"), dict)
                                              else "json"),
                           "watcher_scheme": _judge_scheme or None,
                           # 复盘读数：本次判定对着哪条指令问的（纠偏 episode
                           # 中的目标指令本义就在这，不读 plan 反推）。
                           "instruction": res.get("target_instruction"),
                           "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                           "snap_ts": res.get("snap_ts"), "snap_md5": res.get("snap_md5"),
                           "snap_ts_source": res.get("snap_ts_source"),
                           "snap_frame_id": res.get("snap_frame_id"),
                           "camera_samples": res.get("camera_samples", {}),
                           "state_samples": res.get("state_samples", []),
                           "cancel_requested": res.get("cancel_requested"),
                           "cancel_accepted": res.get("cancel_accepted"),
                           "synthetic_origin": res.get("synthetic_origin"),
                           "future_error_type": res.get("future_error_type"),
                           "alignment_quality": res.get("alignment_quality"),
                           "observation_mode": res.get("observation_mode"),
                           "state_error": res.get("state_error"),
                           "snap_left_frame_id": res.get("snap_left_frame_id"),
                           "snap_right_frame_id": res.get("snap_right_frame_id"),
                           # INITIAL 参考帧也随判定行透传（真发出去才非空）——复盘的
                           # 「喂给模型的数据 = snap 三路 + initial 一帧 + prompt」齐了。
                           "initial_ts": res.get("initial_ts"),
                           "initial_md5": res.get("initial_md5"),
                           "initial_frame_id": res.get("initial_frame_id"),
                           "initial_camera_sample": res.get("initial_camera_sample"),
                           # PREVIOUS（上一判定帧）同理随判定行透传——复盘四证补齐：
                           # snap 三路 + prev 一帧 + initial 一帧 + prompt 模板。
                           "prev_ts": res.get("prev_ts"),
                           "prev_md5": res.get("prev_md5"),
                           "prev_frame_id": res.get("prev_frame_id"),
                           "prev_camera_sample": res.get("prev_camera_sample"),
                           "snap_left_ts_unix_ms": res.get("snap_left_ts_unix_ms") or 0,
                           "snap_right_ts_unix_ms": res.get("snap_right_ts_unix_ms") or 0}
            if home_trigger and state == "complete" and reason == core.home_judge.VOTE_NOTE:
                # 溯源：该行判定是经归位触发替换出来的（模型原始结论仍在
                # res/history 里可查），复盘/邮件一眼可辨。
                judge_event["source"] = core.home_judge.VOTE_SOURCE
                judge_event["judge"] = core.home_judge.VOTE_SOURCE
            if motion_trigger and state == "error" \
                    and reason == core.motion_judge.VOTE_NOTE:
                # 溯源：该行判定是经无运动规则替换出来的，复盘/邮件一眼可辨。
                judge_event["source"] = core.motion_judge.VOTE_SOURCE
                judge_event["judge"] = core.motion_judge.VOTE_SOURCE
            if res.get("action_match") is not None:
                judge_event["action_match"] = res.get("action_match")
            # 悬停「输出」：_judge_one 解析出的结构化 VLM 输出（目标定位/当前持物/
            # 目标外物品计数/直接落位证据）随判定行透传——加性 wire。按**值**过滤
            # （None/空串不写该键），不是按键存在性过滤；current_held_object 在
            # 解析层有 "uncertain" 默认（永非 None/""），所以正常判定行的 output
            # 几乎至少含一个键，老日志/前端仍须按「每个键都可选」渲染。判据
            # 复核（2026-09）曾只承诺"output 不进投票"——现已有一处明确的例
            # 外族：current_held_object 作为模型自报的结构化持物证据，参与两
            # 道否决门（释放门 complete 丢票、归位持物否决）——只作否决、从
            # 不压出终局；其余键仍只是复盘展示（reason 永不被解析回任务语义
            # 的约定不变）。
            output = {key: value for key, value in (
                ("named_objects_located", res.get("named_objects_located")),
                ("current_held_object", res.get("current_held_object")),
                ("outside_target_count", res.get("outside_target_count")),
                ("direct_placement_evidence",
                 res.get("direct_placement_evidence")),
            ) if value not in (None, "")}
            if output:
                judge_event["output"] = output
            # wallbrain_choice：四类概率、原始 logprob、十图时间清单与原始响应
            # 沿既有 watcher_judge 事件/回放出线；概率明确标为未校准。
            evidence_key = "link_choice" if "link_choice" in res else "wallbrain"
            wallbrain = res.get(evidence_key)
            if isinstance(wallbrain, dict):
                judge_event[evidence_key] = wallbrain
                for key in ("probabilities", "label_logprobs", "probability_scope"):
                    if key in wallbrain:
                        judge_event[key] = wallbrain[key]
            if res.get("step") is not None:  # 指令清单 run：判定归属的子步 id
                judge_event["step"] = res["step"]
            if self._correction_episode() is not None:
                judge_event["correction_episode"] = self._correction_episode()
            core.log(judge_event)
            # The operator takeover button is an authoritative physical event.
            # A VLM request may have been in flight when the button was pressed;
            # re-check the sentinel after the response is collected so that this
            # stale response cannot win the terminal-vote race and stop/finish
            # the run before the handoff becomes active.
            # ``in_takeover`` is the phase sampled before this request was
            # dispatched.  Only discard when the physical request arrived
            # during this in-flight call; requests collected while takeover
            # was already active are suppressed below (接管恒抑制，只留痕
            # 不表决)。
            takeover_arrived_inflight = False
            task_id_for_fence = getattr(self.args, "task_id", "")
            if (not in_takeover and isinstance(task_id_for_fence, str)
                    and task_id_for_fence):
                # Read the shared file directly here instead of calling the
                # overridable ``_takeover_active`` helper a second time.  Apart
                # from avoiding an extra filesystem stat in the hot path, this
                # keeps deterministic fixtures (which script that helper) from
                # consuming a second phase sample per judge response.
                takeover_arrived_inflight = os.path.exists(
                    f"/tmp/vla_takeover_{task_id_for_fence}")
            if takeover_arrived_inflight:
                core.log({"phase": "watcher_judge_discarded",
                     "seq": res.get("seq"),
                     "reason": "takeover_requested_while_inflight",
                     "state": state,
                     "instruction": res.get("target_instruction"),
                     "snap_ts": res.get("snap_ts"),
                     "snap_md5": res.get("snap_md5")})
                window.clear()
                voted_state = None
                continue
            # 接管期内模型票不出席（接管就是接管，接管期只认人工判断）：判定
            # 行照常落日志留痕（行上 judge=model 与人工行可区分），但不进滑窗/
            # 纠偏/子步推进/终局——接管画面是人的中间态，模型票没有表决权。
            if suppress_model_votes:
                continue
            # 释放门（2026-09 判定复核）：模型自己在同一次调用里说"目标还在夹爪里"，
            # 却又投 complete——对放置类子步这是自相矛盾的票，**不进滑窗**，只留痕。
            # 实测（146 个 run / 3046 条判定）：complete 票里有 17% 属于这一形态，
            # 典型是"香蕉在盘子上、夹爪就在旁边"被判成已完成、两秒后又改判 mistake，
            # 而机械真值显示夹爪那一刻还夹着香蕉（真释放要等 1.5 秒后的张开段）。
            # 判据用模型自己的结构化字段，不看散文，也不引入任何本体感受通道；
            # 非放置类子步（指令里没有放置动词）不受影响，行为逐字照旧。
            # 判定调用失败的轮不投票：它不是"进行中"，是"这次没判"。混进滑窗既
            # 稀释确认窗口，又让"网关超时"在日志里长得像正常 ongoing（实测容器
            # 3 秒超时对上远端网关：18 次里 14 次失败）。只留痕，不进窗。
            if res.get("judge_failed"):
                core.log({"phase": "watcher_judge_failed", "seq": res.get("seq"),
                          "error": res.get("judge_failed"),
                          "instruction": res.get("target_instruction"),
                          "snap_ts": res.get("snap_ts"),
                          "snap_md5": res.get("snap_md5"),
                          "note": "本轮判定调用失败，不计票"})
                self._note_judge_call(False)
                continue
            self._note_judge_call(True)
            self._track_named_objects(res)
            # 持物先验在丢票闸之前更新：被丢的票（释放门/缺席宽限）同样是"模型
            # 当时说过什么话"的证据——释放门丢的那票本身就是一次持物自报。
            self._track_held_prime(res)
            # 缺席宽限（2026-09 判定复核）：模型投 error 的理由是"目标在视图/历史/记忆里
            # 都没定位到"，但判据无法区分"不在场"与"此刻被挡/在容器里/出画"。
            # 如果**同一个模型**在最近 ABSENCE_GRACE_S 秒内还把它定位到过，那它就在场，
            # 只是暂时看不见——这张 error 票不进滑窗（只留痕）。历史回放：31 条模型
            # error 票里 28 条（90%）落在 30 秒宽限内，其中 10 条曾经直接停机。
            if state == "error" and self._absence_inside_grace(res):
                core.log({"phase": "watcher_judge_dropped", "seq": res.get("seq"),
                          "reason": "absent_but_located_recently",
                          "absence": (res.get("named_objects_located") or "")[:80],
                          "since_seen_s": round(self._absence_age(res), 1),
                          "instruction": res.get("target_instruction"),
                          "snap_ts": res.get("snap_ts"),
                          "snap_md5": res.get("snap_md5")})
                continue
            if state == "complete" and self._completion_release_missing(res):
                core.log({"phase": "watcher_judge_dropped", "seq": res.get("seq"),
                          "reason": "goal_reported_complete_while_target_held",
                          "held": self._held_text(res) or None,
                          "instruction": res.get("target_instruction"),
                          "snap_ts": res.get("snap_ts"),
                          "snap_md5": res.get("snap_md5")})
                continue
            # 持物先验闸（释放门同族）：先验说"模型不久前自报持物"，当前 complete
            # 票却报空/不确定 —— 先给一张「亲眼看见空爪」的票再来谈完成。
            if state == "complete" and self._prime_complete_blocked(res):
                prime = getattr(self, "_held_prime_seen", None) or {}
                core.log({"phase": "watcher_judge_dropped", "seq": res.get("seq"),
                          "reason": "goal_reported_complete_while_prime_held",
                          "held": self._held_text(res) or None,
                          "prime_held": prime.get("held"), "prime_seq": prime.get("seq"),
                          "instruction": res.get("target_instruction"),
                          "snap_ts": res.get("snap_ts"),
                          "snap_md5": res.get("snap_md5")})
                continue
            window.append(state)
            correction_active = self._correction_episode() is not None
            state_actions = self._state_actions(state)
            configured_terminal = state in self.task.stop_states or any(
                action in state_actions for action in ("end", "stop", "mail", "takeover"))
            if configured_terminal:
                count = window.count(state)
                if count >= need:
                    # Confirmed terminal verdict (vote reached the threshold).
                    # A correction has its own terminal vote. Its complete means
                    # only "the temporary detour is done": clear the single
                    # overlay and resume the original active step. Do not call
                    # _advance_step here, otherwise a successful correction would
                    # falsely complete (or stop) the parent task.
                    if (correction_active and state == "complete"
                            and "advance" in state_actions
                            and self.args.enforce_stop):
                        self._finish_correction(res, reason)
                        self._home_judge_confirmed(state)
                        # 纠偏结束回到父步 = 新归位周期（重新实测离带才作数）。
                        self._home_judge_reset_cycle()
                        window.clear()
                        voted_state = None
                        self._mistake_latched = False
                        continue
                    if state == "complete" and "advance" in state_actions and self.args.enforce_stop \
                            and getattr(self, "_plan", None) is not None \
                            and self._advance_step(res, reason):
                        # 新子步看的是全新证据：滑窗/影子锁存全部清零，mistake 的
                        # episode 状态在 _advance_step 内同步复位。归位判断同步
                        # 开新周期（run-65d49c13e56a：只消费不复位，出带窗口被
                        # 判定节拍漏看后消费锁焊死，新步进 home 区永不触发）。
                        self._home_judge_confirmed(state)
                        self._home_judge_reset_cycle()
                        window.clear()
                        voted_state = None
                        continue
                    if (state == "complete" and "advance" in state_actions
                            and self.args.enforce_stop
                            and ((getattr(self, "_plan", None) is not None
                                  and not core.instruction_plan.is_last_step(self._plan))
                                 or (getattr(self, "_plan", None) is None
                                     and getattr(self, "plan_file", None)))):
                        # A non-final step that could not be persisted is a
                        # transient plan/revision/I/O failure, never a terminal
                        # verdict.  Keep the watcher alive and let the next
                        # decision boundary retry against the refreshed plan.
                        core.log({"phase": "watcher_step_advance_pending",
                             "seq": res["seq"], "state": state,
                             "reason": reason,
                             "note": "非最后一步推进暂未提交，保持运行等待重试",
                             "judge": "model", "source": "model"})
                        window.clear()
                        voted_state = None
                        continue
                    # 失败转接管（--takeover-on-error）：确认 error 不自动停机——
                    # 只 touch 接管请求哨兵通知 server 按接管设定转人工接管（回放
                    # 开着先 replay 相位等回放操作），判定与 run 都继续。与影子
                    # 模式同款穿越锁存：同一次确认穿越只发一次接管请求；票数跌回
                    # 阈值以下自动重新武装（人把场景修好后判据改变的情形）。失败
                    # 原因持续存在时票数不会下跌——那条重新武装路走不通，靠
                    # judge_loop 顶部的接管交回沿检测重置（人交回模型 = 新开始）。
                    # complete 不受影响、照常终局。
                    # getattr 防御（与 _mistake_latched 同款）：裸测试 fixture
                    # 没有 takeover_request_file 属性。
                    divert_takeover = (
                        (state == "error" or "takeover" in state_actions) and self.args.enforce_stop
                        and ("takeover" in state_actions
                             or getattr(self.args, "takeover_on_error", False))
                        and getattr(self, "takeover_request_file", None) is not None)
                    if divert_takeover:
                        if voted_state != state:
                            voted_state = state
                            try:
                                self.takeover_request_file.touch()
                            # OSError 兜底：请求哨兵丢失最多表现为接管没来——
                            # 判定管线绝不能被哨兵 I/O 打断。
                            except OSError:
                                pass
                            core.log({"phase": "watcher_stop", "seq": res["seq"], "state": state,
                                 "count": count, "need": need, "window_n": window_n,
                                 "reason": reason, "enforced": False, "takeover": True,
                                 "instruction": res.get("target_instruction"),
                                 "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                                 "snap_ts": res.get("snap_ts"),
                                 "snap_md5": res.get("snap_md5")})
                        # 不停机、不进终局：本圈在 enforce 终局圈的同一位置收口
                        # （确认 error 的圈没有纠偏/mistake 车道要跑的事）；票数
                        # 跌出窗口的重武装发生在非确认圈（那些圈不走本分支）。
                        continue
                    verdict, verdict_reason = state, reason
                    self._home_judge_confirmed(state)
                    self._mail_enabled = "mail" in state_actions
                    should_end = "end" in state_actions or "stop" in state_actions
                    if self.args.enforce_stop and "stop" in state_actions:
                        # -> stop the VLA loop (soft). The fresh sentinel exits THIS
                        # collector on the next lap and the VLA at its next cycle
                        # boundary.
                        self._stop_dispatch.set()
                        self.stop_file.touch()
                        core.log({"phase": "watcher_stop", "seq": res["seq"], "state": state,
                             "count": count, "need": need, "window_n": window_n,
                             "reason": reason, "enforced": True,
                             "instruction": res.get("target_instruction"),
                             "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                             # F4: 决定停机的确认票同样带帧指纹——判定帧绑定
                             # 不该只在 watcher_judge 行上(实测旧行 snap_ts=None)。
                             "snap_ts": res.get("snap_ts"),
                             "snap_md5": res.get("snap_md5")})
                    elif should_end and voted_state != state:
                        self._stop_dispatch.set()
                        # JUDGE-ONLY (--no-enforce-stop): never touch the sentinel —
                        # judging continues and the run ends on the VLA's cycle budget.
                        # Log a verdict row only on the count's CROSSING lap (and again
                        # after it fell below `need` and re-crossed): the watch log's
                        # _watch_verdict tail and the UI both read these lines — the
                        # visible verdict tracks the latest confirmed judgment without
                        # one stop row per continued judge.
                        # （清单 run 的 complete 在影子模式下也不推进子步——影子 =
                        # 观察者，子步推进与纠偏注入一样属于物理影响。）
                        voted_state = state
                        core.log({"phase": "watcher_stop", "seq": res["seq"], "state": state,
                             "count": count, "need": need, "window_n": window_n,
                             "reason": reason, "enforced": False,
                             "instruction": res.get("target_instruction"),
                             "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                             "snap_ts": res.get("snap_ts"),
                             "snap_md5": res.get("snap_md5")})
                else:
                    # 终局候选但票数未满:补一判确认票,不要等下一个节奏点。冷却
                    # (= 一个节奏间隔)内只补一次,持续抖动时调用率至多 2x 常规。
                    boosted = False
                    now = time.time()
                    if now - self._last_boost >= self._judge_interval():
                        self._last_boost = now
                        self._boost_tick.set()
                        boosted = True
                    core.log({"phase": "watcher_candidate", "seq": res["seq"], "state": state,
                         "count": count, "need": need, "window_n": window_n,
                         "boost": boosted,
                         "instruction": res.get("target_instruction"),
                         "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                         # F4: 候选票看的也是这次判定的帧——回放时间轴直接命中
                         # 帧绑定,不再靠同 seq judge 行继承兜底(历史包才走继承)。
                         "snap_ts": res.get("snap_ts"), "snap_md5": res.get("snap_md5")})
            # MISTAKE 车道（§4.2）：做错但可纠正的事。占滑窗位、独立阈值投票，确认后
            # 触发可选纠错注入；绝不直接进入终局路径——唯一的例外是纠偏超限护栏，它
            # 把反复纠不回来的 mistake 升级为确认 error（走统一终局/邮件路径）。
            if state == "mistake":
                m_count = window.count("mistake")
                if m_count >= mistake_need:
                    previous_episode = self._correction_episode()
                    escalation = self._on_mistake_confirmed(res, reason)
                    if escalation is not None:
                        # 失败转接管：纠偏超限升级出的确认 error 与模型直判 error
                        # 同等待遇——不停机、改发接管请求。升级路滑窗里攒的是
                        # mistake 票（终局锁存 voted_state 会瞬间重新武装），故
                        # 用独立锁存：mistake 票跌回阈值以下自动重新武装。
                        if (self.args.enforce_stop
                                and getattr(self.args, "takeover_on_error", False)
                                and getattr(self, "takeover_request_file", None) is not None):
                            if not getattr(self, "_takeover_escalate_latched", False):
                                self._takeover_escalate_latched = True
                                try:
                                    self.takeover_request_file.touch()
                                except OSError:
                                    pass
                                core.log({"phase": "watcher_stop", "seq": res["seq"], "state": "error",
                                     "count": m_count, "need": mistake_need, "window_n": window_n,
                                     "reason": escalation, "enforced": False,
                                     "takeover": True,
                                     "escalated_from": "mistake",
                                     "instruction": res.get("target_instruction"),
                                     "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                                     "snap_ts": res.get("snap_ts"),
                                     "snap_md5": res.get("snap_md5")})
                            continue
                        verdict, verdict_reason = "error", escalation
                        if self.args.enforce_stop:
                            self._stop_dispatch.set()
                            self.stop_file.touch()
                            core.log({"phase": "watcher_stop", "seq": res["seq"], "state": "error",
                                 "count": m_count, "need": mistake_need, "window_n": window_n,
                                 "reason": escalation, "enforced": True,
                                 "escalated_from": "mistake",
                                 "instruction": res.get("target_instruction"),
                                 "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                                 "snap_ts": res.get("snap_ts"),
                                 "snap_md5": res.get("snap_md5")})
                        else:
                            core.log({"phase": "watcher_stop", "seq": res["seq"], "state": "error",
                                 "count": m_count, "need": mistake_need, "window_n": window_n,
                                 "reason": escalation, "enforced": False,
                                 "escalated_from": "mistake",
                                 "instruction": res.get("target_instruction"),
                                 "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                                 "snap_ts": res.get("snap_ts"),
                                 "snap_md5": res.get("snap_md5")})
                    elif self._correction_episode() != previous_episode:
                        # Switching from the parent instruction to a correction,
                        # or replacing a correction with a nested one, starts a
                        # fresh vote window. Old votes describe a different
                        # effective instruction and must not close the new one.
                        window.clear()
                        voted_state = None
                        self._mistake_latched = False
                        continue
                else:
                    core.log({"phase": "watcher_candidate", "seq": res["seq"], "state": "mistake",
                         "count": m_count, "need": mistake_need, "window_n": window_n,
                         "boost": False,
                         "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms")})
            # mistake 的穿越锁存复位（票数跌回阈值以下 → 下次再穿越再触发/再记录）。
            # getattr 防御：单元测试用裸 Watcher 跑本循环，没有新属性。
            if getattr(self, "_mistake_latched", False) and window.count("mistake") < mistake_need:
                self._mistake_latched = False
            # 失败转接管·升级路的锁存复位：mistake 票数跌回阈值以下 → 下次再升级
            # 再发一次接管请求（判据变了，那次失败是新的一次）。getattr 防御同上。
            if (getattr(self, "_takeover_escalate_latched", False)
                    and window.count("mistake") < mistake_need):
                self._takeover_escalate_latched = False
            # Correction ``ongoing`` remains ongoing. Only the correction's
            # confirmed complete branch above or this cycle/time failsafe clears
            # the overlay and returns to the original instruction.
            if verdict is None and getattr(self, "_episode", None) is not None:
                if self._episode_tick(res, state):
                    window.clear()
                    voted_state = None
                    self._mistake_latched = False
                    continue
            # re-arm 抑制期的临街计数：episode 收口后（含本判刚好完成收口的同一
            # lap）累计连判非 mistake；mistake 清零重攒。getattr 防御：单元测试用
            # 裸 Watcher 跑本循环，没有新属性。
            streak = getattr(self, "_rearm_streak", None)
            if streak is not None and getattr(self, "_episode", None) is None:
                if state == "mistake":
                    self._rearm_streak = 0
                elif streak + 1 >= self._rearm_guard_need():
                    self._rearm_streak = None  # 抑制期结束，重新武装
                else:
                    self._rearm_streak = streak + 1
            # Re-arm the shadow-mode latch once the latched state's count falls below
            # the threshold — the next re-cross logs a fresh watcher_stop row.
            if voted_state is not None and window.count(voted_state) < need:
                voted_state = None
        self._stop_dispatch.set()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)   # py>=3.9
        except TypeError:
            self._executor.shutdown(wait=False)
        self._finalize(verdict, verdict_reason)
