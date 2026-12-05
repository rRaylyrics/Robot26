#!/usr/bin/env python3
"""VLA 后端注册表的 POST 路由（VlaMixin）：列后端、按行删除、连通/推理探针测试。

从 platform/server.py 的 Handler._do_POST_unlocked（2026-09 拆分）整段搬出：语句逐行未改，
只去掉一层方法体缩进；分发处改成一次 self._post_vla(path, req, bad_json) 调用。本域只读写
VLA 后端注册表与探针结果，不触发运动。

依赖纪律：模块层不许 import server；server 侧工具经 _srv() 延迟取（保住补丁语义）。"""

import os
from typing import Any

import data_sources.vla_registry as vla_registry


def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    return sys.modules['server']


class VlaMixin:
    """VLA 后端注册表的 POST 路由（原 Handler._do_POST_unlocked 的 VLA 段）。"""

    def _post_vla(self, path, req, bad_json) -> bool:
        """Handle one VLA-backend route; True = 已处理（响应已发出）。"""

        # 文件（持久卷优先），后续 run 仍按 id 白名单引用 —— 任意 URI 仍然不能
        # 绕过注册表直接注入到 /run，与手改 vla_backends.json 的安全模型一致。
        if path == "/vla/backends":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                entry = _srv()._upsert_vla_backend(req)
            except (ValueError, TypeError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            except OSError as exc:
                self._send(500, {"ok": False, "error": f"registry write failed: {exc}"})
                return True
            vla_view = _srv()._control_vla_payload()
            self._send(200, {
                "ok": True,
                "backend": entry,
                "vla_options": vla_view["options"],
                "vla_default": vla_view["default"],
                "vla_notes": vla_view["notes"],
                "vla_metadata": vla_view["metadata"],
            })
            return True
        if path == "/vla/backends/delete":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                # 删除保护依赖的运行态（_srv()._active["vla_backend"]）由本端点即时
                # 读取传入——vla_registry 不持有任务运行态（不 import server）。
                outcome = _srv()._delete_vla_backend(
                    req.get("id"), str(_srv()._active.get("vla_backend") or "")
                )
            except (ValueError, TypeError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            except OSError as exc:
                self._send(500, {"ok": False, "error": f"registry write failed: {exc}"})
                return True
            vla_view = _srv()._control_vla_payload()
            self._send(200, {
                "ok": True,
                **outcome,
                "vla_options": vla_view["options"],
                "vla_default": vla_view["default"],
                "vla_notes": vla_view["notes"],
                "vla_metadata": vla_view["metadata"],
            })
            return True
        if path == "/vla/test":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                probe = vla_registry.probe_vla_request(req, probe=_srv()._probe_vla_endpoint)
            except (ValueError, TypeError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            self._send(200 if probe.get("ok") else 502, probe)
            return True
        return False
