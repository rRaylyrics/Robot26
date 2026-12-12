"""Temporary read-only sampler in the EX001 container. No image files or motion RPCs."""
import base64
import json
import os
import select
import sys
import threading
import time
import uuid

PERIOD = .20
MAX_AGE = .50
MAX_SKEW = .15
IDLE_TIMEOUT = 30
CAMERAS = tuple(filter(None, os.environ.get(
    "EX001_CAMERAS", "head,left_wrist,right_wrist").split(",")))


def stamp_ns(stamp):
    return stamp["sec"] * 1_000_000_000 + stamp["nanosec"]


def camera_frame(img):
    raw = bytes(img.data)
    end = raw.rfind(b"\xff\xd9")
    if not raw.startswith(b"\xff\xd8") or end < 2:
        raise ValueError("Incomplete camera JPEG")
    raw = raw[:end + 2]  # Some head frames have zero padding after EOI.
    stamp = img.header.stamp
    return ({"frame": img.header.frame_id, "bytes": len(raw),
             "stamp": {"sec": stamp.sec, "nanosec": stamp.nanosec}}, raw)


def capture(bridge, readers, owner):
    before = owner()
    cameras, images = {}, {}
    for name, read in readers.items():
        cameras[name], images[name] = camera_frame(read(timeout=1))
    state = bridge.state()
    if before != owner():
        raise ValueError("Controller changed during observation")
    # This private SDK reader never owns control. Report the shared guard instead.
    state.pop("control", None)
    stamps = [stamp_ns(row["stamp"]) for row in (*cameras.values(), *state["arms"].values())]
    skew = max(stamps) - min(stamps)
    if skew > MAX_SKEW * 1e9 or max(stamps) > time.time_ns() + 50_000_000:
        raise ValueError("Sensor timestamps out of range")
    meta = {"cameras": cameras, "camera_order": list(cameras), "state": state,
            "owner": before, "skew_ms": round(skew / 1e6, 2)}
    return min(stamps), meta, images


class Latest:
    """Publish a complete group atomically. Never queue historical images."""
    def __init__(self, sample, owner):
        self.sample = sample
        self.owner = owner
        self.cv = threading.Condition()
        self.latest = None
        self.seq = 0
        self.stream = uuid.uuid4().hex
        self.error = "warming up"
        self.closed = threading.Event()

    def run(self):
        while not self.closed.is_set():
            start = time.monotonic()
            try:
                group = self.sample()
                with self.cv:
                    self.seq += 1
                    self.latest = group
                    self.cv.notify_all()
            except Exception as exc:
                with self.cv:
                    self.latest = None
                    self.error = type(exc).__name__
                    self.cv.notify_all()
            self.closed.wait(max(.01, PERIOD - (time.monotonic() - start)))

    def get(self, timeout=2, after_ns=0):
        deadline = time.monotonic() + timeout
        with self.cv:
            while True:
                if self.latest:
                    oldest, meta, images = self.latest
                    age = (time.time_ns() - oldest) / 1e9
                    if oldest > after_ns and -.05 <= age <= MAX_AGE and meta["owner"] == self.owner():
                        return {"meta": dict(meta, seq=self.seq, stream=self.stream,
                                             age_at_send_ms=round(max(age, 0)*1000, 2)),
                                "jpeg": images}
                    self.error = "stale sample or owner changed"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(self.error)
                self.cv.wait(remaining)


def main():
    # Keep both native SDK banners and Python logs off the protocol channel.
    output = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.path.insert(0, "/opt/xr/runtime/ex001-sdk/bridge")
    from ex001_bridge import Bridge, DEFAULT_URI
    from handoff import current_owner
    bridge = Bridge(DEFAULT_URI)
    robot = bridge.connect()
    table = {"head": robot.head_camera.get_rgb_image,
             "left_wrist": robot.left_arm_camera.get_raw_image,
             "right_wrist": robot.right_arm_camera.get_raw_image}
    readers = {name: table[name] for name in CAMERAS}
    cache = Latest(lambda: capture(bridge, readers, current_owner), current_owner)
    threading.Thread(target=cache.run, daemon=True).start()
    try:
        while select.select([0], [], [], IDLE_TIMEOUT)[0]:
            op = os.read(0, 1)
            if op not in (b"O", b"F"):
                break
            try:
                packet = cache.get(after_ns=time.time_ns() if op == b"F" else 0)
                packet["jpeg"] = {name: base64.b64encode(raw).decode("ascii")
                                  for name, raw in packet["jpeg"].items()}
            except TimeoutError as exc:
                packet = {"error": str(exc)}
            print(json.dumps(packet, separators=(",", ":"), allow_nan=False), file=output, flush=True)
    finally:
        cache.closed.set()


if __name__ == "__main__":
    main()
