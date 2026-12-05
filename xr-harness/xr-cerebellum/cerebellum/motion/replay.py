"""Robot-side disk-backed sliding replay buffer."""

from __future__ import annotations

import base64
import bisect
import dataclasses
import hashlib
import json
import math
import os
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from backend import RobotBackend, RobotRgbObservationData, RobotStateData


CAMERAS = ("camera_front", "camera_left", "camera_right")
CAMERA_FILES = {
    "camera_front": "camera_front.jpg",
    "camera_left": "camera_left.jpg",
    "camera_right": "camera_right.jpg",
}

# 共享收割哨兵（与 platform/recordings.py 的 _HARVEST_MARKER_NAME 同名同义）：
# 平台拷帧期间落在 replay root，清扫线程据此不删样本。staleness 上限兜底平台
# 崩溃残留，避免清扫永久等待。
_HARVEST_MARKER_NAME = ".harvesting"
_HARVEST_MARKER_STALE_S = 600.0

# 采样/落盘解耦（2026-09-12「录制视频有段不动」）：采样线程只把帧快照排进
# 有界队列，replay-writer 线程负责 mkdir/写盘/rename。磁盘延迟（写回抖动、
# 宿主机 I/O 压力、目录项风暴）从此压不住 30Hz 节拍；只有队列真被写线程落
# 下超过预算（默认 128MB ≈ 18s @7MB/s）才丢帧，并如实计数。
_WRITE_QUEUE_MB_DEFAULT = 128.0
_WRITE_QUEUE_SECONDS = 20.0
# 相机流序号的「回退容忍窗」：hub 为凑齐同步三帧可能回退到历史窗内的旧锚点
# （camera_hub 历史窗默认 64 帧），这种回退是「没抓到新帧」；跨度超过这个窗的
# 回退只可能是相机源重建（序号从头开始）——必须放行并重锚，否则录制会静默停在
# 那张旧帧上（宁可多存一帧，不可无声停录）。
_FRAME_SEQUENCE_RESET_GAP = 4096


@dataclass(frozen=True)
class StoredSample:
    timestamp_unix_ms: int
    path: Path
    size_bytes: int


@dataclass(frozen=True)
class _PendingSample:
    """一帧已采样、待落盘的纯内存载荷（采样线程 → 写线程的交接物）。

    images 里的字节是采样当刻的快照（相机缓存帧本身就是不可变 bytes，直接
    借用；bytearray/memoryview 才复制），state 是已算好的 dict。epoch 用来
    作废「被 clear_buffer 清掉的旧窗口」还在途的那一帧。
    """

    timestamp_unix_ms: int
    images: dict[str, tuple[bytes, dict[str, Any]]]
    observation_timestamp_unix_ms: int
    observation_timestamp_source: str
    state: dict[str, Any]
    size_bytes: int
    epoch: int


@dataclass(frozen=True)
class TrajectoryPoint:
    """One command that was actually sent to the two arms.

    This is deliberately independent from the camera/sample replay store.  A
    takeover replay must be able to run without reading or serializing images.

    ``timestamp_unix_ms`` is the wall clock at the moment the command was
    handed to the backend (append happens right after the sends in both the
    chunk loop and the teleop recorder), i.e. the ground-truth execution time
    the replay timeline aligns against (replay-alignment-audit.md F3.1).
    Zero means "unknown" for points persisted before the field existed.

    时间对齐原则修订：ros_topic 热路径下 chunk 循环结束后 controller 会回读
    发布台账（annotate_delivery）——已 publish 的点戳改写为真实 publish 墙钟；
    newest-wins 队列顶替 / 接管丢弃 / 发布失败的点打 ``delivered=False``
    （该指令从未到达机械臂，其戳只保留入队时刻供事故对照，禁止再当执行
    时刻对齐）。同步 sdk_grpc 路径与遥操路径在 append 时即已知送达，
    delivered 恒 True（旧数据无此键按 True 处理）。
    """

    index: int
    left_pose: tuple[float, ...]
    right_pose: tuple[float, ...]
    left_gripper: float
    right_gripper: float
    source_chunk: str = ""
    source_step: int = 0
    control_dt_s: float = 0.0
    timestamp_unix_ms: int = 0
    delivered: bool = True


