"""6.1 import isolation: unchanged task and robot code must remain upstream."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from rap.adapters.robodojo import isaac61


def test_planner_resolves_archive_paths_without_editing_assets(tmp_path, monkeypatch):
    native = tmp_path / 'env/planner_manager/curobo_planner.py'
    native.parent.mkdir(parents=True)
    native.write_text('''
from copy import deepcopy
class CuroboPlanner:
    def _build_robot_and_scene_cfg(self, data, height):
        return deepcopy(data), {'table_height': height}
''')
    monkeypatch.setenv('ROBODOJO_ROOT', str(tmp_path))
    isaac61.original.cache_clear()
    path = Path(isaac61.__file__).parent / 'overlay/env/planner_manager/curobo_planner.py'
    spec = importlib.util.spec_from_file_location('test_planner61', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    planner = module.CuroboPlanner()
    planner.yml_path = str(tmp_path / 'Assets/Robots/x5/curobo.yml')
    data = {'robot_cfg': {'kinematics': {'asset_root_path': '/old/Assets/Robots/x5',
                                        'urdf_path': '/old/Assets/Robots/x5/X5A.urdf'}}}
    robot, scene = planner._build_robot_and_scene_cfg(data, .74)
    assert robot['robot_cfg']['kinematics']['urdf_path'] == str(tmp_path / 'Assets/Robots/x5/X5A.urdf')
    assert data['robot_cfg']['kinematics']['urdf_path'].startswith('/old/')
    assert scene == {'table_height': .74}
    isaac61.original.cache_clear()


def test_simulator_and_cpu_media_use_separate_interpreters(tmp_path, monkeypatch):
    from rap.adapters.robodojo import transport
    root = tmp_path / 'official'
    marker = root / 'env/robot_manager/robot_manager.py'
    marker.parent.mkdir(parents=True)
    marker.touch()
    launched = []
    class Channel:
        info = {}
        def __init__(self, args, **kwargs):
            launched.append(args)
        def close(self):
            pass
    monkeypatch.setattr(transport, 'Channel', Channel)
    monkeypatch.setenv('RAP_MEDIA_PYTHON', '/cpu/python')
    worker = transport.WorkerProcess(root=root, python='/isaac/python', log_dir=tmp_path/'output')
    try:
        assert launched[0][:3] == ['/isaac/python', '-m', 'rap.adapters.robodojo.worker']
        assert [args[0] for args in launched[1:]] == ['/cpu/python', '/cpu/python']
    finally:
        worker.close()


def test_private_base_loading_does_not_replace_native_module(tmp_path, monkeypatch):
    path = tmp_path / 'env/example.py'
    path.parent.mkdir()
    path.write_text('class Base:\n    value = 7\n')
    monkeypatch.setenv('ROBODOJO_ROOT', str(tmp_path))
    isaac61.original.cache_clear()
    before = path.read_bytes()
    module = isaac61.original('env/example.py')
    class Extension(module.Base):
        value = 8
    assert module.Base.value == 7 and Extension.value == 8
    assert 'env.example' not in sys.modules
    assert path.read_bytes() == before
    isaac61.original.cache_clear()


def test_overlay_routes_only_declared_modules_and_keeps_official_files_unchanged():
    root = os.environ.get('ROBODOJO_OFFICIAL_SOURCE')
    if not root:
        pytest.skip('set ROBODOJO_OFFICIAL_SOURCE to verify fixed native source')
    manifest = json.loads((Path(isaac61.__file__).parent / 'sources.json').read_text())
    for row in manifest['overrides']:
        assert hashlib.sha256((Path(root) / row['file']).read_bytes()).hexdigest() == row['official_sha256']
    # A new interpreter prevents previous tests' fake env modules hiding routing errors.
    code = '''
import importlib.util
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from rap.adapters.robodojo.isaac61 import activate
activate()
overrides = ['env.environment.base_env', 'env.environment.task_env',
             'env.scene_manager.scene_manager', 'env.reward_manager.func_parser',
             'env.planner_manager.curobo_planner',
             'env.scene_manager.objects.rigid', 'env.scene_manager.objects.garment']
native = ['env.global_configs', 'env.scene_manager.layout_manager',
          'env.robot_manager.robot_manager', 'env.environment.isaac',
          'env.observation_manager.obs_manager', 'task.RoboDojo.task_registry']
for name in overrides:
    assert '/isaac61/overlay/' in importlib.util.find_spec(name).origin, name
for name in native:
    assert Path(importlib.util.find_spec(name).origin).is_relative_to(sys.argv[1]), name
'''
    subprocess.run([sys.executable, '-c', code, root], check=True,
                   env={**os.environ, 'PYTHONPATH': str(Path(isaac61.__file__).parents[4])})
