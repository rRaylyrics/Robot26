#!/usr/bin/env python3
"""控制面域（2026-09 从 server.py 平移）：

* 域判定：_CONTROL_DOMAIN_ALIASES / _control_domain / _control_selected_domains
* 公开态：_control_public（递归剔除 api_key/token 等敏感键）+ _control_plane_snapshot
* 租约：_control_guarded（POST/PATCH/PUT 共用的进程级闸门）、锁租约的领取/续期/释放、
  actor 解析、域策略下发
* 操作实现：VLA 后端增删与探活、system0 选择与自检、卡片依赖安装、
  /api/v1/runs/<id> 的 control 类操作（action/watcher/correction/…）
* 总入口：_control_plane_operation（/control-plane）与 _control_run_operation

函数体逐行未改；凡是要读 server 的模块级状态/工具（_active / _snapshot / _settings_snapshot /
_pause_payload / _vla_backends …）一律经 _srv() 延迟取——server 会 import 本模块，模块级
反向依赖会成环；延迟取同时保住补丁语义。"""

import copy
import json
import math
import threading

import control_plane
import data_sources.task_cards as task_cards
from domains import ops
from domains import agent_surface as _agent_surface
from domains import rap as rap_domain
from data_sources.settings_store import display_settings

__all__ = [
    '_CONTROL_DOMAIN_ALIASES',
    '_control_domain',
    '_control_public',
    '_control_vla_metadata',
    '_control_vla_payload',
    '_control_selected_domains',
    '_control_plane_snapshot',
    '_control_request_parts',
    '_control_guarded',
    '_control_result',
    '_control_lock_operation',
    '_control_actor',
    '_control_policy_operation',
    '_control_normalized_operation',
    '_control_nested_document',
    '_control_task_id',
    '_control_run_operation',
    '_control_plane_operation',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


#: 快照请求级标记（见 _snapshot_summary_hint）：HTTP 每请求一线程。
_SNAPSHOT_LOCAL = threading.local()

_CONTROL_DOMAIN_ALIASES = {
    "setting": "settings",
    "settings": "settings",
    "watch": "watcher",
    "watcher": "watcher",
    "vla": "vla",
    "system": "system0",
    "system0": "system0",
    "xr": "xr",
    "xr-harness": "xr",
    "xrh": "xr",
    "card": "cards",
    "cards": "cards",
    "run": "run",
    "runtime": "run",
    "rap": "rap",
    "rap-capability": "rap",
    "rap_capability": "rap",
    "rap-capabilities": "rap",
    "capability": "rap",
    "capabilities": "rap",
    "config": "config",
    "policy": "policy",
}


def _control_domain(value):
    key = str(value or "").strip().lower().replace("_", "-")
    return _CONTROL_DOMAIN_ALIASES.get(key, key)


def _control_public(value, key=""):
    """Copy an arbitrary config object while dropping obvious secrets."""
    sensitive = {
        "api_key", "apikey", "token", "password", "secret", "authorization",
        "model_api_key", "vlm_api_key", "llm_api_key",
    }
    lowered = str(key or "").strip().lower().replace("-", "_")
    if lowered in sensitive or lowered.endswith("_api_key"):
        return "***" if value not in (None, "") else ""
    if isinstance(value, dict):
        return {str(k): _control_public(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_control_public(v, key) for v in value]
    return value


def _control_vla_metadata(item):
    """Return the bounded, non-secret VLA metadata exposed on the control API.

    Registry entries are normally normalized by :mod:`vla_registry`, but the
    file is also deliberately hand-editable.  Keep the aggregate endpoint
    useful even when an old/manual entry contains an unexpected type or an
    over-sized value: valid metadata is copied, malformed metadata is omitted,
    and the rest of the entry remains available through the normal redacted
    snapshot.
    """
    if not isinstance(item, dict):
        return {}
    metadata = {}
    notes = item.get("notes")
    if notes in (None, ""):
        notes = item.get("note")  # v1 compatibility alias
    if isinstance(notes, str) and notes.strip():
        metadata["notes"] = notes.strip()[:500]
    description = item.get("description")
    if isinstance(description, str) and description.strip():
        metadata["description"] = description.strip()[:500]
    version = item.get("version")
    if isinstance(version, (str, int, float)) and not isinstance(version, bool):
        # Keep the public shape stable (the WebUI treats backend versions as a
        # display label), while avoiding non-finite JSON values.
        if isinstance(version, float) and not math.isfinite(version):
            version = None
        if version is not None and str(version).strip():
            metadata["version"] = str(version).strip()[:120]
    capabilities = item.get("capabilities")
    if isinstance(capabilities, (list, dict)):
        try:
            encoded = json.dumps(
                capabilities, ensure_ascii=False, separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError):
            encoded = b""
        if encoded and len(encoded) <= 8192:
            metadata["capabilities"] = _control_public(
                copy.deepcopy(capabilities), "capabilities"
            )
    return metadata


def _control_vla_payload():
    registry = _srv()._vla_backends()
    raw_options = registry.get("options") or []
    options = []
    metadata_by_id = {}
    notes = {}
    ids = set()
    for item in raw_options:
        if not isinstance(item, dict):
            continue
        public = _control_public(item)
        metadata = _control_vla_metadata(item)
        # Canonicalize the old singular note and avoid returning malformed
        # metadata verbatim from hand-edited files.  Unknown transport/profile
        # extension keys still pass through unchanged for forward compatibility.
        if isinstance(public, dict):
            for key in ("note", "notes", "description", "version", "capabilities"):
                public.pop(key, None)
            public.update(metadata)
        from action_models.rap import address as model_rap_address, SUPPORTED_TRANSPORTS
        from cerebellum_robot.action_catalog import source_id
        if isinstance(public,dict) and model_rap_address() and item.get("transport","harrix-msgpack") in SUPPORTED_TRANSPORTS:
            public["rap"] = {"service":"rap.v3.RAP", "adapted":True,
                "instance_id":"model."+source_id(item),
                "write_capability":"infer", "read_capability":"prediction"}
        options.append(public)
        backend_id = str(item.get("id") or "").strip().lower()
        if backend_id:
            ids.add(backend_id)
            if metadata:
                metadata_by_id[backend_id] = metadata
            if metadata.get("notes"):
                notes[backend_id] = metadata["notes"]
    configured_default = str(registry.get("default") or "").strip().lower()
    # Resolve once more at the public boundary.  This guards mixed-version
    # callers that return a stale default even if the registry module was not
    # reloaded after an operator emptied the file.
    default = configured_default if configured_default in ids else ""
    return {
        "default": default,
        "options": options,
        # ``notes`` is retained for clients of the first control-plane build;
        # ``metadata`` is the extensible v2 map and includes all four fields.
        "notes": notes,
        "metadata": metadata_by_id,
    }


def _control_selected_domains(raw):
    """Parse the optional GET ``domains`` filter without accepting ``config``
    as a writable lease domain."""
    if raw in (None, "", "all", "*"):
        return list((*control_plane.CONFIG_DOMAINS, "config", "policy"))
    if isinstance(raw, str):
        values = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        values = [str(part).strip() for part in raw if str(part).strip()]
    else:
        raise control_plane.ControlPlaneError(
            "domains 必须是逗号分隔字符串或数组", code="invalid_domains")
    out = []
    for value in values:
        domain = _control_domain(value)
        if domain not in (*control_plane.CONFIG_DOMAINS, "config", "policy"):
            raise control_plane.ControlPlaneError(
                f"未知控制面域：{value}", code="invalid_domains")
        if domain not in out:
            out.append(domain)
    return out or list((*control_plane.CONFIG_DOMAINS, "config", "policy"))


def _snapshot_summary_hint() -> bool:
    """Whether the current snapshot request asked for RAP summaries only.

    ``_control_plane_snapshot`` 是很多调用点共用的聚合入口（WebUI 轮询、CLI、
    MCP、测试），再加一个位置参数会牵动所有调用方；这里用 request 级标记
    承载「本次只取 RAP 摘要」的意图：入口处设置、聚合函数只读。线程安全：
    HTTP 每请求一线程，标记是 thread-local。
    """
    return bool(getattr(_SNAPSHOT_LOCAL, "summary", False))


def _control_plane_snapshot(raw_domains=None, *, include_robot=False, summary=False):
    """Build the cross-domain snapshot used by WebUI/CLI/MCP discovery.

    The default is deliberately useful but bounded: runtime state comes from
    the in-process snapshot (no motion RPC), watcher tasks include normalized
    specs for portable cards, and VLA/API secrets are redacted.  A caller that
    explicitly asks for ``include_robot=1`` gets the existing read-only
    ``_srv()._state_payload`` merge as an optional diagnostic.
    """
    selected = _control_selected_domains(raw_domains)
    _SNAPSHOT_LOCAL.summary = bool(summary)
    result = {
        "ok": True,
        "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
        "scope": control_plane.LOCK_SCOPE,
        "domains": list(control_plane.CONFIG_DOMAINS),
        # Agent 面（2026-10）：一次读全页面 / 一次写全配置的聚合入口。
        "agent_surface": {
            "read": "GET /agent-surface?sections=...（只读、不取租约，18 个 section）",
            "write": "POST /agent-surface/write {changes:[{path,value|merge}]}（自动租约 + 参数级回滚）",
            "sections": list(_agent_surface.READ_SECTIONS),
            "write_paths": list(_agent_surface.WRITE_PATHS),
        },
        "read_only_domains": ["config"],
        # A discovery snapshot is readable by any same-origin client; never
        # hand out the opaque lease token here.  The token is returned only by
        # acquire/renew to the caller that performed that operation.
        "lock": control_plane.public_lock(include_token=False),
        # Policy is a durable operator control, not a writable configuration
        # domain.  Include it in every snapshot so an Agent can explain a
        # 423 without making a second request.
        "policy": control_plane.public_policy(),
    }
    if "settings" in selected:
        result["settings"] = {
            **_srv()._settings_snapshot(),
            **display_settings(),
        }
    if "watcher" in selected:
        # 判据恒为 Link 内置那一套（预设库已取消）：只回方案表。
        result["watcher"] = {"schemes": _srv()._watcher_schemes_payload()}
        # Some deployments do not have the optional capability helper; expose
        # the descriptor only when the symbol exists rather than failing the
        # whole aggregate read.
        capability_fn = globals().get("_watcher_capabilities_payload")
        if callable(capability_fn):
            try:
                result["watcher"]["capabilities"] = capability_fn()
            except Exception as exc:  # diagnostics must remain best effort
                result["watcher"]["capabilities_error"] = f"{type(exc).__name__}: {exc}"
    if "vla" in selected:
        result["vla"] = _control_vla_payload()
    if "system0" in selected:
        result["system0"] = _srv()._system0_snapshot()
    if "xr" in selected:
        result["xr"] = _srv()._xr_harness_public(_srv()._xr_harness_load())
    if "cards" in selected:
        cards = task_cards.list_cards()
        result["cards"] = {"items": _control_public(cards), "count": len(cards)}
    if "run" in selected:
        run_state = _srv()._state_payload() if include_robot else _srv()._snapshot()
        result["run"] = {"state": _control_public(run_state)}
    if "rap" in selected:
        # RAP 目录：Describe 结果 + 投递策略。只读、不取租约；Describe 用短 TTL
        # 缓存，discovery 失败如实写进 runtimes[].discovery_error。
        # ``summary`` 只做本地派生（不要为一次页面刷新打三轮 gRPC）。
        result["rap"] = rap_domain.rap_snapshot_payload(
            summary=bool(_snapshot_summary_hint()))
    if "config" in selected:
        result["config"] = _control_public(_srv()._config_payload())
    # ``policy`` is included above even when a narrow domain filter omits it;
    # retain an explicit key when requested for clients that inspect the filter
    # contract programmatically.
    if "policy" in selected:
        result["policy"] = control_plane.public_policy()
    return result


def _control_request_parts(req, headers=None):
    """Extract the common envelope while accepting a flat legacy-friendly body."""
    body = req if isinstance(req, dict) else {}
    payload = body.get("payload")
    if not isinstance(payload, dict):
        payload = {
            key: value for key, value in body.items()
            if key not in {
                "domain", "resource", "operation", "op", "action", "payload",
                "owner", "lock_token", "config_lock_token",
            }
        }
    else:
        # Accept both the documented nested envelope and a flat MCP/HTTP body.
        # Operation modifiers are intentionally copied when supplied at the
        # envelope level; older callers commonly send ``confirm`` or
        # ``include_robot`` beside ``payload`` rather than nesting them.
        payload = dict(payload)
        for key in ("confirm", "include_robot", "full", "domains", "force", "ttl_s"):
            if key in body and key not in payload:
                payload[key] = body[key]
    headers = headers or {}
    owner = str(
        body.get("owner") or headers.get("X-Control-Owner") or ""
    ).strip()
    token = str(
        body.get("lock_token") or body.get("config_lock_token")
        or headers.get("X-Control-Lock") or ""
    ).strip()
    nested_actor = (
        body.get("payload", {}).get("actor")
        if isinstance(body.get("payload"), dict) else ""
    )
    actor = str(
        headers.get("X-Control-Actor") or body.get("actor") or nested_actor or ""
    ).strip()
    domain = _control_domain(body.get("domain") or body.get("resource"))
    operation = str(
        body.get("operation") or body.get("op") or body.get("action") or "get"
    ).strip().lower().replace("_", "-")
    return domain, operation, payload, owner, token, actor


def _control_guarded(domains, *, owner="", token="", actor="", safety=False, serialize=True):
    """Return a context manager; keeping this tiny makes dispatcher branches
    easy to audit for lock coverage."""
    return control_plane.request_guard(
        domains, owner=owner or None, token=token or None,
        actor=actor or None, safety=safety, serialize=serialize,
    )


def _control_result(domain, operation, value):
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], int):
        payload, status = value
    else:
        payload, status = value, 200
    return {
        "ok": status < 400 and (not isinstance(payload, dict) or payload.get("ok", True) is not False),
        "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
        "domain": domain,
        "operation": operation,
        "result": payload,
        "lock": control_plane.public_lock(include_token=False),
    }, status