class CommandTrajectory:
    """Thread-safe task-scoped list of successfully sent motion commands."""

    def __init__(self, *, max_points: int = 1_500_000,
                 logger: Callable[..., None] | None = None):
        self._max_points = max(1, int(max_points))
        self._logger = logger or (lambda event, **payload: None)
        self._lock = threading.RLock()
        self._points: list[TrajectoryPoint] = []
        # When an operator confirms a replay position, the active timeline is
        # forked at that point so subsequent teleop/model commands form the
        # physical continuation.  The original suffix is retained here (and
        # emitted to the motion JSONL log) as an alternate/error branch for
        # later training analysis instead of being silently discarded.
        self._archived_branches: list[dict[str, Any]] = []
        self._generation = 0

    @staticmethod
    def _point(index: int, left_pose: Sequence[float],
               right_pose: Sequence[float], left_gripper: float,
               right_gripper: float, source_chunk: str, source_step: int,
               control_dt_s: float,
               timestamp_unix_ms: int = 0,
               delivered: bool = True) -> TrajectoryPoint:
        left_values = tuple(float(value) for value in left_pose)
        right_values = tuple(float(value) for value in right_pose)
        if (len(left_values) != 7 or len(right_values) != 7
                or not all(math.isfinite(value) for value in left_values)
                or not all(math.isfinite(value) for value in right_values)):
            raise ValueError("trajectory arm poses must contain seven finite values")
        left_gripper = float(left_gripper)
        right_gripper = float(right_gripper)
        control_dt_s = float(control_dt_s)
        if (not math.isfinite(left_gripper) or not math.isfinite(right_gripper)
                or not math.isfinite(control_dt_s) or control_dt_s < 0):
            raise ValueError("trajectory grippers/control_dt_s must be finite")
        return TrajectoryPoint(
            index=int(index),
            left_pose=left_values,
            right_pose=right_values,
            left_gripper=left_gripper,
            right_gripper=right_gripper,
            source_chunk=str(source_chunk or ""),
            source_step=int(source_step),
            control_dt_s=control_dt_s,
            timestamp_unix_ms=int(timestamp_unix_ms or 0),
            delivered=bool(delivered),
        )

    def annotate_delivery(
        self,
        *,
        source_chunk: str,
        published_by_step: dict[int, int],
        undelivered_steps: set[int] | frozenset[int] = frozenset(),
    ) -> dict[str, Any]:
        """chunk 结束后的发布事实回填（时间对齐原则，t_consume 真源）。

        对 source_chunk 命中的轨迹点：published_by_step[source_step] 给出真
        实 publish 墙钟——时间戳改写为「指令真正上总线的时刻」；
        undelivered_steps 里的点打 delivered=False（指令从未到达机械臂）。
        只改该 chunk 的点，其余（遥操、replay_anchor 等同步已知送达的）不受影响。
        返回统计供日志落行。"""
        chunk = str(source_chunk or "")
        stamped = 0
        unmarked = 0
        with self._lock:
            rebuilt: list[TrajectoryPoint] = []
            for point in self._points:
                if point.source_chunk != chunk:
                    rebuilt.append(point)
                    continue
                if point.source_step in published_by_step:
                    rebuilt.append(dataclasses.replace(
                        point,
                        timestamp_unix_ms=int(
                            published_by_step[point.source_step]),
                        delivered=True,
                    ))
                    stamped += 1
                elif point.source_step in undelivered_steps:
                    rebuilt.append(dataclasses.replace(
                        point, delivered=False))
                    unmarked += 1
                else:
                    rebuilt.append(point)
            self._points = rebuilt
            # 不动 _generation：标注只改时间戳/delivered 标记，不增删改排
            # 轨迹点——generation 语义保持「时间线被重写」（reset/fork），
            # replay control 会话与回放 UI 对它的比对不受标注干扰。
        result = {
            "annotated_chunk": chunk,
            "republished_points": stamped,
            "undelivered_points": unmarked,
        }
        self._logger("trajectory_delivery_annotated", **result)
        return result

    def reset(self, *, left_pose: Sequence[float],
              right_pose: Sequence[float], left_gripper: float,
              right_gripper: float, source_chunk: str = "task_start",
              control_dt_s: float = 0.0,
              timestamp_unix_ms: int | None = None) -> dict[str, Any]:
        point = self._point(
            0, left_pose, right_pose, left_gripper, right_gripper,
            source_chunk, 0, control_dt_s,
            timestamp_unix_ms=(
                int(time.time() * 1000)
                if timestamp_unix_ms is None else int(timestamp_unix_ms)
            ),
        )
        with self._lock:
            self._points = [point]
            self._archived_branches = []
            self._generation += 1
            result = self._status_locked()
        self._logger("trajectory_reset", **result)
        return result

    def append(self, *, left_pose: Sequence[float],
               right_pose: Sequence[float], left_gripper: float,
               right_gripper: float, source_chunk: str = "",
               source_step: int = 0, control_dt_s: float = 0.0,
               timestamp_unix_ms: int | None = None) -> TrajectoryPoint:
        with self._lock:
            if len(self._points) >= self._max_points:
                raise RuntimeError(
                    f"task trajectory exceeds max_points={self._max_points}")
            point = self._point(
                len(self._points), left_pose, right_pose, left_gripper,
                right_gripper, source_chunk, source_step, control_dt_s,
                # Default: the wall clock right here. Both callers (chunk
                # loop, teleop recorder) append immediately after the backend
                # sends, so this is the moment the command physically left.
                timestamp_unix_ms=(
                    int(time.time() * 1000)
                    if timestamp_unix_ms is None else int(timestamp_unix_ms)
                ),
            )
            self._points.append(point)
            return point

    def fork_at(
        self,
        cursor_index: float,
        *,
        anchor_left_pose: Sequence[float] | None = None,
        anchor_right_pose: Sequence[float] | None = None,
        anchor_left_gripper: float | None = None,
        anchor_right_gripper: float | None = None,
        anchor_control_dt_s: float | None = None,
        source_chunk: str = "replay_anchor",
        source_step: int = 0,
    ) -> dict[str, Any]:
        """Fork the active timeline at a replay cursor.

        The prefix through the selected point remains the new physical
        continuation.  A fractional cursor gets one interpolated anchor point
        supplied by the replay controller, so the first teleop sample starts
        exactly where the operator left the arms.  The old suffix is retained
        as an archived branch with its original global indices and is logged
        point-by-point for training/error analysis.
        """
        with self._lock:
            if not self._points:
                return {
                    **self._status_locked(),
                    "forked": False,
                    "fork_cursor_index": 0.0,
                    "preserved_point_count": 0,
                }
            try:
                cursor = float(cursor_index)
            except (TypeError, ValueError) as exc:
                raise ValueError("trajectory fork cursor must be finite") from exc
            if not math.isfinite(cursor):
                raise ValueError("trajectory fork cursor must be finite")
            cursor = max(0.0, min(float(len(self._points) - 1), cursor))
            base_index = int(math.floor(cursor))
            fractional = abs(cursor - float(base_index)) > 1e-6
            prefix = list(self._points[:base_index + 1])
            if fractional and all(
                value is not None
                for value in (
                    anchor_left_pose,
                    anchor_right_pose,
                    anchor_left_gripper,
                    anchor_right_gripper,
                )
            ):
                anchor = self._point(
                    len(prefix),
                    anchor_left_pose,  # type: ignore[arg-type]
                    anchor_right_pose,  # type: ignore[arg-type]
                    float(anchor_left_gripper),  # type: ignore[arg-type]
                    float(anchor_right_gripper),  # type: ignore[arg-type]
                    source_chunk,
                    source_step,
                    float(anchor_control_dt_s or
                          self._points[base_index].control_dt_s),
                    timestamp_unix_ms=int(time.time() * 1000),
                )
                prefix.append(anchor)
            preserved = list(self._points[base_index + 1:])
            branch_id = ""
            if preserved:
                branch_id = (
                    f"trajectory-branch-{self._generation + 1}-"
                    f"{len(self._archived_branches) + 1}"
                )
                self._archived_branches.append({
                    "branch_id": branch_id,
                    "fork_cursor_index": cursor,
                    "source_generation": self._generation,
                    "points": tuple(preserved),
                })
            # Re-number only the active continuation.  Archived points keep
            # their original global index for exact provenance.
            self._points = [
                TrajectoryPoint(
                    index=index,
                    left_pose=point.left_pose,
                    right_pose=point.right_pose,
                    left_gripper=point.left_gripper,
                    right_gripper=point.right_gripper,
                    source_chunk=point.source_chunk,
                    source_step=point.source_step,
                    control_dt_s=point.control_dt_s,
                    timestamp_unix_ms=point.timestamp_unix_ms,
                    delivered=point.delivered,
                )
                for index, point in enumerate(prefix)
            ]
            self._generation += 1
            result = {
                **self._status_locked(),
                "forked": True,
                "fork_cursor_index": cursor,
                "preserved_point_count": len(preserved),
                "archived_branch_count": len(self._archived_branches),
                "archived_point_count": sum(
                    len(branch["points"])
                    for branch in self._archived_branches
                ),
                "branch_id": branch_id,
            }
        self._logger("trajectory_fork", **{
            key: value for key, value in result.items()
            if key != "branch_id"
        }, branch_id=branch_id)
        if branch_id:
            # Batch archival writes so a long VLA suffix does not turn the
            # second takeover click into thousands of synchronous JSONL RPCs.
            # Each batch still contains the complete pose/gripper provenance.
            for offset in range(0, len(preserved), 256):
                batch = preserved[offset:offset + 256]
                self._logger(
                    "trajectory_branch_point",
                    branch_id=branch_id,
                    source_generation=result["trajectory_generation"] - 1,
                    offset=offset,
                    points=[{
                        "index": point.index,
                        "left_pose": point.left_pose,
                        "right_pose": point.right_pose,
                        "left_gripper": point.left_gripper,
                        "right_gripper": point.right_gripper,
                        "source_chunk": point.source_chunk,
                        "source_step": point.source_step,
                        "control_dt_s": point.control_dt_s,
                        "timestamp_unix_ms": point.timestamp_unix_ms,
                        "delivered": point.delivered,
                    } for point in batch],
                )
        return result

    def archived_snapshot(self) -> tuple[dict[str, Any], ...]:
        """Return retained original suffixes for training/export tooling."""
        with self._lock:
            return tuple({
                **branch,
                "points": tuple(branch["points"]),
            } for branch in self._archived_branches)

    def snapshot(self) -> tuple[TrajectoryPoint, ...]:
        with self._lock:
            return tuple(self._points)

    def _status_locked(self) -> dict[str, Any]:
        return {
            "trajectory_generation": self._generation,
            "trajectory_point_count": len(self._points),
            "trajectory_earliest_index": 0 if self._points else None,
            "trajectory_latest_index": (
                len(self._points) - 1 if self._points else None
            ),
            "trajectory_archived_branch_count": len(self._archived_branches),
            "trajectory_archived_point_count": sum(
                len(branch["points"])
                for branch in self._archived_branches
            ),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def dump_jsonl(self, path) -> dict[str, Any]:
        """Write the full trajectory (active line + archived branches) as JSONL.

        F3.5 (replay-alignment-audit.md): every point carries its real send
        wall clock, so the archived file is the ground-truth "which actuator
        motion happened when" record the replay timeline aligns against.
        Called from ReplayStore.stop(); re-dumping on the idempotent second
        StopReplay simply overwrites with the fuller set.
        """
        with self._lock:
            active = list(self._points)
            branches = [
                {**branch, "points": tuple(branch["points"])}
                for branch in self._archived_branches
            ]
            generation = self._generation
        target = Path(path)
        # 写盘+rename 在锁外且无互斥（跨任务的 freeze/finish StopReplay 可并发
        # 在飞）：partial 名带上 pid+线程 id，两方各自写自己的临时文件，后
        # 完成的 replace 也不会动到对方的 inode——避免大轨迹（秒级写盘）
        # 交错覆盖产生半截 JSON 行。
        partial = target.with_name(
            f".{target.name}.{os.getpid()}.{threading.get_ident()}.partial")
        result = {
            "trajectory_generation": generation,
            "point_count": len(active),
            "archived_branch_count": len(branches),
            "archived_point_count": sum(
                len(branch["points"]) for branch in branches),
            "path": str(target),
        }
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            started = time.perf_counter()
            with partial.open("w", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "event": "trajectory_dump",
                    "timestamp_unix_ms": int(time.time() * 1000),
                    **result,
                }, ensure_ascii=False, separators=(",", ":")) + "\n")
                for point in active:
                    stream.write(json.dumps({
                        "event": "point",
                        "index": point.index,
                        "timestamp_unix_ms": point.timestamp_unix_ms,
                        "left_pose": point.left_pose,
                        "right_pose": point.right_pose,
                        "left_gripper": point.left_gripper,
                        "right_gripper": point.right_gripper,
                        "source_chunk": point.source_chunk,
                        "source_step": point.source_step,
                        "control_dt_s": point.control_dt_s,
                        "delivered": point.delivered,
                    }, ensure_ascii=False, separators=(",", ":")) + "\n")
                for branch in branches:
                    stream.write(json.dumps({
                        "event": "branch_start",
                        "branch_id": branch["branch_id"],
                        "fork_cursor_index": branch["fork_cursor_index"],
                        "source_generation": branch["source_generation"],
                        "point_count": len(branch["points"]),
                    }, ensure_ascii=False, separators=(",", ":")) + "\n")
                    for point in branch["points"]:
                        stream.write(json.dumps({
                            "event": "branch_point",
                            "branch_id": branch["branch_id"],
                            "index": point.index,
                            "timestamp_unix_ms": point.timestamp_unix_ms,
                            "left_pose": point.left_pose,
                            "right_pose": point.right_pose,
                            "left_gripper": point.left_gripper,
                            "right_gripper": point.right_gripper,
                            "source_chunk": point.source_chunk,
                            "source_step": point.source_step,
                            "control_dt_s": point.control_dt_s,
                            "delivered": point.delivered,
                        }, ensure_ascii=False, separators=(",", ":")) + "\n")
            partial.replace(target)
            result["duration_ms"] = round(
                (time.perf_counter() - started) * 1000.0, 1)
        except OSError as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
        return result


