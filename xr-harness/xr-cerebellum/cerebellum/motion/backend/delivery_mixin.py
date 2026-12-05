#!/usr/bin/env python3
"""位姿投递台账（DeliveryMixin）：轨迹录制钩子与事件/统计读口。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。供回放与复盘核对「命令到底发出去没有」。"""

import threading
from typing import Callable, Mapping, Protocol, Sequence

from .core import _teleop_frame_worth_recording

class DeliveryMixin:
    """投递台账与录制钩子（原 1273-1276 / 2151-2176 段）。"""

    def set_trajectory_recorder(self, recorder: Callable[..., None] | None) -> None:
        """Install/remove the task trajectory sink used by formal teleop."""
        self._trajectory_recorder = recorder if callable(recorder) else None


    def _journal_pose_delivery(self, event: str, seq: int,
                               ts_unix_ms: int = 0) -> None:
        """发布事实台账（t_consume 真源）：published=真上总线（带墙钟）、
        superseded=入队后被更新帧顶替从未发送、dropped_takeover=交接期被安全
        丢弃、publish_failed=DDS 抛出。controller 在 chunk 边界回读。"""
        with self._pose_delivery_lock:
            self._pose_delivery_journal.append({
                "event": event,
                "seq": int(seq),
                "ts_unix_ms": int(ts_unix_ms),
            })
            condition = getattr(self, "_pose_delivery_condition", None)
            if condition is not None:
                condition.notify_all()

    def pose_delivery_events(self, *, after_seq: int = 0) -> list[dict]:
        """返回 seq > after_seq 的发布事实（按发生顺序）。"""
        with self._pose_delivery_lock:
            return [entry for entry in self._pose_delivery_journal
                    if entry["seq"] > int(after_seq)]

    # 注：发布节奏台账（pose_publish_timing / _note_pose_publish）只住在
    # PoseMixin —— 采样在它的发布线程里，MRO 上 PoseMixin 又先于本 mixin，
    # 放两份只会多一份永远不生效的副本。上面这三个方法是拆分前的重复实现，
    # 照旧保持逐字一致。
    def pose_delivery_stats(self) -> dict:
        return {
            "pose_cmd_seq": self._pose_cmd_seq,
            "superseded_total": self._pose_superseded_total,
            "dropped_takeover_total": self._pose_dropped_takeover_total,
            "publish_failed_total": self._pose_publish_failed_total,
        }
