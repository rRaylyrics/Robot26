#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone platform recording session (continuous mode, no run/VLA).

This is the lifecycle owner for an Agent/direct-drive recording that is not
tied to ``/run``.  It reuses the existing platform recorder and task-package
format: ``recordings._recording_start`` creates the package/recorder and
``recordings._recording_freeze`` + ``_recording_finish`` finalize it.  It never
acquires a motion owner, starts teleop, sends Write/home/stop, or calls VLA.

``skip_action_wait=true`` uses the shared ActionWindowBuffer writer gate;
false keeps continuous recording.  A session pins one registered target and
its source endpoints at start; status/stop use that cached pin and never
re-resolve or probe health before allowing teardown.
"""

from __future__ import annotations

import atexit
import re
import threading
import time
import uuid

import recordings
from data_sources import registered_targets as registered_targets

SESSION_ID_RE = re.compile(r"rec-[A-Za-z0-9_-]{8,56}")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SESSION_FINALIZING = frozenset({"stopping", "finalizing"})


def _srv():
    import sys
    return sys.modules.get("server")


def _error(code, message, status=409, **extra):
    return {"ok": False, "code": code, "error": message, **extra}, status


class _Session:
    def __init__(self, *, session_id, name, endpoint, target=None,
                 target_public=None, pin_public=None, target_source="legacy",
                 skip_action_wait=False):
        self.session_id = session_id
        self.name = name
        self.endpoint = endpoint
        self.target = target
        self.target_public = dict(target_public or {})
        self.pin_public = dict(pin_public or {})
        self.target_source = target_source
        self.machine_id = (self.target_public.get("machine_id")
                           or (self.pin_public.get("machine_id") if self.pin_public else None))
        self.skip_action_wait = bool(skip_action_wait)
        self.state = "starting"
        self.started_at_unix_ms = int(time.time() * 1000)
        self.ended_at_unix_ms = None
        self.ctx = None
        self.manifest = None
        self.error = ""
        self.degraded = False
        self.action_buffer = None
        self.gateway = None
        self.observer = None
        self.actor = ""
        self.finalize_thread = None
        self.stop_requested = False

    def samples(self):
        if self.state in {"ready", "error"} and self.manifest:
            manifest = self.manifest or {}
            return int(((manifest.get("replay") or {}).get("samples")
                        or (manifest.get("platform_recording") or {}).get("sample_count")
                        or 0))
        ctx = self.ctx or {}
        recorder = ctx.get("platform_recorder")
        if recorder is not None:
            try:
                return int((recorder.metadata() or {}).get("sample_count") or 0)
            except Exception:  # noqa: BLE001 - status must stay readable
                pass
        manifest = self.manifest or {}
        return int(((manifest.get("replay") or {}).get("samples")
                    or (manifest.get("platform_recording") or {}).get("sample_count")
                    or 0))

    def public(self):
        active = self.state == "recording"
        finalizing = self.state in _SESSION_FINALIZING
        artifact = ""
        if self.state in {"ready", "error"} and self.ctx:
            artifact = f"/recordings/{self.ctx['task_id']}/download"
        action = {}
        if self.action_buffer is not None:
            try:
                action = self.action_buffer.report()
            except Exception:  # noqa: BLE001
                action = {}
        degraded = bool(self.degraded)
        if self.skip_action_wait and not action.get("physical_motion_detected"):
            degraded = True
        error = self.error
        ctx = self.ctx or {}
        recorder = ctx.get("platform_recorder")
        if active and recorder is not None and not degraded:
            try:
                health = recorder.metadata() or {}
            except Exception:  # noqa: BLE001
                health = {}
            if (int(health.get("error_count") or 0) > 0
                    or (health.get('data_integrity') or {}).get('status') == 'incomplete'):
                degraded = True
                error = str(health.get("last_error") or "recorder_degraded")
        return {
            "active": active,
            "session_id": self.session_id,
            "name": self.name,
            "recording_mode": (self.ctx or {}).get("recording_mode"),
            "endpoint": self.endpoint,
            "machine_id": self.machine_id,
            "target": self.target_public,
            "pin": self.pin_public,
            "target_source": self.target_source,
            "started_at_unix_ms": self.started_at_unix_ms,
            "ended_at_unix_ms": self.ended_at_unix_ms,
            "skip_action_wait": self.skip_action_wait,
            "samples": self.samples(),
            "finalizing": finalizing,
            "degraded": degraded,
            "error": error,
            "artifact_url": artifact,
            "state": self.state,
            "task_id": (self.ctx or {}).get("task_id") or "",
            "manifest_url": (f"/recordings/{self.ctx['task_id']}/manifest"
                             if self.ctx else ""),
            "evidence_scope": ("action_execution_command"
                               if self.skip_action_wait else "continuous"),
            "physical_motion_detected": bool(
                action.get("physical_motion_detected")),
            "evidence_kind": action.get("evidence_kind"),
            "action_windows": len(action.get("windows") or []),
            "uncertain_attempts": len(action.get("uncertain_attempts") or []),
            "action_truncated": bool(action.get("truncated")),
        }


def _inactive_payload():
    return {
        "ok": True,
        "session": {
            "active": False,
            "session_id": None,
            "name": None,
            "endpoint": None,
            "machine_id": None,
            "target": None,
            "pin": None,
            "target_source": None,
            "started_at_unix_ms": None,
            "ended_at_unix_ms": None,
            "skip_action_wait": False,
            "samples": 0,
            "finalizing": False,
            "degraded": False,
            "error": "",
            "artifact_url": None,
            "state": "inactive",
            "task_id": "",
            "manifest_url": "",
        },
    }


class IndependentRecordingManager:
    """Single-session manager; never holds its lock across recorder I/O."""

    def __init__(self):
        self._lock = threading.RLock()
        self._session = None
        self._starting = None
        self._last = None

    # ------------------------------------------------------------- helpers ---
    @staticmethod
    def _current_endpoint():
        server = _srv()
        if server is None:
            return ""
        fn = getattr(server, "_system0_motion_addr", None)
        if callable(fn):
            try:
                value = fn()
            except Exception:  # noqa: BLE001
                return ''
            # Empty is an authoritative unbind/fault, not permission to pick
            # a different runtime through the legacy console resolver.
            return str(value or '')
        try:
            from domains import rap as rap_domain
            return str(rap_domain._select_runtime({})["motion_addr"])
        except Exception:  # noqa: BLE001
            return ""

    def _current(self):
        with self._lock:
            return self._session

    def status(self, machine_id=None):
        if machine_id is not None:
            if not isinstance(machine_id, str) or not machine_id.strip():
                return _error("invalid_machine_id",
                              "machine_id must be a non-empty string", 400)
            machine_id = machine_id.strip()
        with self._lock:
            session = self._session or self._last
        if session is None:
            return _inactive_payload()
        if machine_id is not None and session.machine_id != machine_id:
            return _error("target_mismatch",
                          "machine_id does not match the pinned recording target",
                          409, machine_id=session.machine_id)
        # Cached pin only: status never re-resolves the target or probes health.
        return {"ok": True, "session": session.public()}

    @staticmethod
    def _selected_machine_id():
        server = _srv()
        fn = getattr(server, "_system0_selected_id", None) if server else None
        try:
            from system0_devices import execution_id
            value = execution_id(getattr(server, '_system0', {}), fn() if callable(fn) else '')
        except Exception:  # noqa: BLE001
            value = None
        return str(value).strip() if isinstance(value, str) and value.strip() else None

    def _legacy_target(self):
        endpoint = self._current_endpoint()
        media = self._media_stream_base()
        machine_id = self._selected_machine_id()
        target = {
            "machine_id": machine_id,
            "runtime_id": None,
            "rap_addr": registered_targets._public_rap_addr(endpoint),
            "kind": None,
            "media_declared": bool(media),
            "capabilities_count": 0,
            "home_declared": False,
            "source": "legacy_selected",
        }
        pin = {
            "machine_id": machine_id,
            "runtime_id": None,
            "rap_addr": registered_targets._public_rap_addr(endpoint),
            "source_epoch": None,
            "source": "legacy_selected",
        }
        return target, pin, "legacy", endpoint, media

    def _resolve_start_target(self, body):
        server = _srv()
        selected = self._selected_machine_id()
        if not selected:
            return _error("no_registered_endpoint",
                          "请先在 System0 选择执行设备，再开始独立录制", 409)
        # machine_id is only a stale-client assertion, never a separate picker.
        if "machine_id" in body:
            requested = body.get("machine_id")
            if not isinstance(requested, str) or not requested.strip():
                return _error("invalid_machine_id", "machine_id must be a non-empty string", 400)
            if requested.strip() != selected:
                return _error("system0_target_mismatch",
                              "独立录制统一使用 System0 从端；请在 System0 中切换设备", 409,
                              machine_id=selected)
        registry = getattr(server, 'SYSTEM0_REGISTRY', None) if server else None
        if registry is None or selected not in registry.connections:
            target, pin, target_source, endpoint, media = self._legacy_target()
            if not endpoint:
                return _error("no_registered_endpoint",
                              "当前没有已注册的 System0/RAP endpoint，未启动录制", 409)
            return None, target, pin, target_source, endpoint, media
        raw_machine = selected
        target_source = 'selected_slave'
        try:
            target = registered_targets.resolve_registered_target(
                registry, raw_machine)
        except registered_targets.RegisteredTargetError as exc:
            return _error(exc.code, exc.message, exc.status)
        except Exception as exc:  # noqa: BLE001 - no legacy fallback
            return _error("source_unavailable",
                          f"registered target resolution failed: "
                          f"{type(exc).__name__}", 503)
        endpoint = str(target.endpoints.get("rap_addr") or "")
        if not endpoint:
            return _error("source_unavailable",
                          "resolved target has no RAP address", 503)
        media = str(target.endpoints.get("media") or "")
        return (target, registered_targets.public_target(target),
                registered_targets.public_pin(target), target_source,
                endpoint, media)

    def start(self, body, *, actor=""):
        if not isinstance(body, dict):
            return _error("invalid_argument", "body must be a JSON object", 400)
        from recording_profile import valid_brain_session_id, valid_recording_mode
        if not valid_recording_mode(body.get("recording_mode")):
            return _error("invalid_argument", "recording_mode must be collection or log", 400)
        if not valid_brain_session_id(body.get("brain_session_id")):
            return _error("invalid_argument", "invalid brain_session_id", 400)
        skip_action_wait = body.get("skip_action_wait", False)
        if body.get("recording_mode") == "collection" and skip_action_wait is True:
            return _error("invalid_argument", "collection requires continuous sampling", 400)
        if not isinstance(skip_action_wait, bool):
            return _error("invalid_argument", "skip_action_wait must be a boolean", 400)
        name = body.get("name", "")
        if name in (None, ""):
            name = ""
        if not isinstance(name, str) or (name and not NAME_RE.fullmatch(name)):
            return _error(
                "invalid_argument",
                "name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}", 400)
        if "machine_id" in body:
            requested_machine = body.get("machine_id")
            if (not isinstance(requested_machine, str)
                    or not requested_machine.strip()):
                return _error("invalid_machine_id",
                              "machine_id must be a non-empty string", 400)
        with self._lock:
            if self._starting is not None:
                return _error("start_in_progress", "另一次独立录制正在启动", 409,
                              session_id=self._starting)
            if self._session is not None:
                return _error(
                    "session_active",
                    "已有独立录制会话；先 stop 再 start，不偷换 target",
                    409, session_id=self._session.session_id,
                    target=self._session.target_public)
        resolved = self._resolve_start_target(body)
        if len(resolved) == 2:  # error payload/status
            return resolved
        target, target_public, pin_public, target_source, endpoint, media = resolved
        gateway = self._gateway() if skip_action_wait else None
        if skip_action_wait and gateway is None:
            return _error(
                "observer_unavailable",
                "skip_action_wait=true 需要统一 gateway observer；当前进程没有 "
                "已启动的 gateway，拒绝把连续录像伪装成动作窗口录制", 409)
        buffer = None
        if skip_action_wait:
            buffer = recordings._recording_action_buffer(endpoint)
        with self._lock:
            if self._starting is not None:
                if buffer is not None:
                    buffer.close(ended_ms=int(time.time() * 1000))
                return _error("start_in_progress", "另一次独立录制正在启动", 409,
                              session_id=self._starting)
            if self._session is not None:
                if buffer is not None:
                    buffer.close(ended_ms=int(time.time() * 1000))
                return _error("session_active",
                              "已有独立录制会话；先 stop 再 start，不偷换 target",
                              409, session_id=self._session.session_id,
                              target=self._session.target_public)
            task_id = "rec-" + time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + \
                "-" + uuid.uuid4().hex[:8]
            session = _Session(
                session_id=task_id, name=name, endpoint=endpoint,
                target=target, target_public=target_public,
                pin_public=pin_public, target_source=target_source,
                skip_action_wait=skip_action_wait)
            self._starting = task_id
            self._session = session
        try:
            ctx = recordings._recording_start(
                task_id=task_id,
                instruction=name or "independent recording",
                task="independent",
                detail=name or "continuous platform recording",
                cycles=0,
                record_video=True,
                **{key: body[key] for key in ("recording_mode", "brain_session_id")
                   if body.get(key) is not None},
                # This observer does not own/quiesce other controllers.
                clock_final_fence=False,
                capture_replay=False,
                record_skip=({"vla_wait": True} if skip_action_wait else {}),
                motion_addr=endpoint,
                action_buffer=buffer,
                operator_id=actor or None,
                media_stream_base=media,
                auto_upload=False,
            )
        except Exception as exc:  # noqa: BLE001 - start failure must not leak
            if buffer is not None:
                try:
                    buffer.close(ended_ms=int(time.time() * 1000))
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                if self._session is session:
                    self._session = None
                self._starting = None
                self._last = session
                session.state = "error"
                session.error = f"{type(exc).__name__}: {exc}"
                session.ended_at_unix_ms = int(time.time() * 1000)
            return _error("start_failed", session.error, 503,
                          session_id=session.session_id)
        if buffer is not None and gateway is not None:
            try:
                gateway.add_action_observer(buffer.observe)
                session.observer = buffer.observe
                session.gateway = gateway
            except Exception as exc:  # noqa: BLE001 - fail closed, clean up
                try:
                    buffer.close(ended_ms=int(time.time() * 1000))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    recordings._recording_freeze(ctx)
                    recordings._recording_finish(
                        ctx, None, None, None, 0, lambda _task_id: {})
                except Exception:  # noqa: BLE001
                    pass
                with self._lock:
                    if self._session is session:
                        self._session = None
                    self._starting = None
                    self._last = session
                    session.state = "error"
                    session.error = f"observer_attach_failed: {type(exc).__name__}: {exc}"
                    session.ended_at_unix_ms = int(time.time() * 1000)
                return _error("observer_attach_failed", session.error, 503,
                              session_id=session.session_id)
        with self._lock:
            session.ctx = ctx
            session.action_buffer = buffer
            session.actor = actor
            session.state = "recording"
            self._starting = None
            self._last = session
        return {"ok": True, "session": session.public()}, 200

    @staticmethod
    def _gateway():
        server = _srv()
        service = getattr(server, "_command_service", None) if server else None
        return getattr(service, "gateway", None)

    @staticmethod
    def _media_stream_base():
        server = _srv()
        fn = getattr(server, "_system0_media_stream_base", None) if server else None
        try:
            return str(fn() or "") if callable(fn) else ""
        except Exception:  # noqa: BLE001
            return ""

    def stop(self, body, *, actor=""):
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return _error("invalid_argument", "body must be a JSON object", 400)
        requested = body.get("session_id", "")
        if requested in (None, ""):
            requested = ""
        if requested and (not isinstance(requested, str)
                          or not SESSION_ID_RE.fullmatch(requested)):
            return _error("invalid_argument", "invalid session_id", 400)
        machine_id = None
        if "machine_id" in body:
            machine_id = body.get("machine_id")
            if not isinstance(machine_id, str) or not machine_id.strip():
                return _error("invalid_machine_id",
                              "machine_id must be a non-empty string", 400)
            machine_id = machine_id.strip()
        thread = None
        already_session = None
        with self._lock:
            if self._starting is not None:
                return _error("start_in_progress",
                              "录制仍在启动，稍后再 stop", 409,
                              session_id=self._starting)
            session = self._session or self._last
            if session is None:
                return {**_inactive_payload(), "stopped": True}, 200
            if requested and requested != session.session_id:
                return _error(
                    "stale_session",
                    "session_id 不属于当前录制；拒绝用旧 generation 停止新 session",
                    409, session_id=session.session_id)
            if machine_id is not None and session.machine_id != machine_id:
                return _error(
                    "target_mismatch",
                    "machine_id 不属于当前录制 pin；拒绝停止另一 target 的会话",
                    409, machine_id=session.machine_id)
            if session.state in _SESSION_FINALIZING or session.state != "recording":
                already_session = session
            else:
                session.state = "stopping"
                session.stop_requested = True
                ctx = session.ctx
                thread = threading.Thread(
                    target=self._finalize, args=(session, ctx),
                    name=f"independent-record-finalize-{session.session_id}",
                    daemon=True)
                session.finalize_thread = thread
        # Build the response before the worker can finish, then start it.  The
        # manager lock is not held across recorder metadata or finalize work.
        target = already_session or session
        if thread is not None and target.gateway is not None and target.observer is not None:
            try:
                target.gateway.remove_action_observer(target.observer)
            except Exception:  # noqa: BLE001 - observer teardown is best effort
                pass
            target.gateway = None
            target.observer = None
        response = target.public()
        if thread is not None:
            thread.start()
        return {"ok": True, "stopped": True, "session": response}, 200

    def _finalize(self, session, ctx):
        error = ""
        manifest = None
        try:
            with self._lock:
                if session.state == "stopping":
                    session.state = "finalizing"
            recordings._recording_freeze(ctx)
            manifest = recordings._recording_finish(
                ctx, None, None, None, 0, lambda _task_id: {})
        except Exception as exc:  # noqa: BLE001 - finalize failure is recorded
            error = f"{type(exc).__name__}: {exc}"
            recorder = (ctx or {}).get("platform_recorder")
            if recorder is not None:
                try:
                    recorder.stop()
                except Exception:  # noqa: BLE001
                    pass
        if manifest is None:
            try:
                manifest = recordings._recording_manifest(ctx["package_dir"])
            except Exception:  # noqa: BLE001
                manifest = {}
        with self._lock:
            session.manifest = manifest if isinstance(manifest, dict) else {}
            session.ended_at_unix_ms = int(time.time() * 1000)
            errors = list(session.manifest.get("errors") or [])
            if error:
                errors.append(error)
            session.error = "; ".join(str(item) for item in errors if item)
            integrity = (session.manifest.get('platform_recording') or {}).get('data_integrity') or {}
            session.degraded = bool(errors) or integrity.get('status') == 'incomplete'
            if session.degraded and not session.error:
                session.error = 'recording contains source gaps or incomplete observation groups'
            session.state = ("error" if error or session.manifest.get("status") == "error"
                             else "ready")
            if session.state == "error" and not session.error:
                session.error = "finalize did not produce a ready manifest"
            self._last = session
            if self._session is session:
                self._session = None

    def wait_for_finalize(self, session_id=None, timeout=5.0):
        with self._lock:
            session = self._session or self._last
            thread = session.finalize_thread if session else None
            if session_id and session and session.session_id != session_id:
                thread = None
        if thread is not None:
            thread.join(timeout=max(0.0, float(timeout)))
        return self.status()

    def shutdown(self, timeout=5.0):
        with self._lock:
            session = self._session
        if session is None or session.state != "recording":
            return self.status()
        self.stop({}, actor="shutdown")
        return self.wait_for_finalize(timeout=timeout)


_manager = IndependentRecordingManager()


def status_payload(machine_id=None):
    payload = _manager.status(machine_id=machine_id)
    if isinstance(payload, tuple):
        return payload
    session = payload.get("session") or {}
    # Keep the exact status keys at top level for the documented API, and the
    # nested session object for the shared manager/MCP shape.
    return {**payload, **session, "session": session}, 200


def start_session(body, *, actor=""):
    return _manager.start(body, actor=actor)


def stop_session(body, *, actor=""):
    return _manager.stop(body, actor=actor)


def shutdown():
    return _manager.shutdown()


atexit.register(shutdown)


__all__ = [
    "IndependentRecordingManager",
    "status_payload",
    "start_session",
    "stop_session",
    "shutdown",
]
