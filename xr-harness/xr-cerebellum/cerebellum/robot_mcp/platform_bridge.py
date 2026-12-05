"""Host the upstream gateway on the platform's selected RAP connection.

The upstream owns schemas, validation, RAP calls, images and trajectory recording.
This module only owns lifecycle, connection selection and platform admission.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "src"
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))

UPSTREAM_SHA = "5313d11fba6931f47c54883c809e22fd8b8f638a"
SAFETY_TOOLS = {"robot_safe_stop", "robot_cancel_action"}
CONTROL_TOOLS = {"robot_set_action_paused"}
# Include wrappers and policy execution. Preview calls take the same admission
# gate, so the selected device cannot change between validation and dispatch.
WRITE_TOOLS = {"execute_action", "robot_reset", "run_vla", "execute_policy",
               "robot_start_recording", "robot_stop_recording"}
#: Tools that never move or change robot state.  Everything else is fail-closed
#: through platform admission; a future read-only tool must be added here.
READ_ONLY_TOOLS = {
    "toolset_health", "robot_describe", "robot_status", "robot_get_state",
    "robot_get_obs", "robot_get_action_status", "robot_env_describe",
    "robot_env_state", "robot_env_score", "robot_get_recording",
    "robot_get_video_streams", "object_segment", "object_pose",
    "grasp_estimate", "vlm_query", "plan", "collision_check",
    "policy_list", "policy_get", "vla_infer",
}
OPTIONAL_TOOLS = {"robot_get_recording", "execute_policy",
                  "robot_get_video_streams"}
#: What an unprofiled /robot-tools caller may actually invoke: reads, safety
#: tools, and execute_action's preview path (the call gate in the POST route
#: rejects confirm_motion=true without a profile).  The stdio adapter
#: advertises exactly this subset, so tools/list never names a tool that can
#: only answer with an admission error.
UNPROFILED_TOOLS = READ_ONLY_TOOLS | SAFETY_TOOLS | {"execute_action"}


class Gateway:
    """One event loop per cached upstream MCP instance; Stop can run concurrently."""

    def __init__(self, config):
        from robot_toolset_mcp.server import build_mcp
        from cerebellum_robot.rap_connection import Connection
        self.config = config
        def resident_connection(channel):
            from types import SimpleNamespace
            from cerebellum_robot import platform_observations as pool, platform_commands
            from robot_toolset_mcp.rap_client import parse_endpoint
            backend=Connection(channel)
            if not pool.configured(): return backend
            address,_=parse_endpoint(config.rap_endpoint)
            return SimpleNamespace(state=pool.Reader(address,backend.state),motion=backend.motion,
                env=platform_commands.Env(address,backend.env))
        self.mcp = build_mcp(config, _connection_factory=resident_connection)
        resources = getattr(self.mcp, "rap_resources", ()) or ()
        self.client = resources[0] if resources else None
        if self.client is not None:
            # Embedded in the platform: every motion/Env write must carry a
            # scoped platform command owner.  A missing admission fails closed
            # instead of silently writing to the device over the direct channel.
            self.client.require_platform_routing = True
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True,
                                       name="robot-mcp")
        self.thread.start()
        self.active = 0
        try:
            self.specs = self.run(self.mcp.list_tools())
        except Exception:
            self.close()
            raise

    def close(self):
        for resource in self.mcp.rap_resources:
            resource.close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()

    def run(self, coroutine):
        # Transport/robot RPC deadlines belong to the upstream gateway. Never
        # replay a potentially executed action after an HTTP timeout.
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def call(self, name, arguments, *, allowed_tools=None):
        from robot_toolset_mcp.trajectory import json_value
        from robot_toolset_mcp.tool_access import tool_scope
        async def invoke():
            with tool_scope(allowed_tools):
                return await self.mcp.call_tool(name, arguments)
        result = self.run(invoke())
        if hasattr(result, "model_dump"):
            return result.model_dump(mode="json", by_alias=True, exclude_none=True)
        if isinstance(result, tuple):
            content, structured = result
            return {"content": json_value(content), "structuredContent": json_value(structured),
                    "isError": False}
        return {"content": json_value(result), "isError": False}


_LOCK = threading.Lock()
_GATEWAYS = {}
_FAILURES = {}


def _public_name(name):
    # The platform already exposes rap_<capability> with a different schema
    # (targets rather than batches). Never publish two tools under that name.
    return f"robot_mcp_{name}" if name.startswith("rap_") else name


def _specs(gateway):
    return [{**t.model_dump(mode="json", by_alias=True, exclude_none=True),
             "name": _public_name(t.name)} for t in gateway.specs]


def _selected_connection():
    # Explicitly require the SELECTED connection. domains.rap._select_runtime
    # falls back to another registered robot; that is not appropriate here.
    from domains.rap import _connections
    return next((c for c in _connections() if c.get("selected")), None)


def _config(connection):
    try:
        from data_sources.data_root import data_path
    except ImportError:  # standalone upstream checkout
        from data_sources.data_root import data_path
    from robot_toolset_mcp.config import McpConfig, load_config
    config_path = os.environ.get("CEREBELLUM_ROBOT_MCP_CONFIG", "").strip()
    base = (load_config(config_path) if config_path else
            McpConfig(sam3_address="", pose_address="", grasp_address="", robot_address="",
                      collision_address="", vlm_base_url="", plan_base_url="", vla_uri=""))
    if config_path:
        # Upstream standalone deployments default absent services to localhost.
        # Here an empty/absent address means unconfigured, not an implicit local
        # model server. Explicit environment overrides still take precedence.
        import yaml
        document = yaml.safe_load(Path(config_path).expanduser().read_text()) or {}
        services = document.get("services") or document.get("client", {}).get("services") or {}
        addresses = {}
        for field, env, keys in (
            ("sam3_address", "SAM3_GRPC_ADDR", ("sam3",)),
            ("pose_address", "OBJECT_POSE_GRPC_ADDR", ("object_pose", "pose")),
            ("grasp_address", "GRASP_GRPC_ADDR", ("grasp",)),
            ("collision_address", "COLLISION_GRPC_ADDR", ("collision",)),
        ):
            if not os.environ.get(env) and not any(services.get(key) for key in keys):
                addresses[field] = ""
        vlm = services.get("vlm") or {}
        if not os.environ.get("OPENAI_BASE_URL") and not (vlm.get("base_url") if isinstance(vlm, dict) else vlm):
            addresses["vlm_base_url"] = ""
        base = replace(base, **addresses)
    identity = hashlib.sha256(str(connection["motion_addr"]).encode()).hexdigest()[:12]
    artifacts = Path(data_path("robot_mcp")) / identity
    return replace(base, rap_endpoint=connection["motion_addr"],
                   artifact_dir=artifacts, log_path=artifacts / "calls.jsonl",
                   policy_dir=base.policy_dir or ROOT / "policies")


def _gateway(connection, *, refresh=False, pin=False):
    config = _config(connection)
    key = repr(config)
    with _LOCK:
        if key in _GATEWAYS:
            gateway = _GATEWAYS[key]
            if refresh and gateway.active == 0:
                del _GATEWAYS[key]
                gateway.close()
            else:
                if pin:
                    gateway.active += 1
                return gateway
        failed = _FAILURES.get(key)
        if failed and not refresh and time.monotonic() - failed[0] < 10:
            raise RuntimeError(failed[1])
        # Upstream auxiliary RPC clients keep module-level service addresses.
        # Do not construct a second configuration while the first is in use:
        # it could redirect an in-flight perception call to another service.
        if any(gateway.active for gateway in _GATEWAYS.values()):
            raise RuntimeError("原执行端仍有工具调用，完成后才能切换工具连接或配置")
        for old in _GATEWAYS.values():
            old.close()
        _GATEWAYS.clear()
        try:
            gateway = Gateway(config)
        except Exception as exc:
            _FAILURES[key] = (time.monotonic(), str(exc))
            raise
        _GATEWAYS[key] = gateway
        _FAILURES.pop(key, None)
        if pin:
            gateway.active += 1
        return gateway


def _dependencies(name, config):
    requirements = {
        "object_segment": (config.sam3_address, "SAM3 服务"),
        "object_pose": (config.pose_address, "物体位姿服务"),
        "grasp_estimate": (config.grasp_address, "抓取估计服务"),
        "collision_check": (config.collision_address, "MoveIt 碰撞检查服务"),
        "plan": (config.plan_base_url, "Plan 模型服务"),
        "vlm_query": (config.vlm_base_url and config.vlm_model, "VLM 模型服务"),
        "vla_infer": (config.vla_uri, "VLA 模型服务"),
        "run_vla": (config.vla_uri and config.rap_vla_binding, "VLA 服务及 RAP binding"),
    }
    value = requirements.get(name)
    return value[1] if value and not value[0] else ""


def _tool_call_timeout_ms(config):
    """Let the existing Harness MCP client outlive the gateway's RPC deadlines."""
    # execute_policy accepts up to 600s even when its configured default is lower.
    seconds = [config.timeout_s, config.observation_timeout_s,
               config.motion_timeout_s, config.policy_timeout_s,
               config.plan_timeout_s, 600]
    if any(not math.isfinite(value) or value <= 0 for value in seconds):
        raise ValueError("Robot MCP timeouts must be finite positive seconds")
    return math.ceil((max(seconds) + 30) * 1000)


