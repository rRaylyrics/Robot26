"""Deployment boundaries: source layout, dirty sources, occupied ports and PID ownership."""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('xr_harness_stack', Path(__file__).with_name('stack.py'))
stack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stack)


class DeploymentBoundaries(unittest.TestCase):
    def test_folding_site_resolves_local_sources_and_uses_one_execution_path(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory) / 'site.json'
            args = ['configure-ex001', '--config', str(site), '--model-url',
                    'https://model.example/v1', '--model-id', 'vision']
            stack.main(args)
            config = stack.read(site)
            env, specs = stack.core_spec(config, site)
            self.assertEqual(env['XR_EX001_CLIENT_URL'], 'http://127.0.0.1:8765')
            self.assertEqual(config['harness']['profile'], 'robot26-folding')
            self.assertFalse(config['harness']['fastFly'])
            self.assertFalse(config['rap']['address'])
            self.assertFalse(config['platform']['vlaRegistry'])
            self.assertIn('image', config['harness']['model']['input'])
            self.assertEqual([cwd for _, _, cwd in specs],
                             [stack.ROOT / 'xr-cerebellum', stack.ROOT / 'xr-brain'])
            with self.assertRaisesRegex(ValueError, 'already exists'):
                stack.main(args)
    def test_reuse_rejects_incomplete_harness_before_changing_install_receipts(self):
        for missing in ('native', 'web'):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                harness, platform = root / 'harness', root / 'platform'
                for artifact in (harness / 'apps/cli/lib/bin.js', harness / 'apps/web/dist/index.html',
                                 platform / 'web/dist/index.html'):
                    artifact.parent.mkdir(parents=True, exist_ok=True)
                    artifact.write_text('built')
                if missing == 'web':
                    (harness / 'apps/web/dist/index.html').unlink()
                state = root / 'state'
                state.mkdir()
                receipt = state / 'built-sources.json'
                receipt.write_text('previous receipt')
                profile = state / 'harness/profiles/xr/cordis.patch.yml'
                profile.parent.mkdir(parents=True)
                profile.write_text('previous profile')
                config = {'dataRoot': str(state), 'platform': {'port': 5006},
                          'harness': {'port': 5008, 'mailPort': 5030}}
                with patch.object(stack, 'verify', return_value={}), \
                     patch.object(stack, 'environment', return_value={'XR_API_KEY': 'test'}), \
                     patch.object(stack, 'sources', return_value={'xr-brain': harness, 'xr-cerebellum': platform}), \
                     patch.object(stack, 'check_port'), patch.object(stack, 'run') as run, \
                     patch.object(stack, 'check_harness_runtime', side_effect=ValueError('missing native payload')) as native:
                    expected = 'missing native payload' if missing == 'native' else 'missing build artifact'
                    with self.assertRaisesRegex(ValueError, expected):
                        stack.prepare_core(config, root / 'site.json', reuse=True)
                    self.assertEqual(native.call_count, int(missing == 'native'))
                    run.assert_not_called()
                self.assertEqual(receipt.read_text(), 'previous receipt')
                self.assertEqual(profile.read_text(), 'previous profile')

    @unittest.skipUnless(os.name != 'nt' and shutil.which('node'), 'Requires the POSIX flock backend')
    def test_native_probe_exercises_lazy_binding_instead_of_only_importing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            consumer = root / 'packages/session/session-persistence-jsonl'
            addon = consumer / 'node_modules/@deepseek-ai/node-addon-system'
            addon.mkdir(parents=True)
            (consumer / 'package.json').write_text('{}')
            (addon / 'package.json').write_text(json.dumps({'exports': {'./flock': './flock.cjs'}}))
            binding = addon / 'flock.cjs'
            binding.write_text("exports.tryLockExclusive = async () => require('./bin/system.node').lock();\n")
            imported = subprocess.run(['node', '-e', 'require(process.argv[1])', str(binding)],
                                      capture_output=True, text=True)
            self.assertEqual(imported.returncode, 0, imported.stderr)
            with self.assertRaisesRegex(ValueError, 'system.node') as failure:
                stack.check_harness_runtime(root)
            self.assertIn('build:native-system', str(failure.exception))

    def test_manifest_hashes_shipped_wheel_files_not_colocated_source_tests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'rap/tests').mkdir(parents=True)
            (root / 'rap/tests/test_runtime.py').write_text('source-only test')
            wheel = root / 'rap_runtime.whl'
            with zipfile.ZipFile(wheel, 'w') as archive:
                archive.writestr('rap/server.py', 'runtime code')
                archive.writestr('rap/adapters/robodojo/README.md', 'shipped documentation')
                archive.writestr('rap_runtime.dist-info/METADATA', 'package metadata')
            manifest = stack.rap_wheel_manifest(wheel, 'fixed-revision')
            self.assertEqual(manifest['revision'], 'fixed-revision')
            self.assertEqual(set(manifest['files']), {'server.py', 'adapters/robodojo/README.md'})
            self.assertEqual(manifest['files']['server.py'], hashlib.sha256(b'runtime code').hexdigest())
            with zipfile.ZipFile(wheel, 'w') as archive:
                archive.writestr('other_package/server.py', 'wrong package')
            with self.assertRaisesRegex(ValueError, 'no RAP package files'):
                stack.rap_wheel_manifest(wheel, 'fixed-revision')

    def test_harness_waits_for_healthy_platform_and_tool_catalog(self):
        config = {'platform': {'host': '127.0.0.1', 'port': 5006}}
        for responses in ([{'ok': False}], [{'ok': True}, {'error': {'message': 'not ready'}}],
                          [{'ok': True}, OSError('connection refused')]):
            with self.subTest(responses=responses), patch.object(stack, 'request', side_effect=responses):
                self.assertFalse(stack.harness_dependency_ready(config))
        with patch.object(stack, 'request', side_effect=[{'ok': True}, {'result': {'tools': []}}]) as request:
            self.assertTrue(stack.harness_dependency_ready(config))
            self.assertEqual(request.call_args.args[0], 'http://127.0.0.1:5006/mcp')
            self.assertEqual(request.call_args.args[1]['method'], 'tools/list')

    def test_missing_or_unknown_vla_selection_never_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / 'vla.json'
            stack.write(registry, {'backends': [{'id': 'model-a'}, {'id': 'model-b'}]})
            config = {'platform': {'vlaRegistry': str(registry)}}
            with self.assertRaisesRegex(ValueError, 'Set platform.vlaBackend'):
                stack.vla_backend(config)
            config['platform']['vlaBackend'] = 'unconfigured-model'
            with self.assertRaisesRegex(ValueError, 'Set platform.vlaBackend'):
                stack.vla_backend(config)
            config['platform']['vlaBackend'] = 'model-b'
            self.assertEqual(stack.vla_backend(config), 'model-b')

    def test_guided_configuration_keeps_key_out_of_site_file(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory) / 'site.json'
            with patch('builtins.input', return_value=''), patch.object(stack.getpass, 'getpass', return_value='PRIVATE_TEST_KEY'):
                stack.configure(site)
            self.assertNotIn('PRIVATE_TEST_KEY', site.read_text())
            self.assertEqual(stack.read(site)['rap']['address'], '')
            self.assertEqual(stack.read(site.parent / 'secrets.json')['XR_API_KEY'], 'PRIVATE_TEST_KEY')
            if os.name != 'nt':
                self.assertEqual(site.stat().st_mode & 0o777, 0o600)
                self.assertEqual((site.parent / 'secrets.json').stat().st_mode & 0o777, 0o600)

    def test_core_without_rap_links_settings_and_mailbox(self):
        config = stack.read(stack.ROOT / 'deploy/site.example.json')
        self.assertIs(stack.validate(config), config)
        with self.assertRaisesRegex(ValueError, 'RAP address'):
            stack.validate(config, role='all')
        with patch.object(stack, 'request', return_value={}) as request:
            stack.link(config)
        self.assertEqual([call.args[0].rsplit('/cerebellum', 1)[-1] for call in request.call_args_list],
                         ['/api/v1/config', '/mcp'])

    def test_full_install_can_start_without_model_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory) / 'site.json'
            c = stack.read(stack.ROOT / 'deploy/site.example.json')
            c['harness']['model'].update(baseURL='', id='')
            c['rap'].update(address='127.0.0.1:50055', id='robodojo')
            stack.write(site, c, private=True)
            with patch.object(stack, 'check_port'), patch.object(stack, 'prepare_core') as core, \
                 patch.object(stack, 'install_rap') as rap, patch.object(stack, 'start') as start, \
                 patch.object(stack, 'doctor') as doctor:
                stack.main(['install', '--role', 'all', '--config', str(site)])
            core.assert_called_once_with(c, site.resolve(), False)
            rap.assert_called_once_with(c)
            start.assert_called_once_with(c, site.resolve())
            doctor.assert_called_once_with(c, site.resolve(), 'all')

    def test_model_override_requires_a_url_and_model_id(self):
        with self.assertRaisesRegex(ValueError, 'Provide both'):
            stack.managed_model({'harness': {'model': {'baseURL': 'https://model.example.org/v1'}}})

    def test_source_tree_tracks_current_component_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True,
                                               stderr=subprocess.DEVNULL).strip()

            git('init', '-q')
            component = root / 'xr-brain'
            component.mkdir()
            app = component / 'app.py'
            app.write_text('print("initial")\n')
            git('add', 'xr-brain')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'initial')
            with patch.object(stack, 'ROOT', root), patch.object(stack, 'COMPONENTS', ('xr-brain',)):
                initial = stack.verify()['xr-brain']['revision']
                self.assertEqual(initial, git('rev-parse', 'HEAD:xr-brain'))
                app.write_text('print("updated")\n')
                with self.assertRaisesRegex(ValueError, 'tracked component source changes'):
                    stack.verify()
                git('add', 'xr-brain')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'update')
                self.assertEqual(stack.verify()['xr-brain']['revision'], git('rev-parse', 'HEAD:xr-brain'))
                self.assertNotEqual(stack.verify()['xr-brain']['revision'], initial)
            with patch.object(stack, 'ROOT', root), patch.object(stack, 'COMPONENTS', ('rap-runtime',)):
                with self.assertRaisesRegex(ValueError, 'expected a source directory'):
                    stack.verify()

    def test_live_port_is_not_taken_over(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            with self.assertRaisesRegex(ValueError, 'occupied'):
                stack.check_port(listener.getsockname()[1])

    def test_rap_health_endpoint_follows_configured_listener(self):
        for bind, expected in (
            ('127.0.0.1:50055', ('127.0.0.1', 50055, '127.0.0.1:50055')),
            ('0.0.0.0:50055', ('127.0.0.1', 50055, '127.0.0.1:50055')),
            ('192.0.2.25:52000', ('192.0.2.25', 52000, '192.0.2.25:52000')),
            ('[2001:db8::25]:50055', ('2001:db8::25', 50055, '[2001:db8::25]:50055')),
            ('[::]:50055', ('::1', 50055, '[::1]:50055')),
        ):
            with self.subTest(bind=bind):
                self.assertEqual(stack.rap_health_endpoint(bind), expected)

    def test_rap_port_preflight_checks_the_configured_host(self):
        with patch.object(stack.socket, 'create_connection', side_effect=ConnectionRefusedError) as connect:
            stack.check_port(50055, '192.0.2.25')
        connect.assert_called_once_with(('192.0.2.25', 50055), timeout=1)

    @unittest.skipIf(os.name == 'nt', 'The standalone PID-based supervisor uses POSIX ps')
    def test_stale_pid_record_cannot_signal_another_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stack.write(root / 'supervisor.json', {'pid': os.getpid()})
            with patch.object(stack.os, 'kill') as kill:
                with self.assertRaisesRegex(ValueError, 'ownership changed'):
                    stack.stop({'dataRoot': str(root)}, root / 'site.json')
                kill.assert_not_called()

    def test_http_failure_reports_status_without_private_response_body(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b'{"error":"PRIVATE_TOKEN_IN_RESPONSE"}')
            def log_message(self, *args):
                pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with self.assertRaisesRegex(ValueError, 'HTTP 403') as failure:
                stack.request(f'http://127.0.0.1:{server.server_port}/config')
            self.assertNotIn('PRIVATE_TOKEN', str(failure.exception))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
