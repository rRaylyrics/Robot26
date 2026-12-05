"""录制收尾钩子：标准 bag 入队路由 / payload（三件套的接线测试）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parent.parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import recordings  # noqa: E402
import upload_queue  # noqa: E402


def _package(root, task_id='run-enqueue'):
    package_dir = root / task_id
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        'schema_version': 1, 'task_id': task_id, 'status': 'ready',
        'record_video': True,
        'standard_bag': {'ok': True, 'bag_name': 'cerebellum_' + task_id},
    }
    (package_dir / 'manifest.json').write_text(json.dumps(manifest),
                                               encoding='utf-8')
    (package_dir / ('cerebellum_%s.tar' % task_id)).write_bytes(b'tar')
    return package_dir


class RouteTests(unittest.TestCase):
    def test_standard_bag_route_accepts_enqueue(self):
        route = recordings.recording_standard_bag_route
        self.assertEqual(route('/recordings/run-a/standard_bag/enqueue'),
                         ('run-a', 'enqueue'))
        self.assertEqual(route('/recordings/run-a/standard_bag/upload'),
                         ('run-a', 'upload'))
        self.assertEqual(route('/recordings/run-a/standard_bag/delete'),
                         (None, None))


class EnqueuePayloadTests(unittest.TestCase):
    def test_enqueue_puts_item_on_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _package(root)
            fake = mock.MagicMock()
            fake.enqueue.return_value = {'id': 'q1', 'state': 'pending'}
            fake.status.return_value = {'counts': {'pending': 1}}
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(upload_queue, 'default_queue',
                                   return_value=fake):
                code, payload = recordings._standard_bag_enqueue_payload(
                    'run-enqueue')
            self.assertEqual(code, 200)
            self.assertTrue(payload['ok'])
            self.assertEqual(payload['item']['id'], 'q1')
            self.assertEqual(payload['counts'], {'pending': 1})
            fake.enqueue.assert_called_once()
            self.assertEqual(fake.enqueue.call_args[1]['task_id'], 'run-enqueue')

    def test_enqueue_without_bag_is_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package_dir = root / 'run-nobag'
            package_dir.mkdir()
            (package_dir / 'manifest.json').write_text(
                json.dumps({'task_id': 'run-nobag'}), encoding='utf-8')
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                code, payload = recordings._standard_bag_enqueue_payload(
                    'run-nobag')
            self.assertEqual(code, 404)

    def test_enqueue_invalid_task_id_is_400(self):
        code, _payload = recordings._standard_bag_enqueue_payload('../etc')
        self.assertEqual(code, 400)


if __name__ == '__main__':
    unittest.main()
