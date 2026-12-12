"""Demand-driven transfer from a dedicated robot-side observation cache."""
import json
from pathlib import Path
import shlex
import threading
import time

from mcp.types import CallToolResult, ImageContent, TextContent

if __package__:
    from .vla import connect
else:
    from vla import connect

CAMERAS = ("head", "left_wrist", "right_wrist")


def sampler_command(container):
    source = Path(__file__).with_name("sampler.py").read_text(encoding="utf-8")
    return shlex.join(["docker", "exec", "-i", container, "bash", "-lc",
                       "source /opt/xr/setup.bash >/dev/null 2>&1 && "
                       "exec /usr/bin/python3 -B -u -c " + shlex.quote(source)])


class Observer:
    def __init__(self):
        self.lock = threading.Lock()
        self.ssh = None
        self.channel = None

    def close(self):
        if self.ssh:
            self.ssh.close()
        self.ssh = self.channel = None

    def _request(self):
        if self.channel is None or self.channel.closed:
            self.close()
            self.ssh, self.channel = connect(sampler_command)
        channel = self.channel
        start = time.monotonic()
        channel.sendall(b"O")
        buffer = bytearray()
        while not buffer.endswith(b"\n"):
            if time.monotonic() - start > 5 or len(buffer) > 8_000_000:
                raise TimeoutError("EX001 observation response incomplete")
            if channel.recv_stderr_ready():
                channel.recv_stderr(8192)
            if not channel.recv_ready():
                if channel.closed or channel.exit_status_ready():
                    raise EOFError("Observation worker stopped")
                time.sleep(.003)
                continue
            buffer.extend(channel.recv(65536))
        packet = json.loads(buffer)
        if "error" in packet:
            raise RuntimeError("No fresh sensor group: " + packet["error"])
        meta = packet["meta"]
        if tuple(meta["camera_order"]) != CAMERAS:
            raise ValueError("Unexpected camera order")
        meta["request_ms"] = round((time.monotonic() - start) * 1000, 2)
        meta["age_upper_bound_ms"] = round(meta["age_at_send_ms"] + meta["request_ms"], 2)
        return packet

    def observe(self):
        with self.lock:
            for attempt in range(2):
                try:
                    return self._request()
                except (EOFError, OSError, ValueError):
                    self.close()
                    if attempt:
                        raise


def result(packet, vla):
    meta = dict(packet["meta"], vla=vla)
    content = [TextContent(type="text", text=json.dumps(meta, allow_nan=False))]
    for name in CAMERAS:
        content.append(TextContent(type="text", text=name))
        content.append(ImageContent(type="image", mime_type="image/jpeg", data=packet["jpeg"][name]))
    return CallToolResult(content=content, structured_content=meta)
