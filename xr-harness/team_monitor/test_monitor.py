import json
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

from team_monitor.__main__ import CAMERAS, ClientSource, Monitor, handler_for


def observation():
    now = time.time()
    return {
        "id": "sample-1",
        "captured_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "timestamps": {key: now for key in (*CAMERAS, "left_pose", "right_pose", "left_gripper", "right_gripper")},
        "arms": {
            side: {"position_m": [0.1, 0.2, 0.3], "orientation_xyzw": [0, 0, 0, 1],
                   "gripper_rad": 0.25, "frame_id": "base"}
            for side in ("left", "right")
        },
        "images": {camera: "/9j/2Q==" for camera in CAMERAS},
        "skew_s": 0.0,
    }


@contextmanager
def listening(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        runner = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        runner.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            runner.join()


def request(port, method, path):
    conn = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request(method, path)
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


class MonitorTests(unittest.TestCase):
    def test_connector_and_viewer_routes_only_read(self):
        calls = []
        measured = observation()

        class FakeClient(BaseHTTPRequestHandler):
            def respond(self, payload):
                body = json.dumps({"ok": True, **payload}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                calls.append((self.command, self.path, self.headers.get("Authorization")))
                self.respond({"active": {"state": "running", "instruction": "对折衣物"}, "latest": None})

            def do_POST(self):
                calls.append((self.command, self.path, self.headers.get("Authorization")))
                self.rfile.read(int(self.headers["Content-Length"]))
                self.respond({"observation": measured})

            def log_message(self, *args):
                pass

        with listening(FakeClient) as client_port:
            monitor = Monitor(ClientSource(client_port, "test-read-token"), interval=2, timeout=2, stale_after=3)
            monitor.sample_client_status()
            monitor.sample()
            with listening(handler_for(monitor)) as port:
                code, html = request(port, "GET", "/")
                self.assertEqual(code, 200)
                self.assertIn(b"left_wrist", html)
                self.assertNotIn(b"test-read-token", html)
                code, body = request(port, "GET", "/snapshot")
                self.assertEqual(code, 200)
                data = json.loads(body)
                self.assertEqual(data["status"], "fresh")
                self.assertEqual(data["client"]["active"]["state"], "running")
                self.assertEqual(data["observation"]["images"], measured["images"])
                self.assertEqual(data["observation"]["arms"], measured["arms"])
                _, body = request(port, "GET", "/snapshot?after=sample-1")
                self.assertNotIn("images", json.loads(body)["observation"])
                self.assertGreaterEqual(request(port, "POST", "/snapshot")[0], 400)
                self.assertEqual(request(port, "GET", "/v1/stop")[0], 404)
        self.assertEqual(calls, [("GET", "/v1/status", "Bearer test-read-token"),
                                 ("POST", "/v1/observe", "Bearer test-read-token")])
        monitor.sample_client_status()
        monitor.sample()
        unavailable = monitor.snapshot()
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["client"], {"unavailable": True})
        self.assertNotIn("observation", unavailable)

    def test_frozen_timestamps_age_and_new_sample_recovers(self):
        class FakeSDK:
            current = observation()

            def capture(self, timeout):
                if self.current is None:
                    raise TimeoutError("SDK timed out")
                return self.current

        source = FakeSDK()
        monitor = Monitor(source, interval=2, timeout=2, stale_after=3)
        self.assertEqual(monitor.snapshot()["status"], "waiting")
        monitor.sample()
        self.assertEqual(monitor.snapshot()["status"], "fresh")
        with patch("team_monitor.__main__.time.time", return_value=time.time() + 6):
            monitor.sample()
            stale = monitor.snapshot()
        self.assertEqual(stale["status"], "stale")
        self.assertNotIn("observation", stale)
        source.current = None
        monitor.sample()
        self.assertEqual(monitor.snapshot()["status"], "unavailable")
        source.current = observation()
        monitor.sample()
        self.assertEqual(monitor.snapshot()["status"], "fresh")


if __name__ == "__main__":
    unittest.main()
