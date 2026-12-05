"""Transport/runtime boundary regressions; no robot or model server is contacted."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
_TEMP = tempfile.TemporaryDirectory()
for name, value in {
    'CEREBELLUM_RUNS_ROOT': _TEMP.name + '/runs',
    'CEREBELLUM_RECORDINGS_ROOT': _TEMP.name + '/recordings',
    'CEREBELLUM_SETTINGS_PATH': _TEMP.name + '/settings.json',
    'CEREBELLUM_MOTION_ADDR': '127.0.0.1:1',
    'CEREBELLUM_SIMULATION_MOTION_ADDR': '127.0.0.1:1',
    'CEREBELLUM_MANAENV_MOTION_ADDR': '127.0.0.1:1',
}.items():
    os.environ[name] = value

# Import never starts HTTP/workers, and initial discovery cannot touch hardware.
with mock.patch('grpc.insecure_channel', side_effect=RuntimeError('offline test')):
    from client import ClientRuntime, runtime
    from client.http_api import create_server
import run_request


class ClientSplitTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        patch = lambda name, **kw: self.stack.enter_context(mock.patch.object(runtime, name, **kw))
        patch('RUNS_ROOT', new=self.tmp + '/runs')
        patch('_run_lock', new=threading.Lock())
        patch('_settings_snapshot', return_value={})
        patch('_system0_selected_id', return_value='fake')
        patch('SYSTEM0_BY_ID', new={'fake': {'kind': 'simulation'}})
        self.stack.enter_context(mock.patch.object(runtime.SYSTEM0_REGISTRY, 'errors', {}))
        patch('_system0_vla_backend', return_value='fake-vla')
        self.stack.enter_context(mock.patch.object(run_request, '_vla_backends', return_value={
            'default': 'fake-vla', 'by_id': {'fake-vla': {}}, 'options': []}))
        self.preflight = patch('_preflight_robot_state', return_value=None)
        patch('_recording_start', return_value={})
        patch('_recording_attach_grounding', return_value=None)
        patch('_recording_finish', return_value=None)
        patch('_recording_enqueue_finish', return_value=None)
        patch('_teleop_stop', return_value=None)
        patch('_run_meta_patch', return_value=None)
        patch('RUN_FAST_ACCEPT', new=False)
        self.startup = {'done': threading.Event(), 'started': True, 'error': None}
        self.startup['done'].set()
        self.launch = patch('_launch_run', return_value=self.startup)
        patch('_tls_available', return_value=False)
        patch('WEB_DIST', new='')
        patch('WEB_DIST_FALLBACKS', new=())
        # Fresh process-wide policy/lease state, as on an idle independent client.
        self.stack.enter_context(mock.patch.object(runtime.control_plane, 'get_policy', return_value={
            'agent_mutations_locked': False}))
        self.client = ClientRuntime()
        self.http = create_server('127.0.0.1', 0)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_http)

    def stop_http(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)

    def request(self, path, body=None):
        conn = http.client.HTTPConnection(*self.http.server_address, timeout=4)
        try:
            conn.request('GET' if body is None else 'POST', path,
                         body=None if body is None else json.dumps(body),
                         headers={'Content-Type': 'application/json'})
            reply = conn.getresponse()
            return json.loads(reply.read()), reply.status
        finally:
            conn.close()

    def run_request(self):
        # 监视模型对随夹具给齐（main 2026-10 契约：缺省 monitor=mid_term 时
        # monitor_vlm_* 必填，与判定 vlm_* 解耦；缺它 400 教学式拒绝）。
        return {'instruction': 'test one task', 'run_mode': 'vla',
                'vla_backend': 'fake-vla', 'task_id': 'split-task', 'cycles': 1,
                'home_on_stop': False, 'vlm_base_url': 'http://fake-vlm.invalid', 'vlm_model': 'fake',
                'monitor_vlm_base_url': 'http://fake-mon.invalid', 'monitor_vlm_model': 'fake-mon'}

    def release_fake_run(self):
        if runtime._run_lock.locked():
            runtime._run_lock.release()

    def test_keep_alive_second_request_is_not_swallowed(self):
        conn = http.client.HTTPConnection(*self.http.server_address, timeout=3)
        try:
            ids = []
            for _ in range(2):
                conn.request('GET', '/healthz')
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertTrue(json.loads(response.read())['ok'])
                ids.append(response.getheader('X-XR-Request-Id'))
            self.assertNotEqual(ids[0], ids[1])
        finally:
            conn.close()

    def test_cerebellum_root_with_or_without_trailing_slash_is_health(self):
        for path in ('/cerebellum', '/cerebellum/'):
            with self.subTest(path=path):
                payload, status = self.request(path)
                self.assertEqual(status, 200)
                self.assertTrue(payload['ok'])

    def test_remote_camera_selftest_and_frame_route_share_canonical_stream_ids(self):
        obs = SimpleNamespace(**{
            name: SimpleNamespace(data=b'fake-jpeg')
            for name in runtime._CAMERA_VIEW_FIELDS
        })
        stub = mock.Mock()
        stub.GetObs.return_value = obs
        stream = mock.Mock()
        stream.frame_bytes.return_value = (b'fake-jpeg', {'observation_id': 'remote-frame'})
        with mock.patch.object(runtime, '_system0_motion_addr', return_value='adapter:50050'), \
             mock.patch.object(runtime.motion_client, 'stub', return_value=stub) as connect, \
             mock.patch.object(runtime, '_observation_stream', return_value=stream):
            result = runtime._system0_deps('fake')['get_obs']()
            self.assertEqual(result['views'], {name: 9 for name in runtime._CAMERA_VIEW_FIELDS})
            cameras = runtime._system0_camera_streams('fake')
            self.assertEqual({c['stream_id'] for c in cameras}, set(result['views']))
            self.assertTrue(all(c['stream_id'] == c['id'] for c in cameras))
            connect.assert_called_once_with('adapter:50050')
            conn = http.client.HTTPConnection(*self.http.server_address, timeout=3)
            try:
                conn.request('GET', '/frames/latest/camera_front.jpg')
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader('Content-Type'), 'image/jpeg')
                self.assertEqual(response.getheader('X-XR-Observation-Id'), 'remote-frame')
                self.assertEqual(response.read(), b'fake-jpeg')
                stream.frame_bytes.assert_called_once_with('camera_front')
            finally:
                conn.close()
        self.assertEqual(self.request('/frames/latest/unknown.jpg')[1], 404)

    def test_main_auto_upload_passes_through_both_admission_paths(self):
        with mock.patch.object(runtime, '_recording_start', return_value={}) as recording:
            for route in (None, '/run'):
                req = {**self.run_request(), 'auto_upload': True}
                body, code = self.client.run(req) if route is None else self.request(route, req)
                self.assertEqual(code, 202, body)
                self.assertTrue(recording.call_args.kwargs['auto_upload'])
                self.release_fake_run()

    def test_start_teleop_is_rejected_when_adapter_has_no_teleop(self):
        body, code = self.client.run({**self.run_request(), 'start_teleop': True})
        self.assertEqual(code, 400, body)
        self.launch.assert_not_called()
        self.assertFalse(runtime._run_lock.locked())

    def test_legacy_import_and_new_client_share_live_state(self):
        import server
        self.assertIs(server, runtime)
        with mock.patch.object(server, '_active', {'task_id': 'shared-state'}):
            with mock.patch.object(runtime, '_snapshot', side_effect=lambda: dict(runtime._active)):
                self.assertEqual(self.client.status()['task_id'], 'shared-state')
                body, code = self.request('/status')
                self.assertEqual(code, 200)
                self.assertEqual(body['task_id'], 'shared-state')

    def test_invalid_run_matches_http_without_launching(self):
        expected = self.client.run({})
        actual = self.request('/cerebellum/run', {})
        self.assertEqual(actual, expected)
        self.assertEqual(actual[1], 400)
        self.launch.assert_not_called()
        self.preflight.assert_not_called()

    def test_valid_run_uses_same_admission_and_startup_acknowledgement(self):
        expected = self.client.run(self.run_request())
        self.assertEqual(expected[1], 202)
        self.assertTrue(expected[0]['started'])
        first_call = self.launch.call_args
        self.release_fake_run()
        actual = self.request('/run', self.run_request())
        self.assertEqual(actual, expected)
        self.assertEqual(self.launch.call_args, first_call)
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.preflight.call_count, 2)

    def test_fast_accept_returns_status_url_for_sdk_and_http_routes(self):
        # Production defaults to fast acknowledgement; the blocking-startup
        # tests above must not hide exceptions after the worker is launched.
        with mock.patch.object(runtime, 'RUN_FAST_ACCEPT', True):
            for route in (None, '/run', '/cerebellum/run', '/api/v1/runs'):
                with self.subTest(route=route or 'ClientRuntime.run'):
                    self.release_fake_run()
                    self.launch.reset_mock()
                    body, code = (self.client.run(self.run_request()) if route is None
                                  else self.request(route, self.run_request()))
                    self.assertEqual(code, 202, body)
                    self.assertTrue(body['ok'])
                    self.assertTrue(body['accepted'])
                    self.assertIsNone(body['started'])
                    self.assertEqual(body['startup_state'], 'starting')
                    self.assertEqual(body['task_id'], 'split-task')
                    self.assertEqual(body['status_url'], '/api/v1/runs/split-task')
                    self.launch.assert_called_once()
                    # An accepted request keeps ownership until its worker ends.
                    busy, busy_code = self.request('/run', self.run_request())
                    self.assertEqual(busy_code, 409, busy)
                    self.launch.assert_called_once()
                    self.release_fake_run()

    def test_run_receipt_reports_the_cycles_handed_to_the_worker(self):
        # Fast accept and bounded startup must report the same resolved budget,
        # and it must be the one actually passed to the worker.
        for fast in (False, True):
            with self.subTest(fast=fast), mock.patch.object(
                    runtime, 'RUN_FAST_ACCEPT', fast):
                self.release_fake_run()
                self.launch.reset_mock()
                body, code = self.request(
                    '/run', {**self.run_request(), 'cycles': 2})
                self.assertEqual(code, 202, body)
                self.assertEqual(body['cycles'], 2)
                self.assertEqual(self.launch.call_args.kwargs['cycles'], 2)
        self.release_fake_run()

    def test_run_receipt_marks_human_watcher_backend_as_not_applicable(self):
        self.release_fake_run()
        body, code = self.request('/run', {
            **self.run_request(), 'run_mode': 'joint',
            'watcher_scheme': 'human', 'cycles': 2})
        self.assertEqual(code, 202, body)
        # Legacy field keeps its historical value ...
        self.assertEqual(body['watcher_backend'], 'kimi')
        # ... while the additive fact says no model backend applies.
        self.assertIsNone(body['watcher_backend_effective'])
        self.release_fake_run()

    def test_auto_home_blocks_start_until_hardware_rpc_finishes(self):
        entered = threading.Event()
        finish = threading.Event()
        cleared = threading.Event()

        def home(*args, **kwargs):
            entered.set()
            finish.wait(3)
            return {"ok": False, "error": "simulated return home failure"}

        def refresh():
            if runtime._home_operation is None:
                cleared.set()

        with mock.patch.object(runtime, "_motion_return_home", side_effect=home), \
             mock.patch.object(runtime, "_request_control_refresh", side_effect=refresh), \
             mock.patch.object(runtime, "_recording_start", return_value={}) as record:
            self.assertTrue(runtime._auto_home_internal("previous-run"))
            try:
                self.assertTrue(entered.wait(1))
                reply, code = self.request("/run", self.run_request())
                self.assertEqual(code, 409, reply)
                self.assertIn("回零中", reply["error"])
                self.assertTrue(runtime._snapshot()["zeroing"]["active"])
                record.assert_not_called()
                self.launch.assert_not_called()
            finally:
                finish.set()
                self.assertTrue(cleared.wait(1))
            self.assertEqual(self.request("/run", self.run_request())[1], 202)
            record.assert_called_once()

    def test_busy_gateway_does_not_create_a_phantom_run_or_recording(self):
        from execution.gateway import ControlError
        service = mock.Mock()
        service.worker_environment.return_value = {"CEREBELLUM_COMMAND_OWNER": "test-owner"}
        service.reserve_worker.side_effect = ControlError("control_busy")
        with mock.patch.object(runtime, "_command_service", service), \
             mock.patch.object(runtime, "_recording_start") as record:
            reply, code = self.request("/run", self.run_request())
            self.assertEqual(code, 409, reply)
            self.assertEqual(reply["code"], "control_busy")
            record.assert_not_called()
            self.launch.assert_not_called()
            self.assertFalse(runtime._run_lock.locked())

    def test_stop_during_blocked_preflight_cancels_exactly_that_admission(self):
        entered = threading.Event()
        release = threading.Event()
        stopped = threading.Event()

        def preflight():
            entered.set()
            self.assertTrue(release.wait(2), "test did not release preflight")

        def safe_stop(*args, **kwargs):
            stopped.set()
            return {"ok": True}

        result = {}

        def submit():
            result["reply"] = self.request("/run", self.run_request())

        with mock.patch.object(runtime, "_preflight_robot_state", side_effect=preflight), \
                mock.patch.object(runtime, "_motion_safe_stop", side_effect=safe_stop):
            thread = threading.Thread(target=submit, daemon=True)
            thread.start()
            self.assertTrue(entered.wait(1), "preflight was not entered")
            stop_payload, stop_code = self.request(
                "/stop", {"reason": "race during preflight"})
            self.assertEqual(stop_code, 200, stop_payload)
            release.set()
            thread.join(3)
            self.assertTrue(stopped.wait(1))
        self.assertFalse(thread.is_alive())
        reply, code = result["reply"]
        self.assertEqual(code, 409, reply)
        self.assertEqual(reply["code"], "admission_cancelled")
        self.launch.assert_not_called()
        self.assertFalse(runtime._run_lock.locked())
        with runtime._state_lock:
            self.assertIsNone(runtime._active.get("task_id"))

        # The rejected attempt must not poison the next explicit launch.
        reply, code = self.request("/run", self.run_request())
        self.assertEqual(code, 202, reply)
        self.launch.assert_called_once()
        self.release_fake_run()

    def test_manual_stop_during_preflight_never_starts_teleop(self):
        entered = threading.Event()
        release = threading.Event()

        def preflight():
            entered.set()
            self.assertTrue(release.wait(2))

        profile = {"kind": "simulation", "teleop_available": True,
                   "recording_available": True, "joint_zero_available": False}
        request = {**self.run_request(), "run_mode": "watcher",
                   "execution_scheme": "manual"}
        with mock.patch.object(runtime, "SYSTEM0_BY_ID", {"fake": profile}), \
                mock.patch.object(runtime, "_preflight_robot_state",
                                  side_effect=preflight), \
                mock.patch.object(runtime, "_teleop_start") as teleop_start:
            thread = threading.Thread(
                target=lambda: self.request("/run", request), daemon=True)
            thread.start()
            self.assertTrue(entered.wait(1))
            reply, code = self.request("/stop", {"reason": "manual preflight"})
            self.assertEqual(code, 200, reply)
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        teleop_start.assert_not_called()
        self.launch.assert_not_called()
        self.assertFalse(runtime._run_lock.locked())

    def test_manual_stop_during_teleop_start_tears_down_session(self):
        entered = threading.Event()
        release = threading.Event()
        active = {"value": False}

        def teleop_start(task_id):
            active["value"] = True
            entered.set()
            self.assertTrue(release.wait(2))

        def teleop_stop(reason, task_id=None):
            self.assertEqual(task_id, "split-task")
            active["value"] = False
            return True

        profile = {"kind": "simulation", "teleop_available": True,
                   "recording_available": True, "joint_zero_available": False}
        request = {**self.run_request(), "run_mode": "watcher",
                   "execution_scheme": "manual"}
        with mock.patch.object(runtime, "SYSTEM0_BY_ID", {"fake": profile}), \
                mock.patch.object(runtime, "_preflight_robot_state",
                                  return_value=None), \
                mock.patch.object(runtime, "_teleop_start",
                                  side_effect=teleop_start), \
                mock.patch.object(runtime, "_teleop_stop",
                                  side_effect=teleop_stop) as stop_mock:
            result = {}
            thread = threading.Thread(
                target=lambda: result.update(
                    reply=self.request("/run", request)), daemon=True)
            thread.start()
            self.assertTrue(entered.wait(1))
            reply, code = self.request("/stop", {"reason": "manual start race"})
            self.assertEqual(code, 200, reply)
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(active["value"])
        stop_mock.assert_called_once()
        run_reply, run_code = result["reply"]
        self.assertEqual(run_code, 409, run_reply)
        self.assertEqual(run_reply["code"], "admission_cancelled")
        self.launch.assert_not_called()
        self.assertFalse(runtime._run_lock.locked())

    def test_direct_action_slot_blocks_normal_run(self):
        from domains import action_ops
        active = dict(runtime._active)
        active["task_id"] = None
        active["instruction"] = None
        with mock.patch.object(runtime, "_active", active):
            with action_ops._direct_motion_slot():
                reply, code = self.request("/run", self.run_request())
        self.assertEqual(code, 409, reply)
        self.assertIn("busy", reply["error"])
        self.launch.assert_not_called()
        self.assertFalse(runtime._run_lock.locked())

    def test_stop_before_admission_does_not_cancel_next_launch(self):
        with mock.patch.object(runtime, "_motion_safe_stop",
                               return_value={"ok": True}):
            reply, code = self.request("/stop", {"reason": "idle stop"})
        self.assertEqual(code, 200, reply)
        reply, code = self.request("/run", self.run_request())
        self.assertEqual(code, 202, reply)
        self.launch.assert_called_once()
        self.release_fake_run()

    def test_late_terminate_cannot_stop_newer_task(self):
        with mock.patch.object(runtime, "_active", {"task_id": "newer-run"}), \
             mock.patch.object(runtime, "_stop_payload") as stop:
            reply, code = self.request("/terminate", {"task_id": "older-run"})
            self.assertEqual(code, 409, reply)
            self.assertFalse(reply["ok"])
            stop.assert_not_called()

    def test_sdk_run_is_busy_to_http_and_does_not_launch_twice(self):
        self.assertEqual(self.client.run(self.run_request())[1], 202)
        body, code = self.request('/run', self.run_request())
        self.assertEqual(code, 409)
        self.assertIn('busy', body['error'])
        self.launch.assert_called_once()

    def test_sdk_run_is_busy_to_main_versioned_api(self):
        self.assertEqual(self.client.run(self.run_request())[1], 202)
        body, code = self.request('/api/v1/runs', self.run_request())
        self.assertEqual(code, 409)
        self.assertIn('busy', body['error'])
        self.launch.assert_called_once()

    def test_startup_failure_is_reported_consistently(self):
        self.startup.update(started=False, error='fake model unavailable')
        expected = self.client.run(self.run_request())
        self.assertEqual(expected[1], 200)
        self.assertFalse(expected[0]['started'])
        self.release_fake_run()
        self.assertEqual(self.request('/run', self.run_request()), expected)

    def test_failed_preflight_releases_run_lock_for_retry(self):
        self.preflight.side_effect = RuntimeError('fake state unavailable')
        body, code = self.client.run(self.run_request())
        self.assertEqual(code, 503)
        self.assertFalse(runtime._run_lock.locked())
        self.launch.assert_not_called()
        self.preflight.side_effect = None
        self.assertEqual(self.client.run(self.run_request())[1], 202)

    def test_failed_launch_releases_run_lock(self):
        self.launch.side_effect = RuntimeError('fake worker failed')
        body, code = self.client.run(self.run_request())
        self.assertEqual(code, 500)
        self.assertFalse(runtime._run_lock.locked())

    def test_actor_policy_guard_is_not_bypassed_by_sdk(self):
        error = runtime.control_plane.ControlPlaneError('locked', code='locked')
        with mock.patch.object(runtime, '_control_guarded', side_effect=error):
            with self.assertRaises(runtime.control_plane.ControlPlaneError):
                self.client.run(self.run_request())
            body, code = self.request('/run', self.run_request())
            self.assertEqual(code, error.status)
            self.assertEqual(body, error.payload())
        self.launch.assert_not_called()

    def test_api_only_server_returns_json_404_without_web_build(self):
        body, code = self.request('/')
        self.assertEqual(code, 404)
        self.assertIn('error', body)
        self.assertEqual(self.request('/healthz')[1], 200)

    def test_restarting_http_transport_preserves_runtime(self):
        self.assertEqual(self.client.run(self.run_request())[1], 202)
        self.stop_http()
        self.http = create_server('127.0.0.1', 0)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.assertEqual(self.request('/run', self.run_request())[1], 409)
        self.launch.assert_called_once()

    def test_main_launch_parameters_survive_sdk_and_http_admission(self):
        for route in (None, '/run', '/api/v1/runs'):
            with self.subTest(route=route):
                req = {**self.run_request(), 'judge_initial_frame': 'task',
                       'vla_timeout_s': 42.0}
                body, status = (self.client.run(req) if route is None
                                else self.request(route, req))
                self.assertEqual(status, 202, body)
                self.assertEqual(self.launch.call_args.kwargs['judge_initial_frame'], 'task')
                self.assertEqual(self.launch.call_args.kwargs['vla_timeout_s'], 42.0)
                self.release_fake_run()

    def test_system_monitor_routes_use_shared_runtime(self):
        monitor = mock.Mock()
        monitor.now_payload.return_value = {'ok': True, 'latest': {'task_id': 'sample'}}
        with mock.patch.object(runtime, '_sysmon', monitor):
            body, status = self.request('/system/monitor/now')
            self.assertEqual(status, 200)
            self.assertEqual(body['latest']['task_id'], 'sample')
            monitor.now_payload.assert_called_once()


class ImportBoundaryTests(unittest.TestCase):
    def test_serve_starts_and_stops_main_system_monitor(self):
        from client import http_api
        import host_psi

        monitor, transport, stream = mock.Mock(), mock.Mock(), mock.Mock()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(http_api, 'create_server', return_value=transport))
            # This unit test only exercises the monitor/transport lifecycle.  The
            # production data plane owns real observation/command IPC threads;
            # starting it here (with all Thread objects mocked) leaves a server
            # whose shutdown waits forever for a serve_forever that never ran.
            stack.enter_context(mock.patch.object(runtime, '_start_data_plane'))
            # The resident look stream also owns long-lived IPC/WHEP state and
            # may probe the real RAP endpoint; this boundary test stays offline.
            stack.enter_context(mock.patch.object(
                runtime, '_start_resident_look',
                return_value={'ok': False, 'error': 'offline test'}))
            stack.enter_context(mock.patch.object(host_psi, 'start_sampler'))
            stack.enter_context(mock.patch.object(runtime.threading, 'Thread'))
            stack.enter_context(mock.patch.object(runtime, '_plugins_registry'))
            stack.enter_context(mock.patch.object(runtime, 'sweep_stale_running_runs'))
            stack.enter_context(mock.patch.object(runtime.logging_setup, 'setup_platform_logging'))
            stack.enter_context(mock.patch.object(runtime.recordings,
                                                 'sweep_interrupted_recordings', return_value={'requeued': [], 'interrupted': []}))
            for name in ('_install_diagnostic_handlers', '_start_adapter_discovery_retry',
                         '_start_takeover_button_listener'):
                stack.enter_context(mock.patch.object(runtime, name))
            start_observations = stack.enter_context(
                mock.patch.object(runtime, '_start_observation_stream'))
            stack.enter_context(mock.patch.object(runtime, '_sysmon', monitor))
            stack.enter_context(mock.patch.object(runtime, '_sysmon_instance', return_value=monitor))
            stack.enter_context(mock.patch.object(runtime, '_observation_stream', return_value=stream))
            http_api.main()
        monitor.start.assert_called_once()
        monitor.stop.assert_called_once()
        transport.serve_forever.assert_called_once()
        transport.server_close.assert_called_once()
        stream.stop.assert_called_once()
        start_observations.assert_not_called()

    def test_python_client_import_does_not_load_http_transport(self):
        code = """
import sys
from unittest.mock import patch
with patch('grpc.insecure_channel', side_effect=RuntimeError('offline test')):
    from client import ClientRuntime
assert 'client.http_api' not in sys.modules
from client import runtime
assert sys.modules['server'] is runtime
assert 'client.http_api' not in sys.modules
assert 'rclpy' not in sys.modules
assert callable(ClientRuntime().run)
"""
        env = dict(os.environ)
        env['PYTHONPATH'] = str(ROOT) + os.pathsep + env.get('PYTHONPATH', '')
        result = subprocess.run([sys.executable, '-B', '-c', code], env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_help_requires_no_robot_or_web_dependencies(self):
        result = subprocess.run([sys.executable, '-S', '-m', 'client', '--help'],
                                cwd=ROOT, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('serve', result.stdout)


if __name__ == '__main__':
    unittest.main()
