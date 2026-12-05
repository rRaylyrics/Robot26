"""REST route for exact MCP frame refs (2026-11-09).

The MCP adapter cannot rely on a live platform for unit tests; this exercises
the HTTP branch directly, including the actionable not_found status.
"""
from __future__ import annotations

import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from routes import get_dispatch_mixin as dispatch  # noqa: E402


class _Srv:
    def __init__(self, resolved=None, error=None):
        self.resolved = resolved
        self.error = error
        self.calls = []

    def _control_ws_relay(self, handler, path, query):
        return False

    def _xrh_ws_relay(self, handler, path, query):
        return False

    def _proxy_brain(self, handler, method, path, query):
        return False

    def _system0_camera_streams(self):
        return []

    def _resolve_frame_ref(self, stream_id, frame_id):
        self.calls.append((stream_id, frame_id))
        if self.error is not None:
            raise self.error
        return self.resolved


class _Handler(dispatch.GetDispatchMixin):
    def __init__(self, path, srv):
        self.path = path
        self.headers = {}
        self.sent = []
        self._srv_object = srv

    def _strip_api_prefix(self, path):
        return path

    def _get_api_v1(self, path, query):
        return False

    def _send(self, code, payload, head=False):
        self.sent.append(("json", code, payload))

    def _send_bytes(self, body, content_type, *, headers=None, head=False, code=200):
        self.sent.append(("bytes", code, body, content_type, headers or {}))


def _dispatch(monkeypatch, path, srv):
    monkeypatch.setattr(dispatch, "_srv", lambda: srv)
    handler = _Handler(path, srv)
    handler.do_GET()
    return handler.sent


def test_exact_frame_route_returns_image_and_metadata(monkeypatch):
    srv = _Srv(resolved={"jpeg": b"\xff\xd8exact", "content_type": "image/jpeg",
                         "frame_id": "frame-1", "source": "observation_cache",
                         "timestamp_unix_ms": 1234})
    sent = _dispatch(monkeypatch, "/frames/frame/camera_front/frame-1", srv)
    assert srv.calls == [("camera_front", "frame-1")]
    assert sent[0][0] == "bytes"
    assert sent[0][2] == b"\xff\xd8exact"
    assert sent[0][4]["X-XR-Frame-Id"] == "frame-1"


def test_exact_frame_route_not_found_does_not_fall_back(monkeypatch):
    error = dispatch_lookup_error()
    srv = _Srv(error=error)
    sent = _dispatch(monkeypatch, "/frames/frame/camera_front/missing", srv)
    assert sent[0][0] == "json" and sent[0][1] == 404
    assert sent[0][2]["ok"] is False
    assert sent[0][2]["code"] == "frame_not_found"
    assert sent[0][2]["frame_id"] == "missing"


def test_exact_frame_route_rejects_incomplete_ref(monkeypatch):
    sent = _dispatch(monkeypatch, "/frames/frame/camera_front", _Srv())
    assert sent[0][0] == "json" and sent[0][1] == 400
    assert sent[0][2]["code"] == "invalid_frame_ref"


def dispatch_lookup_error():
    # Import lazily so sys.path setup above is already in effect.
    import server_obs

    return server_obs.FrameRefError(
        "找不到精确帧", code="frame_not_found", status=404,
        details={"stream_id": "camera_front", "frame_id": "missing"})
