#!/usr/bin/env python3
"""VLA activity status — the shared, dependency-free reader every watcher head
uses to describe THIS run's VLA loop into its task_result mail.

Versioning note: watcher/judge_one_mixin.py (the Kimi VLM judge) owns the original
implementation; it was extracted here so human_watcher.py (the 人工判定 head)
can report the IDENTICAL `vla` envelope without importing the watcher package's
K3/grpc dependency chain. The judge prompts ($vla_status) and the mail schema
read the same fields on every watcher head, so an early VLA/control-link death
never reads as 'the task simply didn't finish'.
"""
import json
import os
import re
import time

__all__ = ["VlaStatus", "_tail_lines"]


def _tail_lines(path, max_bytes=32768):
    """Last ~max_bytes of a growing log, split into lines; [] when absent/unreadable."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(-max_bytes, os.SEEK_END)
            data = f.read()
        return data.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


class VlaStatus:
    """Best-effort view of THIS run's VLA loop (the motion_loop stdout log + the
    cerebellum-written exit JSON), refreshed on every read. Answers two questions:
    is it producing work (phase events / cycles flowing) and has it died (exit JSON /
    traceback tail). The judge prompt quotes the one-liner so 'the arm hasn't moved'
    is judged against whether the VLA/control link even commanded motion yet, and the
    task_result mail carries the structured snapshot so an early infrastructure death
    never reads as 'the task simply didn't finish'."""

    def __init__(self, log_path="", exit_file=""):
        self.log_path = log_path or None
        self.exit_file = exit_file or None

    def snapshot(self):
        info = {"available": False, "cycles_validated": 0, "cycles_completed": 0,
                "last_phase": "", "age_s": None, "exited": False, "rc": None,
                "exited_age_s": None, "error_tail": ""}
        if self.log_path:
            lines = _tail_lines(self.log_path)
            if lines:
                info["available"] = True
                err_start = -1
                for i, line in enumerate(lines):
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        if s.startswith("Traceback") and err_start < 0:
                            err_start = i
                        continue
                    ph = ev.get("phase", "")
                    if ph:
                        info["last_phase"] = ph
                        if ph == "cycle_validated":
                            info["cycles_validated"] += 1
                        elif ph == "cycle_complete":
                            info["cycles_completed"] += 1
                if err_start >= 0:
                    info["error_tail"] = self._error_tail(lines[err_start:])
                try:
                    info["age_s"] = round(time.time() - os.path.getmtime(self.log_path), 1)
                except OSError:
                    pass
        if self.exit_file:
            try:
                with open(self.exit_file, "r", encoding="utf-8") as f:
                    ex = json.load(f)
                info["exited"] = True
                info["rc"] = ex.get("rc")
                exited_at = ex.get("exited_at")
                if isinstance(exited_at, (int, float)):
                    info["exited_age_s"] = round(time.time() - exited_at, 1)
            except (OSError, ValueError):
                pass
        return info

    @staticmethod
    def _error_tail(tb_lines):
        """Extract the clue from a traceback block: the FIRST exception line (the primary
        failure — later tracebacks are 'while handling' cleanup noise), plus the gRPC
        `details = "..."` payload when present (that's where e.g. 'No recent end_pose
        data available' lives)."""
        exc_line, details = "", ""
        grab_details = False
        for raw in tb_lines[1:]:
            s = raw.strip()
            if not exc_line and re.match(r"^[\w.]+(Error|Exception|Interrupt|Timeout)\b", s):
                exc_line = s[:160]
                grab_details = True
                continue
            if grab_details and not details:
                m = re.search(r'details\s*=\s*"([^"]{1,120})"', s)
                if m:
                    details = m.group(1)[:120]
                    break
        if exc_line and details:
            return f"{exc_line} | details: {details}"
        # No recognizable exception line: fall back to the last non-empty line.
        non_empty = [l.strip() for l in tb_lines if l.strip()]
        return exc_line or (non_empty[-1][:200] if non_empty else "")

    def _fmt(self, zh):
        """One-line status; zh=False for the judge prompt (English), True for the mail report."""
        info = self.snapshot()
        if not info["available"] and not info["exited"]:
            return ("未知（本任务未配置 VLA 日志来源）" if zh else "unknown (no VLA log source)"
                    ) if not self.log_path else (
                    "尚未产生日志（VLA 循环启动中）" if zh else "no log yet (VLA loop still starting up)")
        phase = info["last_phase"] or "?"
        act = f"cycle_complete×{info['cycles_completed']}" if zh else \
              f"cycle_complete x{info['cycles_completed']}"
        age = f"，最近日志 {info['age_s']}s 前" if zh and info["age_s"] is not None else \
              f", last log {info['age_s']}s ago" if info["age_s"] is not None else ""
        if info["exited"]:
            rc = info["rc"]
            rc_txt = f"rc={rc}" if rc is not None else ("退出码未知" if zh else "rc unknown")
            when = f"，{info['exited_age_s']}s 前" if zh and info["exited_age_s"] is not None else \
                   f", {info['exited_age_s']}s ago" if info["exited_age_s"] is not None else ""
            if rc == 0 and not info["error_tail"]:
                head = f"VLA 循环已正常退出（{rc_txt}{when}；cycle 用尽或被请求停止）" if zh else \
                       f"VLA loop EXITED cleanly ({rc_txt}{when}; cycle budget done or stop requested)"
            else:
                head = f"VLA 循环已异常退出（{rc_txt}{when}）" if zh else \
                       f"VLA loop EXITED abnormally ({rc_txt}{when})"
            err = f"；最后错误：{info['error_tail']}" if zh else \
                  f"; last error: {info['error_tail']}" if info["error_tail"] else ""
            return f"{head}；最后阶段={phase}{age}{err}" if zh else \
                   f"{head}; last phase={phase}{age}{err}"
        head = f"VLA 循环运行中：{act}{age}（阶段={phase}）" if zh else \
               f"VLA loop running: {act}{age} (phase={phase})"
        if info["cycles_completed"] == 0:
            head += ("；尚无任何动作执行完成，机械臂不动属正常现象" if zh else
                     "; no action chunk has finished executing yet — a motionless arm is EXPECTED at this stage")
        elif info["age_s"] is not None and info["age_s"] > 10:
            head += ("；超过 10s 无新日志，疑似卡住" if zh else
                     "; NO new VLA log for >10s — possibly stuck")
        return head

    def prompt_line(self):
        return self._fmt(zh=False)

    def report_line(self):
        return self._fmt(zh=True)
