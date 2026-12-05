#!/usr/bin/env python3
"""任务卡片域的 POST 路由（CardsMixin）：解析 / 新建编辑 / 导入 / 校验 / 列表 / 建议 / 辅助填报。

从 platform/server.py 的 Handler._do_POST_unlocked（2026-09 拆分）整段搬出：语句逐行未改，
只去掉一层方法体缩进；分发处改成一次 self._post_cards(path, req, bad_json) 调用。卡片域
是自成一体的资源域（读写卡片库与 LLM 草稿，不碰运行/安全开关），也是 POST 巨型分发里
最容易切干净的一块。

依赖纪律（同 launch/ 与 routes/ 的其它模块）：模块层不许 import server；要读 server 的
模块级工具（CARD_DISPATCH_LOCK / CARD_DISPATCH_ROOT / _install_card_dependencies）
一律经 _srv() 延迟取，补丁语义因此照旧有效。"""

import os
from typing import Any

import data_sources.task_cards as task_cards


def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    return sys.modules['server']


class CardsMixin:
    """任务卡片域的 POST 路由（原 Handler._do_POST_unlocked 的卡片段）。"""

    def _prepare_card_runtime(self, req, card):
        # Request policy, not portable card data. Browser workflows keep device
        # activation and publishing defaults as separate, explicit actions.
        apply_defaults = req.get("apply_platform_defaults", True)
        if not isinstance(apply_defaults, bool):
            raise ValueError("apply_platform_defaults must be a boolean")
        if apply_defaults:
            return _srv()._install_card_dependencies(card)
        return _srv()._install_card_dependencies(card, apply_platform_defaults=False)

    def _post_cards(self, path, req, bad_json) -> bool:
        """Handle one task-card route; True = 已处理（响应已发出）。"""

        # ── 任务卡片域（数采模式批次二接线）──
        # Read-only experience-card resolution for XR-Harness/Agent callers.
        # It deliberately returns a run template but never starts hardware.
        if path == "/cards/resolve":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                card, matches = task_cards.resolve_card(
                    card_id=req.get("card_id", req.get("id", "")),
                    title=req.get("title", ""), query=req.get("query", ""),
                    tags=req.get("tags", req.get("tag")),
                    card_type=req.get("card_type", req.get("type", "")),
                    purpose=req.get("purpose", ""), match=req.get("match", "all"),
                    limit=req.get("limit", 20),
                )
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            if card is None:
                self._send(404, {"ok": False, "error": "card selection is ambiguous or not found", "matches": matches})
                return True
            self._send(200, {"ok": True, "card": task_cards.project_card(card, req.get("detail", "full")), "matches": matches,
                             "run_template": {"card_id": card.get("card_id"),
                                              "instruction": card.get("instruction"),
                                              "groups": card.get("groups", []),
                                              "vla_backend_def": card.get("vla_backend_def")}})
            return True
        # 新建/编辑卡片（专业模式「生成卡片」保存）：允许缺 card_id（服务端铸造）；
        # 粘贴导入走 /cards/import（同 ID 同内容幂等、不同内容覆盖并回报 imported）。
        if path == "/cards":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                card = task_cards.sanitize_card(req, allow_missing_id=True)
                runtime = self._prepare_card_runtime(req, card)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            self._send(200, {"ok": True, "card": task_cards.save_card(card, runtime=runtime)})
            return True
        if path == "/cards/import":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                card = task_cards.sanitize_card(req, allow_missing_id=False)
                existing = task_cards.load_card(card["card_id"])
                imported = existing is None or task_cards.card_identity(existing) != task_cards.card_identity(card)
                runtime = self._prepare_card_runtime(req, card)
                if not imported and isinstance(existing, dict):
                    # 同内容重复导入也要补装可能被管理员清理掉的依赖；保留原
                    # runtime 中其他诊断字段，新的安装名优先。
                    runtime = {**(existing.get("runtime") or {}), **runtime}
                    card = existing
                card = task_cards.save_card(card, runtime=runtime)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            # imported=False = 同 ID 同内容已存在（幂等 no-op）：前端提示「已导入过」。
            self._send(200, {"ok": True, "card": card, "imported": imported})
            return True
        # 干跑校验（专业模式保存前预检 / CLI `check`）：与新建同一套权威校验
        # （sanitize_card 允许缺 card_id——缺省字段照填充、缺 ID 照铸造），只回
        # 规范化结果、绝不落库，必须排在 /cards/<id> 编辑路由之前命中。
        if path == "/cards/validate":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                card = task_cards.sanitize_card(req, allow_missing_id=True)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            self._send(200, {"ok": True, "card": card})
            return True
        if path.startswith("/cards/") and path.count("/") == 2 \
                and path not in ("/cards/suggest-title", "/cards/assist"):
            card_id = path[len("/cards/"):].strip()
            if not task_cards.CARD_ID_RE.match(card_id):
                self._send(400, {"ok": False, "error": "card_id 不合法"})
                return True
            try:
                card = task_cards.sanitize_card(req, allow_missing_id=False)
                if card["card_id"] != card_id:
                    raise ValueError("URL card_id 与请求体 card_id 不一致")
                runtime = self._prepare_card_runtime(req, card)
                previous = task_cards.load_card(card_id)
                if previous and previous.get("runtime"):
                    runtime = {**previous["runtime"], **runtime}
                card = task_cards.save_card(card, runtime=runtime)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            self._send(200, {"ok": True, "card": card})
            return True
        # 文案使用 XR Brain 的默认模型。
        if path == "/cards/suggest-title":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                suggested = task_cards.suggest_title(req)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            except RuntimeError as exc:
                self._send(502, {"ok": False, "error": str(exc)})
                return True
            self._send(200, {"ok": True, **suggested})
            return True
        # AI 辅助填报：只返回可审阅的文字草稿，不触碰任何运行/安全开关。
        if path == "/cards/assist":
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                suggestion = task_cards.suggest_fill(req)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return True
            except RuntimeError as exc:
                self._send(502, {"ok": False, "error": str(exc)})
                return True
            self._send(200, {"ok": True, "suggestion": suggestion})
            return True
        return False
