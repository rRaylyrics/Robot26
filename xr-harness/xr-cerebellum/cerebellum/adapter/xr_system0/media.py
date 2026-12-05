"""Adapter-owned MediaMTX lifecycle; a media failure never restarts motion."""
import copy
import ipaddress
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlparse


def public_host():
    host = os.environ.get("SYSTEM0_PUBLIC_HOST", "").strip()
    if not host:
        # Host-network deployment only. Ambiguous/NAT deployments must configure
        # the browser-reachable name explicitly on their adapter.
        addresses = subprocess.check_output(["hostname", "-I"], text=True).split()
        host = next((a for a in addresses if not ipaddress.ip_address(a).is_loopback
                     and ipaddress.ip_address(a).version == 4), "")
    if not host or any(c in host for c in "/?#@ "):
        raise ValueError("set SYSTEM0_PUBLIC_HOST to the browser-reachable host")
    return host.strip("[]")


def stop_process(process):
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=2)


class MediaRuntime:
    def __init__(self, manifest, config):
        self.config = copy.deepcopy(config)
        self.manifest = manifest
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.process = None
        self.error = None
        self.restarts = 0
        self.thread = None
        self.paths = [c["stream_path"] for c in manifest["cameras"]]
        self.directory = Path(os.environ.get("SYSTEM0_DATA_DIR", "/data/cerebellum/adapter"))
        self.whep_port = int(os.environ.get("SYSTEM0_WHEP_PORT", config.get("whep_port", 5009)))
        self.rtsp_port = int(os.environ.get("SYSTEM0_RTSP_PORT", config.get("rtsp_port", 5010)))
        self.ice_port = int(os.environ.get("SYSTEM0_ICE_PORT", config.get("ice_port", 5011)))
        self.api_port = int(os.environ.get("SYSTEM0_MEDIA_API_PORT", config.get("api_port", 5012)))
        ports = [self.whep_port, self.rtsp_port, self.ice_port, self.api_port]
        if len(set(ports)) != 4 or any(not 0 < p < 65536 for p in ports):
            raise ValueError("adapter media ports must be distinct and within 1..65535")
        host = public_host()
        authority = f"[{host}]" if ":" in host else host
        manifest["media"] = {"protocol": "whep", "stream_base": f"https://{authority}:{self.whep_port}",
                             "managed_by": "adapter"}
        self.host = host

    def mediamtx_config(self):
        sources = self.config.get("sources", {})
        if set(sources) - set(self.paths):
            raise ValueError("media sources contain an undeclared camera path")
        paths = {}
        for path in self.paths:
            if not path or any(p in {"", ".", ".."} for p in path.split("/")):
                raise ValueError("invalid declared stream path")
            source = sources.get(path, "publisher")
            if source != "publisher" and urlparse(source).scheme not in {"rtsp", "rtsps"}:
                raise ValueError("media source must be publisher or an RTSP URL")
            paths[path] = {"source": source, "overridePublisher": False}
            if source != "publisher":
                paths[path]["rtspTransport"] = "tcp"
        return {
            "logLevel": "warn", "api": True, "apiAddress": f"127.0.0.1:{self.api_port}",
            "rtsp": True, "rtspAddress": f"127.0.0.1:{self.rtsp_port}", "rtspTransports": ["tcp"],
            "rtmp": False, "hls": False, "srt": False,
            "webrtc": True, "webrtcAddress": f":{self.whep_port}", "webrtcEncryption": True,
            "webrtcServerCert": str(self.directory / "tls/cert.pem"),
            "webrtcServerKey": str(self.directory / "tls/key.pem"),
            "webrtcLocalUDPAddress": f":{self.ice_port}", "webrtcLocalTCPAddress": f":{self.ice_port}",
            "webrtcAdditionalHosts": [self.host], "webrtcAllowOrigins": ["*"],
            "authInternalUsers": [
                {"user": "any", "pass": "", "ips": [], "permissions": [{"action": "read", "path": ""}]},
                {"user": "any", "pass": "", "ips": ["127.0.0.1", "::1"],
                 "permissions": [{"action": "publish", "path": ""}, {"action": "api"}]}],
            "paths": paths,
        }

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="adapter-media", daemon=True)
            self.thread.start()

    def _run(self):
        delay = 0.5
        bridge = None
        try:
            while not self.stop.is_set():
                process = None
                started = time.monotonic()
                try:
                    # Reuse the same atomic TLS initializer as the container.
                    from container_init import ensure_tls
                    san = ("IP:" if _is_ip(self.host) else "DNS:") + self.host
                    ensure_tls(self.directory / "tls/cert.pem", self.directory / "tls/key.pem",
                               "DNS:localhost,IP:127.0.0.1," + san)
                    config_path = self.directory / "mediamtx.json"
                    config_path.write_text(json.dumps(self.mediamtx_config()))
                    config_path.chmod(0o600)
                    process = subprocess.Popen(
                        [os.environ.get("SYSTEM0_MEDIAMTX_BIN", "/mediamtx"), str(config_path)],
                        start_new_session=True)
                    with self.lock:
                        self.process, self.error = process, None
                    if self.config.get("observation_bridge") and bridge is None:
                        from .observation_media import ObservationPublisher
                        bridge = ObservationPublisher(self.manifest, self.config["observation_bridge"], self.rtsp_port)
                    while not self.stop.wait(0.2) and process.poll() is None:
                        pass
                    if not self.stop.is_set():
                        raise RuntimeError(f"MediaMTX exited ({process.returncode})")
                except Exception as exc:
                    with self.lock:
                        self.error = f"{type(exc).__name__}: {exc}"
                        self.restarts += 1
                finally:
                    stop_process(process)
                    with self.lock:
                        self.process = None
                if time.monotonic() - started > 30:
                    delay = 0.5
                self.stop.wait(delay)
                delay = min(10.0, delay * 2)
        finally:
            if bridge is not None:
                bridge.close()

    def status(self):
        with self.lock:
            result = {"enabled": True, "process_running": self.process is not None and self.process.poll() is None,
                      "ready": False, "restarts": self.restarts, "error": self.error, "paths": []}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.api_port}/v3/paths/list", timeout=0.5) as response:
                items = {i["name"]: i for i in json.load(response).get("items", [])}
            result["paths"] = [{"path": p, "ready": bool(items.get(p, {}).get("ready")),
                                "bytes_received": items.get(p, {}).get("bytesReceived", 0)} for p in self.paths]
            result["ready"] = result["process_running"] and all(p["ready"] for p in result["paths"])
        except Exception:
            result["error"] = result["error"] or "media API unavailable"
        return result

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=12)


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False