def catalog(*, refresh=False):
    inventory = json.loads((ROOT / "inventory.json").read_text())
    connection = _selected_connection()
    config, specs, error = None, {}, ""
    try:
        if connection:
            config = _config(connection)
            specs = {t["name"]: t for t in _specs(_gateway(connection, refresh=refresh))}
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    write_available = _write_available()
    rows = []
    for item in inventory:
        name = item["name"]
        exposed = name in specs
        dependency = _dependencies(name, config) if config else ""
        configured = bool(config and (item["default"] or name in config.rap_extra_tools
                                      or config.robot_profile and name in {"object_segment", "robot_get_proposal"}))
        if not connection:
            status, reason = "disconnected", "请先在 System 0 方案选择 RAP 执行端"
        elif error:
            status, reason = "unavailable", error
        elif exposed and dependency:
            status, reason = "needs_config", f"需要配置{dependency}"
        elif name in {"robot_reset", "robot_start_recording", "robot_stop_recording",
                      "run_vla"} and not write_available:
            status, reason = "unavailable", "平台命令网关未启用；机器人写操作不可用"
        elif exposed:
            status, reason = "ready", "已接入平台 MCP"
        elif not configured:
            status, reason = "disabled", "可选扩展，尚未启用"
        else:
            status, reason = "unsupported", "当前 RAP 后端或部署模式不提供此工具"
        rows.append({**item, "exposed": exposed, "status": status, "reason": reason,
                     "optional": name in OPTIONAL_TOOLS,
                     "preview": name in UNPROFILED_TOOLS,
                     "write": name in WRITE_TOOLS,
                     "write_available": bool(write_available),
                     "inputSchema": specs.get(name, {}).get("inputSchema"),
                     "description": specs.get(name, {}).get("description", item["description"])})
    # Capability-specific wrappers are generated by upstream from Describe.
    known = {r["name"] for r in rows}
    if "robot_safe_stop" not in known:
        rows.append({
            "name": "robot_safe_stop",
            "label": "安全停止",
            "group": "动作控制",
            "default": False,
            "status": "ready" if connection else "disconnected",
            "reason": ("平台网关确认停止；免确认、绕过运行锁，只作用于当前动作的精确设备"
                       if connection else "请先在 System 0 方案选择 RAP 执行端"),
            "exposed": bool(connection),
            "optional": False,
            "preview": True,
            "write": False,
            "write_available": True,
            "description": ("Stop the exact selected/active robot through the platform gateway. "
                            "Returns terminal proof; if stop cannot be confirmed the gateway "
                            "latches stop_unconfirmed and rejects subsequent motion."),
            "inputSchema": {"type": "object", "additionalProperties": False,
                            "properties": {
                                "reason": {"type": "string", "maxLength": 200},
                                "wait_s": {"type": "number", "minimum": 0, "maximum": 30}}},
        })
        known.add("robot_safe_stop")
    for name, spec in specs.items():
        if name not in known:
            rows.append({"name": name, "label": name, "group": "原子能力", "default": False,
                         "status": "ready", "reason": "由 RAP Describe 生成", "exposed": True,
                         "optional": False, "preview": name in UNPROFILED_TOOLS,
                         "write": _is_write_call(name, {}),
                         "write_available": bool(write_available),
                         "description": spec.get("description", ""), "inputSchema": spec["inputSchema"]})
    exposed_count = len(specs) + (1 if connection else 0)
    return {"ok": not error, "runtime": connection["id"] if connection else None,
            "endpoint": connection["motion_addr"] if connection else None,
            "error": error, "upstream_sha": UPSTREAM_SHA, "mcp_path": "/mcp",
            "config_path": os.environ.get("CEREBELLUM_ROBOT_MCP_CONFIG", ""),
            "write_available": bool(write_available),
            "tools": rows, "exposed_count": exposed_count,
            "tool_call_timeout_ms": _tool_call_timeout_ms(config) if config else None,
            "ready_count": sum(r["status"] == "ready" for r in rows)}