def _control_lock_value(body, key, default=None):
    """Read a lock argument from the flat envelope or its nested payload.

    ``platform_control(domain="lock", payload={...})`` puts the useful fields
    under ``payload`` while the legacy ``/control-plane/lock`` endpoint accepts
    them at the top level.  Accept both spellings; an explicit top-level value
    always wins so an old client cannot be surprised by a nested duplicate.
    """
    if isinstance(body, dict) and key in body:
        return body.get(key)
    payload = body.get("payload") if isinstance(body, dict) else None
    if isinstance(payload, dict) and key in payload:
        return payload.get(key)
    return default


def _control_lock_operation(req, headers=None):
    body = req if isinstance(req, dict) else {}
    operation = str(body.get("operation") or body.get("op") or body.get("action") or "").strip().lower()
    headers = headers or {}
    owner = str(
        _control_lock_value(body, "owner")
        or headers.get("X-Control-Owner") or ""
    ).strip()
    token = str(
        _control_lock_value(body, "lock_token")
        or _control_lock_value(body, "config_lock_token")
        or headers.get("X-Control-Lock") or ""
    ).strip()
    nested_actor = (
        body.get("payload", {}).get("actor")
        if isinstance(body.get("payload"), dict) else ""
    )
    actor = str(
        headers.get("X-Control-Actor") or body.get("actor") or nested_actor or ""
    ).strip()
    if operation not in {"get", "status", ""}:
        # A model/Agent may discover lock state, but cannot mutate lease state
        # while the operator policy is active (including force-release).
        control_plane.ensure_actor_allowed(actor)
    domains = _control_lock_value(body, "domains")
    ttl_s = _control_lock_value(body, "ttl_s")
    if operation in {"acquire", "lock", "take"}:
        state = control_plane.acquire_lock(
            owner,
            domains,
            ttl_s,
            token=token or None,
            actor=actor or None,
        )
    elif operation in {"renew", "refresh"}:
        state = control_plane.renew_lock(
            token, ttl_s, owner=owner or None, actor=actor or None
        )
    elif operation in {"release", "unlock", "drop"}:
        state = control_plane.release_lock(
            token, owner=owner or None,
            force=bool(_control_lock_value(body, "force", False)),
            actor=actor or None,
        )
    elif operation in {"get", "status", ""}:
        state = control_plane.public_lock(include_token=False)
    else:
        raise control_plane.ControlPlaneError(
            "lock operation 需为 acquire/renew/release/get", code="invalid_operation"
        )
    return {
        "ok": True,
        "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
        "lock": state,
    }, 200


