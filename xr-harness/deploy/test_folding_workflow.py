"""Exercise Brain's shipped JS tools and the laptop viewer against one Python bridge."""
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from http.server import ThreadingHTTPServer

from test_ex001_bridge import CONTROL, MONITOR, Observer, OfficialClient, module
from ex001_ssh import handler, ssh_command
from team_monitor.__main__ import ClientSource, Monitor, handler_for


class LiveFixture(Observer):
    def capture(self, directory, *, timeout):
        value = super().capture(directory, timeout=timeout)
        now = time.time()
        value.update(captured_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                     timestamps={k: now for k in (*value["images"], "left_pose", "right_pose",
                                                   "left_gripper", "right_gripper")})
        return value


@unittest.skipUnless(shutil.which("node"), "Requires Node.js")
class FoldingIntegration(unittest.TestCase):
    def test_ssh_targets_official_container_without_putting_requests_in_argv(self):
        command = ssh_command("xr@robot", "official-client", "/opt/robot26 harness", 8765)
        self.assertEqual(command[:2], ["ssh.exe" if os.name == "nt" else "ssh", "-T"])
        self.assertIn("docker exec -i official-client", command[-1])
        self.assertIn("'/opt/robot26 harness/ex001_ssh.py'", command[-1])
        with self.assertRaises(ValueError):
            ssh_command("-oProxyCommand=bad", "official-client", "/opt/robot26", 8765)

    def test_brain_bridge_ledger_and_viewer(self):
        with TemporaryDirectory() as root:
            bridge = module.Bridge(LiveFixture(), lambda: OfficialClient(time.monotonic), root)
            with module.serve(bridge, CONTROL, MONITOR, 0) as api:
                # Exercise the real stdin/stdout relay; OpenSSH and Docker are the
                # only hops substituted on the machine without the official host.
                command = [sys.executable, str(Path(module.__file__).with_name("ex001_ssh.py")),
                           "relay", "--port", str(api.server_port)]
                with ThreadingHTTPServer(("127.0.0.1", 0), handler(command)) as proxy:
                    self.check_workflow(bridge, api, proxy)

    def check_workflow(self, bridge, api, proxy):
        monitor = Monitor(ClientSource(proxy.server_port, MONITOR), interval=.05, timeout=2, stale_after=3)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(monitor)) as viewer:
            stop = threading.Event()
            servers = (api, proxy, viewer)
            workers = [threading.Thread(target=server.serve_forever, args=(.02,)) for server in servers]
            workers += [threading.Thread(target=monitor.run, args=(stop, fn))
                        for fn in (monitor.sample, monitor.sample_client_status)]
            for worker in workers:
                worker.start()
            try:
                subprocess.run(["node", Path(__file__).with_name("folding_workflow.mjs"),
                                str(proxy.server_port), str(viewer.server_port), CONTROL],
                               timeout=20, check=True)
            finally:
                stop.set()
                bridge.close()
                for server in servers:
                    server.shutdown()
                for worker in workers:
                    worker.join()
