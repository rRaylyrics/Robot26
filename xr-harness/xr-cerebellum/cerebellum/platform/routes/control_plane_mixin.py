#!/usr/bin/env python3
"""控制面路由（ControlPlaneMixin）：/control-plane/lock 与 /control-plane/policy。

从 platform/server.py 的 Handler._do_POST_unlocked（2026-09 拆分）整段搬出：语句逐行未改，
只去掉一层方法体缩进；分发处改成一次 self._post_control_plane(path, req, bad_json, headers)
调用。本域是「谁能写、写到什么程度」的闸门（配置锁 + Agent 写策略），与具体业务路由解耦。

依赖纪律：模块层不许 import server；server 侧工具经 _srv() 延迟取（保住补丁语义）。"""

from typing import Any

import control_plane


def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    return sys.modules['server']


class ControlPlaneMixin:
    """控制面路由（原 Handler._do_POST_unlocked 的 /control-plane 段）。"""

    def _post_control_plane(self, path, req, bad_json, headers) -> bool:
        """Handle one control-plane route; True = 已处理（响应已发出）。"""

        if path == "/control-plane/lock":
            if bad_json or not isinstance(req, dict):
                self._send(400, {
                    "ok": False,
                    "error": "invalid json",
                    "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                })
                return True
            try:
                payload, code = _srv()._control_lock_operation(req, self.headers)
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
                return True
            self._send(code, payload)
            return True
        if path == "/control-plane/policy":
            if bad_json or not isinstance(req, dict):
                self._send(400, {
                    "ok": False,
                    "error": "invalid json",
                    "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                })
                return True
            try:
                payload, code = _srv()._control_policy_operation(req, self.headers)
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
                return True
            self._send(code, payload)
            return True
        if path == "/tasks/delete":
            # 任务历史 GC（WebUI「任务历史」勾选删除）：校验 task_ids 后逐条
            # 清理 run/回放/旧日志工件。运行中任务与未知 id 进 skipped，不 5xx 整批。
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            task_ids = req.get("task_ids")
            if (not isinstance(task_ids, list) or not task_ids
                    or any(not isinstance(i, str) for i in task_ids)):
                self._send(400, {"ok": False, "error": "task_ids 必须是非空 task_id 字符串列表"})
                return True
            payload, code = _srv()._delete_tasks_payload(task_ids)
            self._send(code, payload)
            return True
        return False