def _control_actor(req=None, headers=None):
    """Resolve the actor class, preferring the explicit HTTP header.

    The header is the canonical transport for legacy routes; unified envelopes
    may also carry ``actor`` in JSON.  Empty means the backward-compatible
    operator class.
    """
    body = req if isinstance(req, dict) else {}
    headers = headers or {}
    nested_actor = (
        body.get("payload", {}).get("actor")
        if isinstance(body.get("payload"), dict) else ""
    )
    return str(
        headers.get("X-Control-Actor") or body.get("actor") or nested_actor or ""
    ).strip()


def _control_policy_operation(req=None, headers=None):
    """Read or update the durable Agent mutation policy.

    Only operator-class callers may change the flag.  Missing actor remains an
    operator for compatibility with pre-policy clients; model aliases are
    rejected with a machine-readable 403.  This endpoint never touches motion.
    """
    body = req if isinstance(req, dict) else {}
    actor = _control_actor(body, headers)
    operation = str(
        body.get("operation") or body.get("op") or body.get("action") or "get"
    ).strip().lower().replace("_", "-")
    nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    if operation in {"", "get"} and (
        "agent_mutations_locked" in body or "locked" in body
        or "agent_mutations_locked" in nested or "locked" in nested
    ):
        # POST /control-plane/policy is intentionally ergonomic: a flat
        # ``{"agent_mutations_locked": true}`` body means update even when no
        # explicit operation verb is supplied.
        operation = "set"
    if operation in {"", "get", "status", "snapshot", "describe", "list"}:
        return {
            "ok": True,
            "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
            "policy": control_plane.public_policy(),
        }, 200
    if operation not in {"set", "update", "patch", "lock", "unlock"}:
        raise control_plane.ControlPlaneError(
            "policy operation 需为 get/set/lock/unlock",
            code="invalid_operation",
        )
    if control_plane.is_model_actor(actor):
        raise control_plane.ControlPlaneError(
            "只有 operator 可以修改 Agent 写策略",
            status=403,
            code="operator_required",
        )
    if operation == "lock":
        requested = True
    elif operation == "unlock":
        requested = False
    else:
        requested = body.get("agent_mutations_locked", body.get("locked"))
        payload = body.get("payload")
        if requested is None and isinstance(payload, dict):
            requested = payload.get(
                "agent_mutations_locked", payload.get("locked")
            )
    owner = str(
        body.get("owner") or (headers or {}).get("X-Control-Owner") or ""
    ).strip()
    updated_by = actor or owner or "operator"
    policy = control_plane.set_policy(requested, updated_by=updated_by)
    return {
        "ok": True,
        "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
        "policy": policy,
    }, 200


