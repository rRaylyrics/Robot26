"""Latest-frame MJPEG preview; a CPU process consuming the shared capture ring."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import time
from urllib.parse import urlsplit

from .constants import CAMERAS
from .frames import Frames
from .transport import receive, send

RATE_HZ = 10
MEDIA_TYPE = "multipart/x-mixed-replace; boundary=frame"


def stream_descriptions(base_url):
    url = urlsplit(base_url)
    if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment or url.username:
        raise ValueError("RGB stream public URL must be an absolute HTTP(S) base URL")
    return {camera: dict(url=f"{base_url.rstrip('/')}/rgb/{camera}.mjpg",
                        transport="http", encoding="mjpeg", media_type=MEDIA_TYPE,
                        instance_id=camera, max_rate_hz=RATE_HZ) for camera in CAMERAS}


class PreviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, frames):
        self.frames = frames
        self.changed = threading.Condition()
        self.stopped = threading.Event()
        self.clients = 0
        self.latest = None
        self.error = "waiting for camera capture"
        self.encoder = threading.Thread(target=self.capture, daemon=True)
        super().__init__(address, PreviewHandler)
        self.encoder.start()

    def capture(self):
        import cv2
        while not self.stopped.is_set():
            if self.clients:
                try:
                    sequence, raw = self.frames.read()
                    if not raw["env"]["ready"] or raw.get("camera_error"):
                        raise RuntimeError(raw.get("camera_error") or "environment is resetting")
                    if time.time_ns() - raw["timestamp_unix_ns"] > 2_000_000_000:
                        raise RuntimeError("camera capture is stale")
                    if self.latest is None or sequence != self.latest[0]:
                        images = {}
                        for camera, rgb in raw["rgb"].items():
                            ok, data = cv2.imencode(".jpg", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
                                                   [cv2.IMWRITE_JPEG_QUALITY, 85])
                            if not ok:
                                raise RuntimeError("JPEG encoding failed")
                            images[camera] = data.tobytes()
                        with self.changed:
                            self.latest = sequence, raw["timestamp_unix_ns"], images
                            self.error = ""
                            self.changed.notify_all()
                except Exception as exc:
                    with self.changed:
                        self.latest, self.error = None, str(exc)
                        self.changed.notify_all()
            self.stopped.wait(1 / RATE_HZ)

    def server_close(self):
        self.stopped.set()
        with self.changed:
            self.changed.notify_all()
        if self.encoder.is_alive():
            self.encoder.join(timeout=5)
        super().server_close()


class PreviewHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        paths = {f"/rgb/{camera}.mjpg": camera for camera in CAMERAS}
        camera = paths.get(urlsplit(self.path).path)
        if camera is None:
            self.send_error(404)
            return
        server = self.server
        self.connection.settimeout(5)
        with server.changed:
            server.clients += 1
        try:
            sequence, started = 0, False
            while not server.stopped.is_set():
                with server.changed:
                    server.changed.wait_for(lambda: server.stopped.is_set() or
                        (server.latest is not None and server.latest[0] != sequence and
                         time.time_ns() - server.latest[1] <= 2_000_000_000), timeout=2)
                    frame = server.latest
                if server.stopped.is_set():
                    break
                if frame is None or frame[0] == sequence or time.time_ns() - frame[1] > 2_000_000_000:
                    if not started:
                        self.send_error(503, "camera capture unavailable")
                    break
                if not started:
                    self.send_response(200)
                    self.send_header("Content-Type", MEDIA_TYPE)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    started = True
                sequence, timestamp, images = frame
                data = images[camera]
                self.wfile.write((f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(data)}\r\n"
                                  f"X-Timestamp-Unix-Ns: {timestamp}\r\nX-Capture-Sequence: {sequence}\r\n\r\n").encode())
                self.wfile.write(data + b"\r\n")
                self.wfile.flush()
        except (OSError, ConnectionError):
            pass  # A slow/disconnected viewer never queues frames or blocks capture.
        finally:
            with server.changed:
                server.clients -= 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--frames-fd", type=int, required=True)
    parser.add_argument("--bind", required=True)
    args = parser.parse_args()
    host, port = args.bind.rsplit(":", 1)
    sock, frames = socket.socket(fileno=args.fd), Frames(args.frames_fd)
    server = PreviewServer((host, int(port)), frames)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    send(sock, {"ok": True, "result": {}})
    try:
        receive(sock)  # The parent only sends close; streaming uses HTTP directly.
    except EOFError:
        pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        frames.close()
    try:
        send(sock, {"ok": True, "result": {}})
    except BrokenPipeError:
        pass
    sock.close()


if __name__ == "__main__":
    main()