def _window(value: float) -> float:
    value = float(value)
    if not math.isfinite(value) or not 1.0 <= value <= 3600.0:
        raise ValueError("replay window_s must be in [1, 3600]")
    return value


def _rate(value: float) -> float:
    """采样节拍上下限。

    上限 2026-09-12 由 30 提到 120：节拍现在是**取帧轮询**而不是落盘速率——
    每拍只在主相机真出了新帧时才建样本（见 _capture 的帧沿去重），所以把轮询
    配到相机帧率的 2 倍只买到「不漏帧」，不多写一个字节。30 的旧上限会把
    「过采样防漏帧」这条路直接堵死。"""
    value = float(value)
    if not math.isfinite(value) or not 0.2 <= value <= 120.0:
        raise ValueError("replay sample_hz must be in [0.2, 120]")
    return value


def _arm_dict(arm) -> dict[str, Any]:
    return {
        "end_pose": list(arm.end_pose),
        "gripper": float(arm.gripper),
        "joints_pos": list(arm.joints_pos),
        "joints_vel": list(arm.joints_vel),
        # 关节电流（上游可能缺省：保留 []，native/bag 导出如实留空）
        "joints_cur": list(getattr(arm, "joints_cur", None) or []),
        "wrench_local": list(arm.wrench_local),
    }


def _state_dict(state: RobotStateData) -> dict[str, Any]:
    return {
        "timestamp_unix_ms": int(state.timestamp_unix_ms),
        "backend": state.backend,
        # 时间对齐原则：状态 ts 的来源（header=遥测消息头戳 / mixed /
        # read=读取时刻）。旧 backend 无此属性按 "read"（其时辰就是读取时刻）。
        "timestamp_source": getattr(state, "timestamp_source", "read"),
        "left": _arm_dict(state.left),
        "right": _arm_dict(state.right),
    }