def _control_normalized_operation(value):
    """Normalize a unified control-plane operation label.

    The HTTP/CLI/MCP callers do not all use the same spelling (``replace_pending``
    is common in JSON, while a command line often uses ``replace-pending``).
    Keeping this normalization local to the dispatcher means the legacy
    endpoint helpers can retain their historical wire vocabulary.
    """
    return str(value or "").strip().lower().replace("_", "-")


def _control_nested_document(payload, key):
    """Flatten an optional ``plan``/``runtime`` document in a control payload.

    A generic Agent frequently sends ``{"plan": {...}, "task_id": ...}``
    while a small MCP call sends the fields at the top level.  Both forms are
    accepted; top-level routing fields win so a task id cannot be accidentally
    changed by a stale nested object.
    """
    source = payload if isinstance(payload, dict) else {}
    nested = source.get(key)
    if not isinstance(nested, dict):
        return dict(source)
    result = dict(nested)
    for name, value in source.items():
        if name != key:
            result[name] = value
    return result


def _control_task_id(payload):
    """Resolve task_id from a flat or nested run carrier payload."""
    body = payload if isinstance(payload, dict) else {}
    direct = str(body.get("task_id") or "").strip()
    if direct:
        return direct
    for key in ("plan", "runtime"):
        nested = body.get(key)
        if isinstance(nested, dict):
            value = str(nested.get("task_id") or "").strip()
            if value:
                return value
    return ""


