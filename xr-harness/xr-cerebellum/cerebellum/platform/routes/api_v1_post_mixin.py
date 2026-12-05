#!/usr/bin/env python3
"""机器面写口（ApiV1PostMixin，2026-09 从 routes/post_dispatch_mixin.py 平移）：

POST /api/v1/<resource>：

* runs / runs/<id>[/<op>]：任务创建与运行控制（其余操作转发给各自的域实现）
* cards、cards/<id>、cards/dispatch、cards/dispatches/<id>/<action>、cards/resolve、
  cards/validate：卡片库与派发状态机
* config、system0、xr-harness/probe：设置、系统 0 与探针

与只读机器面 routes/api_v1_get_mixin.py 对称。方法体逐行未改；凡是要读 server 的模块级
状态/工具一律经 _srv() 延迟取（本模块由 server import，模块级反向依赖会成环）。"""

import io
import json
import time
import uuid
from urllib.parse import unquote

import data_sources.task_cards as task_cards


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


class ApiV1PostMixin:
    def _post_api_v1(self, path, raw):
        if path.startswith("/api/v1/"):
            resource = path[len("/api/v1/"):].strip("/")
            if resource == "extensions/manage":
                # The saved file is read by the boot parser, whose limit is
                # 64 KiB.  Reject an oversized wire body before the inline
                # dry-run can accept something the next boot would reject.
                if len(raw) > _srv()._extension_profile_max_bytes():
                    self._send(400, {"ok": False, "diagnostics": [
                        "extension profile exceeds the 64 KiB limit"]})
                    return True
                try:
                    req = json.loads(raw.decode() or "{}")
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self._send(400, {"ok": False,
                                     "diagnostics": ["invalid json"]})
                    return True
                if not isinstance(req, dict):
                    self._send(400, {"ok": False, "diagnostics": [
                        "extension profile top level must be an object"]})
                    return True
                payload, code = _srv()._extension_manage_save(req)
                self._send(code, payload)
                return True
            try:
                req = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            if not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            try:
                if resource == "action/infer":
                    # 只推理、绝不发车：chunks 原样回给 Agent 看/改。
                    payload, code = _srv()._action_infer_direct(req)
                elif resource == "action/execute":
                    # 执行外部给定（含 Agent 改过的）chunks；confirm=true 是硬门槛。
                    payload, code = _srv()._action_execute_direct(
                        req, actor=self.headers.get("X-Control-Actor", ""))
                elif resource == "action/run":
                    # 预算式动作执行（MCP motion_run）：一次调用完成「N 轮
                    # 观测→推理→执行」或「只推理」，并带回每轮完整输入输出。
                    payload, code = _srv()._action_run_direct(
                        req, actor=self.headers.get("X-Control-Actor", ""))
                elif resource == "xr-harness/probe":
                    payload, code = _srv()._xr_harness_probe()
                elif resource == "runs":
                    # The legacy /run handler owns the complete request
                    # validation, robot preflight, launch bookkeeping and
                    # startup response.  Keep xr.run.create as a thin API
                    # alias instead of calling _srv()._launch_run with the request
                    # dict (which bypassed all required positional fields and
                    # left MCP callers with a 500 even when other adapters
                    # could still start a task).
                    request = _srv()._apply_card_run_defaults(req)
                    forwarded_raw = json.dumps(
                        request, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    original_path, original_rfile = self.path, self.rfile
                    original_length = self.headers.get("Content-Length")
                    try:
                        self.path = "/run"
                        self.rfile = io.BytesIO(forwarded_raw)
                        if original_length is not None:
                            self.headers.replace_header(
                                "Content-Length", str(len(forwarded_raw))
                            )
                        self._do_POST_unlocked()
                    finally:
                        if original_length is not None:
                            self.headers.replace_header(
                                "Content-Length", original_length
                            )
                        self.path, self.rfile = original_path, original_rfile
                    return
                elif resource.startswith("runs/"):
                    run_id, _, action = resource[len("runs/"):].partition("/")
                    operation = action or "status"
                    req = {**req, "task_id": run_id}
                    canonical_runtime_ops = {
                        "action", "actions", "watcher", "decision", "state",
                        "correction", "correct", "correction-complete",
                        "complete-correction", "authority/takeover",
                        "authority/release", "authority-takeover",
                        "authority-release", "takeover", "release", "pause",
                        "resume", "stop", "terminate", "observe",
                    }
                    if action in canonical_runtime_ops:
                        payload, code = _srv()._runtime_operation_payload(run_id, operation, req)
                    else:
                        payload, code = _srv()._control_run_operation(req, operation,
                            owner=self.headers.get("X-Control-Owner", ""),
                            token=self.headers.get("X-Control-Lock", ""),
                            actor=self.headers.get("X-Control-Actor", ""))
                elif resource == "config":
                    payload, code = _srv()._post_settings(req)
                elif resource == "system0":
                    payload, code = _srv()._system0_save_payload(req.get("system0") or req.get("id"), req.get("gripper_reverse"))
                elif resource == "cards/dispatch":
                    card_id = str(req.get("card_id") or req.get("id") or "").strip()
                    card = task_cards.load_card(card_id) if card_id else None
                    matches = []
                    if card is None and not card_id:
                        card, matches = task_cards.resolve_card(
                            title=req.get("title", ""), query=req.get("query", ""),
                            tags=req.get("tags", req.get("tag")),
                            card_type=req.get("card_type", req.get("type", "")),
                            purpose=req.get("purpose", ""), match=req.get("match", "all"),
                            limit=req.get("limit", 20))
                    if card is None:
                        payload, code = {"ok": False,
                                         "error": "card_id is required or card not found",
                                         **({"matches": matches} if matches else {})}, 404
                    else:
                        operator_id = str(req.get("operator_id") or "").strip()
                        if operator_id and not task_cards.OPERATOR_RE.match(operator_id):
                            payload, code = {"ok": False, "error": "operator_id 不合法"}, 400
                        else:
                            dispatch_id = f"dispatch-{uuid.uuid4().hex[:16]}"
                            # A dispatch may reuse this stored card as a
                            # configuration preset while supplying a fresh,
                            # one-shot instruction/queue.  Persist only the
                            # resolved run payload; never create or mutate a
                            # second card for the invocation.
                            run_overlay = {"card_id": card.get("card_id")}
                            for key in ("instructions", "queue", "instruction",
                                        "task", "detail"):
                                if key in req:
                                    run_overlay[key] = req.get(key)
                            run_payload = _srv()._apply_card_run_defaults(run_overlay)
                            if operator_id:
                                run_payload["operator_id"] = operator_id
                            doc = {
                                "dispatch_id": dispatch_id,
                                "card_id": card_id,
                                "status": "pending_confirmation",
                                "auto_execute": bool(req.get("auto_execute", False)),
                                "operator_id": operator_id or None,
                                "collector_id": str(req.get("collector_id") or "").strip() or None,
                                "card": task_cards.card_summary(card),
                                "run_payload": run_payload,
                                "created_at": time.time(),
                                "updated_at": time.time(),
                            }
                            with _srv().CARD_DISPATCH_LOCK:
                                _srv()._dispatch_write(doc)
                            if doc["auto_execute"]:
                                run_body, run_code = _srv()._dispatch_start(doc, operator_id)
                                with _srv().CARD_DISPATCH_LOCK:
                                    doc["status"] = "started" if run_body.get("started", run_body.get("ok") is True) else "failed"
                                    doc["run"] = run_body
                                    doc["updated_at"] = time.time()
                                    _srv()._dispatch_write(doc)
                                payload, code = {"ok": run_code < 400, "dispatch": _srv()._dispatch_public(doc), **run_body}, run_code
                            else:
                                payload, code = {"ok": True, "dispatch": _srv()._dispatch_public(doc),
                                                 "message": "任务卡片已下发，等待数采员确认执行"}, 202
                elif resource.startswith("cards/dispatches/"):
                    tail = resource[len("cards/dispatches/"):].strip("/")
                    dispatch_id, _, action = tail.partition("/")
                    with _srv().CARD_DISPATCH_LOCK:
                        doc = _srv()._dispatch_read(unquote(dispatch_id))
                        if doc is None:
                            payload, code = {"ok": False, "error": "dispatch not found"}, 404
                        elif action in {"execute", "confirm"}:
                            if doc.get("status") not in {"pending_confirmation", "preempt_pending"}:
                                payload, code = {"ok": False, "error": f"dispatch 状态不可执行: {doc.get('status')}"}, 409
                            else:
                                operator_id = str(req.get("collector_id") or req.get("operator_id") or doc.get("operator_id") or "").strip()
                                if not operator_id or not task_cards.OPERATOR_RE.match(operator_id):
                                    payload, code = {"ok": False, "error": "请提供合法 collector_id/operator_id 后再执行"}, 400
                                else:
                                    doc["status"] = "executing"
                                    doc["operator_id"] = operator_id
                                    doc["collector_id"] = operator_id
                                    doc["updated_at"] = time.time()
                                    _srv()._dispatch_write(doc)
                                    run_body, run_code = _srv()._dispatch_start(doc, operator_id)
                                    doc["status"] = "started" if run_body.get("started", run_body.get("ok") is True) else "failed"
                                    doc["run"] = run_body
                                    doc["updated_at"] = time.time()
                                    _srv()._dispatch_write(doc)
                                    payload, code = {"ok": run_code < 400, "dispatch": _srv()._dispatch_public(doc), **run_body}, run_code
                        elif action in {"cancel", "abort"}:
                            if doc.get("status") not in {"pending_confirmation", "preempt_pending"}:
                                payload, code = {"ok": False, "error": f"dispatch 状态不可取消: {doc.get('status')}"}, 409
                            else:
                                doc["status"] = "cancelled"
                                doc["cancel_reason"] = str(req.get("reason") or "operator_cancel")[:500]
                                doc["updated_at"] = time.time()
                                _srv()._dispatch_write(doc)
                                payload, code = {"ok": True, "dispatch": _srv()._dispatch_public(doc)}, 200
                        else:
                            payload, code = {"ok": False, "error": "unsupported dispatch action"}, 400
                elif resource == "cards/resolve":
                    card, matches = task_cards.resolve_card(
                        card_id=req.get("card_id", req.get("id", "")),
                        title=req.get("title", ""), query=req.get("query", ""),
                        tags=req.get("tags", req.get("tag")),
                        card_type=req.get("card_type", req.get("type", "")),
                        purpose=req.get("purpose", ""), match=req.get("match", "all"),
                        limit=req.get("limit", 20),
                    )
                    if card is None:
                        payload, code = {"ok": False, "error": "card selection is ambiguous or not found", "matches": matches}, 404
                    else:
                        detail = req.get("detail", "full")
                        payload, code = {"ok": True, "card": task_cards.project_card(card, detail), "matches": matches,
                                         "run_template": {"card_id": card.get("card_id"),
                                                          "instruction": card.get("instruction"),
                                                          "groups": card.get("groups", []),
                                                          "vla_backend_def": card.get("vla_backend_def")}}, 200
                elif resource == "cards/validate":
                    payload, code = {"ok": True, "card": task_cards.sanitize_card(req, allow_missing_id=True)}, 200
                elif resource == "cards":
                    card = task_cards.sanitize_card(req, allow_missing_id=True)
                    payload, code = {"ok": True, "card": task_cards.save_card(card, runtime=_srv()._install_card_dependencies(card))}, 200
                elif resource.startswith("cards/"):
                    card_id = unquote(resource[len("cards/"):]).strip("/")
                    if not task_cards.CARD_ID_RE.match(card_id):
                        payload, code = {"ok": False, "error": "card_id 不合法"}, 400
                    else:
                        card = task_cards.sanitize_card(req, allow_missing_id=False)
                        if card.get("card_id") != card_id:
                            raise ValueError("URL card_id 与请求体 card_id 不一致")
                        payload, code = {"ok": True, "card": task_cards.save_card(card, runtime=_srv()._install_card_dependencies(card))}, 200
                else:
                    self._send(404, {"ok": False, "error": "not found"})
                    return True
            except Exception as exc:
                # 带 status 的错误（503 机器人不可达 / 502 模型失败 / 409 冲突）
                # 必须原样上报：Agent 需要据此区分「参数写错了该重试」与
                # 「机器人不在线别重试」，一律折成 400 会把两者混为一谈。
                status = getattr(exc, "status", None)
                code = getattr(exc, "code", None)
                body = {"ok": False, "error": str(exc)}
                if isinstance(code, str) and code:
                    body["code"] = code
                self._send(
                    status if isinstance(status, int) and status >= 400 else 400,
                    body,
                )
                return True
            self._send(code, payload)
            return True
