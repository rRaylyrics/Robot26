import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config_template import TARGETS, initialize_default_config, seed_template


class ConfigTemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / 'data'
        self.template = self.data.parent / 'template.json'
        self.template.write_text(json.dumps({
            'kind': 'xr-cerebellum-config-template',
            'schema_version': 1,
            'files': {
                'system0-connections.json': {
                    'schema_version': 1,
                    'connections': [
                        {'id': 'example-desktop', 'motion_addr': '192.0.2.10:50055'},
                        {'id': 'example-sim', 'motion_addr': '127.0.0.1:50057'},
                    ],
                },
                'system0.json': {'system0': 'example-sim', 'scene_by_system0': {}},
                'vla_backends.json': {
                    'version': 2,
                    'default': 'example-vla',
                    'backends': [{
                        'id': 'example-vla',
                        'label': 'Example VLA',
                        'uri': 'wss://vla.example.com/infer',
                        'transport': 'harrix-msgpack',
                        'preset': 'wallx-dual-arm',
                        'system0_ids': ['example-sim', 'example-desktop'],
                    }],
                },
                'cerebellum_settings.json': {'vla_backend': 'example-vla'},
            },
        }), encoding='utf-8')

    def seed(self, **kwargs):
        return seed_template(self.template, data_dir=self.data, environ=kwargs)

    def test_empty_volume_gets_both_backends_and_compatible_vla(self):
        self.assertEqual(set(self.seed()), set(TARGETS))
        read = lambda name: json.loads((self.data / name).read_text())
        connections = read('system0-connections.json')['connections']
        self.assertEqual({x['id'] for x in connections}, {'example-sim', 'example-desktop'})
        self.assertEqual(read('system0.json')['system0'], 'example-sim')
        self.assertEqual(read('system0.json')['scene_by_system0'], {})
        vla = read('vla_backends.json')['backends'][0]
        self.assertEqual(vla['id'], read('cerebellum_settings.json')['vla_backend'])
        self.assertTrue({'example-sim', 'example-desktop'} <= set(vla['system0_ids']))
        self.assertEqual(vla['preset'], 'wallx-dual-arm')

    def test_rap_address_is_seeded_once(self):
        self.seed(CEREBELLUM_MOTION_ADDR="robot.test:50055")
        path = self.data / "system0-connections.json"
        first = path.read_bytes()
        connections = {row["id"]: row["motion_addr"] for row in json.loads(first)["connections"]}
        self.assertEqual(connections["example-sim"], "robot.test:50055")
        self.assertEqual(connections["example-desktop"], "192.0.2.10:50055")
        self.seed(CEREBELLUM_MOTION_ADDR="another.test:50055")
        self.assertEqual(path.read_bytes(), first)

    def test_restart_preserves_user_edits_and_does_not_reinsert_deleted_vla(self):
        self.seed()
        (self.data / 'vla_backends.json').write_text('{"version":2,"default":"","backends":[]}')
        (self.data / 'system0.json').write_text('{"system0":"example-desktop"}')
        before = {name: (self.data / name).read_bytes() for name in TARGETS}
        self.assertEqual(self.seed(), [])
        self.assertEqual(before, {name: (self.data / name).read_bytes() for name in TARGETS})

    def test_existing_custom_registries_do_not_get_incompatible_defaults(self):
        self.data.mkdir()
        (self.data / 'system0-connections.json').write_text(json.dumps({
            'schema_version': 1, 'connections': [{'id': 'another-robot', 'motion_addr': 'localhost:50054'}]}))
        (self.data / 'vla_backends.json').write_text('{"version":2,"default":"","backends":[]}')
        self.assertEqual(self.seed(), [])
        self.assertFalse((self.data / 'system0.json').exists())
        self.assertFalse((self.data / 'cerebellum_settings.json').exists())

    def test_partial_first_boot_can_finish_without_replacing_existing_file(self):
        self.seed()
        first = (self.data / 'system0-connections.json').read_bytes()
        (self.data / 'cerebellum_settings.json').unlink()
        self.assertEqual(self.seed(), ['cerebellum_settings.json'])
        self.assertEqual((self.data / 'system0-connections.json').read_bytes(), first)

    def test_explicit_paths_are_used(self):
        custom = {variable: str(Path(self.tmp.name) / 'custom' / name) for name, variable in TARGETS.items()}
        self.assertEqual(set(self.seed(**custom)), set(TARGETS))
        for name, variable in TARGETS.items():
            self.assertTrue(Path(custom[variable]).is_file())
            self.assertFalse((self.data / name).exists())

    def test_invalid_template_writes_nothing(self):
        source = json.loads(self.template.read_text())
        source['files']['system0.json']['system0'] = 'unknown'
        path = Path(self.tmp.name) / 'invalid.json'
        path.write_text(json.dumps(source))
        with self.assertRaisesRegex(ValueError, 'Default System0'):
            seed_template(path, data_dir=self.data, environ={})
        self.assertFalse(self.data.exists())

    def test_unexpected_filename_rejected_before_writes(self):
        source = json.loads(self.template.read_text())
        source['files']['../outside.json'] = {}
        path = Path(self.tmp.name) / 'invalid.json'
        path.write_text(json.dumps(source))
        with self.assertRaises(ValueError):
            seed_template(path, data_dir=self.data, environ={})
        self.assertFalse(self.data.exists())

    def test_broken_symlink_is_not_replaced(self):
        self.data.mkdir()
        path = self.data / 'system0.json'
        path.symlink_to('missing.json')
        self.seed()
        self.assertTrue(path.is_symlink())
        self.assertFalse(path.exists())

    def test_disabled_template_does_not_touch_disk(self):
        with mock.patch.dict(os.environ, {'CEREBELLUM_CONFIG_TEMPLATE': ''}), \
                mock.patch('config_template.seed_template') as seed:
            self.assertEqual(initialize_default_config(), [])
            seed.assert_not_called()


if __name__ == '__main__':
    unittest.main()
