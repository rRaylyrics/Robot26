#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""平台自带的 MCP 端点（同一进程、同一端口、同一份 TLS）。

为什么在平台进程里再挂一个 MCP：MCP 是**平台自己**的服务接口（读配置、改配置、
跑动作、转发 RAP 能力），不是第三方集成。让它跟着平台走——同一个 5006 端口、
同一张证书、同一套 actor/租约策略——部署上就只有一个服务要起、只有一个地址要发，
也不用再多一个 8010 端口或额外常驻进程。

与 `platform_mcp.py` 的关系（刻意分层，避免两套工具面分叉）：

* **工具声明**只有一份：`mcp_wire.WIRE_TOOL_NAMES`（5 个 compact wire 工具）+
  `domains.rap.rap_dynamic_tools()`（设备派生的 `rap_*`）。历史细粒度
  `platform_mcp.CORE_TOOL_SPECS` 仍是实现与 v1 冻结契约；本模块只做协议编解码，
  不复制任何 schema；
* **执行**复用同一个进程内 HTTP 客户端语义：`platform_mcp.ControlPlaneClient`
  指向本机端口（一次 loopback，~1ms），因此 `/agent-surface`、`/control-plane`、
  `/api/v1/action/run` 的行为与 stdio 适配器**逐字节一致**；
* **stdio / 独立 HTTP**（8010）入口仍然保留：给不能直连平台端口、或希望把 MCP
  进程与平台隔开的部署（Claude Desktop、别的机器上的 Agent）。两者工具面相同。

协议：MCP JSON-RPC 2.0 over HTTP（stateless）。支持 initialize / tools/list /
tools/call / ping / resources/list；通知类消息回 202 空体。不做 SSE 服务端推送
（全部工具都是请求-响应，没有需要服务端主动推的东西）。

