#!/usr/bin/env python3
'''采集生产者（CaptureMixin）：唯一的 motion 画面读口 + 目标首帧锁存。

从 watcher.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主类。单生产者两档速度（--capture-hz 快缓存 / ~1Hz 记忆缓冲），全部消费者读 _latest_snapshot；目标首帧（INITIAL）按 step×纠偏 episode 分键锁存。
'''

from watcher_registry import is_link_p12a
import hashlib
import time

from . import core

class CaptureMixin:
    '''画面采集与初始帧游标（原 watcher.py 683-850 段）。'''

    def _sample_gripper_state(self):
        """One gripper sample for the timeline: (ts, {arm: opening}).

        Reuses the lazy proto loader the host already binds (core._motion) so the
        watcher process still imports without grpc/proto deployed; it never raises,
        because a failed read simply leaves this second without a sample.
        """
        try:
            _, GetStateRequest = core._motion()
            resp = core.motion_client.call(
                "GetState", GetStateRequest(), 3.0,
                retry_once=True, address=self.args.robot_address)
            return (time.time(), {arm: float(getattr(getattr(resp, arm), "gripper", 0.0) or 0.0)
                                  for arm in ("left", "right")})
        except Exception as exc:
            # 静默失败是这次踩过的坑：绑定写错（AttributeError）被兜住以后表现为
            # "永远没有机械样本"，日志里一个错都不留。首次失败留一条痕，之后闭嘴。
            if not getattr(self, "_state_sample_warned", False):
                self._state_sample_warned = True
                core.log({"phase": "capture_state_error",
                          "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
            return None


    # 机械测量：判定要知道"这只手这段有没有松过手"——画面答不了这个问题。
    # 阈值与 Monitor 侧同源（monitor_frames.STATE_CLOSED/OPEN），措辞必须自带
    # 强弱分级：全程张开是硬否决（夹不住任何东西），全程闭合只是参考（可能
    # 窗口开始前就握着）。
    GRIPPER_CLOSED = 0.30
    GRIPPER_OPENED = 0.60
    GRIPPER_LABEL = ("机械测量（本体感受真值，可直接采信）：夹爪开合 0=闭合、1.89=全开；"
                     "这只手臂的关节运动与夹爪开合由本进程每秒实测，不是画面推断。")

    def _gripper_timeline(self):
        """Recent mechanical gripper facts for the judge prompt ("" when unknown)."""
        samples = list(getattr(self, "_state_samples", None) or [])
        if len(samples) < 2:
            return ""
        base = samples[0][0]
        window = samples[-1][0] - base
        lines = []
        for arm, label in (("left", "左臂"), ("right", "右臂")):
            values = [(round(t - base, 1), per[arm]) for t, per in samples if arm in per]
            if len(values) < 2:
                continue
            openings = [v for _t, v in values]
            transitions = []
            state = ("closed" if openings[0] < self.GRIPPER_CLOSED
                     else "open" if openings[0] > self.GRIPPER_OPENED else None)
            for t, value in values:
                if state == "closed" and value > self.GRIPPER_OPENED:
                    transitions.append("T+%.1fs 张开" % t)
                    state = "open"
                elif state == "open" and value < self.GRIPPER_CLOSED:
                    transitions.append("T+%.1fs 闭合" % t)
                    state = "closed"
            text = "%s夹爪开合 %.2f–%.2f" % (label, min(openings), max(openings))
            if transitions:
                text += "；近 %.0f 秒内的开合变化：%s" % (window, "、".join(transitions))
            elif state == "open":
                text += "；近 %.0f 秒内**一次都没有闭合过**（一直张开 ⇒ 这段不可能夹住任何东西）" % window
            elif state == "closed":
                text += ("；近 %.0f 秒内没有开合变化（一直闭合——可能在本段开始前就已经握着"
                         "东西，不能据此断定没有抓取）" % window)
            else:
                text += "；近 %.0f 秒内没有跨过开合阈值" % window
            lines.append(text)
        if not lines:
            return ""
        return (self.GRIPPER_LABEL + "\n  " + "\n  ".join(lines) +
                "\n  （本判定所用的机械样本最新一条在 %.1f 秒前）"
                % max(0.0, time.time() - samples[-1][0]))

    def capture_loop(self):
        """Single producer, two speeds. The motion service is touched ONLY here
        (--capture-hz, default 30 Hz = the MEASURED source camera rate 30.0 fps):
        every consumer (judge dispatch, step latch, confirm re-judge) reads
        _latest_snapshot — worst-case frame age 0.033 s, mean ~0.017 s, vs ~0.6 s
        with the old 1 Hz single-speed loop (two unsynchronized 1 Hz clocks
        averaged half a period of staleness). The mid-term BUFFER is downsampled
        back to ~1 Hz at append time — its "last 10 frames ≈ 10 s" sampling
        semantics must not accelerate.

        2026-09 现场归因：默认曾是 10 Hz，注释写「matches the measured source
        camera rate (~10 fps)」——那个「~10fps」是**观测 TTL 封顶时代的陈旧读数**
        （TTL 100ms 把有效取帧压到 ≤10Hz，compose 注释实测 8.8fps），相机源实测
        30.0 fps（docs/BINDINGS_MIGRATION.md 的 inbound msg/s front=29.7）。10Hz
        采集让判定帧最坏陈旧 0.1s，而录制是 30fps——「判定帧与录制帧对齐」在源头
        就差 3 帧。30Hz 采集把最坏陈旧压到 0.033s，判定行的 snap_ts 因此更容易在
        state.json.samples[] 里精确命中（exact_ts 档）。"""
        stagnant = 0
        last_identity = None
        last_buffered = 0.0
        period = self._capture_period()
        while not self.stop_file.exists():
            try:
                snap = core.grab_snapshot(self.args.robot_address)
                # Shared source identities advance even when a static scene has
                # identical pixels. Re-reading one fresh cache entry is normal;
                # only the observation service decides whether it has expired.
                cur_md5 = hashlib.md5(snap.get("front", "").encode("ascii")).hexdigest()
                managed = "camera_samples" in snap
                identity = ("source", tuple(sorted(
                    (name, meta.get("frame_id")) for name, meta in snap["camera_samples"].items()))
                    if managed else ("pixels", cur_md5))
                if identity == last_identity:
                    stagnant += 1
                    if stagnant >= 10:
                        core.log({"phase": "capture_repeated_sample" if managed else "capture_stagnant",
                                  "frames": stagnant, "md5": cur_md5[:8],
                                  "frame_id": snap.get("front_frame_id")})
                        stagnant = 0
                else:
                    stagnant = 0
                last_identity = identity
                now = time.time()
                downsample_due = now - last_buffered >= 0.99
                with self.buf_lock:
                    if downsample_due:
                        self.buffer.append(snap)  # ~1 Hz feed for the memory lanes
                        last_buffered = now
                        # 夹爪时间线取样（与记忆缓冲同档、同锁）：判定要知道"这只手
                        # 这段有没有松过"，画面答不了。读失败只是这次没样本。
                        if "state_samples" in snap:
                            state = snap.get("state")
                            sample = (snap["state_ts_unix_ms"] / 1000, {arm: state[arm]["gripper"]
                                      for arm in ("left", "right")}) if state else None
                        else:
                            sample = self._sample_gripper_state()
                        if sample is not None:
                            self._state_samples.append(sample)
                    self._latest_snapshot = snap  # fast cache for every consumer
                    # wallbrain_choice：同一份共享 snapshot 另存短历史，供十图
                    # 选择取 t-3/t-1.5；不新增任何相机/观测读取。
                    if self._wallbrain_mode() or is_link_p12a(self.args):
                        self._record_wallbrain_frame(snap)
                    # 整条 run 的第一帧（judge_initial_frame=task 用）：只锁一次，
                    # 之后任何子步推进/纠偏都不动它——这正是它与 instruction 档的
                    # 唯一区别（后者随子步边界重锁）。
                    if getattr(self, "_task_start_snapshot", None) is None:
                        self._task_start_snapshot = snap
                    # Latch exactly the first physical frame observed after a
                    # target transition.  Do not use the latest frame at the
                    # confirmation moment: that is usually the *end* of the
                    # previous instruction and was the source of identical
                    # INITIAL/CURRENT screenshots in replay.
                    pending = getattr(self, "_initial_capture_pending", None)
                    # Bare/legacy fixtures predate target-scoped state; retain
                    # their original first-frame behavior without affecting real
                    # runs (which always initialize a pending target key).
                    if pending is None and not hasattr(self, "_initial_active_key") \
                            and self._initial_snapshot is None:
                        self._initial_snapshot = snap
                    if pending is not None and pending not in getattr(self, "_initial_by_target", {}):
                        self._initial_by_target[pending] = snap
                        if pending == getattr(self, "_initial_active_key", None):
                            self._initial_snapshot = snap
                        self._initial_capture_pending = None
            except Exception as exc:
                core.log({"phase": "capture_error", "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
            time.sleep(period)

    def _capture_period(self):
        """Fast-cache refresh period. Default 30 Hz: worst-case staleness 0.033 s,
        mean ~0.017 s — matches the MEASURED source camera rate (30.0 fps; the old
        "~10 fps" reading came from the observation-TTL era, not the camera). The
        old 1 Hz cache cost ~0.5 s = ~12% of judge E2E latency (measured snap-age
        0.62 s on run-d90a543a3eb5). grab_snapshot is a local gRPC read of the
        motion server's camera cache (~3-6 ms), so 30 single-producer reads/s are
        cheap; ALL consumers (judge dispatch, mid-term buffer, step latch) read
        this cache instead of calling the vendor service direct."""
        return 1.0 / max(min(self.args.capture_hz, 30.0), 0.2)

    def _latest(self):
        with self.buf_lock:
            return self._latest_snapshot

    def _initial_frame_mode(self):
        """判定首帧档位：off | instruction | task。

        args.judge_initial_frame 归一后是字符串；直接构造 Watcher 的旧测试/调用方
        可能仍给布尔（True = instruction），这里一并兜住——档位判断散落成
        「真值判断」正是旧 --no-judge-initial-frame 时代的坑。
        """
        raw = getattr(self.args, "judge_initial_frame", None)
        if raw is None:
            # 没有该参数 = 裸 fixture / 极老调用方：不带首帧（旧的
            # getattr(..., False) 语义），也让这类最小构造不必准备 buf_lock。
            return "off"
        if isinstance(raw, bool):
            return "instruction" if raw else "off"
        text = str(raw).strip().lower()
        if text in ("off", "instruction", "task"):
            return text
        return "instruction" if text else "off"

    def _task_start_frame(self):
        """整条 run 的第一帧（task 档）。未锁到（极早期）时回落当前目标首帧。"""
        with self.buf_lock:
            snap = getattr(self, "_task_start_snapshot", None)
        return snap if snap is not None else self._initial()

    def _initial(self):
        """Return the initial frame for the currently effective target.

        Base-step frames are retained while a correction is active, so clearing
        the correction naturally restores the original instruction's start frame.
        """
        with self.buf_lock:
            key = getattr(self, "_initial_active_key", None)
            by_target = getattr(self, "_initial_by_target", {})
            if key is not None and key in by_target:
                return by_target[key]
            return getattr(self, "_initial_snapshot", None)

    def _initial_for_target(self, step, correction_episode=None):
        """Read a target-specific initial frame without consulting live plan state."""
        key = self._target_key(step, correction_episode)
        with self.buf_lock:
            by_target = getattr(self, "_initial_by_target", {})
            return by_target.get(key)

    @staticmethod
    def _target_key(step, correction_episode):
        """Stable identity for an effective Link target.

        ``None`` step denotes single-instruction mode.  Episode is intentionally
        part of the key: replacing a correction in the same step starts a new
        target and therefore a new initial frame.
        """
        return (step, correction_episode)

    def _set_initial_target(self, step, correction_episode=None, *, capture=True):
        """Switch the initial-frame cursor at an instruction boundary.

        ``capture=True`` arms the producer to latch the next successful camera
        snapshot.  Restoring a base instruction uses ``capture=False`` when its
        original frame is already known; if it is missing (e.g. correction fired
        before the first camera frame) the method arms a one-shot capture.
        """
        key = self._target_key(step, correction_episode)
        with self.buf_lock:
            by_target = getattr(self, "_initial_by_target", None)
            if by_target is None:
                by_target = self._initial_by_target = {}
            self._initial_active_key = key
            known = key in by_target
            self._initial_snapshot = by_target.get(key)
            if capture or not known:
                self._initial_capture_pending = key
            elif getattr(self, "_initial_capture_pending", None) == key:
                self._initial_capture_pending = None

    def _set_initial_for_plan(self, plan, *, capture=True):
        """Move the initial cursor to the plan's effective target."""
        if plan is None:
            self._set_initial_target(None, None, capture=capture)
            return
        corr = plan.get("correction")
        episode = corr.get("episode") if isinstance(corr, dict) else None
        self._set_initial_target(plan.get("active"), episode, capture=capture)

    def _last_fronts(self, n):
        with self.buf_lock:
            snaps = list(self.buffer)[-n:]
        return [s["front"] for s in snaps]

    def _last_snapshots(self, n):
        with self.buf_lock:
            return list(self.buffer)[-n:]

    def _pause_active(self) -> bool:
        """判定派发/汇总节奏的暂停门：pause 哨兵（server 拥有——/pause、/resume、
        弹窗、接管交接）或人工辅助 hold 哨兵（先停再输理由 / 纠偏等待期）任一
        存在即暂停；capture 照常滚动。悬停语义统一到 hold 后，assist 不再触碰
        pause 哨兵，本门同时读两者：纠偏等待期 VLM 判定调用继续被暂停（不烧钱），
        server 的 /pause 也照旧暂停判定。每个暂停片段只打一次 watcher_paused/
        watcher_resumed（先注意到的循环打点）。"""
        # getattr 防御：单元测试的裸 Watcher（不跑 __init__）没有这些属性。
        pause_file = getattr(self, "pause_file", None)
        hold_file = getattr(self, "hold_file", None)
        paused = ((pause_file is not None and pause_file.exists())
                  or (hold_file is not None and hold_file.exists()))
        if paused != getattr(self, "_pause_logged", False):
            self._pause_logged = paused
            core.log({"phase": "watcher_paused" if paused else "watcher_resumed"})
        return paused

    def _thinking(self, lane):
        """Effective thinking switch for the judge lane: an explicitly-set
        --thinking-judge wins, unset (None) inherits the master --thinking. The
        task-definition force-on (judge_thinking) is ORed by the caller. 进程内
        mid/long 车道已退役（2026-10）：思考轴只剩 judge（Monitor 思考自成一体）。"""
        flag = self.args.thinking_judge
        return self.args.thinking if flag is None else flag