def _control_run_operation(payload, operation, *, owner="", token="", actor=""):
    """Dispatch the run domain behind the unified ``/control-plane`` envelope.

    ``/plan`` and ``/runtime`` remain the canonical task-id/CAS implementations;
    this function only resolves the friendly operation aliases and wraps writes
    in the same actor/lease guard used by the legacy routes.  No process is
    launched here.  Physical run controls continue to require ``confirm=true``
    (except the emergency ``stop`` path).

    Supported examples (all payloads are JSON objects):

    * ``operation=plan|queue`` → read the active or requested Plan;
    * ``operation=runtime`` → read runtime overrides, or edit them when a
      ``patch`` is supplied;
    * ``operation=edit|append|replace_pending|...`` → hot-edit the Plan;
    * ``operation=runtime-edit`` → CAS-edit runtime overrides;
    * ``operation=get`` with ``target/resource=plan|runtime`` → explicit read;
    * ``operation=status|pause|resume|hold|terminate|takeover|stop`` → the
      existing run-control helpers.

    ``task_id`` is always passed through to the existing helpers, which reject
    historical writes and stale revisions.  This is deliberately a small
    adapter rather than a second Plan/runtime implementation.
    """
    body = dict(payload or {}) if isinstance(payload, dict) else {}
    op = _control_normalized_operation(operation) or "get"

    # A nested target lets a single generic ``edit`` operation address either
    # carrier.  Keep aliases broad enough for CLI/MCP clients but deterministic
    # when no target is supplied (generic edit/update defaults to Plan).
    target_raw = (
        body.get("target") or body.get("resource") or body.get("kind")
        or body.get("view") or ""
    )
    # ``_control_domain`` intentionally aliases runtime→run for top-level
    # control domains.  A run payload needs the finer-grained runtime carrier,
    # so normalize these target labels before applying the domain aliases.
    target_key = _control_normalized_operation(target_raw)
    if target_key in {
        "runtime", "overrides", "runtime-overrides", "runtime-override",
    }:
        target = "runtime"
    elif target_key in {"plan", "queue", "instructions", "steps", "plan-draft"}:
        target = "plan"
    else:
        target = _control_domain(target_raw) if target_raw else ""

    plan_reads = {
        "plan", "queue", "plan-get", "queue-get", "get-plan",
        "get-queue", "plan-status", "queue-status",
    }
    runtime_reads = {
        "runtime", "runtime-get", "get-runtime", "overrides",
        "runtime-overrides", "runtime-status", "get-overrides",
    }
    plan_mutations = {
        _control_normalized_operation(item) for item in _srv()._PLAN_EDIT_OPS
    }
    # ``plan``/``queue`` and ``runtime`` can carry a nested operation.  The
    # outer verb remains a useful target selector; the nested verb decides
    # whether it is a read or a mutation.
    nested_operation = _control_normalized_operation(
        body.get("edit_operation") or body.get("plan_operation")
        or body.get("runtime_operation")
    )
    if not nested_operation:
        candidate = body.get("operation") or body.get("op") or body.get("action")
        # A payload's operation is meaningful only when the outer dispatcher
        # selected a carrier/verb.  Do not reinterpret run-control fields such
        # as ``action=cancel`` below.
        if candidate and op in {
            "plan", "queue", "plan-get", "queue-get", "edit", "modify",
            "patch", "runtime", "runtime-get", "runtime-edit",
            "runtime-patch", "runtime-update", "override-edit",
        }:
            nested_operation = _control_normalized_operation(candidate)
    if not nested_operation:
        # The same nested form is accepted inside ``plan``/``runtime``
        # documents (for example ``payload={"plan":{"operation":"append"}}
        # ).  Read it only after the outer payload check so a routing operation
        # cannot be confused with an arbitrary field in a card/config object.
        for nested_key in ("plan", "runtime"):
            nested_value = body.get(nested_key)
            if not isinstance(nested_value, dict):
                continue
            candidate = (
                nested_value.get("edit_operation")
                or nested_value.get("plan_operation")
                or nested_value.get("runtime_operation")
                or nested_value.get("operation")
                or nested_value.get("op")
                or nested_value.get("action")
            )
            if candidate:
                nested_operation = _control_normalized_operation(candidate)
                break

    # Explicit target hints take precedence over a generic outer verb.  A
    # payload with ``patch`` is also unambiguously a runtime mutation when the
    # outer operation is ``runtime``/``edit``.
    runtime_document = body.get("runtime")
    has_runtime_patch = isinstance(body.get("patch"), dict)
    if isinstance(runtime_document, dict):
        has_runtime_patch = has_runtime_patch or isinstance(
            runtime_document.get("patch"), dict
        )
    # A direct ``operation=runtime`` call with fields such as ``thinking`` or
    # ``watcher_scheme`` is an edit, not an accidental read.  Only known
    # runtime keys count here: metadata such as ``include_robot`` should not
    # accidentally turn a status/read request into a write.
    runtime_field_names = {
        "vla_backend", "backend_id", "backend", "vla_uri", "uri",
        "vla_transport", "vla_image_passing_mode", "vla_profile", "profile",
        "watcher_scheme", "scheme", "watcher_backend", "backend_scheme",
        "watcher_type", "vlm_base_url", "vlm_model",
        "watcher_params", "watcher_states", "states",
        "skip_first_step", "rtc", "thinking", "thinking_judge",
        "enforce_stop", "judge_interval_s",
        "confirm_n", "metadata",
        "long_memory_mode",
    }
    has_runtime_fields = any(key in runtime_field_names for key in body)
    if isinstance(runtime_document, dict):
        has_runtime_fields = has_runtime_fields or any(
            key in runtime_field_names for key in runtime_document
        )
    runtime_mutation_ops = {
        "runtime-edit", "runtime-update", "runtime-patch", "runtime-set",
        "runtime-upsert", "runtime-override-edit", "override-edit",
        "override-update", "override-patch",
    }
    generic_edit_ops = {"edit", "modify", "patch", "mutate", "set", "update"}
    physical_aliases = {
        "stop", "pause", "resume", "hold", "terminate", "takeover",
        "cancel", "cancel-takeover", "cancel_takeover", "take-over",
        "terminate-task",
    }
    is_physical_op = op in physical_aliases

    # Resolve a read first, except when the caller explicitly supplied a
    # nested mutation operation or a runtime patch.
    nested_is_mutation = nested_operation in plan_mutations or nested_operation in {
        "edit", "modify", "patch", "mutate", "set", "update",
    } or nested_operation in runtime_mutation_ops
    resolved_task_id = _control_task_id(body)
    if op in plan_reads and target != "runtime" and not nested_is_mutation:
        return _srv()._plan_get_payload(resolved_task_id or None)
    if op in runtime_reads and target != "plan" and not nested_is_mutation \
            and not has_runtime_patch and not has_runtime_fields:
        return _srv()._runtime_get_payload(resolved_task_id or None)
    if op == "get":
        if target == "plan":
            return _srv()._plan_get_payload(resolved_task_id or None)
        if target == "runtime":
            return _srv()._runtime_get_payload(resolved_task_id or None)
        return {"state": _srv()._state_payload() if body.get("include_robot") else _srv()._snapshot()}, 200
    if op in {"status", "snapshot", "describe", "run-status", "state"} and not target:
        return {"state": _srv()._state_payload() if body.get("include_robot") else _srv()._snapshot()}, 200

    # Determine whether this is a Plan or runtime override edit.  An explicit
    # target always wins; runtime aliases/patches otherwise select runtime,
    # while all remaining edit aliases target the Plan.
    runtime_edit = (
        not is_physical_op and (
            target == "runtime" or op in runtime_mutation_ops
            or (op == "runtime" and (has_runtime_patch or has_runtime_fields
                                      or nested_is_mutation))
            or (op in generic_edit_ops and has_runtime_patch and target != "plan")
        )
    )
    plan_edit = (
        not is_physical_op and (
            target == "plan" or op in plan_mutations
            or (op in generic_edit_ops and not runtime_edit)
            or (op in {"plan", "queue"} and nested_is_mutation)
        )
    )

    if runtime_edit:
        request = _control_nested_document(body, "runtime")
        # Outer aliases carry the actual runtime mutation verb only when it is
        # not already supplied in the payload.  ``_srv()._runtime_edit_payload``
        # strips operation/op/action before applying the patch.
        if nested_operation and nested_operation not in runtime_reads:
            request["operation"] = nested_operation
        # The unified run surface is Agent-facing.  Require an explicit
        # confirmation bit for hot model/judge changes even though the legacy
        # task-id endpoint remains available to trusted WebUI callers; actor
        # policy and the run lease are checked below as a second boundary.
        if request.get("confirm") is not True:
            raise control_plane.ControlPlaneError(
                "运行时覆盖写操作需要 confirm=true",
                code="confirmation_required",
            )
        with _control_guarded(
            ("run",), owner=owner, token=token, actor=actor
        ):
            return _srv()._runtime_edit_payload(
                request, str(request.get("task_id") or "").strip() or None
            )

    if plan_edit:
        request = _control_nested_document(body, "plan")
        if nested_operation and nested_operation not in plan_reads:
            request["operation"] = nested_operation
        elif op in plan_mutations:
            request["operation"] = op
        elif op in generic_edit_ops and not request.get("operation"):
            # ``edit`` with only instruction(s) follows the same inference as
            # the canonical endpoint; an empty edit gets a deterministic 400.
            request["operation"] = "update" if "instruction" in request else (
                "replace" if "instructions" in request or "steps" in request else ""
            )
        elif op in {"plan", "queue"} and not request.get("operation"):
            # We reached this path only for a malformed target/patch request;
            # let the canonical helper return its normal validation message.
            request["operation"] = ""
        if request.get("confirm") is not True:
            raise control_plane.ControlPlaneError(
                "Plan 热编辑写操作需要 confirm=true",
                code="confirmation_required",
            )
        with _control_guarded(
            ("run",), owner=owner, token=token, actor=actor
        ):
            return _srv()._plan_edit_payload(
                request, str(request.get("task_id") or "").strip() or None
            )

    # Existing physical run controls.  They intentionally stay last so a
    # payload's ``action`` field cannot turn a plan/runtime read into a
    # takeover/stop command.
    control_aliases = {
        "cancel": "cancel-takeover", "cancel_takeover": "cancel-takeover",
        "take-over": "takeover", "terminate-task": "terminate",
    }
    control_op = control_aliases.get(op, op)
    control_ops = {
        "stop", "pause", "resume", "hold", "terminate", "takeover",
        "cancel-takeover",
    }
    if control_op not in control_ops:
        raise control_plane.ControlPlaneError(
            "run 域 operation 需为 get/status、plan/queue、runtime、Plan 编辑或 pause/resume/hold/terminate/takeover/stop",
            code="unsupported_operation",
        )
    # ``confirm`` is carried in the payload by the MCP/CLI envelope.  STOP is
    # the emergency safety path and deliberately bypasses this check and any
    # held lease; all other physical controls require an explicit true bit.
    if control_op != "stop" and body.get("confirm") is not True:
        raise control_plane.ControlPlaneError(
            "运行控制写操作需要 confirm=true", code="confirmation_required"
        )
    def _run_stop_payload():
        payload, code = _srv()._stop_request_payload(body)
        if code >= 400:
            raise control_plane.ControlPlaneError(
                payload.get("error") or "stop 参数不合法",
                status=code,
                code=payload.get("code") or "invalid_argument",
            )
        return payload

    fn = {
        "stop": _run_stop_payload,
        "pause": _srv()._pause_payload,
        "resume": _srv()._resume_payload,
        "hold": lambda: _srv()._hold_payload(body.get("action")),
        "terminate": lambda: _srv()._terminate_payload(str(body.get("reason") or "")),
        "takeover": lambda: _srv()._takeover_payload(
            action=str(body.get("action") or "").strip().lower() or None
        ),
        "cancel-takeover": lambda: _srv()._takeover_payload(action="cancel"),
    }[control_op]
    if control_op == "stop":
        # Safety stop must remain available while /run is still inside its
        # admission window (it holds the run-domain lock).  _stop_payload
        # advances the atomic stop epoch and uses its scoped gateway stop.
        result = fn()
    else:
        with _control_guarded(
            ("run",), owner=owner, token=token, actor=actor,
            safety=False,
        ):
            result = fn()
    # 统一控制面的契约是 ``(payload, status)``：stop/pause/resume 等 helper
    # 历史上直接回载荷（或 (payload, code) 元组），这里统一成二元组——否则
    # 调用方解构会炸成 400「too many values to unpack」。
    if isinstance(result, tuple) and len(result) == 2:
        payload_out, status_out = result
        if isinstance(payload_out, int) and not isinstance(payload_out, bool):
            return status_out, payload_out
        return payload_out, status_out if isinstance(status_out, int) else 200
    return result, 200


