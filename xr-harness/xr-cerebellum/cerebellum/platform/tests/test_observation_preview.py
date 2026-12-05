import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from observation_preview import serve_preview


class PreviewTests(unittest.TestCase):
    def test_latest_only_errors_and_source_switch(self):
        source = ["sim-a"]
        frames = iter([
            {"cache": {"sequence": 1}, "images": ["first"]},
            {"cache": {"sequence": 1}, "images": ["duplicate"]},
            {"cache": {"sequence": 2, "stale": True}, "images": ["stale"]},
        ])
        def capture():
            try:
                return next(frames)
            except StopIteration:
                source[0] = "sim-b"
                return {"images": ["wrong robot"]}
        host = SimpleNamespace(_system0_camera_streams=lambda: [], OBS_CACHE_HZ=10,
            _system0_observation_key=lambda: source[0],
            _observation_stream=lambda: SimpleNamespace(get=capture))
        handler = Mock(command="GET", wfile=io.BytesIO())
        with patch("observation_preview.time.sleep"):
            serve_preview(handler, host)
        events = [json.loads(line[6:]) for line in handler.wfile.getvalue().decode().splitlines()
                  if line.startswith("data: ")]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["images"], ["first"])
        self.assertEqual(events[1], {"error": "observation_stale", "images": []})
        self.assertTrue(handler.close_connection)

    def test_whep_and_head_do_not_capture(self):
        host = Mock(OBS_CACHE_HZ=10)
        handler = Mock(command="HEAD")
        host._system0_camera_streams.return_value = [{"whep_url": "http://media/whep"}]
        serve_preview(handler, host)
        handler._send.assert_not_called()
        host._system0_camera_streams.return_value = [{"mjpeg_url": "http://worker/rgb/front.mjpg"}]
        serve_preview(handler, host)
        handler._send.assert_not_called()
        host._system0_camera_streams.return_value = []
        serve_preview(handler, host)
        host._observation_stream.assert_not_called()

    def test_disconnect_stops_reading(self):
        host = Mock(OBS_CACHE_HZ=10)
        host._system0_camera_streams.return_value = []
        host._observation_stream.return_value.get.return_value = {"images": []}
        handler = Mock(command="GET")
        handler.wfile.write.side_effect = BrokenPipeError
        serve_preview(handler, host)
        host._observation_stream.return_value.get.assert_called_once()


def test_loading_envelope_survives_preview_without_becoming_stale_error():
    from types import SimpleNamespace
    source = ['sim']
    loading = {'observation_id': None, 'images': [], 'error': '', 'state': 'loading',
               'code': 'environment_reset', 'cache': {'stale': True, 'sequence': 1}}
    def capture():
        if source[0] == 'done': return {}
        source[0] = 'done'
        return loading
    # Keep the source stable until the first event is actually written.
    out = io.BytesIO()
    handler = Mock(command='GET', wfile=out)
    host = SimpleNamespace(_system0_observation_key=lambda: 'sim' if not out.getvalue() else 'changed',
                           _observation_stream=lambda: SimpleNamespace(get=lambda: loading), OBS_CACHE_HZ=10)
    with patch('observation_preview.time.sleep'):
        serve_preview(handler, host)
    event = json.loads(out.getvalue().decode().split('data: ')[1])
    assert event['state'] == 'loading' and event['error'] == '' and event['images'] == []
