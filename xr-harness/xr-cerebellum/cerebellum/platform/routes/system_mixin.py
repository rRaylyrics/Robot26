#!/usr/bin/env python3
"""系统与采集域（SystemMixin）：System0 执行层选择/自检、主从跟随开关、归位基准标定、
手眼标定与 grounding 冻结/保存。

沿用 main 的路由拆分；分发处通过 self._post_system(path, req, bad_json) 调用。
所有已响应分支返回 True，避免再次进入未匹配路由处理。

依赖纪律：模块层不许 import server；server 侧工具经 _srv() 延迟取（保住补丁语义）。"""

import os
from typing import Any

from urllib.parse import unquote



def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    return sys.modules['server']


class SystemMixin:
    """原 Handler._do_POST_unlocked 的对应段（2026-09 拆分，语句逐行搬运）。"""

    def _post_system(self, path, req, bad_json) -> bool:
        """Handle one route of this domain; True = 已处理（响应已发出）。"""

        if path == '/kinematics/convert':
            import kinematics_service
            payload,code=kinematics_service.convert(None if bad_json else req)
            self._send(code,payload)
            return True
        # Native next-task context: additive selection, zero motion/Stop/activation.
        if path in ("/system0/context/select", "/system0/context/clear"):
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "scope": "next_task",
                                 "code": "invalid_request", "error": "invalid json"})
                return True
            fn = (_srv()._native_context_select_payload
                  if path.endswith("/select")
                  else _srv()._native_context_clear_payload)
            payload, code = fn(req)
            self._send(code, payload)
            return True
        # System 0 执行层：选择（持久化，advisory）与连通自检（只读探测，任意时刻可发）。
        if path == "/system0":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._system0_save_payload(
                req.get("system0"), req.get("gripper_reverse"), req.get("scene"),
                master=req.get("master"), slave=req.get("slave"), seed=req.get("seed"))
            self._send(code, payload)
            return True
        if path == '/system0/refresh':
            if bad_json or not isinstance(req, dict):
                self._send(400, {'ok': False, 'error': 'invalid json'})
                return True
            payload, code = _srv()._system0_refresh_payload(req)
            self._send(code, payload)
            return True
        if path == "/system0/configure":
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._system0_configure_payload(req)
            self._send(code, payload)
            return True
        if path == "/system0/probe":
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._system0_probe_payload(req)
            self._send(code, payload)
            return True
        if path in ("/system0/inputs/read", "/system0/inputs/remove"):
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            fn = _srv()._system0_input_read_payload if path.endswith("/read") else _srv()._system0_input_remove_payload
            payload, code = fn(req)
            self._send(code, payload)
            return True
        if path == '/system0/simulation-policy':
            if bad_json or not isinstance(req, dict):
                self._send(400, {'ok': False, 'error': 'invalid json'})
                return True
            import simulation_pacing
            payload, code = simulation_pacing.save(_srv(), req)
            self._send(code, payload)
            return True
        if path == "/system0/rap/action":
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            import rap_console
            payload, code = rap_console.execute(_srv(), req)
            self._send(code, payload)
            return True
        if path == "/system0/selftest":
            payload, code = _srv()._system0_selftest_payload(req.get("system0"))
            self._send(code, payload)
            return True
        if path == "/system0/reset":
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            reset_args = {key: req[key] for key in ('options', 'expected_episode_id') if key in req}
            payload, code = _srv()._system0_reset_payload(req.get("system0"), req.get("scene"), **reset_args)
            self._send(code, payload)
            return True
        # 主从跟随开关（System 0 详细调节）：持久化默认 + 立即向 motion 应用。
        if path == "/teleop-settings":
            if bad_json or not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._teleop_settings_payload(req)
            self._send(code, payload)
            return True
        if path == "/master_follow":
            if bad_json or req.get("enabled") is None:
                self._send(400, {"ok": False, "error": "missing required boolean field: enabled"})
                return True
            payload, code = _srv()._master_follow_payload(bool(req.get("enabled")))
            self._send(code, payload)
            return True
        # 归位判断 home 基准标定：当前姿态存为基准（clear=true 清除）。只读
        # GetState，随时可发，对在跑 run 不生效。
        if path == "/home-judge/calibrate":
            payload, code = _srv()._home_judge_calibrate_payload(
                clear=bool(req.get("clear")))
            self._send(code, payload)
            return True
        # 抓夹零点校准（独立维护操作，2026-09-19 零点漂移事故后落地）：
        # System 0 执行层「每台机详情」弹窗 / MCP / CLI 共用。同步阻塞
        # ~25-35s——按钮工作流就是「按下转圈等结果」，与 hand-eye 不同不需要
        # start/status 两拍。
        # 2026-10-27 起支持 {system0}: 这是**那台 RAP 机自己**的能力（夹爪零点
        # 漂移是它的硬件事实），不是平台能力——所以要从「平台设置」搬到「每台机
        # 的详情」里按机器校准。不给 system0 时沿用当前选中的执行端（老行为）。
        if path == "/gripper-zero/calibrate":
            target = str((req if isinstance(req, dict) else {}).get("system0")
                         or "").strip() or None
            payload, code = _srv()._gripper_zero_calibrate_payload(target)
            self._send(code, payload)
            return True
        if path == "/groundings/capture":
            payload, code = _srv()._capture_grounding_payload()
            self._send(code, payload)
            return True
        if path.startswith("/groundings/"):
            grounding_id = unquote(path[len("/groundings/"):]).strip("/")
            payload, code = _srv()._save_grounding_payload(grounding_id, req)
            self._send(code, payload)
            return True
        return False