依赖纪律：只 import stdlib 与同级模块；**不 import mcp**（平台镜像不装可选依赖）。
图片结果直接按 MCP 规范产出 `{"type":"image","data":...,"mimeType":...}` 内容块。
"""
from __future__ import annotations

from contextvars import ContextVar

import json
import os
import re
from typing import Any

import platform_mcp
import mcp_wire
import mcp_toolsets

__all__ = [
    "PROTOCOL_VERSION",
    "rpc",
    "tool_catalog",
    "mcp_instructions",
]

#: 能协商的协议版本（新到旧）；客户端请求的版本在其中就直接回用。
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

#: 平台内 /mcp 与 stdio 适配器共用同一份操作手册。
def mcp_instructions() -> str:
    from mcp_result_view import native_result_view, COMPACT_INSTRUCTIONS
    return platform_mcp.MCP_INSTRUCTIONS + (COMPACT_INSTRUCTIONS if native_result_view() else "")


def _result_view_config_error() -> str:
    """Return one actionable message for a bad compact config, else ''."""
    try:
        from mcp_result_view import native_result_view
        native_result_view()
    except (ValueError, OSError) as exc:
        return str(exc)
    return ""


_REQUEST_ORIGIN = ContextVar("mcp_request_origin", default=None)


def _in_process_client(actor: str = ""):
    """A ControlPlaneClient that talks to THIS platform over loopback.

    走本机端口而不是直接调函数，是为了让「工具语义」只有一份实现：校验、租约、
    回滚、审计、错误码全部照旧走 /agent-surface 与 /control-plane，MCP 只做编解码。
    """
    port = int(os.environ.get("CEREBELLUM_PORT", "5006"))
    base = _REQUEST_ORIGIN.get() or os.environ.get("CEREBELLUM_SELF_URL", "").strip() or f"http://127.0.0.1:{port}"
    return platform_mcp.ControlPlaneClient(
        base,
        owner=os.environ.get("XR_CONTROL_OWNER", "platform-mcp"),
        actor=actor or os.environ.get("CEREBELLUM_MCP_ACTOR", "agent"),
    )


def _image_block(data_b64: str, mime: str) -> dict:
    return {"type": "image", "data": data_b64, "mimeType": mime or "image/jpeg"}


def _json_text(value: Any) -> dict:
    return {"type": "text",
            "text": json.dumps(value, ensure_ascii=False, default=str)}


def _usable_image_data(value: Any) -> bool:
    """Reject empty values and compact-mode archive placeholders."""
    if not isinstance(value, str) or not value:
        return False
    from mcp_result_view import is_archived_binary
    return not is_archived_binary(value)


def _image_blocks(value: Any, blocks: list) -> bool:
    """Append one block per image found in ``value``; return True if it was pixels."""
    # 0) platform_mcp returned a neutral RAP-observation carrier because the
    #    optional ``mcp`` package (FastMCP Image) is not installed here.
    if isinstance(value, dict) and isinstance(value.get("_rap_inline_images"), list):
        payload = value.get("_rap_payload")
        found = False
        for image in value["_rap_inline_images"]:
            if not isinstance(image, dict) or not _usable_image_data(image.get("base64")):
                continue
            blocks.append(_image_block(image["base64"],
                                       image.get("mimeType") or "image/jpeg"))
            found = True
        if found:
            blocks.append(_json_text(payload))
        return found
    # 1) FastMCP Image（stdio 适配器路径，装了 mcp 时 core 工具直接回 Image 对象）
    to_content = getattr(value, "to_image_content", None)
    if callable(to_content):
        try:
            content = to_content()
            data = getattr(content, "data", "")
            if isinstance(data, (bytes, bytearray)):
                import base64 as _base64

                data = _base64.b64encode(bytes(data)).decode("ascii")
            blocks.append({"type": "image", "data": str(data),
                           "mimeType": getattr(content, "mimeType", "image/jpeg")})
            return True
        except Exception:  # noqa: BLE001 - fall through to the dict path
            return False
    if not isinstance(value, dict):
        return False
    # 2) attachment 的单图载荷
    if (_usable_image_data(value.get("base64"))
            and str(value.get("content_type", "")).startswith("image/")):
        blocks.append(_image_block(value["base64"], value.get("content_type")))
        blocks.append(_json_text({k: v for k, v in value.items() if k != "base64"}))
        return True
    # 3) platform_read 的 frames.images：有几路相机就几块图（不拼图、不写死路数）
    sections = value.get("sections")
    if isinstance(sections, dict):
        found = False
        for section in sections.values():
            frames = section.get("frames") if isinstance(section, dict) else None
            images = frames.get("images") if isinstance(frames, dict) else None
            if not isinstance(images, list):
                continue
            kept = []
            for frame in images:
                if isinstance(frame, dict) and _usable_image_data(frame.get("base64")):
                    blocks.append(_image_block(frame["base64"],
                                               frame.get("media_type") or "image/jpeg"))
                    kept.append({k: v for k, v in frame.items() if k != "base64"})
                    found = True
                else:
                    kept.append(frame)
            frames["images"] = kept
        if found:
            blocks.append(_json_text(value))
            return True
    # 4) motion_run(infer/preview) 的 inputs.views[*].inline_base64（图片去重后出块）
    views_blocks = 0
    candidates = []
    top_inputs = value.get("inputs")
    if isinstance(top_inputs, dict) and isinstance(top_inputs.get("views"), dict):
        candidates.append(top_inputs["views"])
    for run in value.get("runs") or []:
        views = ((run or {}).get("inputs") or {}).get("views")
        if isinstance(views, dict):
            candidates.append(views)
    seen_views = set()
    for views in candidates:
        for source, info in list(views.items()):
            if not isinstance(info, dict) or not _usable_image_data(info.get("inline_base64")):
                continue
            key = (source, info.get("frame_id"), info.get("t_frame_unix_ms"))
            raw = info.pop("inline_base64", "")
            if key in seen_views:
                info["image_block"] = "shared"
                continue
            seen_views.add(key)
            blocks.append(_image_block(raw, info.get("media_type") or "image/jpeg"))
            info["image_block"] = True
            views_blocks += 1
    if views_blocks:
        blocks.append(_json_text(value))
        return True
    # 5) motion_run(action) 的 rounds[*].frames_after.images（2026-10-26 新增）
    rounds = value.get("rounds")
    if isinstance(rounds, list):
        found = False
        for item in rounds:
            frames_after = item.get("frames_after") if isinstance(item, dict) else None
            images = frames_after.get("images") if isinstance(frames_after, dict) else None
            if not isinstance(images, list):
                continue
            kept = []
            for frame in images:
                if isinstance(frame, dict) and _usable_image_data(frame.get("base64")):
                    blocks.append(_image_block(frame["base64"],
                                               frame.get("media_type") or "image/jpeg"))
                    kept.append({k: v for k, v in frame.items() if k != "base64"})
                    found = True
                else:
                    kept.append(frame)
            frames_after["images"] = kept
        if found:
            blocks.append(_json_text(value))
            return True
    return False


def _content(payload: Any) -> list:
    """Convert one tool result into MCP content blocks.

    一次调用里出现几张图就产出几个 image 块（相机路数由设备决定），其余信息合成
    一个 text 块。工具结果可能是 dict、FastMCP Image 或它们的列表，这里统一处理。
    """
    blocks: list = []

    def walk(value: Any) -> None:
        if isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
            return
        if _image_blocks(value, blocks):
            return
        blocks.append(_json_text(value))

    walk(payload)
    if not blocks:
        blocks.append(_json_text({}))
    return blocks


def _rap_tools(client=None) -> list[dict]:
    """Only list device tools explicitly delivered by this resident platform."""
    from domains.rap import delivered_mcp_tools

    try:
        if client is None:
            catalog = delivered_mcp_tools()
        else:
            catalog = client.rap("dynamic_tools", {}).get("tools", [])
    except Exception as exc:  # optional device discovery must not hide core tools
        platform_mcp._warn_once(f"RAP 工具目录不可用：{type(exc).__name__}: {exc}")
        return []
    tools = []
    seen: set[str] = set()
    for tool in catalog:
        name = str(tool.get("name") or "")
        if not name.startswith("rap_") or name in seen:
            continue
        seen.add(name)
        tools.append({
            "name": name,
            "description": (
                f"RAP 能力 {tool.get('capability')}（{tool.get('profile')}）："
                f"{tool.get('summary')}。targets 每项 instance_id+capability+action，"
                "同一 HTTP 调用即一个同步批次；默认只预览，confirm_motion=true 才执行。"
            ),
            "inputSchema": platform_mcp._rap_tool_schema(tool),
            "_tool": tool,
        })
    return tools


def _legacy_tools_enabled() -> bool:
    """``xr.*`` 旧工具面是否暴露（2026-10-27 默认下线）。

    为什么下线：36 个旧工具里约 28 个与核心工具语义重复（``xr.robot.state`` ↔
    ``platform_read(sections="robot")``、``xr.run.*`` ↔ ``motion_run``+``runtime``），
    而且描述普遍 ≤60 字、参数 0~1 个——Agent 面对「两个工具做同一件事」必然犹豫，
    还白占 tools/list 的上下文预算（实测 50 → 14）。
    一个都不丢：长期记忆改走 ``platform_read/write`` 的 ``memory`` 段/路径（已实现），
    卡片走 ``sections="cards"`` / ``platform_write(cards.*)``。
    外部集成方若仍依赖旧名，部署时设 ``CEREBELLUM_MCP_LEGACY_TOOLS=1`` 临时恢复。
    """
    return str(os.environ.get("CEREBELLUM_MCP_LEGACY_TOOLS", "0")).strip().lower() \
        not in {"0", "false", "off", "no", ""}


def tool_catalog(actor: str = "", *, client=None, include_robot: bool = False,
                 toolset_lookup=None) -> list[dict]:
    """Every tool this unprofiled endpoint serves: 5 wire tools + device RAP.

    Profile-selected trusted toolsets follow the RAP tools.  Robot MCP tools
    are added only when an explicit integrity-checked tool profile is in force
    (the caller uses the manifest's frozen specs instead).  An unprofiled
    legacy ``/mcp`` session therefore keeps the compact platform surface and
    never silently gains robot motion tools.
    """
    catalog = []
    # Canonical five-name wire surface.  Historical flat names stay callable
    # below for plain direct clients, but are deliberately not advertised next
    # to the compact names: duplicate semantics would make DSH choose badly.
    for spec in mcp_wire.wire_specs():
        catalog.append({
            "name": spec["name"],
            "description": spec["description"],
            "inputSchema": spec["inputSchema"],
        })
    catalog.extend(_rap_tools(client))
    # Trusted profile-selected toolsets use the exact same provider as the
    # standalone stdio/HTTP adapter.  The candidate catalog is off by default;
    # enabled tools are already namespaced (toolset_<id>_<action>) and cannot
    # collide with the wire names or device-derived rap_* tools.  The runtime
    # injects the lookup built from its one ExtensionRegistry; a standalone
    # direct caller may build the same registry lookup once here.  An empty
    # selected set skips provider construction entirely, so the ordinary core
    # surface keeps its old cost/shape.
    lookup = toolset_lookup
    if lookup is None and str(
            os.environ.get(mcp_toolsets.PROFILE_ENV) or "").strip():
        lookup = mcp_toolsets.registry_lookup()
    selected_ids = getattr(lookup, "extension_ids", None)
    if lookup is not None and (selected_ids is None or selected_ids):
        toolset_provider = mcp_toolsets.provider(lookup=lookup)
        mcp_toolsets.report_diagnostics(toolset_provider.diagnostics)
        catalog.extend(toolset_provider.specs())
    if include_robot:
        catalog.extend(platform_mcp.robot_tool_specs(client or _in_process_client(actor)))
    # 旧 xr.* 默认下线（CEREBELLUM_MCP_LEGACY_TOOLS=1 可临时恢复）。
    if _legacy_tools_enabled():
        try:
            import control_mcp

            for name in control_mcp.TOOLS:
                catalog.append({"name": name, **control_mcp.TOOLS_META[name]})
        except Exception:  # noqa: BLE001 - legacy surface is optional
            pass
    return catalog


def _json_path(parts) -> str:
    path = "$"
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(part)) else f"[{part!r}]"
    return path


def _argument_error(name: str, schema: Any, arguments: dict) -> dict | None:
    """Concise JSON-Schema error before a tool function sees malformed kwargs."""
    if not isinstance(schema, dict) or not schema:
        return None
    try:
        import jsonschema

        from referencing import Registry

        validator = jsonschema.Draft202012Validator(schema, registry=Registry())
        errors = list(validator.iter_errors(arguments))
    except ImportError:  # pragma: no cover - platform requirements include jsonschema
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        missing = [key for key in required if key not in arguments]
        if not missing:
            return None
        return {"ok": False, "code": "invalid_arguments", "tool": name,
                "error": f"{name} 缺少必填参数：{', '.join(missing)}",
                "missing": missing}
    except Exception as exc:  # A broken contract cannot establish valid arguments.
        return {"ok": False, "code": "tool_schema_unavailable", "tool": name,
                "error": f"{name} 参数契约无法解析 ({type(exc).__name__})"}
    if not errors:
        return None
    first = errors[0]
    path = _json_path(list(getattr(first, "absolute_path", ()) or ()))
    details = []
    for error in errors[:3]:
        error_path = _json_path(list(getattr(error, "absolute_path", ()) or ()))
        details.append({"path": error_path, "message": getattr(error, "message", str(error))})
    return {
        "ok": False,
        "code": "invalid_arguments",
        "tool": name,
        "path": path,
        "error": f"{name} 参数不合法：{path} {getattr(first, 'message', str(first))}",
        "details": details,
    }


def _wire_vocabulary(tool_manifest) -> bool:
    """True when this /mcp session speaks the five-tool wire vocabulary.

    Unprofiled sessions and version-2 frozen manifests see the compact names
    (``look`` / ``rap`` / ``pipeline`` included); version-1 manifests keep the
    historical flat names and, with them, the legacy envelopes verbatim.
    """
    if tool_manifest is None:
        return True
    try:
        return int(tool_manifest.get("version") or 1) >= 2
    except (TypeError, ValueError):
        return False


def _call_tool(name: str, arguments: dict, *, actor: str = "", owner: str = "",
               lock_token: str = "", tool_manifest=None,
               toolset_lookup=None, brain_session_id=None,
               _compact_attachment: bool = False,
               _compact_platform_read: bool = False) -> dict:
    """Execute one tool; returns an MCP CallToolResult dict."""
    from mcp_result_view import native_result_view
    result_view = native_result_view()
    client = _in_process_client(actor)
    if owner:
        client.owner = owner
    if lock_token:
        client.lock_token = lock_token
    # 1) Compact multiplexers validate the narrow envelope, then translate to
    #    the exact legacy function and re-enter this same dispatcher.  The
    #    legacy branch below supplies the original nested schema validation,
    #    receipt handling, single execution and native image semantics.  A
    #    compact name is therefore never a second implementation.
    if name in mcp_wire.MULTIPLEXED_WIRE_TOOLS:
        spec = mcp_wire.spec_for(name)
        problem = _argument_error(name, spec.get("inputSchema") or {}, arguments)
        if problem is not None:
            return _result(problem)
        target, params = mcp_wire.route(name, arguments)
        # Transport identity (actor/owner/runtime/endpoint/...) is assigned by
        # the platform; compact params must not spoof it.  Reuse the same guard
        # the frozen-profile authorization path applies to legacy arguments.
        import agent_tool_profiles
        agent_tool_profiles._reject_identity_fields(params)
        return _call_tool(
            target, params, actor=actor, owner=owner,
            lock_token=lock_token, tool_manifest=tool_manifest,
            toolset_lookup=toolset_lookup, brain_session_id=brain_session_id,
            _compact_attachment=(
                name == "platform" and isinstance(arguments, dict)
                and str(arguments.get("op") or "").strip() == "attachment"),
            # Compact platform reads keep the legacy payload but not its
            # generic cross-tool hint (hidden names / write+motion advice).
            _compact_platform_read=target == "platform_read")
    # 1b) Trusted MCP toolsets are an explicitly selected, read-only extension.
    #     A frozen manifest never reaches this branch for an unlisted name: the
    #     tools/call loop above checks the manifest specs first.  Disabled
    #     candidates stay out of tools/list and return a bounded not-enabled
    #     error instead of reaching a handler.  The ordinary core/frozen path
    #     must not even construct a provider: the cheap name test comes first.
    if tool_manifest is None and mcp_toolsets.is_toolset_name(name):
        toolset_provider = mcp_toolsets.provider(lookup=toolset_lookup)
        mcp_toolsets.report_diagnostics(toolset_provider.diagnostics)
        if toolset_provider.owns(name):
            return _result(toolset_provider.call(name, arguments))
    # 2) Legacy core functions (still reachable as hidden direct aliases, and
    #    the exact names/specs of v1 frozen manifests).  look/rap/pipeline are
    #    also canonical wire names and take this path unchanged.
    for spec in platform_mcp.CORE_TOOL_SPECS:
        if spec["name"] != name:
            continue
        problem = _argument_error(name, spec.get("schema") or {}, arguments)
        if problem is not None:
            return _result(problem)
        with platform_mcp.request_client(client, tool_manifest, result_view, brain_session_id=brain_session_id):
            function = result_view.wrap(spec["fn"], name, native=True) if result_view else spec["fn"]
            payload = function(**(arguments or {}))
        if (result_view is not None and name == "attachment"
                and isinstance(arguments, dict)
                and str(arguments.get("ref") or "").startswith("receipt:")
                and arguments.get("format", "meta") in {"json", "text"}):
            # An explicit receipt read is the archived JSON, byte-for-byte.
            # Do not re-encode an archived image carrier into content blocks.
            return {"content": [_json_text(payload)],
                    "isError": isinstance(payload, dict) and payload.get("ok") is False}
        if _compact_attachment and name == "attachment":
            payload = mcp_wire.project_attachment_meta(arguments, payload)
        if _compact_platform_read and name == "platform_read":
            payload = mcp_wire.project_platform_read(payload)
        if _wire_vocabulary(tool_manifest):
            # Wire look/pipeline/rap calls keep the legacy payload but not its
            # wire-invisible rows: hidden-name advice and platform-local paths.
            if name == "look":
                payload = mcp_wire.project_look(payload)
            elif name == "pipeline":
                payload = mcp_wire.project_pipeline(payload)
            elif name == "rap" and mcp_wire.is_wire_rap_profiles(arguments):
                payload = mcp_wire.project_rap_profiles(payload)
        return _result(payload)
    # 3) 设备派生 RAP 工具
    if name.startswith("rap_"):
        for tool in _rap_tools(None):
            if tool["name"] != name:
                continue
            problem = _argument_error(name, tool.get("inputSchema") or {}, arguments)
            if problem is not None:
                return _result(problem)
            handler = platform_mcp._make_rap_handler(client, name, tool["_tool"], actor=actor)
            if result_view:
                handler = result_view.wrap(handler, name, native=True)
            return _result(handler(**(arguments or {})))
    # 4) Robot MCP only exists inside an explicit frozen task profile.  The
    #    unprofiled legacy surface must never silently gain robot writes.
    if tool_manifest and name in set(tool_manifest.get('groups', {}).get('robot', [])):
        import robot_tools
        payload = robot_tools.bridge().call(
            name, arguments or {}, actor=actor,
            tool_manifest=tool_manifest)
        # Robot MCP already returns an MCP CallToolResult-shaped payload.  Keep
        # its image/structured content, but redact platform secret keys.
        return platform_mcp.redact_secrets(payload)
    # 5) 旧 xr.* 工具（默认下线；CEREBELLUM_MCP_LEGACY_TOOLS=1 时 loopback 到旧 API）
    if not _legacy_tools_enabled():
        return _result({"ok": False, "code": "unknown_tool",
                        "error": f"未知工具：{name}（旧 xr.* 已下线，请用 "
                                 "platform/motion/look/rap/pipeline；"
                                 "platform 支持 snapshot/run_context/read/write/"
                                 "control/cards/attachment，motion 支持 run/action；"
                                 "需要临时恢复设 CEREBELLUM_MCP_LEGACY_TOOLS=1）"})
    try:
        import control_mcp

        if name in control_mcp.TOOLS:
            port = int(os.environ.get("CEREBELLUM_PORT", "5006"))
            value = control_mcp.call_tool(
                name, arguments or {},
                base_url=_REQUEST_ORIGIN.get() or os.environ.get("CEREBELLUM_SELF_URL", "").strip()
                or f"http://127.0.0.1:{port}",
                token=os.environ.get("XR_CONTROL_TOKEN"),
                # Bind the optional legacy xr.* tools to the same transport
                # role as the core tools; missing actor would otherwise turn
                # into the REST operator default.
                actor=actor or os.environ.get("CEREBELLUM_MCP_ACTOR", "agent"))
            return _result(value)
    except Exception as exc:  # noqa: BLE001 - surfaced as a tool error
        return {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                "isError": True}
    return {"content": [{"type": "text",
                         "text": f"未知工具：{name}（可用 wire 工具："
                                 "platform, motion, look, rap, pipeline）"}],
            "isError": True}


def _result(payload: Any) -> dict:
    if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[1], int):
        payload = payload[0] if not isinstance(payload[0], int) else payload[1]
    envelope = payload[-1] if isinstance(payload, list) and payload else payload
    is_error = isinstance(envelope, dict) and envelope.get("ok") is False
    return {"content": _content(payload), "isError": bool(is_error)}


def rpc(message: dict, *, actor: str = "", base_url: str | None = None,
        owner: str = "", lock_token: str = "",
        tool_profile: str = "", toolset_lookup=None) -> tuple[dict | None, int]:
    token = _REQUEST_ORIGIN.set(base_url)
    try:
        return _rpc(message, actor=actor, owner=owner, lock_token=lock_token,
                    tool_profile=tool_profile, toolset_lookup=toolset_lookup)
    finally:
        _REQUEST_ORIGIN.reset(token)


def _rpc(message: dict, *, actor: str = "", owner: str = "",
         lock_token: str = "", tool_profile: str = "",
         toolset_lookup=None) -> tuple[dict | None, int]:
    """Handle one JSON-RPC message; returns (response, http_status).

    通知类消息（无 id）按 MCP 规范回 202 + 空体，因此这里返回 (None, 202)。
    """
    if not isinstance(message, dict):
        return _error(None, -32600, "invalid request"), 400
    method = str(message.get("method") or "")
    request_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    is_notification = "id" not in message or request_id is None
    config_error = _result_view_config_error()
    if config_error and not is_notification:
        # One stable error for initialize/list/call.  The stdio builder raises
        # the same message at startup; do not turn every tools/call into a
        # different per-request tool failure.
        return _error(request_id, -32603,
                      f"MCP result view misconfigured: {config_error}"), 200
    manifest = None
    if tool_profile:
        try:
            from system1_tool_profiles import load_manifest
            manifest = load_manifest(tool_profile)
        except (ValueError, OSError, RuntimeError) as exc:
            return _error(request_id, -32602, str(exc)), 200
    if method == "initialize":
        requested = str(params.get("protocolVersion") or "")
        version = requested if requested in SUPPORTED_VERSIONS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0", "id": request_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "xr-cerebellum",
                               "version": str(platform_mcp.__dict__.get("MCP_SERVER_VERSION", "1")),
                               "title": "具身联调平台"},
                "instructions": (__import__("agent_tool_profiles").instructions(manifest) if manifest else mcp_instructions()),
            },
        }, 200
    if method in {"notifications/initialized", "notifications/cancelled"} or is_notification:
        return None, 202
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}, 200
    if method == "tools/list":
        tools = []
        catalog = (manifest["specs"] if manifest
                   else tool_catalog(actor, toolset_lookup=toolset_lookup))
        for tool in catalog:
            tools.append({key: value for key, value in tool.items() if not key.startswith("_")})
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}}, 200
    if method == "tools/call":
        name = str(params.get("name") or "")
        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            arguments = {}
        elif isinstance(raw_arguments, dict):
            arguments = raw_arguments
        else:
            return {"jsonrpc": "2.0", "id": request_id, "result": _result({
                "ok": False, "code": "invalid_arguments", "tool": name,
                "error": "tools/call arguments 必须是 JSON 对象",
                "path": "$.arguments"})}, 200
        try:
            credentials = {key: value for key, value in {"owner": owner, "lock_token": lock_token}.items() if value}
            if manifest:
                import agent_tool_profiles
                spec = next((item for item in manifest.get('specs', [])
                             if item.get('name') == name), None)
                if spec is None:
                    raise PermissionError(f'Tool not enabled for this Agent task: {name}')
                agent_tool_profiles.operation_allowed(name, arguments, manifest['groups'])
                # Validate against the frozen manifest schema, not a later live
                # schema that could have changed since the task was prepared.
                problem = _argument_error(name, spec.get('inputSchema') or {}, arguments)
                if problem is not None:
                    result = _result(problem)
                    return {"jsonrpc": "2.0", "id": request_id, "result": result}, 200
                credentials['tool_manifest'] = manifest
            meta = params.get("_meta")
            brain_session_id = meta.get("xr/brain_session_id") if isinstance(meta, dict) else None
            from recording_profile import valid_brain_session_id
            if not valid_brain_session_id(brain_session_id):
                raise ValueError("invalid Brain session ID")
            result = _call_tool(name, arguments, actor=actor,
                                toolset_lookup=toolset_lookup, brain_session_id=brain_session_id,
                                **credentials)
        except Exception as exc:  # noqa: BLE001 - MCP errors are data, not crashes
            result = {"content": [{"type": "text",
                                  "text": f"{type(exc).__name__}: {exc}"}],
                      "isError": True}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}, 200
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}, 200
    if method in {"prompts/list", "logging/setLevel"}:
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}, 200
    return _error(request_id, -32601, f"method not found: {method}"), 200


def _error(request_id, code: int, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}}
