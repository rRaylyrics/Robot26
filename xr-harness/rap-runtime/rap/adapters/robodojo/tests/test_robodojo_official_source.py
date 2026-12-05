"""Optional offline parity against an unmodified, pinned official checkout.

Run with ROBODOJO_OFFICIAL_SOURCE=/path/to/RoboDojo; no Isaac/GPU or writes.
"""
import ast
from copy import deepcopy
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from rap.adapters.robodojo.engine import PINNED_REVISION
from rap.adapters.robodojo.extensions.action_executor import NativeActionExecutor
from rap.adapters.robodojo.extensions.scene import SavedLayout, SceneReset


@pytest.fixture(scope='module')
def source():
    path = os.environ.get('ROBODOJO_OFFICIAL_SOURCE')
    if not path:
        pytest.skip('set ROBODOJO_OFFICIAL_SOURCE for official-source parity checks')
    root = Path(path)
    assert subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip() == PINNED_REVISION
    subprocess.run(['git', '-C', str(root), 'diff', '--exit-code', 'HEAD'], check=True, capture_output=True)
    return root


def functions(path):
    return {n.name: n for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.FunctionDef)}


def test_native_control_feedback_limits_the_requested_gripper_target(source):
    tree = ast.parse((source/'env/robot_manager/control_manager.py').read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'MetaControl')
    scope = dict(np=np, deepcopy=deepcopy)
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<official MetaControl>', 'exec'), scope)
    robot = SimpleNamespace(ee_type='gripper', gripper_scale=[-.01, .044],
                            gripper_move={'mimic': ['joint8', 1, 0]})
    rm = SimpleNamespace(get_robot_obs_name=lambda: ['left_ee_joint_state'], restore_name=lambda x: x,
                         get_robot_by_gripper_name=lambda x: robot,
                         get_end_effector_real_val=lambda *a, **kw: [[.04, .04]])
    command = {'left_ee_joint_state': {'position': [-.01, -.01]}}
    filtered = scope['MetaControl'](command).get_action(rm, 0)
    assert filtered['left_ee_joint_state']['position'][0] == pytest.approx(.0292)
    assert command['left_ee_joint_state']['position'][0] == -.01


def test_stack_blocks_completion_and_full_score_gate_match_official(source):
    from typing import Any, List, Tuple
    from rap.adapters.robodojo.completion import completion_contract
    tree = ast.parse((source/'env/reward_manager/reward_manager.py').read_text())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    scope = dict(Any=Any, List=List, Tuple=Tuple, safe_deepcopy_keep_callable=deepcopy,
                 Func_Parser=lambda _: SimpleNamespace())
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<official reward>', 'exec'), scope)
    reward = scope['RewardManager'](1)
    nodes = functions(source/'task/RoboDojo/tasks/stack_blocks.py')
    exec(compile(ast.Module(body=[nodes['run_reward'], nodes['get_score']], type_ignores=[]),
                 '<official stack_blocks>', 'exec'), scope)
    task = SimpleNamespace(reward_manager=reward, _stacked_xy_thresholds=lambda: [.0175])
    scope['run_reward'](task)
    scope['get_score'](task)
    contract = completion_contract(reward)
    assert contract['success_stages'][0]['and'][1] == {
        'predicate': 'all_robot_back_to_origin',
        'parameters': {'pos_threshold': .15, 'rot_threshold': 20}}
    # Even after both process-score stages, missing run_reward success caps at 15.
    reward.score_completed_count[0] = 2
    assert reward.get_score([0.0]) == [15.0]
    assert reward.get_score([1.0]) == [100.0]
    reward.check_list[0].clear()
    assert len(contract['success_stages']) == 1


@pytest.mark.parametrize('name', ['get_action_type', 'process_control_info', 'validate_action_dict',
                                 'step', 'have_empty', 'get_control_empty'])
def test_execution_primitives_match_official_ast(source, name):
    import inspect
    official = functions(source/'src/eval_client/eval_env.py')[name]
    rap = functions(Path(inspect.getfile(NativeActionExecutor)))[name]
    for node in (official, rap):
        if ast.get_docstring(node) is not None:
            node.body.pop(0)  # moving a method changes docstring indentation
    assert ast.dump(rap, include_attributes=False) == ast.dump(official, include_attributes=False)