def specs():
    connection = _selected_connection()
    if not connection:
        return []
    try:
        return _specs(_gateway(connection))
    except Exception:
        # Keep the platform's own tools usable when the robot is disconnected.
        return []


def _command_service(server):
    service = getattr(server, "_command_service", None)
    return service if service is not None and getattr(service, "gateway", None) is not None else None


def _mcp_result(payload):
    """Keep the upstream MCP result shape for HTTP/FastMCP consumers."""
    if isinstance(payload, dict) and isinstance(payload.get("content"), list):
        return payload
    is_error = isinstance(payload, dict) and payload.get("ok") is False
    return {
        "content": [{"type": "text",
                     "text": json.dumps(payload, ensure_ascii=False, default=str)}],
        "structuredContent": payload,
        "isError": bool(is_error),
    }


def _write_available(server=None):
    server = server if server is not None else sys.modules.get("server")
    return _command_service(server) is not None


def _active_address(server, connection):
    active = dict(getattr(server, "_active", {}) or {})
    return str(active.get("direct_address") or connection["motion_addr"])


def _gateway_snapshot(service, address):
    try:
        return dict(service.gateway.snapshot(address) or {})
    except Exception as exc:  # noqa: BLE001 - status is diagnostics only
        return {"error": f"{type(exc).__name__}: {exc}"}


