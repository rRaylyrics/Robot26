import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock


PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402


class BrowserObservationPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    @staticmethod
    def _streams():
        return [{"id": "camera_front", "whep_url": "https://robot/live/1/whep"}]

    def test_browser_cannot_restart_get_obs_when_whep_is_advertised(self):
        capture = mock.Mock(return_value={"observation_id": "should-not-run", "images": []})
        request = urllib.request.Request(
            self.base + "/cerebellum/obs",
            headers={"Referer": self.base + "/"},
        )
        with mock.patch.object(server, "_system0_camera_streams", side_effect=self._streams), \
                mock.patch.object(server, "_obs_payload", capture):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=5)
        self.assertEqual(raised.exception.code, 410)
        self.assertIn("WHEP", json.loads(raised.exception.read())["error"])
        capture.assert_not_called()

    def test_headless_observation_api_remains_available(self):
        payload = {"observation_id": "api", "images": []}
        with mock.patch.object(server, "_system0_camera_streams", side_effect=self._streams), \
                mock.patch.object(server, "_obs_payload", return_value=payload) as capture:
            with urllib.request.urlopen(self.base + "/cerebellum/obs", timeout=5) as response:
                self.assertEqual(json.load(response), payload)
        capture.assert_called_once_with(include_images=True)


if __name__ == "__main__":
    unittest.main()
