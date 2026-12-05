"""手眼自动标定（face/head 相机 ↔ 基座系）：彩色标记球随臂走网格 → Kabsch 解。

物理模型：face/head 相机为 RGB-D。操作员把一颗亮色标记球贴在某臂夹爪末
端，标定线程让该臂在厂商 workspace 内缩的安全盒里按蛇形网格缓慢移动
（姿态全程恒定——标记偏移在基座系不变，求解会把它吸进平移项，无需预先
量标记位置），每点停留采样若干帧。每帧做 HSV 彩色分割找最大团块，质心
像素 + 邻域深度中位数经内参反投影成相机系 3D 点，与厂商 FK 报的基座系三
元组配成对应点对；≥3 点（实际 ≥6 灰色点）Kabsch/SVD 求解 R,t 即
camera_from_neutral——与回放「轨迹叠加」（settings.trajectory_overlay）
消费的手眼矩阵完全同向（基座系末端点 → face 相机系 → 针孔像素）。

依赖隔离：本模块纯函数（解包/检测/求解/规划）不 import motion.proto/
serializing 层，单测（tests/test_hand_eye_calibration.py）免 gRPC 生成件
直跑；controller 只在 start/status/cancel 三个方法里调本模块。
"""
from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass, field

import numpy as np

# 彩色标记 HSV 量程（OpenCV HSV：H∈[0,179]，S,V∈[0,255]）。保守取高饱和，
# 形心由最大连通团块计——背景里零散同色像素不进团块（面积门）。
HSV_MARKERS = {
    # 红色跨 H 轴两端，两段取并集。
    "red": ((0, 120, 80), (12, 255, 255), (165, 120, 80), (179, 255, 255)),
    "orange": ((8, 150, 100), (22, 255, 255), None, None),
    "yellow": ((22, 150, 120), (38, 255, 255), None, None),
    "green": ((40, 130, 90), (85, 255, 255), None, None),
    "blue": ((95, 140, 90), (130, 255, 255), None, None),
}

# 请求参数钳带：速度与安全盒由代码硬钳，客户端只许在带内微调。
_SPEED_MIN_MPS = 0.01
_SPEED_MAX_MPS = 0.08
_SPEED_DEFAULT_MPS = 0.04
# 预留边距：标定点与厂商 workspace 边界的净空（臂不贴边）。
_BOX_MARGIN_M = 0.05


@dataclass(frozen=True)
class Intrinsics:
    """face/head 相机内参（平台 settings 的值经请求下发，不信客户端自报）。"""
    fx: float
    fy: float
    cx: float
    cy: float


def _as_pose7(values) -> tuple[float, ...]:
    pose = tuple(float(v) for v in values)
    if len(pose) != 7 or not all(math.isfinite(v) for v in pose):
        raise ValueError("arm end_pose must contain seven finite values")
    return pose


def _dist(a, b) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


# ── 压缩深度解包 ───────────────────────────────────────────────────────────────

def decode_depth_m(data: bytes):
    """厂商 compressedDepth（PNG16 / 16UC1）→ 米制 float32 数组；坏帧 → None。

    RealSense 层惯例 = 毫米 PNG；0 / 65535 视作无效（NODATA）。单位经
    depth_scale_m 带内校正（默认 1e-3）。"""
    if not data:
        return None
    import cv2  # 延迟 import：免 cv2 环境（纯解算单测）也能 import 本模块
    raw = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(raw, cv2.IMREAD_UNCHANGED)
    if img is None or img.ndim != 2:
        return None
    return img.astype(np.float32) * 1e-3


def decode_rgb(data: bytes):
    """厂商 compressed RGB（jpeg/png 字节）→ BGR 帧；坏帧 → None。"""
    if not data:
        return None
    import cv2
    raw = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    return img if (img is not None and img.ndim == 3) else None


# ── HSV 彩色标记检测 ───────────────────────────────────────────────────────────