def _is_write_call(name, arguments):
    if name in SAFETY_TOOLS or name in CONTROL_TOOLS:
        return True
    if name in READ_ONLY_TOOLS:
        return False
    if name in WRITE_TOOLS:
        # execute_action is a read-only preview unless the caller explicitly
        # confirms the motion.  execute_policy cannot move unless its outer
        # confirm_motion is true (the child call also requires the same bit).
        if name in {"execute_action", "execute_policy"}:
            return arguments.get("confirm_motion") is True
        return True
    # Unknown/new tool names fail closed: an unclassified capability is not
    # allowed to write directly just because it was added upstream.
    return True


def _safe_stop(server, connection, arguments, actor, owner, lock_token):
    import control_plane
    reason = str(arguments.get("reason") or "robot_mcp.safe_stop")
    try:
        wait_s = float(arguments.get("wait_s") or 10)
    except (TypeError, ValueError):
        wait_s = 10.0
    wait_s = max(1.0, min(wait_s, 30.0))
    address = _active_address(server, connection)
    service = _command_service(server)
    if service is None:
        # Embedded/legacy fallback: still use the platform's scoped stop path,
        # never a direct RAP Control call.
        with control_plane.request_guard(("run",), actor=actor, owner=owner,
                                         token=lock_token, safety=True, serialize=False):
            if not hasattr(server, "_stop_payload"):
                raise RuntimeError("平台命令网关未启用，无法确认停止")
            return server._stop_payload(reason, wait_s=wait_s)
    with control_plane.request_guard(("run",), actor=actor, owner=owner,
                                     token=lock_token, safety=True, serialize=False):
        try:
            stop = service.gateway.prepare_stop(address, reason, timeout=wait_s)() or {}
        except Exception as exc:  # noqa: BLE001 - surfaced as unconfirmed
            stop = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        gateway = _gateway_snapshot(service, address)
        confirmed = bool(stop.get("ok")) and not gateway.get("blocked")
        return {
            **stop,
            "ok": confirmed,
            "address": address,
            "request_id": "stop-" + uuid.uuid4().hex,
            "gateway": gateway,
            "blocked": bool(gateway.get("blocked")),
            "stop_unconfirmed": not confirmed,
            "code": None if confirmed else "stop_unconfirmed",
            "error": "" if confirmed else str(stop.get("error") or "stop was not confirmed"),
        }


