"""Exercise Brain's shipped JS tools and the laptop viewer against one Python bridge."""
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from http.server import ThreadingHTTPServer

from test_ex001_bridge import CONTROL, MONITOR, Observer, OfficialClient, module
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
    def test_brain_bridge_ledger_and_viewer(self):
        with TemporaryDirectory() as root:
            bridge = module.Bridge(LiveFixture(), lambda: OfficialClient(time.monotonic), root)
            with module.serve(bridge, CONTROL, MONITOR, 0) as api:
                monitor = Monitor(ClientSource(api.server_port, MONITOR), interval=.05, timeout=1, stale_after=3)
                with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(monitor)) as viewer:
                    stop = threading.Event()
                    workers = [threading.Thread(target=server.serve_forever, args=(.02,)) for server in (api, viewer)]
                    workers += [threading.Thread(target=monitor.run, args=(stop, fn))
                                for fn in (monitor.sample, monitor.sample_client_status)]
                    for worker in workers:
                        worker.start()
                    try:
                        subprocess.run(["node", Path(__file__).with_name("folding_workflow.mjs"),
                                        str(api.server_port), str(viewer.server_port), CONTROL],
                                       timeout=20, check=True)
                    finally:
                        stop.set()
                        bridge.close()
                        viewer.shutdown()
                        api.shutdown()
                        for worker in workers:
                            worker.join()
