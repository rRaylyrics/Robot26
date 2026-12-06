"""Serve measured EX001 observations through a loopback-only web viewer."""

import argparse
import base64
import json
import math
import os
import time
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit


CAMERAS = ("front", "left_wrist", "right_wrist")
DASHBOARD = Path(__file__).with_name("dashboard.html")


class SDKSource:
    def __init__(self, server):
        from ex001.sdk import SDK

        self.sdk = SDK(server=server)

    def capture(self, timeout):
        with TemporaryDirectory(prefix="ex001-monitor-") as directory:
            snapshot = self.sdk.capture(directory, timeout=timeout)
            snapshot["images"] = {
                camera: base64.b64encode(Path(snapshot["images"][camera]).read_bytes()).decode("ascii")
                for camera in CAMERAS
            }
        return snapshot


class ClientSource:
    def __init__(self, port, token):
        self.port = port
        self.token = token

    def _request(self, method, path, timeout, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            headers = {"Authorization": f"Bearer {self.token}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status == 401 or response.status == 403:
                raise RuntimeError(f"官方 Client 拒绝监控凭据 (HTTP {response.status})")
            payload = json.load(response)
            if not isinstance(payload, dict):
                raise ValueError("官方 Client 响应格式无效")
            if response.status != 200 or payload.get("ok") is not True:
                raise RuntimeError(payload.get("error") or f"官方 Client HTTP {response.status}")
            return payload
        finally:
            conn.close()

    def capture(self, timeout):
        return self._request("POST", "/v1/observe", timeout, body=b"{}")["observation"]

    def read_status(self, timeout):
        payload = self._request("GET", "/v1/status", timeout)
        return {
            key: {field: payload[key].get(field) for field in ("run_id", "state", "instruction", "stop_confirmed")}
            if isinstance(payload.get(key), dict) else None
            for key in ("active", "latest")
        }


class Monitor:
    def __init__(self, source, *, interval, timeout, stale_after):
        self.source = source
        self.interval = interval
        self.timeout = timeout
        self.stale_after = stale_after
        self._lock = Lock()
        self._observation = None
        self._age_at_receive = None
        self._received_at = None
        self._error = None
        self._client_status = None
        self._client_read_at = None

    def sample_client_status(self):
        if not hasattr(self.source, "read_status"):
            return
        try:
            status = self.source.read_status(min(self.timeout, 1.0))
        except (OSError, ValueError, RuntimeError, HTTPException):
            status = {"unavailable": True}
        with self._lock:
            self._client_status = status
            self._client_read_at = time.monotonic()

    def sample(self):
        try:
            observation = self.source.capture(self.timeout)
            timestamps = list(observation["timestamps"].values())
            if not timestamps or not all(math.isfinite(value) and value > 0 for value in timestamps):
                raise ValueError("观测缺少有效的传感器时间戳")
            if not all(observation["images"].get(camera) for camera in CAMERAS):
                raise ValueError("观测缺少一路或多路相机图像")
            if not all(observation["arms"].get(side) for side in ("left", "right")):
                raise ValueError("观测缺少左臂或右臂状态")
            current_time = time.time()
            if max(timestamps) > current_time + 1:
                raise ValueError("传感器时间戳超前，检查机器人与监控主机时钟")
            age = max(0, current_time - min(timestamps))
            with self._lock:
                self._observation = observation
                self._age_at_receive = age
                self._received_at = time.monotonic()
                self._error = None
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, OverflowError, HTTPException) as exc:
            with self._lock:
                self._error = f"{type(exc).__name__} · {exc}"

    def run(self, stop, sample):
        while not stop.is_set():
            started = time.monotonic()
            sample()
            stop.wait(max(0, self.interval - (time.monotonic() - started)))

    def snapshot(self, after=None):
        with self._lock:
            age = None
            if self._received_at is not None:
                age = self._age_at_receive + time.monotonic() - self._received_at
            result = {"age_s": age, "stale_after_s": self.stale_after}
            if self._client_status is not None:
                client_age = time.monotonic() - self._client_read_at
                result["client"] = self._client_status if client_age <= self.interval + 2 else {
                    "unavailable": True
                }
            if self._error:
                return {**result, "status": "unavailable", "detail": self._error}
            if age is None:
                return {**result, "status": "waiting"}
            if age > self.stale_after:
                return {**result, "status": "stale"}
            observation = self._observation
            result.update(status="fresh", observation={
                key: observation[key] for key in ("id", "captured_at", "arms", "timestamps", "skew_s")
            })
            if after != observation["id"]:
                result["observation"]["images"] = observation["images"]
            return result


def handler_for(monitor):
    html = DASHBOARD.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/":
                self.reply("text/html; charset=utf-8", html)
            elif url.path == "/snapshot":
                after = parse_qs(url.query).get("after", [None])[0]
                self.reply("application/json", json.dumps(monitor.snapshot(after), allow_nan=False).encode())
            else:
                self.send_error(404)

        def reply(self, content_type, body):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src data:; "
                             "script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass

        def log_message(self, format, *args):
            pass

    return Handler


def positive_seconds(raw):
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a finite number of seconds above zero")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", help="read SDK directly at this address (skip official Client)")
    parser.add_argument("--client-port", type=int, default=8765, help="official Client loopback port (default: 8765)")
    parser.add_argument("--port", type=int, default=18765, help="loopback HTTP port (default: 18765)")
    parser.add_argument("--interval", type=positive_seconds, default=2, help="sample period in seconds (default: 2)")
    parser.add_argument("--timeout", type=positive_seconds, default=10, help="capture timeout in seconds (default: 10)")
    parser.add_argument("--stale-after", type=positive_seconds, default=3, help="maximum sensor age in seconds (default: 3)")
    args = parser.parse_args()
    if args.server:
        source = SDKSource(args.server)
    else:
        token = os.getenv("XR_EX001_MONITOR_TOKEN", "")
        if not token:
            parser.error("set XR_EX001_MONITOR_TOKEN to the official Client's read-only token or use --server")
        source = ClientSource(args.client_port, token)
    monitor = Monitor(source, interval=args.interval, timeout=args.timeout, stale_after=args.stale_after)
    stop = Event()
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(monitor)) as server:
        samples = [monitor.sample]
        if isinstance(source, ClientSource):
            samples.append(monitor.sample_client_status)
        samplers = [Thread(target=monitor.run, args=(stop, sample), daemon=True) for sample in samples]
        for sampler in samplers:
            sampler.start()
        print(f"EX001 monitor http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            for sampler in samplers:
                sampler.join()


if __name__ == "__main__":
    main()