def _control_action(server, connection, name, arguments, actor, owner, lock_token):
    import control_plane
    from google.protobuf.json_format import MessageToDict
    from cerebellum_robot.rap_protocol import rap_pb2 as pb

    service = _command_service(server)
    if service is None:
        raise RuntimeError("平台命令网关未启用，无法控制动作")
    address = _active_address(server, connection)
    if name == "robot_cancel_action":
        action_id = str(arguments.get("action_id") or "")
        request_id = str(arguments.get("request_id") or "")
        if bool(action_id) == bool(request_id):
            raise ValueError("robot_cancel_action 需要 action_id 或 request_id（二选一）")
        request = pb.ControlRequest(cancel=pb.ActionQuery(
            **({"action_id": action_id} if action_id else {"request_id": request_id})))
    else:
        action_id = str(arguments.get("action_id") or "")
        if not action_id:
            raise ValueError("robot_set_action_paused 需要 action_id")
        paused = bool(arguments.get("paused", True))
        request = pb.ControlRequest(**(
            {"pause" if paused else "resume": pb.ActionQuery(action_id=action_id)}))
    with control_plane.request_guard(("run",), actor=actor, owner=owner,
                                     token=lock_token, safety=False, serialize=False):
        response = service.gateway.control(
            address, "platform", request, privileged=True, timeout=10)
    if response.WhichOneof("result") != "action":
        raise RuntimeError("RAP 未返回动作控制结果")
    return {"ok": True, "address": address,
            "action": MessageToDict(response.action, preserving_proto_field_name=True,
                                    always_print_fields_with_no_presence=True)}


@contextmanager
def _admit(server, gateway, name, arguments, connection, actor, owner, lock_token):
    """Admit one state-changing robot call through the platform motion gateway.

    A write reserves the exact selected device, publishes its request identity,
    and receives a revocable worker credential from the platform command
    service.  The upstream RapClient is configured to route ExecuteAction /
    Control / Env writes through that credential; without this context it fails
    closed.  Safety tools are handled before this function and never take the
    run lock.
    """
    if not _is_write_call(name, arguments):
        yield
        return
    if _command_service(server) is None:
        raise RuntimeError("平台命令网关未启用；机器人写操作不可用")
    from domains import action_ops
    request_id = str(arguments.get("request_id") or "").strip()
    if not request_id:
        request_id = "robot-" + uuid.uuid4().hex
    guard = (server._control_guarded(("run", "system0"), actor=actor, owner=owner,
                                     token=lock_token)
             if hasattr(server, "_control_guarded") else nullcontext())
    with guard:
        with action_ops._direct_motion_slot(
                address=connection["motion_addr"], request_id=request_id,
                purpose=f"robot_mcp:{name}") as slot:
            routing = (slot or {}).get("routing")
            if not routing:
                raise RuntimeError("平台未返回可撤销的机器人执行归属；写操作未下发")
            client = gateway.client
            if client is None:
                raise RuntimeError("Robot MCP 客户端未连接；写操作未下发")
            client.set_command_routing(routing)
            try:
                yield
            finally:
                client.set_command_routing(None)


