#!/usr/bin/env python3
'''定速生产者（DispatchMixin）：每个节奏点派发一次判定。

从 watcher.py（2026-09 拆分）平移。并发上限内调用重合，满了 shed（只记日志绝不排队）；候选票出现时收集侧 boost 立刻补一判，让确认票骑最新帧。派发时快照有效目标，在飞调用不会被后续纠偏/子步推进改写。
'''

import os
import time

from watcher_registry import is_link_p12a

from . import core

class DispatchMixin:
    '''判定派发循环与节拍等待（原 watcher.py 2287-2413 段）。'''

    def _observation_identity(self, snapshot):
        """A frame cohort identity, not a perceptual-content hash.

        Pixel-identical fresh frames are distinct observations; different
        pixels attached to the same observation do not earn another vote.
        Legacy dictionary-only captures use identity of their cache object.
        """
        imported = getattr(self, "_last_judge_observation_identity", None)
        observation_id = snapshot.get("observation_id")
        if observation_id:
            return ("observation", str(observation_id))
        frames = []
        for short, stream in (("front", "camera_front"), ("left", "camera_left"),
                              ("right", "camera_right")):
            frame = (snapshot.get("camera_samples", {}) or {}).get(stream) or {}
            identity = (snapshot.get(short + "_frame_id") or frame.get("frame_id")
                        or snapshot.get(short + "_ts_unix_ms"))
            frames.append(identity)
        if any(frames):
            return tuple(frames)
        # Unknown frame identity cannot be used repeatedly as another event.
        return ("snapshot_object", id(snapshot))

    def _observation_freshness(self, snapshot, previous_identity=None):
        """Reject duplicate/retrograde observations without stopping the robot."""
        identity = self._observation_identity(snapshot)
        if identity == previous_identity:
            return identity, "duplicate_observation"
        samples = [(s.get("timestamp_unix_ms", 0) / 1000.0)
                   for s in (snapshot.get("camera_samples", {}) or {}).values()
                   if isinstance(s, dict) and isinstance(s.get("timestamp_unix_ms"), (int, float))
                   and not isinstance(s.get("timestamp_unix_ms"), bool)
                   and s["timestamp_unix_ms"] > 0]
        if samples and min(samples) <= 0:
            return identity, "invalid_camera_timestamp"
        current_ts = snapshot.get("ts")
        if isinstance(current_ts, (int, float)) and not isinstance(current_ts, bool):
            previous_ts = getattr(self, "_last_judge_snapshot_ts", None)
            if isinstance(previous_ts, (int, float)) and current_ts < previous_ts:
                return identity, "retrograde_observation"
        return identity, None

    def _dispatch_loop(self):
        """Producer: fires a judge request at a FIXED cadence, with up to
        judge_concurrency calls in flight — they OVERLAP, so the fixed send rate holds
        even when one call takes longer than the interval. Each submission takes the
        next send seq; the collector records results strictly in seq order. When the
        in-flight cap is hit the tick is SHED (logged), never queued — bounds load on
        the VLM and bounds memory. A collector BOOST (terminal candidate seen,
        cooldown per cadence) wakes the sleep early for one immediate extra judge:
        the confirming vote then rides a fresh frame instead of waiting out the
        interval."""
        interval = self._judge_interval()
        # The first captured frame is valid evidence.  Do not insert a fixed
        # startup hole before the first judge; use the interruptible sleeper so
        # an explicit legacy delay still cannot make stop/pause sluggish.
        start_delay = max(0.0, float(self.args.start_delay_s))
        if start_delay:
            sleeper = getattr(self, "_sleep_or_stop", None)
            if sleeper is not None:
                if sleeper(start_delay):
                    self._stop_dispatch.set()
                    return
            else:  # lightweight test fixtures from the pre-sentinel contract
                time.sleep(start_delay)
        while not self.stop_file.exists() and not self._stop_dispatch.is_set():
            # Runtime edits are observed at tick boundaries.  In-flight calls
            # retain their original request; the next submission uses the new
            # endpoint/model/cadence and state policy.
            self._refresh_runtime_overrides()
            interval = self._judge_interval()
            if self._pause_active() or self._takeover_judging_suppressed():
                # Paused（或接管抑制）: no new judge dispatches (seq is NOT consumed).
                # In-flight calls still land and get collected — the collector
                # idles once they drain（接管抑制时收集侧同样只留痕不投票）。
                if self._sleep_or_stop(0.5):
                    break
                continue
            with self._inflight_lock:
                full = len(self._inflight) >= self.args.judge_concurrency
            if full:
                core.log({"phase": "judge_shed", "reason": "concurrency_cap",
                     "cap": self.args.judge_concurrency})
            else:
                # Reads the fast capture cache (--capture-hz, default 30 Hz) —
                # worst-case frame age 0.033 s; the single producer in capture_loop
                # is the only caller of the motion service.
                snap = self._latest()
                if snap is None:
                    core.log({"phase": "judge_shed", "reason": "no_snapshot"})
                    # Capture starts beside dispatch.  A transient empty cache
                    # must wait for the first frame, not consume a full judge
                    # cadence and recreate a multi-second blank at the head of
                    # the replay timeline.
                    if self._sleep_or_stop(0.05):
                        break
                    continue
                elif (snapshot_identity := self._observation_freshness(
                        snap, getattr(self, "_last_judge_observation_identity", None)))[1]:
                    reason = snapshot_identity[1]
                    core.log({"phase": "judge_shed", "reason": reason,
                              "observation_identity": snapshot_identity[0],
                              "note": "same physical evidence never earns a new verdict"})
                else:
                    # 上一判定帧（2026-09-19 Link 近史梯度）：上一次派发用的快照随本次
                    # 一并交给 _judge_one（只取前摄一路），首判（尚无上一次）为 None。
                    # 锁存放派发循环里——它是唯一派发点（boost 只是提前唤醒本循环，
                    # 确认票的重判也走这条路），单生产者无竞态；在飞 worker 各持入参
                    # 拷贝，本行覆盖 _prev_judge_snap 不会改写它们已拿到的画面。
                    prev_snapshot = getattr(self, "_prev_judge_snap", None)
                    self._prev_judge_snap = snap
                    snapshot_identity = self._observation_identity(snap)
                    self._last_judge_observation_identity = snapshot_identity
                    self._last_judge_snapshot_ts = snap.get("ts")
                    with self._inflight_lock:
                        self._next_seq += 1
                        seq = self._next_seq
                    # Sampled AT the fire tick (right before submit): what the user set
                    # the cadence for. Dispatched wall-clock, not collect wall-clock.
                    triggered_at = time.time()
                    target_plan = self._plan_view()
                    if target_plan is not None:
                        target_instruction = core.instruction_plan.effective_judged_instruction(
                            target_plan, self.args.instruction)
                        target_corr = target_plan.get("correction")
                        target_correction_episode = (
                            target_corr.get("episode")
                            if isinstance(target_corr, dict) else None)
                    else:
                        target_instruction = getattr(self.args, "instruction", "")
                        target_correction_episode = None
                    # Snapshot the INITIAL at the same fire tick as the CURRENT
                    # frame.  A slow/in-flight worker must not later read a newer
                    # instruction's initial frame.  档位决定给哪一帧：
                    #   instruction — 本目标的（子步/纠偏）开始帧；
                    #   task        — 整条 run 的第一帧（永不变）；
                    #   off         — 不带。
                    initial_mode = self._initial_frame_mode()
                    if initial_mode == "task":
                        initial_snapshot = self._task_start_frame()
                    elif initial_mode == "instruction":
                        initial_snapshot = self._initial_for_target(
                            target_plan.get("active") if target_plan is not None else None,
                            target_correction_episode)
                    else:
                        initial_snapshot = None
                    target_step = target_plan.get("active") if target_plan is not None else None
                    judge_snap = snap
                    if is_link_p12a(self.args):
                        judge_snap = self._link_dispatch_snapshot(
                            seq, snap, initial_snapshot,
                            (target_step, target_correction_episode, target_instruction))
                    fut = self._executor.submit(
                        self._judge_one, seq, judge_snap, triggered_at,
                        target_instruction, target_correction_episode,
                        initial_snapshot,
                        target_step, prev_snapshot)
                    # Preserve target identity even if the future raises before
                    # producing a normal result; the collector then applies the
                    # same stale-target filter to the synthetic ongoing result.
                    try:
                        fut._watcher_target_instruction = target_instruction
                        fut._watcher_correction_episode = target_correction_episode
                        # Diagnostic-only snapshot metadata for the collector's
                        # synthetic inflight/timeout result.  Deliberately keep
                        # only identifiers/timestamps; never retain base64 pixels.
                        try:
                            fut._watcher_triggered_at = int(triggered_at * 1000)
                        except (TypeError, ValueError, OverflowError):
                            fut._watcher_triggered_at = None
                        camera_samples = {}
                        for name, sample in (snap.get("camera_samples") or {}).items():
                            if not isinstance(sample, dict):
                                continue
                            camera_samples[name] = {
                                key: sample.get(key) for key in
                                ("frame_id", "timestamp_unix_ms", "timestamp_unix_ns",
                                 "timestamp_source", "clock_id", "instance", "capability")
                                if key in sample
                            }
                        fut._watcher_snapshot_meta = {
                            "snap_ts": snap.get("ts"),
                            "snap_ts_source": snap.get("ts_source"),
                            "snap_frame_id": snap.get("front_frame_id"),
                            "snap_left_frame_id": snap.get("left_frame_id"),
                            "snap_right_frame_id": snap.get("right_frame_id"),
                            "snap_left_ts_unix_ms": snap.get("left_ts_unix_ms") or 0,
                            "snap_right_ts_unix_ms": snap.get("right_ts_unix_ms") or 0,
                            "camera_samples": camera_samples,
                            "state_samples": snap.get("state_samples") or [],
                            "alignment_quality": snap.get("alignment_quality"),
                            "observation_mode": snap.get("observation_mode"),
                            "state_error": snap.get("state_error"),
                        }
                    except Exception:
                        pass
                    with self._inflight_lock:
                        self._inflight[seq] = fut
            if self._wait_tick(interval):
                break
        self._stop_dispatch.set()

    def _wait_tick(self, interval):
        """Sleep one cadence tick, waking EARLY on a collector boost (a terminal
        CANDIDATE landed — the confirming vote should ride the next fresh frame NOW,
        not one full cadence later; saves up to judge_interval_s per confirmation).
        Returns True when dispatch should stop (sentinel seen / dispatch cancelled)."""
        self._boost_tick.clear()
        end = time.time() + interval
        while time.time() < end:
            if self.stop_file.exists() or self._stop_dispatch.is_set():
                return True
            if self._boost_tick.wait(timeout=min(0.5, max(0.0, end - time.time()))):
                return False  # boosted: fall through and fire this tick immediately
        return False

    def _collect_timeout_s(self):
        """单票 judge 收集的超时上限 = judge_timeout×2+5s（覆盖一次完整 VLM 调用
        加一次透明重试的窗口）。裸测试 fixture 的 Mock/Namespace args 取不到数值
        时退回 65s（= 默认 judge_timeout 30 套同一公式）。"""
        try:
            return float(self.args.judge_timeout) * 2 + 5
        except (AttributeError, TypeError, ValueError):
            return 65.0

    def _read_assist_cached(self, path):
        """judge_loop 每圈（50ms 轮询）都读一次人工辅助哨兵 JSON——无缓存时约
        20 次读盘/秒，而绝大多数圈文件根本没变。mtime 短路：写方（server）对
        assist 文件是原子替换写，mtime（ns 级 st_mtime_ns）不变即内容未变，直接
        复用上次解析结果；mtime 变化（含文件消失，记为 None——「不存在」是最
        常见的稳态，同样可缓存）才真正读盘解析。缓存按 path 为键挂在 watcher
        实例上：读取入口带 path 参数，同一实例可能先后读不同 assist 文件（测试
        夹具/多 run 复用），单槽缓存会串味。getattr 兜底：裸测试 fixture 不跑
        __init__，没有该属性。"""
        try:
            mtime = os.stat(path).st_mtime_ns
        except (OSError, TypeError):
            # OSError = 文件尚不存在；TypeError = Mock args 的 path 不是字符串。
            mtime = None
        cache = getattr(self, "_assist_cache", None)
        if cache is None:
            cache = self._assist_cache = {}
        hit = cache.get(path)
        if hit is not None and hit[0] == mtime:
            return hit[1]
        data = core._read_human_assist(path)
        cache[path] = (mtime, data)
        return data
