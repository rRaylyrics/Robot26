"""defer 档按需补编：路由 / 状态机 / manifest 回写。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parent.parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import recordings  # noqa: E402


def _write_package(root, task_id='run-ondemand', *, mode='defer', encoded=False,
                   videos=None, record_video=True, with_state=True):
    package_dir = root / task_id
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        'schema_version': 1, 'task_id': task_id, 'status': 'ready',
        'record_video': record_video, 'instruction': 'pick',
        'started_at_unix_ms': 1000, 'ended_at_unix_ms': 2000,
        'video': {'mode': mode, 'encoded': encoded},
        'videos': videos or {},
        'standard_bag': {'ok': True, 'bag_name': 'cerebellum_' + task_id},
    }
    (package_dir / 'manifest.json').write_text(json.dumps(manifest),
                                               encoding='utf-8')
    if with_state:
        (package_dir / 'state.json').write_text(
            json.dumps({'samples': [{'timestamp_unix_ms': 1, 'path': 's0'}]}),
            encoding='utf-8')
    return package_dir


class RouteTests(unittest.TestCase):
    def test_video_encode_route(self):
        route = recordings.recording_video_encode_route
        self.assertEqual(route('/recordings/run-a/video/encode'),
                         ('run-a', 'encode'))
        self.assertEqual(route('/recordings/run-a/manifest'), (None, None))
        self.assertEqual(route('/recordings/run-a/video/front.mp4'),
                         (None, None))


class PendingTests(unittest.TestCase):
    def test_pending_truth_table(self):
        pending = recordings.video_encode_pending
        self.assertTrue(pending({'record_video': True,
                                 'video': {'mode': 'defer', 'encoded': False}}))
        self.assertFalse(pending({'record_video': True,
                                  'video': {'mode': 'defer', 'encoded': True}}))
        self.assertFalse(pending({'record_video': True,
                                  'video': {'mode': 'eager', 'encoded': True}}))
        self.assertFalse(pending({'record_video': False,
                                  'video': {'mode': 'defer', 'encoded': False}}))
        self.assertFalse(pending({'record_video': True}))
        self.assertFalse(pending(None))


class RetryableTests(unittest.TestCase):
    """eager 编码失败（镜像没带 cv2）但源帧还在 → 可补编；部分成功 / 源帧已删
    / 从未录制 都不参与（重编只会把好包换成残缺包）。"""

    def test_truth_table(self):
        retry = recordings.video_encode_retryable
        failed = {'error': 'OpenCV unavailable: No module named \'cv2\''}
        self.assertTrue(retry({'record_video': True,
                               'video': {'mode': 'eager', 'encoded': True},
                               'videos': failed}))
        # defer 待编走 pending 那条路，不重复计入 retry。
        self.assertFalse(retry({'record_video': True,
                                'video': {'mode': 'defer', 'encoded': False},
                                'videos': {}}))
        # 部分成功：已删源图，重编会丢掉已出片的那几路。
        self.assertFalse(retry({'record_video': True,
                                'video': {'mode': 'eager'},
                                'videos': {'front': {'frames': 3},
                                           'error': 'left: no frames'}}))
        # 已出片（无 error）。
        self.assertFalse(retry({'record_video': True, 'video': {'mode': 'eager'},
                                'videos': {'front': {'frames': 3}}}))
        # 未勾录制 / 无 videos / 非 dict。
        self.assertFalse(retry({'record_video': False,
                                'videos': failed}))
        self.assertFalse(retry(None))

    def test_status_reports_failed_and_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root, mode='eager', encoded=True, videos={
                'error': "OpenCV unavailable: No module named 'cv2'"})
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                status = recordings.video_encode_status('run-ondemand')
        self.assertEqual(status['state'], 'failed')
        self.assertTrue(status['retryable'])
        self.assertIn('cv2', status['detail'])


class RequestTriggerTests(unittest.TestCase):
    """请求补编时必须真正起线程：defer 的 pending 与 eager 失败的 retryable 两条路
    都不能被「不是 pending 就直接返回」挡掉（2026-11-03 现场：点「可补编」无反应）。"""

    def test_failed_retryable_starts_worker(self):
        calls = []
        status = {'ok': True, 'state': 'failed', 'retryable': True}
        with mock.patch.object(recordings, 'video_encode_status', return_value=status), \
             mock.patch.object(recordings, 'encode_pending_video',
                               side_effect=lambda task_id, idle_probe=None: calls.append(task_id)):
            result = recordings.request_video_encode('run-retry')
            for _ in range(100):
                if calls:
                    break
                time.sleep(0.01)
        self.assertEqual(result['state'], 'started')
        self.assertEqual(calls, ['run-retry'])

    def test_ready_does_not_start_worker(self):
        calls = []
        status = {'ok': True, 'state': 'ready', 'retryable': False}
        with mock.patch.object(recordings, 'video_encode_status', return_value=status), \
             mock.patch.object(recordings, 'encode_pending_video',
                               side_effect=lambda task_id, idle_probe=None: calls.append(task_id)):
            result = recordings.request_video_encode('run-ready')
            time.sleep(0.05)
        self.assertEqual(result['state'], 'ready')
        self.assertEqual(calls, [])


class StatusTests(unittest.TestCase):
    def test_status_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root)
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                self.assertEqual(
                    recordings.video_encode_status('run-ondemand')['state'],
                    'pending')
            _write_package(root, videos={'front': {'frames': 3}}, encoded=True)
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                self.assertEqual(
                    recordings.video_encode_status('run-ondemand')['state'],
                    'ready')
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                self.assertEqual(
                    recordings.video_encode_status('run-missing')['state'],
                    'missing')


class EncodeTests(unittest.TestCase):
    def test_encode_pending_writes_manifest_and_skips_bag_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root)
            captured = {}
            real_write = recordings.json_store.write_json

            def capture(path, payload):
                captured['manifest'] = payload
                return real_write(path, payload)

            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(recordings.json_store, 'write_json', capture), \
                 mock.patch.object(recordings,
                                   '_encode_videos_in_subprocess') as enc:
                enc.return_value = ({'front': {'frames': 12}}, None, '')
                result = recordings.encode_pending_video('run-ondemand')
            self.assertTrue(result['ok'])
            self.assertEqual(result['state'], 'encoded')
            self.assertEqual(captured['manifest']['videos'],
                             {'front': {'frames': 12}})
            self.assertTrue(captured['manifest']['video']['encoded'])
            # 补编只补 MP4：标准 bag 不重导
            self.assertTrue(enc.call_args[0][2]['standard_bag_done'])
            self.assertFalse(enc.call_args[0][2]['skip_encode'])

    def test_deferred_encode_keeps_frozen_skip_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = _write_package(root)
            path = package / 'manifest.json'
            manifest = json.loads(path.read_text())
            skip = {"flags": {"pause": True}, "ranges": [{"start_ms": 1100, "end_ms": 1200}]}
            manifest['video']['skip'] = skip
            path.write_text(json.dumps(manifest))
            def encode(folder, samples, ctx, ended_ms, **kwargs):
                self.assertEqual(ctx['record_skip_windows'], skip)
                ctx['record_skip_frames'] = {"kept": 8, "dropped": 2}
                return {'front': {'frames': 8}}, None, ''
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(recordings, '_encode_videos_in_subprocess', encode):
                self.assertTrue(recordings.encode_pending_video('run-ondemand')['ok'])
            result = json.loads(path.read_text())['video']['skip']
            self.assertEqual(result['ranges'], skip['ranges'])
            self.assertEqual(result['dropped_frames'], 2)

    def test_encode_pending_is_noop_when_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root, videos={'front': {'frames': 2}}, encoded=True)
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(recordings,
                                   '_encode_videos_in_subprocess') as enc:
                result = recordings.encode_pending_video('run-ondemand')
            self.assertTrue(result['ok'])
            self.assertEqual(result['state'], 'already')
            enc.assert_not_called()

    def test_retry_after_encoder_failure_writes_mp4_and_clears_error(self):
        """补 cv2 后重编：manifest.videos 换成真出片、失败的记账撤掉、
        mode 记成 retry（不再被当成 defer 待编）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = _write_package(root, mode='eager', encoded=True, videos={
                'error': "OpenCV unavailable: No module named 'cv2'"})
            path = package / 'manifest.json'
            manifest = json.loads(path.read_text())
            manifest['errors'] = ['视频编码失败：OpenCV unavailable']
            manifest['_video_encode_error'] = '视频编码失败：OpenCV unavailable'
            path.write_text(json.dumps(manifest))
            (package / 'frames' / 'sample-1500-000000').mkdir(parents=True)

            def encode(folder, samples, ctx, ended_ms, **kwargs):
                # 源 JPEG 在盘上才重建 native 索引（否则会把已定稿的索引覆盖
                # 成空的）。
                self.assertTrue(ctx['vendor_record']['record_backend'] == 'native')
                return {'front': {'frames': 40}}, None, ''

            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(recordings,
                                   '_encode_videos_in_subprocess', encode):
                result = recordings.encode_pending_video('run-ondemand')
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['state'], 'encoded')
            written = json.loads(path.read_text())
            self.assertEqual(written['videos'], {'front': {'frames': 40}})
            self.assertEqual(written['video']['mode'], 'retry')
            self.assertTrue(written['video']['encoded'])
            self.assertEqual(written['errors'], [])
            self.assertNotIn('_video_encode_error', written)
            # 包大小随补编重算：首收尾失败时 JPEG 全保留记下的 1.6GB 级旧值
            # 不能再挂在任务历史「包大小」列上。
            self.assertGreater(written.get('package_bytes', 0), 0)
            self.assertEqual(written['files']['download'], 'run-ondemand-full.zip')
            self.assertFalse(list(package.glob('*.zip')))
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                self.assertEqual(
                    recordings.video_encode_status('run-ondemand')['state'],
                    'ready')

    def test_retry_still_failing_keeps_reason_and_stays_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root, mode='eager', encoded=True,
                           videos={'error': 'old reason'})
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(recordings,
                                   '_encode_videos_in_subprocess') as enc:
                enc.return_value = ({'error': 'still no cv2'}, None, '')
                result = recordings.encode_pending_video('run-ondemand')
            self.assertFalse(result['ok'])
            self.assertEqual(result['state'], 'failed')
            written = json.loads((root / 'run-ondemand' / 'manifest.json').read_text())
            self.assertEqual(written['videos'], {'error': 'still no cv2'})
            self.assertIn('still no cv2', written['errors'][0])
            # 重复失败不叠加同一条记账。
            self.assertEqual(len(written['errors']), 1)

    def test_retry_skips_native_index_when_source_jpegs_are_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root, mode='eager', encoded=True,
                           videos={'error': 'cv2 missing'})
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)), \
                 mock.patch.object(recordings,
                                   '_encode_videos_in_subprocess') as enc:
                enc.return_value = ({'front': {'frames': 1}}, None, '')
                recordings.encode_pending_video('run-ondemand')
            self.assertNotIn('record_backend',
                             enc.call_args[0][2]['vendor_record'])

    def test_encode_pending_without_samples_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_package(root, with_state=False)
            with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(root)):
                result = recordings.encode_pending_video('run-ondemand')
            self.assertFalse(result['ok'])
            self.assertEqual(result['state'], 'error')


