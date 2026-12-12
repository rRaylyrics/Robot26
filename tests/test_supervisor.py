"""Run with Linux Python. All children are local fakes, no Docker or robot."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "server/client_supervisor.py").read_text()


@unittest.skipUnless(sys.platform.startswith("linux"), "needs Linux process groups")
class TestSupervisor(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = folder.name

    def source(self):
        return SOURCE.replace("/opt/xr/runtime/ex001-sdk/bridge", str(ROOT / "bridge")).replace(
            "import handoff", f"import handoff\nhandoff.LOCK = {self.tmp + '/test.lock'!r}")

    def launch(self, duration=4, body="sleep 20", lease=2):
        source = self.source()
        source = source.split('if __name__ == "__main__":')[0]
        source += f"\nsupervise(['bash', '-c', {body!r}], {duration}, lease={lease})"
        proc = subprocess.Popen([sys.executable, "-u", "-c", source],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup_process, proc)
        return proc

    def cleanup_process(self, proc):
        proc.stdin.close()
        proc.wait(timeout=8)
        proc.stdout.close()

    def finish(self, proc, reason):
        out, _ = proc.communicate(timeout=8)
        events = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(events[-1]["state"], "EXITED", events)
        self.assertEqual(events[-1]["reason"], reason)
        self.assertEqual(proc.returncode, 0)

    def test_targeted_stop(self):
        proc = self.launch()
        first = json.loads(proc.stdout.readline())
        self.assertEqual(first["state"], "RUNNING")
        other = self.launch()
        self.assertEqual(json.loads(other.stdout.readline())["state"], "BUSY")
        self.assertIsNone(proc.poll())
        proc.stdin.write("HS")
        proc.stdin.flush()
        self.finish(proc, "stop")
        with self.assertRaises(ProcessLookupError):
            os.killpg(first["pid"], 0)

    def test_eof(self):
        self.finish(self.launch(), "disconnected")

    def test_deadlines(self):
        for duration, lease, reason in [(.25, 2, "timeout"), (2, .25, "heartbeat_lost")]:
            Path(self.tmp, "test.lock.owner").unlink(missing_ok=True)
            proc = self.launch(duration, lease=lease)
            proc.wait(timeout=8)
            self.finish(proc, reason)

    def test_unexpected_exit(self):
        proc = self.launch(body="exit 17")
        proc.wait(timeout=5)
        self.finish(proc, "unexpected_exit")

    def test_wire_protocol(self):
        script = Path(self.tmp) / "fake.sh"
        script.write_text('exec sleep 20\n')
        source = self.source()
        source = source.replace('/opt/xr/bot/x2robot_client/share/x2robot_client/scripts/start_ex001.sh',
                                str(script))
        proc = subprocess.Popen([sys.executable, "-u", "-c", source],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup_process, proc)
        self.assertEqual(json.loads(proc.stdout.readline())["state"], "READY")
        config = dict(session_id="fake", duration=4, key="fake", endpoint="wss://fake",
                      mode="sync", instruction="fold towel")
        proc.stdin.write(json.dumps(config) + "\n")
        proc.stdin.flush()
        self.assertEqual(json.loads(proc.stdout.readline())["state"], "RUNNING")
        proc.stdin.write("S")
        proc.stdin.flush()
        self.finish(proc, "stop")

    def test_cli(self):
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "bridge"))
        from server.client_supervisor import client_args
        from server.vla import EMBODIMENT
        for mode in ("sync", "rtc"):
            task = "fold 'blue' towel; $(echo x)"
            argv = client_args(dict(mode=mode, key="fake", endpoint="wss://fake",
                                    instruction=task, embodiment=EMBODIMENT))
            self.assertEqual(argv[argv.index("--instruction") + 1], task)
            self.assertEqual(argv[argv.index("--embodiment") + 1], "teletwin_desktop/gripper-g")
            self.assertNotIn("--home-on-stop", argv)
            self.assertIn("--attach", argv)
            self.assertFalse(any(json.loads(argv[argv.index("--return-body") + 1]).values()))
            params = json.loads(argv[-1])
            self.assertEqual(params["interpolate_multiplier"], 8 if mode == "rtc" else 7)
            self.assertEqual("--camera-resize-width" in argv, mode == "rtc")


if __name__ == "__main__":
    unittest.main()
