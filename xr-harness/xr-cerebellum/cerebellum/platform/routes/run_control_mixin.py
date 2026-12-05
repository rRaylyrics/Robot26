#!/usr/bin/env python3
"""运行控制与人工判定域（RunControlMixin）：停机/终止、暂停恢复、关节归零、接管与
接管理由、人工辅助与弹窗、人工判定、纠偏与 hold。

从 platform/server.py 的 Handler._do_POST_unlocked（2026-09 拆分）整段搬出：语句逐行未改，
只去掉一层方法体缩进；分发处改成一次 self._post_run_control(path, req, bad_json) 调用。
本域是全平台唯一的运行状态入口——停机权与接管都在这里收口。

依赖纪律：模块层不许 import server；server 侧工具经 _srv() 延迟取（保住补丁语义）。"""

import os
from typing import Any



def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    return sys.modules['server']


class RunControlMixin:
    """原 Handler._do_POST_unlocked 的对应段（2026-09 拆分，语句逐行搬运）。"""

    def _post_run_control(self, path, req, bad_json) -> bool:
        """Handle one route of this domain; True = 已处理（响应已发出）。"""

        if path == "/stop":
            payload, code = _srv()._stop_request_payload(req)
            self._send(code, payload)
            return True
        if path == "/shutdown":
            payload, code = _srv()._shutdown_payload(str(req.get("reason", "")))
            self._send(code, payload)
            return True
        if path == "/joint_zero":
            machine_id = None
            if "machine_id" in req:
                machine_id = req.get("machine_id")
                if not isinstance(machine_id, str) or not machine_id.strip():
                    self._send(400, {
                        "ok": False, "code": "invalid_machine_id",
                        "error": "machine_id 必须是非空字符串"})
                    return True
                machine_id = machine_id.strip()
            duration_s = None
            if "duration_s" in req:
                duration_s = req.get("duration_s")
                if (isinstance(duration_s, bool)
                        or not isinstance(duration_s, (int, float))):
                    self._send(400, {
                        "ok": False, "code": "invalid_duration_s",
                        "error": "duration_s 必须是数字"})
                    return True
            payload, code = _srv()._joint_zero_payload(
                str(req.get("operation", "query")), machine_id, duration_s)
            self._send(code, payload)
            return True
        # Run-control endpoints (idle → 409). Bodies are best-effort: /pause /resume take
        # none, /terminate an optional {reason} that lands in the task_result mail.
        if path == "/pause":
            payload, code = _srv()._pause_payload()
            self._send(code, payload)
            return True
        if path == "/resume":
            payload, code = _srv()._resume_payload()
            self._send(code, payload)
            return True
        if path == "/terminate":
            reason = str(req.get("reason", ""))
            expected = req.get("task_id")
            payload, code = (_srv()._terminate_payload(reason, expected_task_id=str(expected))
                             if expected else _srv()._terminate_payload(reason))
            self._send(code, payload)
            return True
        if path == "/takeover":
            payload, code = _srv()._takeover_payload(
                action=str(req.get("action") or "").strip().lower() or None)
            self._send(code, payload)
            return True
        if path == "/takeover/hold":
            payload, code = _srv()._takeover_hold_payload()
            self._send(code, payload)
            return True
        if path == "/takeover/replay-axis":
            if bad_json or not isinstance(req, dict) or "axis" not in req:
                self._send(400, {"ok": False, "error": "missing required field: axis"})
                return True
            payload, code = _srv()._takeover_replay_axis_payload(req.get("axis"))
            self._send(code, payload)
            return True
        if path == "/human-assist":
            payload, code = _srv()._human_assist_payload(
                req.get("action"), req.get("note"),
                finalize_reason=bool(req.get("finalize_reason")),
                target_correction_episode=req.get("correction_episode"),
                step=req.get("step"))
            self._send(code, payload)
            return True
        if path == "/human-dialog":
            payload, code = _srv()._human_dialog_payload(
                req.get("open"), req.get("kind"), req.get("task_id"))
            self._send(code, payload)
            return True
        if path == "/verdict":
            payload, code = _srv()._verdict_payload(
                req.get("verdict"), str(req.get("note") or ""),
                step=req.get("step"),
                want_correction_episode=req.get("correction_episode"))
            self._send(code, payload)
            return True
        if path == "/hold":
            payload, code = _srv()._hold_payload(req.get("action"))
            self._send(code, payload)
            return True
        if path == "/correction":
            payload, code = _srv()._correction_payload(req.get("action"), req.get("instruction"),
                                                str(req.get("note") or ""))
            self._send(code, payload)
            return True
        return False
