"""Graceful platform-only restart admission for a local supervised process."""

import json
import os
import ssl
import threading
from ipaddress import ip_address
from urllib.parse import urlsplit

from . import runtime


RESTART_PATH = "/api/v1/extensions/restart"


class Maintenance:
    def __init__(self, server):
        self.server = server
        self.lock = threading.Lock()
        self.writes = 0
        self.restarting = False
        self.available = (os.environ.get("CEREBELLUM_SUPERVISED_RESTART") == "1"
                          and ip_address(server.server_address[0]).is_loopback)

    def authorized(self, handler, *, check_origin=True):
        try:
            host = handler.headers.get("Host", "")
            scheme = "https" if isinstance(handler.connection, ssl.SSLSocket) else "http"
            parsed = urlsplit(f"{scheme}://{host}")
            return (self.available and ip_address(handler.client_address[0]).is_loopback
                    and parsed.hostname in ("127.0.0.1", "localhost", "::1")
                    and parsed.netloc == host and not parsed.path and not parsed.query and not parsed.fragment
                    and parsed.username is None and parsed.port == self.server.server_port
                    and (not check_origin or handler.headers.get("Origin") == f"{scheme}://{host}"))
        except ValueError:
            return False

    def enter(self):
        with self.lock:
            if self.restarting:
                return False
            self.writes += 1
            return True

    def leave(self):
        with self.lock:
            self.writes -= 1

    def request(self, handler):
        if not self.authorized(handler):
            handler._send(403, {"ok": False, "error": "Restart requires a local, supervised console"})
            handler.close_connection = True
            return
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= 512:
                raise ValueError("invalid restart body length")
            body = json.loads(handler.rfile.read(length))
            if not isinstance(body, dict) or body.get("confirm") is not True:
                raise ValueError("confirmation missing")
        except (ValueError, UnicodeError):
            handler._send(400, {"ok": False, "error": "Restart requires confirm=true"})
            handler.close_connection = True
            return

        with self.lock:
            busy = self.restarting or self.writes > 0
            if not busy:
                self.restarting = True
        if busy:
            handler._send(409, {"ok": False, "error": "Platform is handling another operation"})
            return

        accepted = False
        try:
            blocker = _restart_blocker()
            if not blocker:
                accepted = _suspend_finalizers()
                if not accepted:
                    blocker = "A recording or bag is being finalized"
        finally:
            if not accepted:
                with self.lock:
                    self.restarting = False

        if blocker:
            handler._send(409, {"ok": False, "error": blocker})
            return
        try:
            handler._send(202, {"ok": True, "boot_id": runtime._EXTENSION_BOOT_ID})
        finally:
            # The existing supervisor starts a new child after normal cleanup.
            threading.Thread(target=self.server.shutdown, daemon=True).start()


def _restart_blocker():
    import independent_recording

    if runtime._extension_management_state().get("error"):
        return "Repair the saved plugin configuration before restarting"
    if runtime._launch_idle_s() <= 0:
        return "A task, teleoperation or homing is active"
    independent, _ = independent_recording.status_payload()
    if independent.get("active") or independent.get("state") == "finalizing":
        return "An independent recording is active"
    if runtime.recordings._finalize_inflight:
        return "A recording or bag is being finalized"
    if runtime._hand_eye_status()[0].get("busy"):
        return "A calibration is active"
    service = runtime._command_service
    if service is not None:
        with service.gateway.lock:
            for device in service.gateway.devices.values():
                if (device.active or device.recording or device.reservation
                        or device.stopping or device.transferring or device.blocked):
                    return "RAP has active or unconfirmed operations"
    return None


def _suspend_finalizers():
    import bag_export_queue
    import finalize_queue

    recording = finalize_queue.default_queue()
    bag = bag_export_queue.default_queue()
    if not recording.suspend_claims():
        return False
    if not bag.suspend_claims():
        recording.resume_claims()
        return False
    return True
