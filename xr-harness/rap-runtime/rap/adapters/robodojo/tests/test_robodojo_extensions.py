"""RAP extension composition and reset regressions, without Isaac imports."""
from copy import deepcopy
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from rap.adapters.robodojo.extensions import attach_extensions
from rap.adapters.robodojo.extensions.planner import PlannerExtension
from rap.adapters.robodojo.extensions.scene import ArticulationReset, SavedLayout, SceneReset


def saved_layout():
    return {'Rigid': {'egg': [dict(category_idx=0, default_pos=[1, 0, 1])]},
            'Articulation': {'egg_holder': [dict(category_idx=0, default_pos=[0, 0, 1],
                default_ori=[1, 0, 0, 0], physics={'reset_drive': True})]}}


@pytest.mark.parametrize('change,reusable', [('pose', True), ('model', False),
    ('count', False), ('physics', False), ('scale', False), ('room', False)])
def test_reuse_only_when_scene_structure_matches(change, reusable):
    previous, new = saved_layout(), saved_layout()
    obj = new['Articulation']['egg_holder'][0]
    if change == 'pose': obj.update(default_pos=[9, 1, 1], default_ori=[0, 0, 0, 1])
    if change == 'model': obj['category_idx'] = 2
    if change == 'count': new['Rigid']['egg'].append(deepcopy(new['Rigid']['egg'][0]))
    if change == 'physics': obj['physics']['reset_drive'] = False
    if change == 'scale': obj['scale'] = [2, 2, 2]
    if change == 'room': new['Room'] = {'size': 2}
    owner = SimpleNamespace(saved_layouts=[previous])
    assert SavedLayout.can_reuse_layout(owner, 0, new) is reusable
    assert previous == saved_layout()


def test_attach_reuses_handles_without_changing_official_classes(monkeypatch):
    class Official:
        def __init__(self):
            self.handle = object()
        def original(self): return 'official'
    for module, name in [('env.scene_manager.layout_manager', 'LayoutManager'),
                         ('env.scene_manager.scene_manager', 'SceneManager'),
                         ('env.planner_manager.curobo_planner', 'CuroboPlanner'),
                         ('env.scene_manager.objects.articulation', 'ArticulationObject')]:
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(**{name: Official}))
    scene, layout, planner = Official(), Official(), Official()
    untouched = Official()
    scene.layout_manager = layout
    layout.scene_manager = scene
    rm = SimpleNamespace(planner={'arm': planner}, ik_solver={'arm': planner})
    env = SimpleNamespace(scene_manager=scene, robot_manager=rm)
    original_class = dict(Official.__dict__)
    attach_extensions(env)
    assert dict(Official.__dict__) == original_class
    assert env.scene_manager is scene and env.scene_manager.handle is scene.handle
    assert env.scene_manager.layout_manager is layout
    assert env.scene_manager.layout_manager.handle is layout.handle
    assert env.scene_manager.layout_manager.scene_manager is env.scene_manager
    assert layout.scene_manager is scene
    assert rm.planner['arm'] is rm.ik_solver['arm']
    assert rm.planner['arm'].handle is planner.handle
    assert not hasattr(untouched, '_extract_trajectory')
    assert type(untouched) is Official
    assert rm.planner['arm'] is planner
    assert env.scene_manager.original() == 'official'


def test_layout_reference_restored_even_when_official_loader_fails():
    class Base:
        def load_saved_layout(self, env_idx):
            raise RuntimeError('missing asset')
    class Layout(SavedLayout, Base): pass
    owner = Layout(); original = saved_layout(); owner.saved_layouts = [original]
    with pytest.raises(RuntimeError, match='missing asset'):
        owner.load_saved_layout(0)
    assert owner.saved_layouts[0] is original and original == saved_layout()


