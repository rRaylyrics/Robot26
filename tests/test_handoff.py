"""Offline cases for the shared Linux lock, settling and stale ownership."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if sys.platform.startswith("linux"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
    import handoff


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux flock")
class Guard(unittest.TestCase):
    def test_lock(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(handoff, "LOCK", os.path.join(d, "lock")))
        with handoff.exclusive() as lock:
            handoff.mark(lock, "VLA", "a")
            with self.assertRaises(BlockingIOError):
                with handoff.exclusive():
                    self.fail()
        with handoff.exclusive() as lock:
            self.assertEqual(handoff.record(lock), dict(owner="VLA", session_id="a"))

    def sample(self):
        ns = time.time_ns()
        return {"arms": {k: {"position": [0, 0, 0], "quaternion": [0, 0, 0, 1],
                              "stamp": {"sec": ns // 10**9, "nanosec": ns % 10**9}}
                         for k in handoff.SIDES},
                "grippers": {k: {"position": .4} for k in handoff.SIDES}}

    def test_fresh(self):
        self.assertEqual(handoff.verify_still(self.sample, interval=.001)["samples"], 7)

    def test_no_stale_or_moving(self):
        for kind in ("stale", "left", "right", "gripper", "nan", "rotation"):
            first, last = self.sample(), self.sample()
            if kind == "stale":
                last = first
            elif kind == "gripper":
                last["grippers"]["right"]["position"] += .05
            elif kind == "rotation":
                last["arms"]["right"]["quaternion"] = [0, 1, 0, 0]
            elif kind == "nan":
                last["arms"]["left"]["position"][0] = float("nan")
            else:
                last["arms"][kind]["position"][0] = .01
            with self.subTest(kind=kind), self.assertRaises(RuntimeError):
                handoff.verify_still(iter([first, last]).__next__, count=2, interval=.001)


if __name__ == "__main__":
    unittest.main()