def call(name, arguments, *, actor="", owner="", lock_token="", server=None, tool_manifest=None):
    if not isinstance(name, str) or not name:
        raise ValueError("name 必须是非空字符串")
    if not isinstance(arguments, dict):
        raise ValueError("arguments 必须是 JSON object")
    receipt_mode = os.environ.get('CEREBELLUM_ROBOT_MODEL_RECEIPTS', 'full')
    if receipt_mode not in {'full', 'compact'}:
        raise ValueError('CEREBELLUM_ROBOT_MODEL_RECEIPTS must be full or compact')
    store = None
    if receipt_mode == 'compact':
        from data_sources.data_root import data_path
        from mcp_result_view import ReceiptStore
        store = ReceiptStore(os.environ.get('CEREBELLUM_MCP_RECEIPT_DIR') or data_path('mcp-receipts'))
    connection = _selected_connection()
    if not connection:
        raise RuntimeError("请先选择已连接的 RAP 执行端")
    if server is None:
        import server
    if name in SAFETY_TOOLS:
        return _mcp_result(_safe_stop(server, connection, arguments, actor, owner, lock_token))
    if name in CONTROL_TOOLS:
        return _mcp_result(_control_action(server, connection, name, arguments, actor, owner, lock_token))
    gateway = _gateway(connection, pin=True)
    try:
        source_name = next((t.name for t in gateway.specs if _public_name(t.name) == name), None)
        if source_name is None:
            raise ValueError(f"当前执行端未启用工具：{name}")
        dependency = _dependencies(source_name, gateway.config)
        if dependency:
            raise RuntimeError(f"需要配置{dependency}")
        if tool_manifest:
            import agent_tool_profiles
            agent_tool_profiles.operation_allowed(name, arguments, tool_manifest['groups'])
            if (tool_manifest['runtime'], tool_manifest['endpoint']) != (connection['id'], connection['motion_addr']):
                raise RuntimeError('Selected RAP connection changed; refresh tools for a new session')
            expected = tool_manifest.get('provider_schema_hashes', {}).get(name)
            spec = next(t for t in gateway.specs if t.name == source_name)
            shape = {'name': name, 'description': spec.description or '', 'inputSchema': spec.inputSchema}
            actual = hashlib.sha256(json.dumps(shape, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if expected and actual != expected:
                raise RuntimeError('RAP tool contract changed; refresh tools for a new session')
        call_args = dict(arguments)
        if source_name in {"execute_action", "robot_reset"} and not call_args.get("request_id"):
            # Publish the same durable identity in the platform stop ledger and
            # in the RAP stream so a scoped stop can name exactly this action.
            call_args["request_id"] = "robot-" + uuid.uuid4().hex
        try:
            with _admit(server, gateway, source_name, call_args, connection,
                        actor, owner, lock_token):
                result = gateway.call(source_name, call_args,
                                      allowed_tools=tool_manifest['groups']['robot'] if tool_manifest else None)
            if store is not None:
                from robot_mcp.model_receipt import project_receipt
                return project_receipt(source_name, result, store=store)
            return result
        except Exception as exc:
            code = str(getattr(exc, "code", "") or "")
            if code in {"stop_unconfirmed", "run_busy", "control_busy",
                        "control_reserved", "owner_revoked", "owner_mismatch",
                        "homing", "teleop_active", "takeover_active",
                        "replay_busy", "command_endpoint_unavailable"}:
                return _mcp_result({
                    "ok": False, "code": code, "error": str(exc),
                    "stop_unconfirmed": code == "stop_unconfirmed",
                    "dispatched": False, "outcome": "not_dispatched",
                    "next": ("call robot_safe_stop and confirm the gateway barrier is clear"
                             if code == "stop_unconfirmed" else None),
                })
            raise
    finally:
        with _LOCK:
            gateway.active -= 1
