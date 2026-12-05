#!/usr/bin/env python3
"""GET 机器面（ApiV1GetMixin）：/api/v1/<resource> 的只读资源读取。

从 platform/server.py 的 Handler.do_GET（2026-09 拆分）整段搬出：语句逐行未改，只去掉一层
方法体缩进；分发处改成一次 self._get_api_v1(path, query) 调用。与 POST 侧那批不同，GET 侧
没有跨路由共享的前置解析状态（do_GET 是独立方法），因此可以安全逐行搬运。

依赖纪律：模块层不许 import server（server 会 import 本包）；server 侧工具一律经 _srv()
延迟取——补丁语义（patch server._config_payload 等）因此继续有效。"""

import base64
import io
import json
import os
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, unquote

import control_plane
import platform_mcp
import data_sources.task_cards as task_cards


def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    return sys.modules['server']


class ApiV1GetMixin:
    def _get_api_v1(self, path, query) -> bool:
        """GET /api/v1/<resource> 只读资源读取；命中返回 True（已回包）。"""
        if path.startswith("/api/v1/"):
            resource = path[len("/api/v1/"):].strip("/")
            try:
                if resource == "capabilities":
                    self._send(200, {"ok": True,
                                     "vla_models": _srv()._control_vla_payload().get("options", []),
                                     "watchers": _srv()._watcher_schemes_payload().get("schemes", []),
                                     "runtime": {
                                         "authority_sources": ["ai", "human"],
                                         "watcher_states": ["ongoing", "complete", "error", "mistake"],
                                         "operations": ["action", "watcher", "correction",
                                                        "correction-complete", "takeover", "release",
                                                        "pause", "resume", "stop", "terminate", "observe"],
                                         "requires_expected_revision": True,
                                     },
                                     "robots": [{"id": "default", "label": "XR Robot", "available": True}],
                                     "system0": _srv()._system0_snapshot(),
                                     "cards": task_cards.list_cards()})
                elif resource.startswith("action/"):
                    # GET /api/v1/action/<action_id>：取回一次推理的完整记录
                    # （输入帧溯源 + 原始 chunks），供 action_execute 溯源核对。
                    action_id = unquote(resource[len("action/"):]).strip("/")
                    payload, code = _srv()._action_record_payload(action_id)
                    self._send(code, payload)
                elif resource == "config":
                    self._send(200, {"ok": True, "revision": 1, "values": _srv()._config_payload()})
                elif resource == "policy":
                    self._send(200, {"ok": True, "revision": 1, "locks": {},
                                     "policy": control_plane.public_policy()})
                elif resource == "application-rap":
                    from action_models.rap import inventory
                    self._send(200,inventory())
                elif resource in ("vla-models", "action-models"):
                    models=_srv()._control_vla_payload().get("options", [])
                    self._send(200, {"ok": True, "vla_models": models, "action_models": models})
                elif resource == "watchers":
                    self._send(200, {"ok": True, "watchers": _srv()._watcher_schemes_payload().get("schemes", [])})
                elif resource == "robots":
                    self._send(200, {"ok": True, "robots": [{"id": "default", "label": "XR Robot", "available": True}]})
                elif resource.startswith("robots/") and resource.endswith("/observe"):
                    robot_id = unquote(resource[len("robots/"):-len("/observe")]).strip("/") or "default"
                    params = parse_qs(query, keep_blank_values=False)
                    metadata_only = str(params.get("include_images", ["1"])[0]).lower() in {
                        "0", "false", "no", "metadata"
                    }
                    self._send(200, {"ok": True, **_srv()._obs_payload(include_images=not metadata_only),
                                     "robot_id": robot_id})
                elif resource == "extensions":
                    # 统一扩展只读盘点：状态 + 启用来源；不含安装路径/秘密，
                    # 也不触发装载或采样。
                    try:
                        payload = _srv()._extensions_payload()
                    except Exception as exc:  # noqa: BLE001 - 固定契约永远是 200
                        payload = {"ok": True, "schema": 1, "source": "unavailable",
                                   "extensions": [], "diagnostics": [
                                       "extension inventory unavailable: "
                                       + type(exc).__name__]}
                    self._send(200, payload)
                elif resource == "extensions/manage":
                    # 插件管理：原盘点 + 已安装候选 + boot/文件管理权。
                    # 只读，不重载 registry、不启动任何插件。
                    try:
                        payload = _srv()._extensions_manage_payload()
                    except Exception as exc:  # noqa: BLE001 - 固定契约永远是 200
                        payload = _srv()._extensions_manage_fallback(exc)
                    maintenance = getattr(getattr(self, "server", None), "maintenance", None)
                    if maintenance and maintenance.authorized(self, check_origin=False):
                        payload["management"]["restart_available"] = True
                    self._send(200, payload)
                elif resource == "shadow-watchers":
                    # 只读运行结果：不触发采样、不执行插件、不产生任何动作。
                    try:
                        payload = _srv()._shadow_watchers_payload()
                    except Exception as exc:  # noqa: BLE001 - 固定契约永远是 200
                        payload = {"ok": True, "plugins": [],
                                   "profile_error": "shadow watcher unavailable: "
                                                    + type(exc).__name__}
                    self._send(200, payload)
                elif resource == "system0":
                    self._send(200, _srv()._system0_snapshot())
                elif resource == "cards":
                    params = parse_qs(query, keep_blank_values=False)
                    tags = params.get("tag", []) + params.get("tags", [])
                    self._send(200, {"ok": True, "cards": task_cards.list_cards(
                        query=params.get("query", [""])[0], tags=tags,
                        card_type=params.get("card_type", params.get("type", [""]))[0],
                        purpose=params.get("purpose", [""])[0],
                        match=params.get("match", ["all"])[0],
                        limit=params.get("limit", [None])[0],
                    )})
                elif resource == "cards/dispatches":
                    with _srv().CARD_DISPATCH_LOCK:
                        items = []
                        try:
                            names = sorted(os.listdir(_srv().CARD_DISPATCH_ROOT), reverse=True)
                        except OSError:
                            names = []
                        for name in names:
                            if name.endswith(".json"):
                                item = _srv()._dispatch_read(name[:-5])
                                if item:
                                    items.append(_srv()._dispatch_public(item))
                    self._send(200, {"ok": True, "dispatches": items})
                elif resource.startswith("cards/dispatches/"):
                    dispatch_id = unquote(resource[len("cards/dispatches/"):]).strip("/")
                    item = _srv()._dispatch_read(dispatch_id)
                    if item is None:
                        self._send(404, {"ok": False, "error": "dispatch not found"})
                    else:
                        self._send(200, {"ok": True, "dispatch": _srv()._dispatch_public(item)})
                elif resource == "cards/resolve":
                    self._send(405, {"ok": False, "error": "use POST /api/v1/cards/resolve"})
                elif resource == "mail":
                    payload, code = _srv()._mail_payload(query)
                    self._send(code, payload)
                elif resource == "mails":
                    payload, code = _srv()._mails_payload(query)
                    self._send(code, payload)
                elif resource == "runs":
                    self._send(200, {"ok": True, "runs": _srv()._tasks_payload()})
                elif resource.startswith("runs/"):
                    tail = unquote(resource[len("runs/"):]).strip("/")
                    task_id, _, suffix = tail.partition("/")
                    if suffix == "events":
                        params = parse_qs(query, keep_blank_values=False)
                        payload, code = _srv()._runtime_events_payload(
                            task_id, limit=params.get("limit", [500])[0])
                    elif suffix == "timings":
                        params = parse_qs(query, keep_blank_values=False)
                        payload, code = _srv()._runtime_timings_payload(
                            task_id, limit=params.get("limit", [2000])[0])
                    elif suffix == "reviews":
                        payload, code = _srv()._runtime_operation_payload(
                            task_id, "reviews", {"task_id": task_id})
                    else:
                        runtime = _srv()._runtime_snapshot_payload(task_id)
                        plan_payload, plan_code = _srv()._plan_get_payload(task_id)
                        if runtime is not None:
                            payload, code = {
                                "ok": plan_code < 400,
                                "run_id": task_id,
                                "runtime": runtime,
                                "plan": plan_payload,
                            }, plan_code
                        else:
                            payload, code = plan_payload, plan_code
                    self._send(code, payload)
                else:
                    self._send(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                self._send(500, {"ok": False, "error": str(exc)})
            return True