def test_real_official_loader_keeps_saved_object_identity(source):
    # Execute the real loader, isolating only asset/Isaac dependencies.
    nodes = functions(source/'env/scene_manager/layout_manager.py')
    selected = [nodes[k] for k in ['load_saved_layout', '_generate_object_paths']]
    scope = dict(deepcopy=deepcopy, os=os, OBJECTS_PATH='/assets', DictConfig=type('DictConfig', (), {}),
                 load_object_metadata=lambda *a: {}, load_desc_info=lambda *a: None)
    exec(compile(ast.Module(body=selected, type_ignores=[]), '<official layout>', 'exec'), scope)
    Base = type('OfficialLayout', (), {n.name: scope[n.name] for n in selected})
    class Layout(SavedLayout, Base): pass
    owner = Layout()
    layout = {'Rigid': {'block': [{'category_idx': 0, 'default_pos': [1, 2, 3]}]},
              'Articulation': {'box': [{'category_idx': 0, 'default_pos': [0, 1, 2]}]}}
    owner.saved_layouts = [layout]; owner.env_roots = ['/World/env_0']
    records = []
    owner._set_env_seed = owner.cluttered_generator_init = lambda *a: None
    owner.clear_layout_state = lambda *a: records.clear()
    owner.instance_type_by_env = [{}]
    owner.object_records_by_type = {k: SimpleNamespace(add_instance=lambda *a: records.append(a)) for k in layout}
    first = owner.load_saved_layout(0)
    layout['Rigid']['block'][0]['default_pos'] = [4, 5, 6]
    # Changing input dictionary order must not move object identities.
    owner.saved_layouts[0] = dict(reversed(list(layout.items())))
    for _ in range(3):
        result = owner.load_saved_layout(0)
        for kind, cat in [('Rigid', 'block'), ('Articulation', 'box')]:
            assert result[kind][cat][0]['prim_path'] == first[kind][cat][0]['prim_path']
        assert len(records) == 2
    assert result['Rigid']['block'][0]['default_pos'] == [4, 5, 6]
    assert 'inst_name' not in layout['Rigid']['block'][0]


def test_scene_reset_uses_official_reload_lifecycle(source):
    nodes = functions(source/'env/scene_manager/scene_manager.py')
    selected = [nodes['reload_scene'], nodes['post_init']]
    scope = {'torch': SimpleNamespace(arange=lambda *a, **kw: [0])}
    exec(compile(ast.Module(body=selected, type_ignores=[]), '<official scene>', 'exec'), scope)
    Base = type('OfficialScene', (), {n.name: scope[n.name] for n in selected})
    class Scene(SceneReset, Base): pass
    owner = Scene(); events = []
    owner.setup_scene = True; owner.num_envs = 1; owner.device = 'cpu'
    owner._rigid_and_dynamic_objects = [{}]
    owner._articulation_objects = [{'obj': SimpleNamespace(initialize=lambda: events.append('init'))}]
    owner.reload_envs = lambda ids: events.append('reload')
    owner.reload_scene(); owner.reload_scene()
    assert events == ['init', 'reload', 'reload']


def test_rap_joint_batch_emits_the_exact_official_sequence(source):
    from rap.adapters.robodojo.tests.test_robodojo_action_executor import Executor
    from rap.adapters.robodojo.tests.test_robodojo_engine import engine, joint_target

    scope = dict(np=np, deepcopy=deepcopy)
    node = functions(source/'src/eval_client/eval_env.py')['process_control_info']
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<official joint interpolation>', 'exec'), scope)
    native = Executor()
    e = engine()
    e._velocity_limits = lambda *args: pytest.fail('RAP must not time native joint commands')
    def controls(values):
        action = {}
        for arm in ('left', 'right'):
            action[arm+'_arm_joint_state'] = values[arm]['joints_pos']
            action[arm+'_ee_joint_state'] = [values[arm]['gripper']]
        return native.prepare_action(action, 0)[0]
    e._native_controls = controls
    e.env.execute_control_info = native.execute_control_info
    targets = [joint_target('arm1', [.8]*6), joint_target('arm2', [-.5]*6)]
    for t in targets: t['action']['gripper'] = .2
    assert e.prepare(targets)['required_steps'] == 1
    expected = scope['process_control_info'](native, controls(e.pending['goals']), 0)
    assert e.tick()['action_complete']
    assert native.applied == expected
    assert native.physics_steps == 10 and e.steps == 1
