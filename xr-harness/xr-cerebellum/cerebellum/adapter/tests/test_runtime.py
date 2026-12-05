import ast
import base64
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'adapter'), str(ROOT / 'platform'), str(ROOT / 'deploy'), str(ROOT)]
from xr_system0.runtime import AdapterRuntime
from xr_system0.media import MediaRuntime
from xr_system0.observation_media import observation_types
from data_sources.system0_registry import validate_descriptor
from google.protobuf.json_format import MessageToDict
from xr_system0.diagnostics import teleop_snapshot


class ContractTests(unittest.TestCase):
    def test_describe_exports_validated_capabilities_and_status_is_optional(self):
        manifest = json.loads((ROOT / 'adapter/config/manaenv.system0.json').read_text())
        runtime = AdapterRuntime(manifest, {'teleop_diagnostics': False})
        try:
            described = MessageToDict(runtime.describe(None, None))
            validate_descriptor(described, manifest['id'])
            capabilities = {c['id'] for c in described['capability_manifest']['capabilities']}
            self.assertIn('simulation.reset', capabilities)
            self.assertNotIn('teleop.master_arm', capabilities)
            self.assertFalse(MessageToDict(runtime.status(None, None))['teleop_diagnostics']['available'])
        finally:
            runtime.close()

    def test_diagnostics_distinguish_live_complete_and_abandoned_files(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(teleop_snapshot(directory)['recording'])
            path = Path(directory) / 'test-teleopdiag.jsonl'
            path.write_text(json.dumps({'t': 1234, 'c': 'arm.left.pose'}) + '\n')
            live = teleop_snapshot(directory)
            self.assertTrue(live['recording'])
            self.assertEqual(live['latest_t_ms'], 1234)
            os.utime(path, (1, 1))
            self.assertFalse(teleop_snapshot(directory)['recording'])
            with path.open('a') as handle:
                handle.write(json.dumps({'type': 'summary', 'samples': 1}) + '\n')
            finished = teleop_snapshot(directory)
            self.assertFalse(finished['recording'])
            self.assertEqual(finished['summary']['samples'], 1)

    def test_every_packaged_manifest_matches_implemented_protocol(self):
        methods = set(re.findall(r'\brpc\s+(\w+)\(', (ROOT / 'motion/motion.proto').read_text()))
        for path in [ROOT / 'motion/system0.json', *list((ROOT / 'adapter/config').glob('*.system0.json'))]:
            value = json.loads(path.read_text())
            with self.subTest(path=path.name):
                validate_descriptor(value, value['id'])
                self.assertFalse(set(value['interfaces']) - methods)

    def test_contradictory_action_and_optional_method_families_rejected(self):
        manifest = json.loads((ROOT / 'motion/system0.json').read_text())
        for change in ({'layout':'joint_angles'}, {'gripper_range':[-1,1]}):
            candidate = {**manifest, 'action':{**manifest['action'], **change}}
            with self.assertRaises(ValueError): validate_descriptor(candidate, candidate['id'])
        for method in ['ReturnHome', 'StopRecord', 'CancelHandEyeCalibration']:
            candidate = {**manifest, 'interfaces':[m for m in manifest['interfaces'] if m != method]}
            with self.assertRaises(ValueError): validate_descriptor(candidate, candidate['id'])
        self.assertNotIn('SetReplayFollow', manifest['interfaces'])

    def test_wire_schema_exactly_matches_canonical_proto(self):
        module = ast.parse((ROOT / 'motion/motion_pb2.py').read_text())
        serialized = next(ast.literal_eval(n.args[0]) for n in ast.walk(module) if isinstance(n,ast.Call)
                          and isinstance(n.func,ast.Attribute) and n.func.attr == 'AddSerializedFile')
        self.assertEqual(base64.b64decode((ROOT / 'adapter/xr_system0/motion_descriptor.b64').read_text()), serialized)
        request, response = observation_types()
        self.assertEqual(request(rgb_only=True).SerializeToString(), b'\x08\x01')
        obs = response(); obs.camera_front.data = b'jpeg'; obs.error = 'test'
        decoded = response.FromString(obs.SerializeToString())
        self.assertEqual(decoded.camera_front.data, b'jpeg')

    def test_no_config_does_not_advertise_input_hardware(self):
        runtime = AdapterRuntime({'inputs':{'available':True}})
        self.assertFalse(runtime.manifest['inputs']['available'])
        runtime.close()

    def test_media_misconfiguration_does_not_remove_control_descriptor(self):
        with mock.patch.dict(os.environ, {'SYSTEM0_PUBLIC_HOST':'invalid/host'}):
            runtime = AdapterRuntime({'id':'test','interfaces':['SafeStop'],'cameras':[]}, {'media':{'sources':{}}})
        self.assertEqual(runtime.manifest['interfaces'], ['SafeStop'])
        self.assertIsNotNone(runtime.media_error)
        self.assertEqual(runtime.manifest['media']['protocol'], 'none')
        runtime.close()

    def test_custom_paths_are_owned_by_adapter_and_sources_stay_private(self):
        manifest = {'cameras':[{'id':'camera_front','stream_path':'robot/roof'}]}
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ,
                {'SYSTEM0_PUBLIC_HOST':'robot.example','SYSTEM0_DATA_DIR':directory}):
            runtime = MediaRuntime(manifest, {'sources':{'robot/roof':'rtsp://127.0.0.1:9554/camera'}})
            config = runtime.mediamtx_config()
        self.assertEqual(set(config['paths']), {'robot/roof'})
        self.assertEqual(manifest['media']['stream_base'], 'https://robot.example:5009')
        self.assertNotIn('9554', json.dumps(manifest))

    def test_crashed_media_worker_is_supervised_and_stopped_without_motion_restart(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ,
                {'SYSTEM0_PUBLIC_HOST':'127.0.0.1','SYSTEM0_DATA_DIR':directory}):
            script = Path(directory)/'fake-media'
            script.write_text('#!/bin/sh\nexec sleep 30\n'); script.chmod(0o755)
            with mock.patch.dict(os.environ, {'SYSTEM0_MEDIAMTX_BIN':str(script)}), mock.patch('container_init.ensure_tls'):
                runtime = MediaRuntime({'cameras':[{'stream_path':'arbitrary/front'}]}, {'sources':{}})
                runtime.start()
                try:
                    deadline=time.monotonic()+3
                    while runtime.process is None and time.monotonic()<deadline: time.sleep(.01)
                    first=runtime.process
                    self.assertIsNotNone(first)
                    first.kill()
                    deadline=time.monotonic()+3
                    while (runtime.process is None or runtime.process is first) and time.monotonic()<deadline: time.sleep(.01)
                    second=runtime.process
                    self.assertIsNotNone(second)
                    self.assertIsNot(first,second)
                    self.assertGreaterEqual(runtime.restarts,1)
                finally: runtime.close()
                self.assertFalse(runtime.thread.is_alive())
                self.assertIsNotNone(second.poll())
