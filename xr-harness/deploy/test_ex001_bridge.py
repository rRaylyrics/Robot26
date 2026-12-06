import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


spec = importlib.util.spec_from_file_location("ex001_bridge", Path(__file__).parents[1] / "ex001_bridge.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
from ex001.client import client_command

CONTROL = "fixture-control-token"
MONITOR = "fixture-monitor-token"


class Observer:
    def __init__(self):
        self.stamp = 100
        self.wait = None
        self.entered = threading.Event()
        self.timeout = None

    def capture(self, directory, *, timeout):
        self.timeout = timeout
        if self.wait is not None:
            self.entered.set()
            if not self.wait.wait(timeout=1):
                raise AssertionError("Test capture was not released")
        self.stamp += 1
        identifier = uuid4().hex
        target = Path(directory) / identifier
        target.mkdir()
        images = {}
        for camera in ("front", "left_wrist", "right_wrist"):
            path = target / f"{camera}.jpg"
            path.write_bytes(b"\xff\xd8test\xff\xd9")
            images[camera] = str(path)
        arm = {
            "position_m": [0, 0, 0], "orientation_xyzw": [0, 0, 0, 1],
            "frame_id": "base", "pose_timestamp": self.stamp,
            "gripper_timestamp": self.stamp, "gripper_rad": 0,
        }
        return {"id": identifier, "arms": {"left": arm, "right": arm}, "images": images,
                "captured_at": "fixture", "skew_s": 0, "timestamps": {"front": self.stamp}}


class OfficialClient:
    def __init__(self, clock):
        self.clock = clock
        self.process_stopped = True
        self.stop_fails = False
        self.instruction = None
        self.deadline = None

    def start(self, instruction, label, *, timeout, rtc=False):
        self.instruction = instruction
        _, self.launch_parameters = client_command(
            instruction, "quanta_x1_pro/gripper-g", "wss://fixture.invalid/vla", "fixture-secret", rtc)
        self.deadline = self.clock() + timeout
        self.process_stopped = False

    def is_running(self):
        if self.clock() >= self.deadline:
            self.process_stopped = True
            raise TimeoutError("Watchdog stopped the fixture")
        return not self.process_stopped

    def stop(self):
        if self.stop_fails:
            raise RuntimeError("Process still active")
        self.process_stopped = True


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.observer = Observer()
        self.clients = []
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bridge = self.new_bridge()

    def new_bridge(self, **options):
        return module.Bridge(self.observer, self.make_client, Path(self.directory.name) / uuid4().hex,
                             clock=lambda: self.now, **options)

    def make_client(self):
        client = OfficialClient(lambda: self.now)
        self.clients.append(client)
        return client

    def observe(self, **args):
        return self.bridge.observe(args, can_control=True)["observation"]

    def command(self, run_id="fold-1", *, observation=None, timeout=30):
        return {"request_id": run_id, "instruction": "Fold the red towel once.",
                "observation_id": observation or self.observe()["id"], "timeout_s": timeout}

    def assert_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(module.BridgeError) as failure:
            fn(*args, **kwargs)
        self.assertEqual(failure.exception.code, code)

    def test_full_step_preserves_instruction_and_requires_stopped_observation(self):
        command = self.command()
        receipt = self.bridge.start(command)
        self.assertEqual(receipt["state"], "running")
        self.assertEqual(receipt["client_parameters"]["infer-type"], "sync")
        self.assertEqual(receipt["client_parameters"]["infer-params"]["async_params"]["algorithm"], "sync")
        self.assertNotIn("camera-resize-width", receipt["client_parameters"])
        self.assertEqual(self.clients[0].instruction, command["instruction"])
        self.assertEqual(self.bridge.start(command)["run_id"], "fold-1")
        self.assertEqual(len(self.clients), 1)
        self.assert_error("request_conflict", self.bridge.start, {**command, "instruction": "New instruction"})
        self.assert_error("device_busy", self.bridge.start, {**command, "request_id": "fold-2"})
        self.assertFalse(self.observe(run_id="fold-1")["admissible"])
        self.assert_error("stop_required", self.observe, run_id="fold-1", stationary=True)
        self.assertTrue(self.bridge.stop("fold-1")["stop_confirmed"])
        self.assert_error("stale_observation", self.bridge.start, {**command, "request_id": "fold-2"})
        self.assertFalse(self.observe()["admissible"])
        stopped = self.observe(run_id="fold-1", stationary=True)
        self.assertTrue(stopped["stationary"])
        self.assertTrue(stopped["admissible"])
        self.assertEqual(self.bridge.start(self.command("fold-2", observation=stopped["id"]))["state"], "running")
        self.bridge.close()
        self.assertTrue(self.clients[1].process_stopped)

    def test_deadline_and_timeout_vary_independently_from_stop_confirmation(self):
        self.bridge = self.new_bridge(remaining_seconds=12)
        self.assertEqual(self.bridge.status()["batch_remaining_s"], 12)
        self.now = 5
        self.assertEqual(self.bridge.start(self.command())["step_remaining_s"], 7)
        self.now = 12
        timed_out = self.bridge.status("fold-1")
        self.assertEqual(timed_out["state"], "timed_out")
        self.assertTrue(timed_out["stop_confirmed"])
        after = self.observe(run_id="fold-1", stationary=True)
        self.assert_error("batch_expired", self.bridge.start, self.command("fold-2", observation=after["id"]))

    def test_unconfirmed_stop_blocks_new_motion_and_allows_retry(self):
        self.bridge.start(self.command())
        self.clients[0].stop_fails = True
        failed = self.bridge.stop("fold-1")
        self.assertEqual(failed["state"], "error")
        self.assertFalse(failed["stop_confirmed"])
        self.assert_error("device_busy", self.bridge.start, self.command("fold-2"))
        self.clients[0].stop_fails = False
        self.assertTrue(self.bridge.stop("fold-1")["stop_confirmed"])

    def test_expired_observation_and_delayed_start_cancellation(self):
        command = self.command()
        self.now = module.OBSERVATION_ADMISSION_S + 1
        self.assert_error("stale_observation", self.bridge.start, command)
        self.assertEqual(self.bridge.stop("fold-1")["state"], "cancelled")
        self.assertEqual(self.bridge.start(self.command())["state"], "cancelled")
        self.assertEqual(len(self.clients), 0)

    def test_stop_during_capture_remains_available_and_old_evidence_is_rejected(self):
        self.bridge.start(self.command())
        self.observer.wait = threading.Event()
        errors = []

        def capture():
            try:
                self.observe(run_id="fold-1")
            except module.BridgeError as error:
                errors.append(error.code)

        worker = threading.Thread(target=capture)
        worker.start()
        try:
            self.assertTrue(self.observer.entered.wait(1))
            self.assertTrue(self.bridge.stop("fold-1")["stop_confirmed"])
        finally:
            self.observer.wait.set()
            worker.join(1)
        self.assertEqual(errors, ["run_changed"])

    def test_http_routes_use_distinct_control_and_monitor_roles(self):
        with module.serve(self.bridge, CONTROL, MONITOR, 0) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()

            def http(path, token=CONTROL, data=None):
                request = Request(f"http://127.0.0.1:{server.server_port}{path}",
                                  data=json.dumps(data).encode() if data is not None else None,
                                  headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
                try:
                    response = urlopen(request, timeout=3)
                except HTTPError as error:
                    response = error
                with response:
                    return response.status, json.load(response)

            try:
                self.assertEqual(http("/v1/status", "unknown")[0], 401)
                self.assertIsNone(http("/v1/status", MONITOR)[1]["active"])
                _, read_only = http("/v1/observe", MONITOR, {})
                self.assertFalse(read_only["observation"]["admissible"])
                self.assertEqual(self.observer.timeout, module.MONITOR_CAPTURE_LIMIT_S)
                self.assertEqual(http("/v1/runs", MONITOR, self.command())[0], 403)
                self.assertEqual(http("/v1/runs/fold-1/stop", MONITOR, {})[0], 403)
                self.assertEqual(http("/v1/runs", CONTROL, self.command())[1]["state"], "running")
                self.assertEqual(http("/v1/runs/fold-1", MONITOR)[1]["instruction"], "Fold the red towel once.")
                self.assertTrue(http("/v1/runs/fold-1/stop", CONTROL, {})[1]["stop_confirmed"])
            finally:
                server.shutdown()
                worker.join()


if __name__ == "__main__":
    unittest.main()
