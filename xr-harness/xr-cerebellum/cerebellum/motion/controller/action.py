#!/usr/bin/env python3
"""ActionController 本体：按 MRO 组合租约/回放/动作三条车道。

从 motion/controller.py（2026-09 拆分）平移：类名、方法名、方法体与类属性逐字不变，只是实现分到同级 mixin；对外仍只认 from controller import ActionController。
"""

from motion_math import _clip  # noqa: F401  ActionController 自身用到
from .obs_adapter import _ReplayObsAdapter  # noqa: F401  __init__ 里构造回放视图
from .action_mixin import ActionMixin
from .core import *  # noqa: F401,F403
from .replay_mixin import ReplayMixin
from .runtime_mixin import RuntimeMixin
from .rtc_mixin import RtcMixin

class ActionController(RtcMixin, ActionMixin, ReplayMixin, RuntimeMixin):
    """版本见 version 属性（原 controller.py 337-2830 段）。"""

    # 2026-09-10 补回：拆分时漏搬的类属性（原 controller.py 410 行逐字复制）。
    # motion/server.py 的 Health/Status 读 controller.version，缺了就是启动即
    # AttributeError——测试不覆盖这条读路，只有真跑起来才暴露。
    version = "0.7.1"

    def __init__(self, backend: RobotBackend, config: SafetyConfig):
        self.backend = backend
        self.config = config
        self._logger = JsonlActionLogger(config.log_path)
        # Measured-pose sampler for chunk execution diagnostics. Off the
        # control path by construction: the vendor backend serves get_state()
        # from its refresher-thread cache, so sampling never touches the
        # 160 Hz command cadence. Covers each chunk plus a trailing tail so
        # the post-stream servo convergence is captured too.
        self._pose_track_enabled = os.environ.get(
            "CEREBELLUM_MOTION_POSE_TRACK_ENABLED", "1"
        ).strip().lower() not in ("0", "false", "no")
        pose_track_hz = float(
            os.environ.get("CEREBELLUM_MOTION_POSE_TRACK_HZ", "10")
        )
        self._pose_track_period_s = 1.0 / max(1.0, min(pose_track_hz, 50.0))
        self._pose_track_tail_s = max(
            0.0,
            float(os.environ.get("CEREBELLUM_MOTION_POSE_TRACK_TAIL_S", "2.0")),
        )
        self._pose_logger = JsonlActionLogger(
            os.environ.get(
                "CEREBELLUM_MOTION_POSE_TRACK_PATH",
                "/tmp/robocontrol_pose_track.jsonl",
            )
            if self._pose_track_enabled
            else ""
        )
        self._action_lock = threading.Lock()
        self._rtc_lock = threading.RLock()
        self._rtc_session = None
        self._rtc_close_lock = threading.Lock()
        self._rtc_closed_sessions = set()
        self._rtc_cancelled_sessions = {}
        # 归零让路（2026-09-11 用户定调）：关节归零在飞时来了新任务要「直接开始」
        # ——既不能等归零走完（~2.5s 的 288 步行程），更不能把新任务的第一个
        # chunk 拒成 busy。新动作先置位 _home_preempt，return_home 在下一步跳出
        # 循环（保持当前位姿、立刻释放动作锁），随后新动作毫秒级拿到锁。
        self._home_preempt = threading.Event()
        self._home_active = False
        self._state_lock = threading.Lock()
        self._replay_control_lock = threading.RLock()
        self._replay_control: dict | None = None
        # 观测 TTL 缓存（观察者扇出合并）：多个消费方（VLA 环、watcher judge、
        # 记忆 lane、Guard 桥、UI /obs）线性到达时，后端摄像通道本来是把每路
        # GetObs 串行现抓（front→左腕→右腕→深度 ≈ 570ms/次），N 路并发就 N 倍
        # 轮转。TTL 内命中直接复用同一批次帧——staleness 上界就是 TTL，实测
        # 3 消费者场景下每路 1.6s → ≤ TTL + grpc 传输。CEREBELLUM_MOTION_OBS_CACHE_TTL_MS
        # = 0 可完全关闭（恢复逐拍现抓）。
        ttl_ms = float(os.environ.get("CEREBELLUM_MOTION_OBS_CACHE_TTL_MS", "100"))
        self._obs_cache_ttl_s = max(0.0, ttl_ms / 1000.0)
        self._obs_cache: dict[str, tuple[float, object]] = {}
        # 每键一把锁，而不是所有键共用一把（2026-09-12「录制视频冻结」归因）。
        # 旧实现所有键共用 _obs_cache_mutex 且**持锁跨 producer 调用**：一次
        # 深度全量 GetObs 的厂商轮询（front→左腕→右腕→深度 ≈ 570ms）就把同进程
        # 的回放采样线程按在锁上等一整轮，30Hz 节拍整段丢拍——录下来的 mp4 只能
        # 拿上一帧重复补槽。实测 run-aba6fb1a280b：137.6s 录制里 57 段 >66ms
        # 空洞、合计 11.7s 冻结、最长 1005ms；同期 camera-hub 入流 29.7/30.0/30.0Hz、
        # waits=0（源没丢帧，是采样线程被锁停）。拆键后 rgb（只有回放采样用）
        # 不再排在 obs_full/obs_rgb 的慢轮后面；同键内仍保持「TTL 内一次抓取、
        # 多消费方复用同一批」。
        self._obs_cache_mutex = threading.Lock()  # 只保护「键 → 锁」映射本身
        self._obs_cache_locks: dict[str, threading.Lock] = {}
        self._busy = False
        self._stop_sequence = 0
        self._stop_pending = 0
        self._last_stop_reason = ""
        self._closed = False
        # 手眼自动标定（F9）：同一时刻至多一次；线程模型 = HandEyeCalibrationRun
        # daemon + stop event，status 查询不写状态，safe_stop 级联 cancel。
        self._hand_eye: HandEyeCalibrationRun | None = None
        self._hand_eye_lock = threading.Lock()
        self._cache: OrderedDict[str, dict] = OrderedDict()
        self._backend_control_active = False
        initial = self.backend.get_state()
        self._logger.write(
            "service_started",
            backend=self.backend.name,
            initial_state=_robot_state_dict(initial),
        )
        self.replay = ReplayStore(
            # 采样器与观察者消费方合并同一批帧：此前 ReplayStore 直连 backend，
            # 采样周期与 GetObs 消费方各自独立打相机通道（hub 现抓数翻倍）；
            # 经 _ReplayObsAdapter 改走 _obs_cached TTL 批帧后，TTL 窗口内 VLA 环 /
            # watcher / WebUI / 采样器共享一次 hub 快照（超窗自然刷新）。
            # get_state 必须保持原版 RobotState（状态对象），不套 StateSnapshot。
            _ReplayObsAdapter(self),
            root=config.replay_root,
            window_s=config.replay_window_s,
            sample_hz=config.replay_sample_hz,
            max_disk_mb=config.replay_max_disk_mb,
            idle_close_s=config.replay_idle_close_s,
            logger=self._logger.write,
        )
        self.trajectory = CommandTrajectory(
            max_points=config.replay_max_trajectory_points,
            logger=self._logger.write,
        )
        # 录制线生效配置一次性落日志（2026-09 现场归因）：观测 TTL 与采样节拍
        # 是「录下来多少帧」的两个直接输入，而它们的**代码默认与部署值长期
        # 不一致**（TTL 100 vs 10、sample_hz 5 vs 平台下发的 60）。不打印就只能
        # 靠翻部署脚本 + 读代码默认值去猜——现场那台到底按哪个数录的，日志里
        # 必须一眼可见。sample_hz 的实际生效值由平台 StartReplay 决定，这里报
        # 的是 motion 自身的配置缺省（平台下发会覆盖）。
        print(
            f"[recording] motion 录制线生效配置: "
            f"obs_cache_ttl_ms={self._obs_cache_ttl_s * 1000.0:g} "
            f"(CEREBELLUM_MOTION_OBS_CACHE_TTL_MS, 代码默认 100 / provision 默认 10) "
            f"| replay_sample_hz_default={config.replay_sample_hz:g} "
            f"(CEREBELLUM_REPLAY_SAMPLE_HZ 由平台下发覆盖) "
            f"| replay_window_s={config.replay_window_s:g} "
            f"| replay_root={config.replay_root}",
            flush=True)
        # Vendor teleoperation publishes the master-arm stream directly from
        # the backend.  Register a non-blocking recorder so those accepted
        # dual-arm frames become the continuation of the same task timeline;
        # backends without teleop support (including the mock) simply omit it.
        trajectory_recorder = getattr(backend, "set_trajectory_recorder", None)
        if callable(trajectory_recorder):
            trajectory_recorder(self._record_teleop_point)
        if config.replay_autostart:
            self.replay.start()

    def _record_teleop_point(
        self,
        *,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
        left_gripper: float,
        right_gripper: float,
        source_chunk: str = "teleop",
        source_step: int = 0,
        control_dt_s: float = 0.0,
    ) -> None:
        """Append one successfully published master-arm teleop frame.

        Recording is diagnostic state and must never interrupt the physical
        teleop stream if the trajectory reaches its configured bound or a
        malformed vendor frame arrives.
        """
        try:
            self.trajectory.append(
                left_pose=left_pose,
                right_pose=right_pose,
                left_gripper=left_gripper,
                right_gripper=right_gripper,
                source_chunk=source_chunk,
                source_step=source_step,
                control_dt_s=control_dt_s,
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.write(
                "teleop_trajectory_append_failed",
                source_chunk=source_chunk,
                source_step=source_step,
                error=f"{type(exc).__name__}: {exc}",
            )

    def acquire_lease(self, client_id: str, ttl_ms: int) -> dict:
        client_id = client_id.strip()
        if not client_id or len(client_id) > 128:
            raise InvalidArgument("client_id must contain 1..128 characters")
        ttl_ms = int(ttl_ms or self.config.lease_ttl_default_ms)
        return {
            "acquired": True,
            "lease_token": "lease-disabled",
            "client_id": client_id,
            "ttl_ms": ttl_ms,
            "expires_at_unix_ms": int(time.time() * 1000) + ttl_ms,
        }

    def renew_lease(self, token: str, ttl_ms: int) -> dict:
        del token
        ttl_ms = int(ttl_ms or self.config.lease_ttl_default_ms)
        return {
            "acquired": True,
            "lease_token": "lease-disabled",
            "client_id": "lease-free",
            "ttl_ms": ttl_ms,
            "expires_at_unix_ms": int(time.time() * 1000) + ttl_ms,
        }

    def release_lease(self, token: str, reason: str = "") -> dict:
        del token
        started = time.perf_counter()
        self._logger.write("lease_compatibility_release", reason=reason)
        return self._operation_result(started)

    def lease_snapshot(self) -> dict:
        return {"held": False, "client_id": "", "expires_in_ms": 0}

    def log_event(self, event: str, **payload) -> None:
        self._logger.write(event, **payload)

    def request_stop(self, reason: str) -> int:
        with self._state_lock:
            self._stop_sequence += 1
            self._last_stop_reason = reason
            sequence = self._stop_sequence
        self._logger.write("stop_requested", reason=reason, sequence=sequence)
        return sequence

    def get_state(self) -> StateSnapshot:
        robot_state = self.backend.get_state()
        with self._state_lock:
            return StateSnapshot(
                robot=robot_state,
                busy=self._busy,
                lease_client_id="",
                lease_expires_in_ms=0,
                last_stop_reason=self._last_stop_reason,
            )

    def _obs_lock(self, key: str) -> threading.Lock:
        """Per-key producer lock (see __init__): keys never queue behind each other."""
        with self._obs_cache_mutex:
            lock = self._obs_cache_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._obs_cache_locks[key] = lock
            return lock

    def _obs_cached(self, key: str, producer, *, wait: bool = True):
        """TTL fan-out merge: concurrent consumers within the TTL share one fresh
        capture instead of queueing serially through the vendor camera reads.
        The *key's* lock is held across the producer call so a follower that
        queued re-checks the cache the previous caller just refreshed
        (double-check pattern) — exactly one SDK round per key per TTL window.

        wait=False is the replay sampler's read port: if somebody else is mid-
        round on this key, hand back the last batch (possibly past TTL) instead
        of queueing.  The sampler runs on a hard 30Hz beat — a stale batch just
        fails the same-frame dedupe, while queueing costs the whole round."""
        if self._obs_cache_ttl_s <= 0:
            return producer()
        lock = self._obs_lock(key)
        if lock.acquire(blocking=wait):
            try:
                cached = self._obs_cache.get(key)
                if (cached is not None
                        and time.monotonic() - cached[0] <= self._obs_cache_ttl_s):
                    return cached[1]
                value = producer()
                self._obs_cache[key] = (time.monotonic(), value)
                return value
            finally:
                lock.release()
        cached = self._obs_cache.get(key)
        if cached is not None:
            return cached[1]
        # 首拍（这个键还没人抓过）：只能等一轮，之后就有底了。
        with lock:
            cached = self._obs_cache.get(key)
            if cached is not None:
                return cached[1]
            value = producer()
            self._obs_cache[key] = (time.monotonic(), value)
            return value

    def get_obs(self, rgb_only: bool = False):
        # Cache keys ARE distinct: rgb consumers never pay/vend the depth read,
        # depth consumers never get served a depth-less rgb batch from cache.
        if rgb_only:
            return self._obs_cached(
                "obs_rgb", lambda: self.backend.get_obs(include_depth=False),
            )
        return self._obs_cached(
            "obs_full", lambda: self.backend.get_obs(include_depth=True),
        )

    def get_rgb_obs(self):
        # "rgb" 只被回放采样线程消费（ReplayObsAdapter）——**不走 TTL 批帧**。
        #
        # 2026-09 现场归因（「三视频录制好卡、左右臂根本没有 30FPS」）：TTL 缓存
        # 是给「多消费方扇出合并」用的，而这个键**没有第二个消费者**（VLA 环走
        # obs_rgb、watcher/UI 走 obs_rgb/obs_full，键在 2026-09-12 拆开），TTL
        # 命中因此不省任何一次取帧，只把采样线程的新鲜取帧率按 1/TTL 封顶：
        # 代码默认 100ms ⇒ 录制 ≤10Hz（compose 注释里实测 8.8fps），而相机源是
        # 30Hz、采样节拍标称 60Hz——录下来的 mp4 就只有 10fps 且丢 2/3 帧。
        # 部署侧把 TTL 调到 10ms 才勉强绕开，代码默认值仍是个地雷。
        #
        # 直接调 producer 不增加相机通道压力：hub 自身的快照 memo 已保证「同一
        # 代帧只选一次」（CameraCache._select_locked 按流序号 memo），采样线程
        # 拿到的仍是缓存帧；同帧去重（front 序号）照旧，样本数 = 相机帧数。
        return self.backend.get_rgb_obs()


    def _begin_motion(self, token: str) -> None:
        del token
        with self._state_lock:
            if self._closed:
                raise MotionAborted("controller is closing")
            if self._stop_pending:
                raise MotionAborted("safe stop is pending")
        try:
            self.backend.begin_control("rpc-motion")
        except Exception as exc:
            try:
                self.backend.end_control("activation_failed")
            except Exception as cleanup_exc:
                self._logger.write(
                    "backend_activation_cleanup_failed",
                    error=f"{type(cleanup_exc).__name__}: {cleanup_exc}",
                )
            raise ControlError(
                f"failed to activate {self.backend.name} control: {exc}"
            ) from exc
        with self._state_lock:
            self._backend_control_active = True
            abort_reason = ""
            if self._closed:
                abort_reason = "controller is closing"
            elif self._stop_pending:
                abort_reason = "safe stop is pending"
            else:
                self._busy = True
        if abort_reason:
            self._end_motion()
            raise MotionAborted(abort_reason)

    def _end_motion(self, reason: str = "motion_complete", *,
                    keep_session: bool | None = None) -> None:
        with self._state_lock:
            self._busy = False
            active = self._backend_control_active
            self._backend_control_active = False
        if active:
            try:
                # keep_session=True：这次收尾后面马上还有下一位控制者（回放确认后
                # 转遥操/回模型），会话留给空闲宽限，别走「释放再重激活」——
                # 机器人侧模式切换实测已到 200–400ms，接管手感就卡在这里。
                if keep_session is None:
                    self.backend.end_control(reason)
                else:
                    self.backend.end_control(reason, keep_session=keep_session)
            except Exception as exc:
                self._logger.write(
                    "backend_deactivation_failed",
                    reason=reason,
                    error=f"{type(exc).__name__}: {exc}",
                )

    def _ensure_active(
        self,
        token: str,
        stop_sequence: int,
        is_active: Callable[[], bool],
        operation: str,
    ) -> None:
        del token
        if not is_active():
            raise MotionAborted(f"{operation} RPC was cancelled")
        with self._state_lock:
            if self._closed:
                raise MotionAborted("controller is closing")
            if self._stop_sequence != stop_sequence:
                raise MotionAborted(
                    self._last_stop_reason or f"{operation} was stopped"
                )


    def _request_id(self, request_id: str) -> str:
        request_id = request_id.strip()
        if not request_id or len(request_id) > 128:
            raise InvalidArgument("request_id must contain 1..128 characters")
        return request_id

    def _control_dt(self, value: float) -> float:
        value = value or self.config.control_dt_default_s
        if not self.config.control_dt_min_s <= value <= self.config.control_dt_max_s:
            raise InvalidArgument(
                "control_dt_s must be in "
                f"[{self.config.control_dt_min_s}, "
                f"{self.config.control_dt_max_s}]"
            )
        return float(value)

    def _interpolation(self, value: int) -> int:
        value = value or self.config.interpolation_default
        if not 1 <= value <= self.config.interpolation_max:
            raise InvalidArgument(
                f"interpolation must be in [1, {self.config.interpolation_max}]"
            )
        return int(value)

    def _gripper(self, value: float) -> float:
        if not math.isfinite(value):
            raise InvalidArgument("gripper command must be finite")
        if self.config.software_motion_limits_enabled:
            return _clip(value, self.config.gripper_min, self.config.gripper_max)
        # In transparent mode the vendor SDK owns its native command limits.
        return float(value)

    def _cached(self, key: str) -> dict | None:
        with self._state_lock:
            result = self._cache.get(key)
            if result is not None:
                self._cache.move_to_end(key)
            return result

    def _cache_result(self, key: str, result: dict) -> None:
        with self._state_lock:
            self._cache[key] = result
            self._cache.move_to_end(key)
            while len(self._cache) > self.config.idempotency_cache_size:
                self._cache.popitem(last=False)

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self.request_stop("service_shutdown")
        self.replay_control_stop(
            request_id="service-shutdown", reason="service_shutdown"
        )
        self.replay.close()
        with self._action_lock:
            self._end_motion()
            self.backend.close()
        self._logger.write("service_stopped")
        self._logger.close()


def _robot_state_dict(state: RobotStateData) -> dict:
    return {
        "timestamp_unix_ms": state.timestamp_unix_ms,
        "backend": state.backend,
        "timestamp_source": getattr(state, "timestamp_source", "read"),
        "left": asdict(state.left),
        "right": asdict(state.right),
    }