def detect_marker(rgb_bytes, depth_m, color: str, intr: Intrinsics,
                  min_area_px: int = 40) -> dict | None:
    """在 RGB 帧上找彩色标记球 → 像素质心 + 深度邻域中位数 → 相机系 3D 点。

    返回 None 的理由分三档（检测日志里区分「没看到球 / 球上没深度 / 团块太
    小」），调用侧按失败理由决定是否采样重试；成功输出面积/深度散布供
    向导展示质量。深度取团块 3×3 邻域内 [0.15, 2.5]m 有效值中位数——
    RealSense 结构光在亮球边缘的空洞由邻域中位数吸收。"""
    import cv2
    if color not in HSV_MARKERS:
        raise ValueError(f"unknown marker color: {color}")
    img = decode_rgb(rgb_bytes)
    if img is None:
        return {"reason": "rgb_decode_failed"}
    if depth_m is None:
        return {"reason": "depth_unavailable"}
    (lo1, hi1, lo2, hi2) = HSV_MARKERS[color]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array(lo1, dtype=np.uint8),
                       np.array(hi1, dtype=np.uint8))
    if lo2 is not None:
        mask = cv2.bitwise_or(mask, cv2.inRange(
            hsv, np.array(lo2, dtype=np.uint8), np.array(hi2, dtype=np.uint8)))
    # 形态学开闭：消孤点、并团块（标定球约 8–40 px 直径）。
    kernel = np.ones((3, 3), dtype=np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    count, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    if count <= 1:
        return {"reason": "marker_not_found"}
    # 跳过背景行（index 0）；最大团块即标定球（面积门拒绝反光碎块）。
    best = int(np.argmax(stats[1:, cv2.CC_STAT_AREA]) + 1)
    area = int(stats[best, cv2.CC_STAT_AREA])
    if area < min_area_px:
        return {"reason": "blob_too_small", "area": area}
    u, v = (float(centroids[best][0]), float(centroids[best][1]))
    h, w = depth_m.shape
    u0, u1 = max(0, int(u) - 1), min(w, int(u) + 2)
    v0, v1 = max(0, int(v) - 1), min(h, int(v) + 2)
    neighborhood = depth_m[v0:v1, u0:u1].ravel()
    valid = neighborhood[(neighborhood > 0.15) & (neighborhood < 2.5)]
    if valid.size < 2:
        return {"reason": "no_depth_on_blob", "area": area, "u": u, "v": v}
    depth = float(np.median(valid))
    spread = float(np.max(valid) - np.min(valid))
    point = (float((u - intr.cx) * depth / intr.fx),
             float((v - intr.cy) * depth / intr.fy),
             depth)
    return {"reason": None, "u": u, "v": v, "depth_m": depth,
            "area": area, "depth_spread_m": spread, "camera_xyz": point}


# ── Kabsch 刚性求解（numpy SVD） ───────────────────────────────────────────────

def solve_camera_from_neutral(pairs, intr: Intrinsics):
    """点对 [(neutral_xyz, camera_xyz), ...] → 4×4 相机从基座系位姿矩阵。

    绝对定向：centroid 对齐 → SVD → R=V·diag(1,1,det(V·Uᵀ))·Uᵀ（反射修正），
    t=q̄−R·p̄；行列式容差 1e-3。intr 参数解本函数不使用（像素残差由
    pixel_residuals 另算），保留签名便于后续加权/Kabsch-ML 扩展。≥3 点
    （调用侧要求 ≥6）。"""
    del intr
    if len(pairs) < 3:
        raise ValueError("need at least 3 point pairs")
    src = np.array([p for p, _q in pairs], dtype=np.float64)
    dst = np.array([q for _p, q in pairs], dtype=np.float64)
    p_mean = src.mean(axis=0)
    q_mean = dst.mean(axis=0)
    src_c = src - p_mean
    dst_c = dst - q_mean
    h_mat = src_c.T @ dst_c
    u_m, _s, vt = np.linalg.svd(h_mat)
    d_fix = np.diag([1.0, 1.0, np.linalg.det(vt.T @ u_m.T)])
    rot = vt.T @ d_fix @ u_m.T
    if abs(np.linalg.det(rot) - 1.0) > 1e-3:
        raise ValueError("Kabsch reflection fix failed")
    trans = q_mean - rot @ p_mean
    mat = np.eye(4)
    mat[:3, :3] = rot
    mat[:3, 3] = trans
    return mat


def pixel_residuals(matrix16, pairs_pixels, intr: Intrinsics):
    """matrix16（16 行主序 camera_from_neutral）× [(neutral, (u,v)), ...]
    → 每点像素残差（重投影与实测质心的欧氏距）。"""
    mat = np.array(matrix16, dtype=np.float64).reshape(4, 4)
    out = []
    for neutral, (u_meas, v_meas) in pairs_pixels:
        src = np.array([float(neutral[0]), float(neutral[1]),
                        float(neutral[2]), 1.0])
        point = mat @ src
        z_c = float(point[2])
        u = intr.fx * float(point[0]) / z_c + intr.cx
        v = intr.fy * float(point[1]) / z_c + intr.cy
        out.append(math.hypot(u - u_meas, v - v_meas))
    return out


# ── 标定路径规划（安全盒 + 蛇形排序 + 末端钳速插值） ─────────────────────────────

def build_waypoints(workspace_min, workspace_max, count_xyz=(3, 2, 2),
                    margin_m: float = _BOX_MARGIN_M):
    """厂商 workspace 统一内缩 margin 后取 count_xyz 网格（蛇形：相邻点欧氏距
    尽量短，行进总长约网格遍历的下界）；盒太小（任一轴 < 2·margin+0.05m）
    → 空（运动侧据此拒单，而不是贴着边跑）。"""
    lo = [workspace_min[i] + margin_m for i in range(3)]
    hi = [workspace_max[i] - margin_m for i in range(3)]
    if any(hi[i] - lo[i] < 0.05 for i in range(3)):
        return []
    xs = np.linspace(lo[0], hi[0], count_xyz[0])
    ys = np.linspace(lo[1], hi[1], count_xyz[1])
    zs = np.linspace(lo[2], hi[2], count_xyz[2])
    # 蛇形连续性规则：y/z 反向只改行序，x 的翻转只按「遍历行号」奇偶
    # （行号与起始点无关）——否则换层时 x 会被双重取反，出现一个长跳段。
    points = []
    for zi, z in enumerate(zs):
        y_seq = list(reversed(list(ys))) if zi % 2 else list(ys)
        for yi, y in enumerate(y_seq):
            x_seq = list(reversed(list(xs))) if yi % 2 else list(xs)
            for x in x_seq:
                points.append((float(x), float(y), float(z)))
    return points


def lerp_pose(from_pose, to_xyz, fraction) -> tuple:
    """末端位姿线性插值（只在 xyz 三维——姿态全程恒定，四元数原样透传）。"""
    f = min(1.0, max(0.0, float(fraction)))
    return tuple(
        float(from_pose[i]) + (to_xyz[i] - from_pose[i]) * f if i < 3
        else float(from_pose[i]) for i in range(7))


# ── 标定管线状态机（controller 持有一个实例） ───────────────────────────────────

@dataclass
class _CalibPoint:
    index: int
    target: tuple
    # moving → sampling → ok | sample_failed | skipped_unreachable
    phase: str = "pending"
    neutral_xyz: tuple | None = None      # 采样时刻的厂商 FK 真值
    measurements: list = field(default_factory=list)  # (u,v,camera_xyz,area)
    camera_xyz: tuple | None = None       # 多帧 3D 中位数
    median_px: tuple | None = None        # 多帧像素质心中位数（残差显示用）
    residual_px: float | None = None
    reason: str | None = None


class HandEyeCalibrationRun:
    """一次手眼标定：worker 线程走网格、慢速移动、采样、求解。
    线程模型与 replay/pose_track 同款 daemon；状态读走 status()（锁内快照），
    取消置 stop_event（move 循环每拍检查 + 帧间检查）。
    """

    SETTLE_S = 0.5              # 到位后停稳再采样（结构光/柔性振动余振）
    SAMPLES_PER_POINT = 4       # 每点采 4 帧（10Hz × 0.4s）
    MIN_FRAMES_OK = 2           # ≥2 帧同指（中位数）才算有效点
    MIN_PAIRS_SOLVE = 6         # 求解最少有效点对（Kabsch 数学下界 3）

    def __init__(self, controller, *, arm: str, color: str,
                 intrinsics: Intrinsics, speed_mps: float,
                 slow_ratio: float = 0.25):
        if arm not in ("left", "right"):
            raise ValueError("arm must be left or right")
        if color not in HSV_MARKERS:
            raise ValueError(f"unknown marker color: {color}")
        self._ctl = controller
        self._backend = controller.backend
        self._config = controller.config
        self._logger = controller._logger
        self.arm = arm
        self.color = color
        self.intr = intrinsics
        # 速度硬钳：客户端建议速度压进 [0.01, 0.08] m/s（默认 0.04），再乘
        # slow_ratio（默认 0.25 —— 标定用匀速慢档，采样与视觉余振都吃得住）。
        clamped = min(_SPEED_MAX_MPS, max(_SPEED_MIN_MPS, float(speed_mps)))
        self.speed_mps = max(0.002, clamped * float(slow_ratio))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._waypoints = [_CalibPoint(index=i, target=t) for i, t in
                           enumerate(build_waypoints(self._config.workspace_min,
                                                     self._config.workspace_max))]
        if not self._waypoints:
            raise ValueError(
                "workspace too small for a calibration grid "
                f"(min {list(self._config.workspace_min)}, "
                f"max {list(self._config.workspace_max)}, margin "
                f"{_BOX_MARGIN_M}m)")
        self._result: dict | None = None
        self._error: str | None = None
        self._finished = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="hand-eye-calibration", daemon=True)

    # -- 对外表面 ----------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self, why: str) -> None:
        self._stop.set()
        self._logger.write("hand_eye_stop", reason=why)

    def status(self) -> dict:
        with self._lock:
            points = [{
                "index": p.index,
                "target": list(p.target),
                "phase": p.phase,
                "neutral_xyz": list(p.neutral_xyz) if p.neutral_xyz else None,
                "camera_xyz": list(p.camera_xyz) if p.camera_xyz else None,
                "residual_px": p.residual_px,
                "reason": p.reason,
            } for p in self._waypoints]
            done = sum(1 for p in self._waypoints if p.phase == "ok")
            sampled = sum(1 for p in self._waypoints
                          if p.phase in ("ok", "sample_failed",
                                         "skipped_unreachable"))
            active = next((p.index for p in self._waypoints
                           if p.phase in ("moving", "sampling")), None)
            return {
                "busy": not self._finished.is_set(),
                "arm": self.arm, "color": self.color,
                "speed_mps": round(self.speed_mps, 4),
                "points": points, "done": done, "sampled": sampled,
                "active_waypoint": active,
                "error": self._error,
                "result": self._result,
            }

    # -- 内部管线 ----------------------------------------------------

    def _arm_pose(self):
        state = self._backend.get_state()
        return _as_pose7(getattr(state, self.arm).end_pose)

    def _clamp_to_workspace(self, pose7):
        """中性坐标硬钳到厂商 workspace（发令前最后一道闸）。xyz 三轴
        clamp；姿态不动。点本来就从网格来、绝不会越界——这是防御。"""
        lo, hi = self._config.workspace_min, self._config.workspace_max
        return tuple(
            min(max(pose7[i], lo[i]), hi[i]) if i < 3
            else float(pose7[i]) for i in range(7))

    def _move_to(self, point: _CalibPoint) -> bool:
        """匀速线性线段 → 目标点（仅本臂位移，双臂位姿每拍直读）。
        取消/异常 → False。"""
        start = self._arm_pose()
        dist = _dist(start[:3], point.target)
        # 每拍 25ms、每拍位移 = speed×25ms（→ 40Hz 下发；本段 dt 不挂在
        # 100Hz 控制节拍上，慢档下厂商伺服富余）。
        steps = max(2, int(math.ceil(dist / max(0.001, self.speed_mps * 0.025))))
        for k in range(1, steps + 1):
            if self._stop.is_set():
                return False
            pose = self._clamp_to_workspace(
                lerp_pose(start, point.target, k / steps))
            other = "left" if self.arm == "right" else "right"
            other_pose = _as_pose7(getattr(self._backend.get_state(), other)
                                   .end_pose)
            args = (pose, other_pose) if self.arm == "left" \
                else (other_pose, pose)
            self._backend.send_arm_end_pose(*args)
            time.sleep(0.025)
        return True

    def _sample_point(self, point: _CalibPoint) -> bool:
        """就位采样：停 SETTLE_S → 10Hz × SAMPLES_PER_POINT 帧 HSV 检测；
        ≥MIN_FRAMES_OK 帧有效 → camera_xyz 取逐帧 3 维中位数。"""
        time.sleep(self.SETTLE_S)
        measurements = []
        for _ in range(self.SAMPLES_PER_POINT):
            if self._stop.is_set():
                return False
            obs = self._backend.get_obs(rgb_only=False)
            detect = detect_marker(
                obs.camera_front.data if obs.camera_front else b"",
                decode_depth_m(obs.depth.data if obs.depth else b""),
                self.color, self.intr)
            if detect and detect.get("reason") is None:
                measurements.append((detect["u"], detect["v"],
                                     detect["camera_xyz"], detect["area"]))
            time.sleep(0.1)
        if len(measurements) < self.MIN_FRAMES_OK:
            return False
        med = tuple(float(np.median([m[2][i] for m in measurements]))
                    for i in range(3))
        med_px = (float(np.median([m[0] for m in measurements])),
                  float(np.median([m[1] for m in measurements])))
        with self._lock:
            point.neutral_xyz = self._arm_pose()[:3]
            point.camera_xyz = med
            point.median_px = med_px
            point.measurements = measurements
        return True

    def _run(self) -> None:
        stuck = 0
        try:
            for point in self._waypoints:
                if self._stop.is_set():
                    break
                with self._lock:
                    point.phase = "moving"
                try:
                    moved = self._move_to(point)
                except Exception as exc:  # noqa: BLE001
                    self._logger.write("hand_eye_move_failed",
                                       index=point.index,
                                       error=f"{type(exc).__name__}: {exc}")
                    with self._lock:
                        point.phase = "skipped_unreachable"
                        point.reason = "move_failed"
                    continue
                if not moved:
                    break  # stop 取消——剩余点不再尝试
                with self._lock:
                    point.phase = "sampling"
                try:
                    ok = self._sample_point(point)
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    self._logger.write("hand_eye_sample_failed",
                                       index=point.index,
                                       error=f"{type(exc).__name__}: {exc}")
                with self._lock:
                    point.phase = "ok" if ok else "sample_failed"
                    if not ok:
                        point.reason = "marker_sample_failed"
                        stuck += 1
            pairs = [(p.neutral_xyz, p.camera_xyz)
                     for p in self._waypoints if p.phase == "ok"
                     and p.neutral_xyz and p.camera_xyz]
            pair_pixels = [(p.neutral_xyz, p.median_px)
                           for p in self._waypoints if p.phase == "ok"
                           and p.median_px]
            if len(pairs) < self.MIN_PAIRS_SOLVE:
                raise RuntimeError(
                    f"only {len(pairs)} usable waypoints after the run "
                    f"(need ≥{self.MIN_PAIRS_SOLVE})——标记球看不见/深度空/")
            # 求解（求解失败 = 负行列式/病态网格 → 参数错抛到外层成 error）。
            mat = solve_camera_from_neutral(pairs, self.intr)
            residues = pixel_residuals(
                [float(v) for v in mat.reshape(4, 4).ravel()],
                pair_pixels, self.intr)
            rms = math.sqrt(sum(r * r for r in residues) /
                            max(1, len(residues)))
            ok_points = [p for p in self._waypoints if p.phase == "ok"]
            for p, r in zip(ok_points, residues):
                p.residual_px = round(r, 2)
            self._result = {
                "camera_from_neutral": [round(float(v), 6)
                                        for v in mat.reshape(4, 4).ravel()],
                "rms_px": round(rms, 2),
                "pairs": len(pairs),
                "rejected": len(self._waypoints) - len(pairs),
            }
            self._logger.write("hand_eye_done", arm=self.arm, **self._result)
        except Exception as exc:  # noqa: BLE001
            self._error = f"{type(exc).__name__}: {exc}"
            self._logger.write("hand_eye_error", error=self._error, stuck=stuck)
        finally:
            self._finished.set()


def solve_and_project(pairs, intr: Intrinsics):
    """纯函数测试口：点对 → (matrix16 平展)——求解本身不含像素语义，
    残差请用 pixel_residuals 自行计算（保持函数正交）。"""
    mat = solve_camera_from_neutral(pairs, intr)
    return [float(v) for v in mat.reshape(4, 4).ravel()]
