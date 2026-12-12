import base64
import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from server import observation as obs
from server import sampler


def stamp(offset=0):
    sec, ns = divmod(time.time_ns() + offset, 10**9)
    return dict(sec=sec, nanosec=ns)


class Robot:
    def __init__(self):
        self.owner = "SDK"
        self.offset = 0
        self.valid = True

    def camera(self, timeout):
        header = SimpleNamespace(frame_id="camera_frame",
                                 stamp=SimpleNamespace(**stamp(self.offset)))
        data = b"\xff\xd8fake\xff\xd9\0\0" if self.valid else b"incomplete"
        return SimpleNamespace(header=header, data=data)

    def state(self):
        return dict(control=False, grippers={"left": {}, "right": {}},
                    arms={k: {"stamp": stamp()} for k in ("left", "right")})

    def capture(self):
        return sampler.capture(self, dict.fromkeys(obs.CAMERAS, self.camera), lambda: self.owner)


class Observations(unittest.TestCase):
    def setUp(self):
        self.robot = Robot()
        self.cache = sampler.Latest(self.robot.capture, lambda: self.robot.owner)

    def test_background_and_images(self):
        worker = threading.Thread(target=self.cache.run, daemon=True)
        worker.start()
        try:
            first = self.cache.get()
            with self.cache.cv:
                self.assertTrue(self.cache.cv.wait_for(lambda: self.cache.seq >= 3, 2))
            second = self.cache.get()
            self.assertGreater(second["meta"]["seq"], first["meta"]["seq"])
            self.assertEqual(second["meta"]["stream"], first["meta"]["stream"])
            self.assertNotIn("control", second["meta"]["state"])
            second["jpeg"] = {k: base64.b64encode(v).decode() for k, v in second["jpeg"].items()}
            result = obs.result(second, {"state": "RUNNING"})
            self.assertEqual(json.loads(result.content[0].text), result.structured_content)
            self.assertEqual(len(result.content), 7)
            for i, name in enumerate(obs.CAMERAS):
                self.assertEqual(result.content[1 + 2*i].text, name)
                self.assertEqual(base64.b64decode(result.content[2 + 2*i].data),
                                 b"\xff\xd8fake\xff\xd9")
        finally:
            self.cache.closed.set()
            worker.join(1)

    def test_incomplete_and_unsynchronized(self):
        self.robot.valid = False
        with self.assertRaises(ValueError):
            self.robot.capture()
        self.robot.valid = True
        self.robot.offset = -300_000_000
        with self.assertRaises(ValueError):
            self.robot.capture()

    def test_old_group_or_changed_owner(self):
        oldest, meta, imgs = self.robot.capture()
        self.cache.latest = oldest - 10**9, meta, imgs
        with self.assertRaises(TimeoutError):
            self.cache.get(.01)
        self.cache.latest = oldest, meta, imgs
        self.robot.owner = "VLA"
        with self.assertRaises(TimeoutError):
            self.cache.get(.01)

    def test_camera_subset(self):
        # A reduced subset must render only what the sampler returned, in order.
        packet = {"meta": {"camera_order": ["head"], "seq": 1, "stream": "s"},
                  "jpeg": {"head": base64.b64encode(b"\xff\xd8x\xff\xd9").decode()}}
        result = obs.result(packet, {"state": "RUNNING"})
        self.assertEqual(len(result.content), 3)
        self.assertEqual(result.content[1].text, "head")
        self.assertEqual(result.content[2].data, base64.b64encode(b"\xff\xd8x\xff\xd9").decode())
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        with self.assertRaises(ValueError):
            obs.Observer().observe(("nose",))
        self.assertIn("EX001_CAMERAS=head;", obs.sampler_command("c1", ("head",)))

    def test_idle_worker_reconnect(self):
        observer = obs.Observer()
        with patch.object(observer, "_request", side_effect=[EOFError(), "fresh"]) as request:
            self.assertEqual(observer.observe(), "fresh")
            self.assertEqual(request.call_count, 2)