class FrameTimeTests(unittest.TestCase):
    """逐帧绝对时刻账（2026-10-26 帧↔动作对齐）：frame_time_ms = 相机 header
    时刻、frame_sample_ms = 样本时刻，两者与 mp4 帧号逐位对齐——下游对齐只认
    这两列绝对时间，不依赖 fps/采样抖动。"""

    @staticmethod
    def _package_with_samples(root):
        package = root / 'run-frametime'
        samples = [
            {'timestamp_unix_ms': 1000, 'path': 'frames/sample-1000-000000'},
            {'timestamp_unix_ms': 1083, 'path': 'frames/sample-1083-000001'},
            {'timestamp_unix_ms': 1167, 'path': 'frames/sample-1167-000002'},
        ]
        images = [
            # header 时刻 / fallback 时刻 / 缺 sample.json 三种形态。
            {'camera_front': {'timestamp_unix_ms': 986,
                              'timestamp_source': 'header'}},
            {'camera_front': {'timestamp_unix_ms': 1070,
                              'timestamp_source': 'fallback'}},
            None,
        ]
        for sample, image in zip(samples, images):
            directory = package / sample['path']
            directory.mkdir(parents=True)
            if image is not None:
                (directory / 'sample.json').write_text(
                    json.dumps({'images': image}), encoding='utf-8')
        return str(package), samples

    def test_read_camera_frame_stamps_keeps_header_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            package, samples = self._package_with_samples(Path(tmp))
            stamps = recordings._read_camera_frame_stamps(package, samples)
        front = stamps['front']
        self.assertEqual(front[0], 986)          # header：真帧产生时刻
        self.assertIsNone(front[1])              # fallback：读取时刻顶替，不可当真
        self.assertIsNone(front[2])              # sample.json 缺失
        # 其余两路同样逐位对齐（同一份夹具没写它们的键 → 全 None）。
        self.assertEqual(stamps['left'], [None, None, None])
        self.assertEqual(stamps['right'], [None, None, None])

    def test_frame_time_block_aligns_with_span_and_tolerance(self):
        ordered = [{'timestamp_unix_ms': ms} for ms in (1000, 1083, 1167)]
        stamps = recordings._FrameStamps([986, None, 1150])
        block = recordings._frame_time_block(
            ordered, (1, 3), 1000, 12.0, stamps)
        # 分段 (1,3)：只取全局 1..2 号帧，时刻表按全局下标取。
        self.assertEqual(block['frame_time_ms'], [None, 1150])
        self.assertEqual(block['frame_sample_ms'], [1083, 1167])
        # 容差 = 一个标称周期（1000/fps），四舍五入取整。
        self.assertEqual(block['frame_time_tolerance_ms'], 83)

    def test_merge_chunk_meta_stitches_frame_times(self):
        chunks = [
            {'frames': 2, 'frame_time_ms': [10, 11], 'frame_sample_ms': [20, 21],
             'fps': 12.0, 't0_unix_ms': 0, 'slot_collisions': 0,
             'placeholder_frames': 0},
            {'frames': 4, 'frame_time_ms': [12, None, 14, 15],
             'frame_sample_ms': [22, 23, 24, 25], 'fps': 12.0,
             't0_unix_ms': 0, 'slot_collisions': 0, 'placeholder_frames': 0},
        ]
        merged = recordings._merge_chunk_meta(chunks)
        self.assertEqual(merged['frame_time_ms'], [10, 11, 12, None, 14, 15])
        self.assertEqual(merged['frame_sample_ms'], [20, 21, 22, 23, 24, 25])
        self.assertEqual(merged['frames'], 4)


if __name__ == '__main__':
    unittest.main()