def test_reset_initializes_articulation_once_and_zeros_velocity_after_pose():
    events = []
    class Base:
        def post_init(self): events.append('initial')
    class Scene(SceneReset, Base): pass
    scene = Scene(); scene.setup_scene = True
    scene.post_init(); scene.setup_scene = False; scene.post_init()
    class NativeArticulation:
        def apply_saved_pose(self): events.append('restore positions and drive targets')
        def get_joint_velocities(self): return np.array([1., -2.])
        def set_joint_velocities(self, v): events.append(v.tolist())
    class Articulation(ArticulationReset, NativeArticulation): pass
    Articulation().apply_saved_pose()
    assert events == ['initial', 'restore positions and drive targets', [0., 0.]]


@pytest.mark.parametrize('device', ['cpu', 'cuda'])
def test_retained_objects_receive_new_seed_pose_before_apply(device):
    cfg = dict(inst_name='obj_0_1', default_pos=[2, 3, 1], default_ori=[1, 0, 0, 0])
    class Base:
        def reload_env_scene(self, env_id, object_types=None):
            self.config = {f'env{env_id}': {kind: {'obj': [cfg]} for kind in ['Rigid', 'Articulation']}}
    class Scene(SceneReset, Base): pass
    scene = Scene(); scene.device = SimpleNamespace(type=device)
    articulation, rigid = SimpleNamespace(), SimpleNamespace()
    scene._articulation_objects = [{'obj_0_1': articulation}]
    scene._rigid_and_dynamic_objects = [{'obj_0_1': rigid}]
    scene.reload_env_scene(0)
    assert articulation.default_pos == cfg['default_pos']
    assert articulation.instance_config == cfg and articulation.instance_config is not cfg
    assert hasattr(rigid, 'default_pos') == (device == 'cuda')


def test_planner_keeps_native_path_and_adds_joint_order_and_timestep():
    positions = np.array([[0, 1], [2, 3]])
    class Base:
        def plan_path(self, *args, **kw): return {'status': self.status, 'position': positions}
    class Planner(PlannerExtension, Base): pass
    p = Planner(); p.active_joints_name = ['b', 'a']; p.dt = .004; p.status = 'Success'
    result = p.plan_path([], [], [])
    assert result['position'] is positions and result['joint_names'] == ['b', 'a']
    assert result['dt'] == .004
    p.status = 'Fail'
    assert 'joint_names' not in p.plan_path([], [], [])


def test_planner_extension_preserves_single_gpu_owner(monkeypatch):
    import gc
    destroyed = []
    class Manager: pass
    class OfficialPlanner:
        def __del__(self): destroyed.append(self.handle)
    for module, name, cls in [('env.scene_manager.layout_manager', 'LayoutManager', Manager),
                             ('env.scene_manager.scene_manager', 'SceneManager', Manager),
                             ('env.planner_manager.curobo_planner', 'CuroboPlanner', OfficialPlanner),
                             ('env.scene_manager.objects.articulation', 'ArticulationObject', Manager)]:
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(**{name: cls}))
    scene = Manager(); scene.layout_manager = Manager()
    planner = OfficialPlanner(); planner.handle = 'gpu'
    env = SimpleNamespace(scene_manager=scene, robot_manager=SimpleNamespace(
        planner={'arm': planner}, ik_solver={'arm': planner}))
    attach_extensions(env)
    del planner
    gc.collect()
    assert destroyed == []
    assert env.robot_manager.planner['arm'] is env.robot_manager.ik_solver['arm']
    del env
    gc.collect()
    assert destroyed == ['gpu']


def test_reward_geometry_is_scoped_to_one_physics_state():
    class Native:
        calls = 0
        def get_instance_pose(self, env_idx, label, inst_name, relative):
            self.calls += 1
            return [self.calls]

    class Layout(SavedLayout, Native):
        pass

    layout = Layout()
    with layout.reward_geometry():
        layout.get_instance_pose(0, inst_name='basket')[0] = -1
        assert layout.get_instance_pose(0, inst_name='basket') == [1]
    assert layout.get_instance_pose(0, inst_name='basket') == [2]