class ReplayStore:
    """Continuously persist only the newest replay window on robot storage.

    Recording-session ownership (task isolation): the store is a process-wide
    singleton shared by every run, so start/stop carry an ``owner`` (platform
    run task_id). A non-empty owner on start takes over the session
    unconditionally — that is how a newly launched run reclaims the store from
    a finished or leaked predecessor. Anonymous calls (empty owner: robot MCP
    tools, legacy RPC, a neighbour run's teardown) are honoured only while the
    session is unowned; a stop whose owner does not match, or any anonymous
    mutation while owned, is denied: sampling, buffer, window and sample rate
    stay untouched and the returned status carries ``denied=True``. Ownership
    is released by the owner's own successful stop. Without this guard, the
    previous run's harvest (idempotent StopReplay + standby restore
    StartReplay(window_s=30)) could shrink an already-running next run's
    3600 s window to the 30 s standby window and silently prune all but its
    last 30 s of frames (incident run-6afee5c1a4bf).

    Standby sampling policy (2026-09-11「待机回放不再常开」): the disk window is
    on demand. The process no longer opens one at boot (replay_autostart) and the
    platform no longer restores a standby window when a run finishes. Every stored
    sample writes three JPEGs plus state, so a standby window costs ~1.5 MB/s at
    5 Hz (~130 GB/day) and ~6.8 MB/s at 30 Hz (~590 GB/day) of pure SSD wear on
    the system disk, while its content was never consumed: the next run opens with
    clear_buffer=True and deletes exactly that standby window, so it is not a
    pre-roll either. Stopping the sampler keeps the data — stored samples stay on
    disk and readable (GetReplayFrame/StreamReplay keep working); "live" is an
    explicit robot_replay_start. Anonymous windows additionally close themselves
    after idle_close_s without a frame read, so one forgotten start cannot turn
    back into a permanently writing window."""

    def __init__(
        self,
        backend: RobotBackend,
        *,
        root: str,
        window_s: float = 30.0,
        sample_hz: float = 5.0,
        max_disk_mb: float = 4096.0,
        idle_close_s: float = 0.0,
        write_queue_mb: float = _WRITE_QUEUE_MB_DEFAULT,
        logger: Callable[..., None] | None = None,
    ):
        self.backend = backend
        self.root = Path(root).expanduser().resolve()
        self.samples_dir = self.root / "samples"
        self._window_s = _window(window_s)
        self._sample_hz = _rate(sample_hz)
        self._max_disk_bytes = int(float(max_disk_mb) * 1024 * 1024)
        if not 64 * 1024 * 1024 <= self._max_disk_bytes <= 64 * 1024**3:
            raise ValueError("replay max_disk_mb must be in [64, 65536]")
        self._logger = logger or (lambda event, **payload: None)
        self._samples: deque[StoredSample] = deque()
        self._disk_bytes = 0
        self._protected: dict[Path, int] = {}
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sequence = 0
        self._started_at_unix_ms = 0
        self._last_capture_unix_ms = 0
        # 主相机（front）帧身份：hub 按流单调自增的序号，判「这一拍抓到的是
        # 不是新帧」。0 = 源不带序号（vendor SDK 兜底），退回头戳判重。
        self._last_front_sequence = 0
        self._attempt_count = 0
        self._capture_count = 0
        self._error_count = 0
        self._duplicate_skipped = 0
        self._last_error = ""
        # 节拍台账（2026-09-11「相机链路丢帧」）：每轮记 (本轮耗时, 唤醒延迟,
        # 样本时间戳间隔)。有它才能一眼分辨「采样线程自己慢」与「源就慢」——
        # 现场实测源稳定 30Hz、落盘 0.3ms，而样本只有 25.8Hz，问题在节拍本身。
        self._cadence: deque[tuple[float, float, float, float, float]] = deque(
            maxlen=900)
        # 写线程与有界队列（见文件头 _WRITE_QUEUE_MB_DEFAULT 注记）。
        self._write_queue: deque[_PendingSample] = deque()
        self._pending_bytes = 0
        self._write_queue_bytes_max = max(
            16 * 1024 * 1024, int(float(write_queue_mb) * 1024 * 1024))
        self._write_queue_max = max(
            60, int(self._sample_hz * _WRITE_QUEUE_SECONDS))
        self._write_thread: threading.Thread | None = None
        self._writer_closing = False
        self._write_dropped = 0
        self._write_cleared = 0
        self._write_errors = 0
        self._write_ms: deque[float] = deque(maxlen=900)
        self._buffer_epoch = 0
        # 采样线程私有：最近一轮的分段耗时（取帧/读状态），供节拍台账归因。
        self._last_stage_ms: tuple[float, float] = (0.0, 0.0)
        self._last_obs_ms = 0.0
        self._last_state_ms = 0.0
        # 录制会话归属：非空 = 某 run（owner task_id）独占中，匿名写一律拒绝。
        self._owner = ""
        # 空闲自动收窗：匿名窗口（无 owner：MCP robot_replay_start / 横向工具）
        # 超过 idle_close_s 没有任何帧读取即自行停采样——**停的只是写入，样本
        # 留盘照读**。run 持有者窗口（owner 非空）永不自动收窗：run 期间平台
        # 根本不读帧，「无读取」在那种会话里是正常态而不是空闲。0 = 关闭保护。
        self._idle_close_s = max(0.0, float(idle_close_s or 0.0))
        self._last_read_unix_ms = 0
        self._idle_close_count = 0
        self._self_stopped_unix_ms = 0
        self._load_existing()

    @staticmethod
    def _timestamp_from_name(name: str) -> int:
        parts = name.split("-")
        if len(parts) != 3 or parts[0] != "sample":
            return 0
        try:
            return int(parts[1])
        except ValueError:
            return 0

    @staticmethod
    def _directory_size(path: Path) -> int:
        return sum(
            item.stat().st_size
            for item in path.iterdir()
            if item.is_file() and not item.is_symlink()
        )

    def _load_existing(self) -> None:
        self.samples_dir.mkdir(parents=True, exist_ok=True)
        loaded: list[StoredSample] = []
        for path in self.samples_dir.iterdir():
            if path.name.startswith(".sample-") and path.name.endswith(".partial"):
                shutil.rmtree(path, ignore_errors=True)
                continue
            timestamp = self._timestamp_from_name(path.name)
            if timestamp and path.is_dir() and (path / "sample.json").is_file():
                loaded.append(
                    StoredSample(timestamp, path, self._directory_size(path))
                )
        loaded.sort(key=lambda sample: sample.timestamp_unix_ms)
        with self._lock:
            self._samples.extend(loaded)
            self._disk_bytes = sum(sample.size_bytes for sample in loaded)
            reference = loaded[-1].timestamp_unix_ms if loaded else 0
            self._prune_locked(reference)

    def _delete_sample_locked(self, sample: StoredSample) -> bool:
        if self._protected.get(sample.path, 0):
            return False
        shutil.rmtree(sample.path, ignore_errors=True)
        self._disk_bytes = max(0, self._disk_bytes - sample.size_bytes)
        return True

    def _prune_locked(self, now_unix_ms: int) -> None:
        cutoff = now_unix_ms - int(self._window_s * 1000)
        while self._samples:
            oldest = self._samples[0]
            if (
                oldest.timestamp_unix_ms >= cutoff
                and self._disk_bytes <= self._max_disk_bytes
            ):
                break
            if not self._delete_sample_locked(oldest):
                break
            self._samples.popleft()

    def _next_directory(self, timestamp_unix_ms: int) -> tuple[Path, Path]:
        with self._lock:
            self._sequence = (self._sequence + 1) % 1_000_000
            name = f"sample-{timestamp_unix_ms}-{self._sequence:06d}"
        final = self.samples_dir / name
        partial = self.samples_dir / f".{name}.partial"
        return partial, final

    @staticmethod
    def _snapshot_bytes(data) -> bytes:
        """载荷快照：不可变 bytes 直接借用，其余（bytearray/memoryview）复制。

        异步落盘写的必须是采样当刻那批字节，而不是相机缓存随后改写的同一块缓冲。
        """
        return data if type(data) is bytes else bytes(data)

    def _payload(
        self,
        timestamp_unix_ms: int,
        observation: RobotRgbObservationData,
        state: RobotStateData,
        *,
        epoch: int,
    ) -> _PendingSample:
        """采样快照（纯内存、不碰磁盘）：落盘交给 replay-writer 线程。"""
        images: dict[str, tuple[bytes, dict[str, Any]]] = {}
        total = 0
        for camera in CAMERAS:
            image = getattr(observation, camera)
            data = self._snapshot_bytes(image.data)
            total += len(data)
            images[camera] = (data, {
                "format": image.format,
                "frame_id": image.frame_id,
                "timestamp_unix_ms": int(image.timestamp_unix_ms),
                "timestamp_source": getattr(
                    image, "timestamp_source", "header"),
                "encoded_size": len(data),
                # 帧身份入档（KB 级冗余换可对账）：建包侧据此断言
                # 「样本数 == 主相机帧数」，也留证这一帧到底是谁。
                "sequence": int(getattr(image, "sequence", 0) or 0),
            })
        return _PendingSample(
            timestamp_unix_ms=int(timestamp_unix_ms),
            images=images,
            observation_timestamp_unix_ms=int(
                getattr(observation, "timestamp_unix_ms", 0) or 0),
            observation_timestamp_source=str(
                getattr(observation, "timestamp_source", "header")),
            state=_state_dict(state),
            size_bytes=total,
            epoch=int(epoch),
        )

    def _persist(self, pending: _PendingSample) -> StoredSample:
        timestamp_unix_ms = int(pending.timestamp_unix_ms)
        partial, final = self._next_directory(timestamp_unix_ms)
        partial.mkdir(parents=False)
        try:
            for camera, (data, _meta) in pending.images.items():
                (partial / CAMERA_FILES[camera]).write_bytes(data)
            front = pending.images["camera_front"][0]
            document = {
                "version": 1,
                "timestamp_unix_ms": timestamp_unix_ms,
                "observation_timestamp_unix_ms": (
                    pending.observation_timestamp_unix_ms),
                "observation_timestamp_source": (
                    pending.observation_timestamp_source),
                # 判定帧绑定指纹（md5(base64(front JPEG))[:8]，与 watcher 的
                # snap_md5 同口径）：采样当刻在写线程里算一次，终局建包时直接读
                # ——不再把 3 758 张 front JPEG 从盘上重读一遍算它（实测 520MB
                # 复读 + 同样的哈希 CPU 全压在收尾关键路径上）。
                "front_md5": hashlib.md5(
                    base64.b64encode(front)).hexdigest()[:8],
                "images": {
                    camera: meta for camera, (_data, meta) in
                    pending.images.items()},
                "state": pending.state,
            }
            blob = json.dumps(
                document, ensure_ascii=False, separators=(",", ":"))
            (partial / "sample.json").write_text(blob, encoding="utf-8")
            partial.rename(final)
            # 体积用载荷实算：不再 iterdir + 逐文件 stat（30Hz 下就是每秒 30 次
            # 目录走查的纯开销）。
            return StoredSample(
                timestamp_unix_ms,
                final,
                pending.size_bytes + len(blob.encode("utf-8")),
            )
        except Exception:
            shutil.rmtree(partial, ignore_errors=True)
            raise

    def _enqueue(self, pending: _PendingSample) -> bool:
        """快照排进有界队列；False = 队列满，按实丢帧计数（宁可少一帧，不停拍）。"""
        with self._lock:
            if (self._pending_bytes + pending.size_bytes
                    > self._write_queue_bytes_max
                    or len(self._write_queue) >= self._write_queue_max):
                self._write_dropped += 1
                self._last_error = (
                    "replay write queue overflow; sample dropped "
                    f"(pending={self._pending_bytes}B "
                    f"queued={len(self._write_queue)})")
                return False
            self._write_queue.append(pending)
            self._pending_bytes += pending.size_bytes
        return True

    def _write_loop(self) -> None:
        """落盘线程：FIFO 出队写样本；空转 50ms 轮询，收尾时抽干队列再退。

        队列 FIFO 且只有一个写者，_samples 表仍严格按采样时刻有序。
        """
        while True:
            with self._lock:
                item = (
                    self._write_queue.popleft() if self._write_queue else None)
                if item is not None:
                    self._pending_bytes = max(
                        0, self._pending_bytes - item.size_bytes)
                closing = self._writer_closing
            if item is None:
                if closing:
                    return
                time.sleep(0.05)
                continue
            if item.epoch != self._buffer_epoch:
                # 被 clear_buffer 作废的旧窗口帧：不落盘（也就没有 inode 要删）。
                with self._lock:
                    self._write_cleared += 1
                continue
            started = time.monotonic()
            try:
                stored = self._persist(item)
            except Exception as exc:
                with self._lock:
                    self._write_errors += 1
                    self._last_error = f"{type(exc).__name__}: {exc}"
                continue
            elapsed_ms = (time.monotonic() - started) * 1000.0
            with self._lock:
                self._samples.append(stored)
                self._disk_bytes += stored.size_bytes
                self._write_ms.append(elapsed_ms)
                self._prune_locked(item.timestamp_unix_ms)

    def _finish_writer(self, timeout_s: float = 60.0) -> None:
        """收窗：队列里已采到的帧全部落盘后才让写线程退出（stop/空闲收窗同路）。"""
        with self._lock:
            self._writer_closing = True
        thread = self._write_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        with self._lock:
            if thread is None or not thread.is_alive():
                self._write_thread = None

    def _capture(self) -> bool:
        """采一帧并排队；False = 主相机没出新帧（去重跳过）或队列满（已计数丢弃）。

        采样线程的占地到排队为止：取帧 → 主相机帧沿去重 → 读状态 → 建内存
        快照。落盘由 replay-writer 承担——磁盘延迟再也压不住节拍。

        过采样档（2026-09-12「视频有一段不动」）：节拍按 env 配到相机帧率的
        2 倍（60Hz），只为「每一张相机图都至少被看一次」。30Hz 自由跑的节拍与
        30Hz 相机相位缓慢相对滑动，实测每 100 帧漏 2-3 帧（视频里表现为画面
        停一拍）；而每拍都建样本又会把同一张图存两遍。帧沿去重把这两件事一次
        解决：样本数 = 相机帧数，一个不多一个不少。
        """
        obs_started = time.monotonic()
        observation = self.backend.get_rgb_obs()
        obs_ms = (time.monotonic() - obs_started) * 1000.0
        # 时间对齐原则（视频轨枢轴 = t_frame 真源）：样本权威时刻取**主相机**
        # （front——它就是回看页的主时钟）帧的产生时刻，而不是三路头戳 max、更
        # 不是采集墙钟。max 会随左右腕各自的相位把枢轴推后 0-21ms（实测），
        # 同一张主相机图因此可能落进两个不同的视频槽位；而按主相机帧沿采样
        # 之后，「第 i 个样本 ≡ 主相机第 i 帧」是构造性的。
        front = observation.camera_front
        timestamp = int(getattr(front, "timestamp_unix_ms", 0) or 0)
        front_sequence = int(getattr(front, "sequence", 0) or 0)
        if timestamp <= 0:
            # 头戳缺失（旧 backend / 零戳）：退回合成的观测枢轴，再不行用墙钟
            # ——sample.json 的 observation_timestamp_source 会如实标记。
            timestamp = int(getattr(observation, "timestamp_unix_ms", 0) or 0)
            if timestamp <= 0:
                timestamp = int(time.time() * 1000)
        # 同一帧不重复入库（2026-09-11 头戳版 → 2026-09-12 帧身份版）：过采样
        # 档下每张图会被两拍看到（实测 901 次轮询/15s 里 446 次是同一张），序号
        # 相同即同一帧；头戳版对「hub 回退到旧锚点」无能为力（头戳倒退会被当成
        # 新帧存成乱序），序号版一并解决。序号缺失（vendor SDK 兜底）退化成头戳
        # 相等判重，与旧行为逐字一致。去重放在 get_state 之前——没有新画面时连
        # 状态都不必读。
        with self._lock:
            if front_sequence > 0 and self._last_front_sequence > 0:
                # 序号是本地单调计数器：同号或回退都不是新帧。回退跨度超过
                # 历史窗 = 相机源重建（序号从头开始），放行并重锚。
                duplicate = (
                    front_sequence <= self._last_front_sequence
                    and self._last_front_sequence - front_sequence
                    <= _FRAME_SEQUENCE_RESET_GAP
                )
            else:
                duplicate = timestamp == self._last_capture_unix_ms
            if duplicate:
                self._duplicate_skipped += 1
                return False
            if front_sequence > 0:
                self._last_front_sequence = front_sequence
            self._last_capture_unix_ms = timestamp
            self._capture_count += 1
            self._last_error = ""
            epoch = self._buffer_epoch
        state_started = time.monotonic()
        state = self.backend.get_state()
        state_ms = (time.monotonic() - state_started) * 1000.0
        self._last_stage_ms = (obs_ms, state_ms)
        pending = self._payload(timestamp, observation, state, epoch=epoch)
        writer = self._write_thread
        if writer is None or not writer.is_alive():
            # 写线程没在跑（单测直调 _capture；或线程异常退出）：就地落盘，保持
            # 旧语义——宁可这一拍慢，也不把帧丢在没人消费的队列里。
            stored = self._persist(pending)
            with self._lock:
                self._samples.append(stored)
                self._disk_bytes += stored.size_bytes
                self._prune_locked(timestamp)
            return True
        return self._enqueue(pending)

    def _run(self) -> None:
        """采样节拍：绝对时刻表 + 同帧去重（2026-09-11「相机链路丢帧」修复）。

        现场归因：相机源稳定 30Hz（camera-hub inbound msg/s front=29.7 /
        left=30.0 / right=30.0），单样本落盘 0.3ms（不是瓶颈），但录下来的样本
        只有 25.8Hz、mp4 里 14% 的槽位是补出来的重复帧。原因是旧循环「先干活
        再补睡」：wait = period − 本轮耗时，于是**每一轮都把自己的唤醒延迟累加
        进周期**（实测均值 ~5.5ms）——30Hz 的节拍稳定跑到 38.8ms，正好只能抓到
        33.33/38.8 = 86% 的相机帧。

        改成绝对时刻表（next_deadline += period）后，某一轮醒晚了下一轮就少睡
        对应的时间，滞后不再逐轮累积，长跑速率回到标称值；只有落后超过一个
        周期才重新锚定，避免长停顿之后的追帧突发。配合 _capture 的同帧去重，
        样本序列就此**锁在相机帧沿**上，而不是自由跑在自己的时钟上。"""
        next_deadline = time.monotonic()
        previous_sample_ms = 0
        while not self._stop_event.is_set():
            started = time.monotonic()
            with self._lock:
                period_s = 1.0 / self._sample_hz
                self._attempt_count += 1
            next_deadline += period_s
            failed = False
            stored = False
            try:
                stored = self._capture()
            except Exception as exc:
                failed = True
                with self._lock:
                    self._error_count += 1
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    self._prune_locked(int(time.time() * 1000))
            finished = time.monotonic()
            if stored:
                with self._lock:
                    sample_ms = self._last_capture_unix_ms
                interval_ms = (
                    float(sample_ms - previous_sample_ms)
                    if previous_sample_ms else 0.0)
                previous_sample_ms = sample_ms
                obs_ms, state_ms = self._last_stage_ms
                with self._lock:
                    self._cadence.append((
                        (finished - started) * 1000.0,
                        (started - (next_deadline - period_s)) * 1000.0,
                        interval_ms,
                        obs_ms,
                        state_ms,
                    ))
            wait_s = next_deadline - time.monotonic()
            if wait_s < -period_s:
                # 落后超过一个周期：重新锚定（长停顿/被抢占之后不追帧）。
                next_deadline = time.monotonic()
                wait_s = 0.0
            if failed:
                # 连续失败防牙膏轮询：仅在异常轮施加 50ms 底线。
                wait_s = max(0.05, wait_s)
            if self._idle_expired_locked(int(time.time() * 1000)):
                with self._lock:
                    self._idle_close_count += 1
                    sample_count = len(self._samples)
                self._self_stopped_unix_ms = int(time.time() * 1000)
                self._logger(
                    "replay_idle_closed",
                    idle_s=self._idle_close_s,
                    sample_count=sample_count,
                )
                self._stop_event.set()
                break
            self._stop_event.wait(max(0.0, wait_s))
        # 线程退出即注销自身（空闲收窗与 stop() 两条路径都走这里）：留着死亡
        # 引用不影响判活（status/start 都按 is_alive() 读），但会让下一次
        # start 的 already_running 判读多绕一层，容易看错。
        with self._lock:
            if self._thread is threading.current_thread():
                self._thread = None
        # 采样线程收尾：队列里已采到的帧全部落盘后才让写线程退出（stop 与空闲
        # 收窗两条路都经过这里）——落盘晚于收窗，但一帧不丢。
        self._finish_writer()

    def _clear_locked(self) -> None:
        """Detach the buffered samples and delete them on a background daemon thread.

        This runs on the task-takeover path (``start(clear_buffer=True)``), i.e.
        on the next run's ``/run`` request thread inside the motion process.  A
        141 s task at 30 Hz leaves ~4 200 sample directories (~4 GB, three JPEGs
        each) behind; ``shutil.rmtree``-ing them inline held ``self._lock`` for
        ~18 s and parked the next launch for that whole time (incident
        brain-8966b69c → brain-d514eff0: the next run's StartReplay did not take
        effect until 18.4 s after its ``/run`` was accepted).  Detaching the
        deque in-memory is O(1) under the lock; the slow disk work happens in a
        daemon thread that must never touch the store lock.

        Protected samples (a concurrent ``get_frame``/``stream`` read) are kept in
        the deque and on disk — they are skipped rather than raced, and the normal
        ``_prune_locked`` deletes them once the reader unprotects them.  New-run
        captures append to the *back* of the deque and are never touched by the
        purge (it only ever deletes the detached ``pending`` list).
        """
        # 队列里还没落盘的帧同属被清掉的窗口：整体作废（队列里的直接扔，写线程
        # 手里那帧按 epoch 丢弃）。它们从没落盘 = 没有 inode 需要删。
        self._buffer_epoch += 1
        if self._write_queue:
            self._write_cleared += len(self._write_queue)
            self._write_queue.clear()
            self._pending_bytes = 0
        pending: list[StoredSample] = []
        retained: deque[StoredSample] = deque()
        for sample in self._samples:
            if self._protected.get(sample.path, 0):
                retained.append(sample)
                continue
            self._disk_bytes = max(0, self._disk_bytes - sample.size_bytes)
            pending.append(sample)
        self._samples = retained
        if pending:
            self._purge_async_locked(pending)

    def _purge_async_locked(self, samples: Sequence[StoredSample]) -> None:
        """Delete ``samples`` off the caller's thread.  Caller holds ``_lock`` and
        has already detached the samples and decremented ``_disk_bytes``.

        共享收割哨兵：平台把上一 run 的帧样本拷进包时会在 replay root 落
        ``.harvesting``（见 platform/recordings.py 的 _mark_replay_harvest）。
        清扫线程在哨兵存续期间不删样本，否则下一 run 的 StartReplay 清扫会与
        平台拷帧竞态、删掉还没拷走的帧（回看视频整段缺失）。哨兵带 staleness
        上限，平台崩溃/残留不会永久阻塞清扫。"""
        to_delete = list(samples)
        marker = self.samples_dir.parent / _HARVEST_MARKER_NAME

        def _purge() -> None:
            for sample in to_delete:
                # A reader may have protected the dir between detach and delete;
                # skipping leaves a harmless orphan instead of racing the read.
                if self._protected.get(sample.path, 0):
                    continue
                self._await_harvest_clear(marker)
                shutil.rmtree(sample.path, ignore_errors=True)

        threading.Thread(
            target=_purge,
            name="robot-replay-purge",
            daemon=True,
        ).start()

    @staticmethod
    def _await_harvest_clear(marker: Path) -> None:
        """Block (on the purge daemon thread) until the platform's frame harvest
        sentinel is gone or stale.  Never raises, never holds the store lock."""
        while True:
            try:
                if not marker.exists():
                    return
                age_s = time.time() - marker.stat().st_mtime
            except OSError:
                return
            if age_s > _HARVEST_MARKER_STALE_S:
                # 平台崩溃/残留：按陈旧处理，回收磁盘，避免永久占用。
                return
            time.sleep(0.2)

    def _touch_read_locked(self) -> None:
        """Record one real consumption (frame/clip read); anonymous windows live on it."""
        self._last_read_unix_ms = int(time.time() * 1000)

    def _idle_expired_locked(self, now_unix_ms: int) -> bool:
        """Has an anonymous window been idle past idle_close_s (caller holds lock)?

        Owner-bound (run) windows are exempt: a run never reads frames while it
        records, so "no reads" is its normal state rather than idleness."""
        if self._idle_close_s <= 0 or self._owner:
            return False
        last = self._last_read_unix_ms or self._started_at_unix_ms
        if not last:
            return False
        return (now_unix_ms - last) >= int(self._idle_close_s * 1000)

    def start(
        self,
        *,
        window_s: float = 0.0,
        sample_hz: float = 0.0,
        clear_buffer: bool = False,
        owner: str = "",
    ) -> dict[str, Any]:
        owner = str(owner or "")
        with self._lock:
            if not owner and self._owner:
                # 会话被某 run 独占：匿名 start（横向工具/邻居 run 的收尾恢复）
                # 一律打回，窗口/节拍/缓冲/采样线程分毫不动。
                result = self._status_locked()
                result["denied"] = True
                self._logger("replay_denied", op="start", owner=self._owner)
                return result
            if owner:
                # 声明归属的 start 永远接管会话——新 run 由此从已收尾/泄漏的
                # 前任手里夺回 store（平台发车串行，无并发接管）。
                self._owner = owner
            if window_s:
                self._window_s = _window(window_s)
            if sample_hz:
                self._sample_hz = _rate(sample_hz)
            if clear_buffer:
                self._clear_locked()
            self._prune_locked(int(time.time() * 1000))
            # 开窗即计时：一次都没被读过的匿名窗口同样会在 idle_close_s 后自停。
            self._touch_read_locked()
            already_running = self._thread is not None and self._thread.is_alive()
            if not already_running:
                self._stop_event.clear()
                self._started_at_unix_ms = int(time.time() * 1000)
                # 写线程与采样线程同生命周期（曾存活的写线程直接续用）。
                self._writer_closing = False
                if (self._write_thread is None
                        or not self._write_thread.is_alive()):
                    self._write_thread = threading.Thread(
                        target=self._write_loop,
                        name="robot-replay-writer",
                        daemon=True,
                    )
                    self._write_thread.start()
                self._thread = threading.Thread(
                    target=self._run,
                    name="robot-replay-store",
                    daemon=True,
                )
                self._thread.start()
            result = self._status_locked()
            result["already_running"] = already_running
        self._logger(
            "replay_started",
            window_s=result["window_s"],
            sample_hz=result["sample_hz"],
            clear_buffer=clear_buffer,
            already_running=already_running,
            owner=self._owner or None,
        )
        return result

    def stop(self, *, clear_buffer: bool = False, owner: str = "") -> dict[str, Any]:
        owner = str(owner or "")
        with self._lock:
            if self._owner and owner != self._owner:
                # 非持有者停不下来：上一 run 的幂等收尾 stop 不得掐断下一 run
                # 的采样；匿名/横向 stop 在会话被占期间同样打回。
                result = self._status_locked()
                result["denied"] = True
                self._logger(
                    "replay_denied", op="stop",
                    owner=self._owner, caller=owner or None)
                return result
            thread = self._thread
            self._stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=40.0)
        # 采样线程退出时已抽干队列；这里再幂等收一次，兜住「采样线程从未启动/
        # 被强杀」时写线程留在后台的情况。
        self._finish_writer()
        with self._lock:
            if thread is None or not thread.is_alive():
                self._thread = None
            if clear_buffer:
                self._clear_locked()
            # 持有者自己的 stop 即交还会话（stop 成功 = 本会话录制结束）。
            self._owner = ""
            result = self._status_locked()
            result["cleared"] = clear_buffer
        self._logger("replay_stopped", clear_buffer=clear_buffer,
                     owner=owner or None)
        return result

    def _cadence_locked(self) -> dict[str, Any]:
        """节拍台账分位（调用方持锁）：采样线程到底慢在哪。

        body_ms = 单轮采样占地（取帧 + 读状态；落盘已移出到写线程）；obs_ms/
        state_ms = body 的两段拆分（谁在占时间一眼可见）；wake_latency_ms = 唤醒
        延迟（睡过头，GIL/CPU 争抢的直接读数）；sample_interval_ms = 相邻**入库
        样本**的时间戳间隔，effective_hz 就是录制真正达到的帧率，与标称
        sample_hz 一比即知丢了多少。"""
        rows = list(self._cadence)
        if not rows:
            return {}

        def pct(index: int, q: float) -> float:
            values = sorted(row[index] for row in rows if len(row) > index)
            return round(values[min(len(values) - 1, int(len(values) * q))], 2)

        intervals = [row[2] for row in rows if row[2] > 0]
        effective = None
        if intervals:
            effective = round(1000.0 / (sum(intervals) / len(intervals)), 2)
        result = {
            "frames": len(rows),
            "body_ms_p50": pct(0, 0.5),
            "body_ms_p90": pct(0, 0.9),
            "body_ms_max": round(max(row[0] for row in rows), 2),
            "wake_latency_ms_p50": pct(1, 0.5),
            "wake_latency_ms_p90": pct(1, 0.9),
            "sample_interval_ms_p50": pct(2, 0.5),
            "sample_interval_ms_p90": pct(2, 0.9),
            # 最长入库间隔（2026-09）：p90 看不到的那一次「画面停一拍」——
            # 现场「视频有一段不动」的量级就是它。
            "sample_interval_ms_max": round(max(intervals), 2) if intervals else None,
            "effective_hz": effective,
        }
        if any(len(row) > 4 for row in rows):
            # 分段归因（2026-09-12）：body 里到底是谁在占时间。
            result["obs_ms_p50"] = pct(3, 0.5)
            result["obs_ms_p90"] = pct(3, 0.9)
            result["state_ms_p50"] = pct(4, 0.5)
            result["state_ms_p90"] = pct(4, 0.9)
        write_ms = list(self._write_ms)
        if write_ms:
            ordered = sorted(write_ms)
            result["write_ms_p50"] = round(ordered[len(ordered) // 2], 2)
            result["write_ms_p90"] = round(
                ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))], 2)
            result["write_ms_max"] = round(ordered[-1], 2)
        return result

    def _status_locked(self) -> dict[str, Any]:
        running = self._thread is not None and self._thread.is_alive()
        reference = (
            int(time.time() * 1000)
            if running or not self._samples
            else self._samples[-1].timestamp_unix_ms
        )
        self._prune_locked(reference)
        count = len(self._samples)
        first = self._samples[0].timestamp_unix_ms if count else 0
        last = self._samples[-1].timestamp_unix_ms if count else 0
        return {
            "running": running,
            "window_s": self._window_s,
            "sample_hz": self._sample_hz,
            "sample_count": count,
            "buffered_s": round(max(0, last - first) / 1000.0, 3),
            "earliest_timestamp_unix_ms": first,
            "latest_timestamp_unix_ms": last,
            "disk_bytes": self._disk_bytes,
            "max_disk_bytes": self._max_disk_bytes,
            "started_at_unix_ms": self._started_at_unix_ms,
            "last_capture_unix_ms": self._last_capture_unix_ms,
            "attempt_count": self._attempt_count,
            "capture_count": self._capture_count,
            "error_count": self._error_count,
            "duplicate_skipped": self._duplicate_skipped,
            "last_error": self._last_error,
            "cadence": self._cadence_locked(),
            # 写线程台账（2026-09-12 采样/落盘解耦）：pending = 已采未落盘的帧，
            # write_dropped = 队列真被写满而丢掉的帧（正常情况下恒 0）。
            "pending_count": len(self._write_queue),
            "pending_bytes": self._pending_bytes,
            "pending_bytes_max": self._write_queue_bytes_max,
            "write_dropped": self._write_dropped,
            "write_cleared": self._write_cleared,
            "write_errors": self._write_errors,
            "idle_close_s": self._idle_close_s,
            "last_read_unix_ms": self._last_read_unix_ms,
            "idle_closed_count": self._idle_close_count,
            "self_stopped_unix_ms": self._self_stopped_unix_ms,
            "storage_path": str(self.root),
            # 录制会话归属（"" = 无独占/待机）；配合 denied 让调用方一眼分辨
            # 「被执行」与「被别人占着、原样打回」。
            "owner": self._owner,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def dump_status_json(self, path, *, extra: dict | None = None) -> dict[str, Any]:
        """把录制健康档写到 ``path``（收窗时调用，2026-09 现场要求）。

        为什么落盘而不是只走 RPC：`ReplayStatus` proto 里只有 5 个字段，
        `duplicate_skipped` / `write_dropped` / `cadence.effective_hz` 这些**已经
        算好**的数字在系统里没有任何出口——「这个 run 到底录了多少帧、丢在哪」
        只能靠翻 motion 的 stdout 日志。落一份 JSON 到 replay 根目录，由平台在
        冻结点随 trajectory.jsonl 一起拷进包（同一条既有通路、同一套新鲜度
        校验），数字就永久留在包里可查，且不需要动 proto。

        ``extra`` 由调用方补（相机线累计台账、生效配置）——本方法只保证
        「状态快照 + 写入时刻」这两件它自己知道的事。写失败由调用方决定是否
        上抛（收窗纪律：健康档写不出来不该让一次录制收尾失败）。"""
        payload = {
            "schema": "cerebellum-replay-status",
            "schema_version": 1,
            "written_at_unix_ms": int(time.time() * 1000),
            "status": self.status(),
        }
        if extra:
            payload.update(extra)
        target = Path(path)
        partial = target.with_name(
            f".{target.name}.{os.getpid()}.{threading.get_ident()}.partial")
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        partial.write_text(blob, encoding="utf-8")
        os.replace(partial, target)
        return {"ok": True, "path": str(target),
                "bytes": len(blob.encode("utf-8"))}

    @staticmethod
    def _nearest(samples: list[StoredSample], target: int) -> StoredSample:
        timestamps = [sample.timestamp_unix_ms for sample in samples]
        index = bisect.bisect_left(timestamps, target)
        candidates = samples[max(0, index - 1) : min(len(samples), index + 1)]
        return min(candidates, key=lambda sample: abs(sample.timestamp_unix_ms - target))

    def _protect(self, samples: list[StoredSample]) -> None:
        for sample in samples:
            self._protected[sample.path] = self._protected.get(sample.path, 0) + 1

    def _unprotect(self, samples: list[StoredSample]) -> None:
        for sample in samples:
            count = self._protected.get(sample.path, 0) - 1
            if count > 0:
                self._protected[sample.path] = count
            else:
                self._protected.pop(sample.path, None)
        reference = (
            int(time.time() * 1000)
            if self._thread is not None and self._thread.is_alive()
            else (self._samples[-1].timestamp_unix_ms if self._samples else 0)
        )
        self._prune_locked(reference)

    @staticmethod
    def _read(sample: StoredSample) -> dict[str, Any]:
        document = json.loads(
            (sample.path / "sample.json").read_text(encoding="utf-8")
        )
        return {
            "timestamp_unix_ms": sample.timestamp_unix_ms,
            "requested_delta_ms": 0,
            "images": {
                camera: {
                    **document["images"][camera],
                    "data": (sample.path / CAMERA_FILES[camera]).read_bytes(),
                }
                for camera in CAMERAS
            },
            "state": document["state"],
        }

    @staticmethod
    def _interpolate_state(low: dict[str, Any], high: dict[str, Any], alpha: float,
                           timestamp_unix_ms: int) -> dict[str, Any]:
        """Interpolate robot state between adjacent capture samples.

        Replay capture is intentionally lightweight (normally 5 Hz), while a
        joystick scrub can arrive at tens of Hz.  Returning the nearest sample
        made the arm hold the same target for several input events, which was
        perceived as a jumpy, stepped replay.  Interpolating the pose and
        gripper keeps the source capture rate independent from scrub smoothness.
        """
        alpha = max(0.0, min(1.0, float(alpha)))

        def blend(values_a, values_b):
            try:
                if len(values_a) != len(values_b):
                    return list(values_a)
                return [float(a) + (float(b) - float(a)) * alpha
                        for a, b in zip(values_a, values_b)]
            except (TypeError, ValueError):
                return list(values_a)

        def arm(name: str) -> dict[str, Any]:
            a = low.get(name) or {}
            b = high.get(name) or a
            pose = blend(a.get("end_pose", []), b.get("end_pose", a.get("end_pose", [])))
            # Normalize the interpolated quaternion to avoid introducing scale
            # into the command when adjacent orientations differ.
            if len(pose) >= 7:
                q = pose[3:7]
                norm = math.sqrt(sum(v * v for v in q))
                if norm > 1e-9:
                    pose[3:7] = [v / norm for v in q]
            result = dict(a)
            result["end_pose"] = pose
            try:
                result["gripper"] = float(a.get("gripper", 0.0)) + (
                    float(b.get("gripper", a.get("gripper", 0.0)))
                    - float(a.get("gripper", 0.0))) * alpha
            except (TypeError, ValueError):
                pass
            for key in ("joints_pos", "joints_vel", "joints_cur", "wrench_local"):
                if key in a and key in b:
                    result[key] = blend(a[key], b[key])
            return result

        return {
            "timestamp_unix_ms": int(timestamp_unix_ms),
            "backend": low.get("backend", high.get("backend", "")),
            "left": arm("left"),
            "right": arm("right"),
        }

    def get_frame(
        self,
        *,
        timestamp_unix_ms: int = 0,
        offset_ms: int = 0,
        interpolate: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            samples = list(self._samples)
            if not samples:
                raise RuntimeError("replay buffer is empty")
            self._touch_read_locked()
            base = int(timestamp_unix_ms) or samples[-1].timestamp_unix_ms
            target = base + int(offset_ms)
            index = bisect.bisect_left(
                [sample.timestamp_unix_ms for sample in samples], target
            )
            selected = self._nearest(samples, target)
            low = samples[max(0, index - 1)]
            high = samples[min(len(samples) - 1, index)]
            protected = [selected]
            if low.path != selected.path:
                protected.append(low)
            if high.path not in {sample.path for sample in protected}:
                protected.append(high)
            self._protect(protected)
        try:
            result = self._read(selected)
            if (interpolate and low.timestamp_unix_ms < target < high.timestamp_unix_ms
                    and high.timestamp_unix_ms > low.timestamp_unix_ms):
                lower = self._read(low)
                upper = self._read(high)
                alpha = ((target - low.timestamp_unix_ms)
                         / (high.timestamp_unix_ms - low.timestamp_unix_ms))
                result["state"] = self._interpolate_state(
                    lower["state"], upper["state"], alpha, target
                )
                # Keep the public sample timestamp backward-compatible (it is
                # the selected disk sample), while exposing the exact virtual
                # cursor used by smooth scrubbing to the controller.
                result["interpolated_timestamp_unix_ms"] = target
                # Preserve the nearest-sample quantization error for clients
                # that display it, even though the state itself is smoothly
                # interpolated at the requested timestamp.
                result["requested_delta_ms"] = selected.timestamp_unix_ms - target
            else:
                result["requested_delta_ms"] = selected.timestamp_unix_ms - target
            result["requested_timestamp_unix_ms"] = target
            return result
        finally:
            with self._lock:
                self._unprotect(protected)

    def stream(
        self,
        *,
        start_timestamp_unix_ms: int = 0,
        start_offset_ms: int = 0,
        duration_ms: int = 0,
        max_samples: int = 1000,
    ) -> Iterator[dict[str, Any]]:
        duration_ms = int(duration_ms)
        max_samples = int(max_samples or 1000)
        if duration_ms < 0 or duration_ms > 3_600_000:
            raise ValueError("duration_ms must be in [0, 3600000]")
        if not 1 <= max_samples <= 10_000:
            raise ValueError("max_samples must be in [1, 10000]")
        with self._lock:
            available = list(self._samples)
            if not available:
                raise RuntimeError("replay buffer is empty")
            self._touch_read_locked()
            earliest = available[0].timestamp_unix_ms
            latest = available[-1].timestamp_unix_ms
            if start_timestamp_unix_ms:
                start = int(start_timestamp_unix_ms) + int(start_offset_ms)
            elif start_offset_ms:
                start = latest + int(start_offset_ms)
            else:
                start = earliest
            end = min(latest, start + duration_ms) if duration_ms else latest
            selected = [
                sample
                for sample in available
                if start <= sample.timestamp_unix_ms <= end
            ][:max_samples]
            if not selected:
                selected = [self._nearest(available, start)]
            self._protect(selected)
        try:
            for sample in selected:
                with self._lock:
                    # 长片段边发边续命：别在客户端正读到一半时把窗口收了。
                    self._touch_read_locked()
                result = self._read(sample)
                result["requested_timestamp_unix_ms"] = start
                yield result
        finally:
            with self._lock:
                self._unprotect(selected)

    def close(self) -> None:
        # 进程级关停不属于「横向写」：带上会话当前归属走持有者通道，任务
        # 独占期间也能优雅停（匿名 stop 会被归属保护打回——那是对的，
        # 但 shutdown 不能因此留下采样线程）。
        with self._lock:
            owner = self._owner
        self.stop(clear_buffer=False, owner=owner)


__all__ = ["CAMERAS", "ReplayStore", "StoredSample"]