def _control_plane_operation(req, headers=None):
    """Dispatch one envelope.  Returns ``(payload, status)`` and never launches
    a motion process implicitly; explicit run controls are delegated to the
    existing safety helpers below."""
    domain, operation, payload, owner, token, actor = _control_request_parts(req, headers)
    # Accept carrier names as top-level aliases too.  ``runtime`` normally
    # normalizes to the writable ``run`` domain, but preserving its carrier
    # here makes ``{domain: "runtime", operation: "get"}`` do what a generic
    # Agent expects instead of returning the aggregate run status.  Likewise,
    # ``domain=plan|queue`` is a convenient shorthand for the Plan carrier.
    raw_domain = _control_normalized_operation(
        ((req or {}).get("domain") or (req or {}).get("resource"))
        if isinstance(req, dict) else ""
    )
    if raw_domain in {
        "runtime", "overrides", "runtime-overrides", "runtime-override",
    }:
        domain = "run"
        if isinstance(payload, dict):
            payload = dict(payload)
            payload.setdefault("target", "runtime")
    elif raw_domain in {"plan", "queue", "instructions", "steps"}:
        domain = "run"
        if isinstance(payload, dict):
            payload = dict(payload)
            payload.setdefault("target", "plan")
    if domain in ("", "control", "control-plane", "lock"):
        return _control_lock_operation(req, headers)
    if domain == "policy":
        # Unified alias for the dedicated /control-plane/policy endpoint.
        policy_req = dict(req or {})
        policy_req.setdefault("operation", operation)
        policy_req.setdefault("payload", payload)
        if actor:
            policy_req.setdefault("actor", actor)
        return _control_policy_operation(policy_req, headers)
    if domain == "config":
        if operation not in {"get", "snapshot", "list"}:
            raise control_plane.ControlPlaneError(
                "config 域只支持 get/snapshot", code="read_only"
            )
        return _control_plane_snapshot(payload.get("domains")), 200

    # 「网页能点、MCP 够不到」的运维/人工操作域（2026-10）。它们刻意不在租约域
    # 表里：队列与监视是进程内状态，不是可被租约串行化的配置；运动相关的几项
    # （遥操启停/关节归零/关机）由 ops 域自己套 run 闸门，与 /run 同款。
    _confirm = bool(payload.get("confirm")) if isinstance(payload, dict) else False
    if ops.is_ops_domain(domain):
        return ops.control_ops_operation(
            domain, operation, payload,
            owner=owner, token=token, actor=actor, confirm=_confirm,
        )
    if ops.is_human_domain(domain):
        return ops.control_human_operation(
            domain, operation, payload, actor=actor, confirm=_confirm,
        )

    # RAP 注册机（2026-10）：`rap` 虽是 CONFIG_DOMAINS 成员（投递策略可加租约
    # 串行化），但读操作（profiles/describe/status/state/obs）必须永远可用——
    # 掉线排障时没人愿意先申请租约。写操作（call 的执行、register/unregister）
    # 各自在域内套 run 闸/直接落盘，这里只做分派。
    if rap_domain.is_rap_domain(domain):
        try:
            return rap_domain.control_rap_operation(
                operation, payload, actor=actor, confirm=_confirm,
            )
        except rap_domain._RapError as exc:  # noqa: SLF001 - protocol boundary
            raise control_plane.ControlPlaneError(
                str(exc), status=exc.status, code=exc.code
            ) from exc

    if domain not in control_plane.CONFIG_DOMAINS:
        raise control_plane.ControlPlaneError(
            f"未知控制面域：{domain or '(空)'}", code="invalid_domain"
        )

    read_ops = {"get", "list", "status", "snapshot", "describe"}
    if domain == "settings":
        if operation in read_ops:
            return {"settings": {**_srv()._settings_snapshot(), **display_settings()}}, 200
        if operation in {"set", "update", "patch", "reset"}:
            body = {"reset": True} if operation == "reset" else payload
            with _control_guarded(("settings",), owner=owner, token=token, actor=actor):
                return _control_result(domain, operation, _srv()._post_settings(body))
    elif domain == "watcher":
        # 判定方案（link/human/rules）是只读注册表；判据本体 = Link 内置，
        # 没有可安装的判定任务（watcher_tasks 预设层 2026-09 取消）。
        if operation in read_ops:
            return {"schemes": _srv()._watcher_schemes_payload()}, 200
        op = _control_normalized_operation(operation)
        if op in {"observe", "status", "context", "judge", "decide", "decision"}:
            # Async Agent watcher: observe is the canonical run_context read;
            # judge is the only write and requires the run-scoped credential.
            # A local import avoids the control_plane<->runtime_ops module cycle.
            from domains.runtime_ops import _agent_watcher_operation
            return _agent_watcher_operation(op, payload, actor=actor)
        return {"ok": False, "error": "判定任务预设层已取消：判据恒为 Link 内置"}, 400
    elif domain == "vla":
        if operation in read_ops:
            return _control_vla_payload(), 200
        if operation == "rtc-check":
            from action_models.selfcheck import check
            from domains.action_ops import ActionError
            try:
                return _control_result(domain, operation, check(payload))
            except ActionError as exc:
                raise control_plane.ControlPlaneError(str(exc), status=exc.status, code=exc.code) from exc
        if operation in {"set", "update", "upsert", "save"}:
            with _control_guarded(("vla",), owner=owner, token=token, actor=actor):
                entry = _srv()._upsert_vla_backend(payload.get("entry", payload))
            return {"backend": _control_public(entry), **_control_vla_payload()}, 200
        if operation in {"delete", "remove"}:
            with _control_guarded(("vla",), owner=owner, token=token, actor=actor):
                outcome = _srv()._delete_vla_backend(
                    payload.get("id"), str(_srv()._active.get("vla_backend") or "")
                )
            return {**outcome, **_control_vla_payload()}, 200
        if operation in {"test", "probe"}:
            probe = _srv()._probe_vla_endpoint(
                payload.get("uri"), str(payload.get("transport") or "harrix-msgpack"),
                timeout_s=min(float(payload.get("timeout_s") or 5.0), 15.0),
                probe_inference=bool(payload.get("probe_inference", True)),
            )
            return probe, 200 if probe.get("ok") else 502
    elif domain == "system0":
        if operation in read_ops:
            return _srv()._system0_snapshot(), 200
        if operation in {"set", "update", "select", "save"}:
            selected = payload.get("system0", payload.get("selected")) or _srv()._system0_selected_id()
            with _control_guarded(("system0",), owner=owner, token=token, actor=actor):
                return _srv()._system0_save_payload(selected, payload.get("gripper_reverse"))
        # 2026-10：注册/输入池/重置这些「注册弹窗与仿真面板」的操作此前只有
        # legacy 路由，Agent 完全够不到。它们都是 system0 域的原子操作，塞进
        # 同一域比再开五个工具更省工具位。
        if operation in {"assign", "assign_devices"}:
            # One canonical master/slave assignment implementation, not a
            # second selector or a legacy per-run execution override.
            for role in ("master", "slave"):
                if role in payload and not isinstance(payload[role], dict):
                    raise control_plane.ControlPlaneError(
                        f"{role} must be a device selection object",
                        code="invalid_arguments")
            selected = payload.get("system0") or _srv()._system0_selected_id()
            with _control_guarded(("system0",), owner=owner, token=token, actor=actor):
                return _srv()._system0_save_payload(
                    selected, master=payload.get("master"), slave=payload.get("slave"))
        if operation in {"selftest"}:
            return _srv()._system0_selftest_payload(payload.get("system0"))
        if operation in {"probe", "handshake"}:
            return _srv()._system0_probe_payload(dict(payload))
        if operation in {"inputs", "input_list"}:
            return _srv()._system0_inputs.snapshot(), 200
        if operation in {"input_remove", "inputs_remove"}:
            return _srv()._system0_input_remove_payload(dict(payload))
        if operation in {"configure", "register"}:
            with _control_guarded(("system0",), owner=owner, token=token, actor=actor):
                return _srv()._system0_configure_payload(dict(payload))
        if operation in {"activate", "switch"}:
            target = payload.get("system0", payload.get("selected"))
            with _control_guarded(("system0",), owner=owner, token=token, actor=actor,
                                  safety=False):
                return _srv()._system0_activate_payload(
                    target, payload.get("gripper_reverse"), payload.get("scene"))
        if operation in {"reset"}:
            # 仿真重置会重建场景：与 /run 同域串行，且必须显式确认。
            if payload.get("confirm") is not True:
                raise control_plane.ControlPlaneError(
                    "system0.reset 会重建仿真场景，需要 confirm=true",
                    code="confirmation_required")
            with _control_guarded(("system0",), owner=owner, token=token, actor=actor):
                return _srv()._system0_reset_payload(
                    payload.get("system0", payload.get("selected")), payload.get("scene"))
    elif domain == "xr":
        if operation in read_ops:
            return {"config": _srv()._xr_harness_public(_srv()._xr_harness_load())}, 200
        if operation in {"set", "update", "save"}:
            with _control_guarded(("xr",), owner=owner, token=token, actor=actor):
                return _srv()._post_xr_harness(payload)
        if operation in {"probe", "test"}:
            return _srv()._xr_harness_probe()
    elif domain == "cards":
        if operation in {"list", "snapshot"}:
            cards = task_cards.list_cards(
                query=payload.get("query", ""), tags=payload.get("tags", payload.get("tag")),
                card_type=payload.get("card_type", payload.get("type", "")),
                purpose=payload.get("purpose", ""), match=payload.get("match", "all"),
                limit=payload.get("limit"),
            )
            return {"cards": cards}, 200
        if operation in {"search", "find"}:
            return {"cards": task_cards.list_cards(
                query=payload.get("query", ""), tags=payload.get("tags", payload.get("tag")),
                card_type=payload.get("card_type", payload.get("type", "")),
                purpose=payload.get("purpose", ""), match=payload.get("match", "all"),
                limit=payload.get("limit", 20),
            )}, 200
        if operation in {"get", "describe"}:
            card_id = str(payload.get("card_id") or payload.get("id") or "").strip()
            card = task_cards.load_card(card_id) if task_cards.CARD_ID_RE.match(card_id) else None
            if card is None:
                return {"ok": False, "error": f"card not found: {card_id}"}, 404
            return {"card": card}, 200
        if operation in {"resolve", "select", "use"}:
            card, matches = task_cards.resolve_card(
                card_id=payload.get("card_id", payload.get("id", "")),
                title=payload.get("title", ""), query=payload.get("query", ""),
                tags=payload.get("tags", payload.get("tag")),
                card_type=payload.get("card_type", payload.get("type", "")),
                purpose=payload.get("purpose", ""), match=payload.get("match", "all"),
                limit=payload.get("limit", 20),
            )
            if card is None:
                return {"ok": False, "error": "card selection is ambiguous or not found", "matches": matches}, 404
            detail = payload.get("detail", "full")
            projected = task_cards.project_card(card, detail)
            return {"card": projected, "matches": matches,
                    "run_template": {"card_id": card.get("card_id"),
                                     "instruction": card.get("instruction"),
                                     "groups": card.get("groups", []),
                                     "vla_backend_def": card.get("vla_backend_def")}}, 200
        if operation == "validate":
            return {"card": task_cards.sanitize_card(payload, allow_missing_id=True)}, 200
        if operation in {"create", "save", "upsert", "import", "update"}:
            raw_card = payload.get("card") if isinstance(payload.get("card"), dict) else payload
            allow_missing = operation in {"create", "save", "upsert"}
            with _control_guarded(control_plane.CONFIG_DOMAINS, owner=owner, token=token, actor=actor):
                card = task_cards.sanitize_card(raw_card, allow_missing_id=allow_missing)
                existing = task_cards.load_card(card["card_id"])
                imported = existing is None or task_cards.card_identity(existing) != task_cards.card_identity(card)
                runtime = _srv()._install_card_dependencies(card)
                if operation == "import" and not imported and isinstance(existing, dict):
                    runtime = {**(existing.get("runtime") or {}), **runtime}
                    card = existing
                card = task_cards.save_card(card, runtime=runtime)
            return {"card": card, "imported": imported}, 200
        if operation in {"delete", "remove"}:
            card_id = str(payload.get("card_id") or payload.get("id") or "").strip()
            with _control_guarded(control_plane.CONFIG_DOMAINS, owner=owner, token=token, actor=actor):
                deleted = task_cards.delete_card(card_id)
            return ({"deleted": card_id} if deleted else {"ok": False, "error": "card not found"}), (200 if deleted else 404)
    elif domain == "run":
        return _control_run_operation(
            payload, operation, owner=owner, token=token, actor=actor
        )

    raise control_plane.ControlPlaneError(
        f"{domain} 域不支持 operation={operation}", code="unsupported_operation"
    )
