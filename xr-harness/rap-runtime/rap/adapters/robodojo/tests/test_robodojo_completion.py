from types import SimpleNamespace

import numpy as np

from rap.adapters.robodojo.completion import completion_contract


def test_completion_preserves_home_rules_after_native_stage_is_consumed():
    home = ("all_robot_back_to_origin", {"pos_threshold": .15, "rot_threshold": 20})
    reward = SimpleNamespace(check_list=[[[('is_stacked', {'label_list': ['a', 'b', 'c']}), home]]],
                             final_check_list=[[]], query_list=[[]])
    contract = completion_contract(reward)
    reward.check_list[0].clear()
    home[1]['pos_threshold'] = 999
    assert contract['success_stages'][0]['and'][1] == {
        'predicate': 'all_robot_back_to_origin',
        'parameters': {'pos_threshold': .15, 'rot_threshold': 20}}
    assert 'BOTH' in contract['home_semantics']
    assert '100-point' in contract['score_semantics']


def test_nested_conditions_preserve_native_alternating_operators():
    a, b, c = [('test', {'value': value}) for value in 'abc']
    reward = SimpleNamespace(check_list=[[[a, [b, [c]]]]], final_check_list=[[]], query_list=[[]])
    rule = completion_contract(reward)['success_stages'][0]
    assert rule['and'][1]['or'][1]['and'][0]['parameters']['value'] == 'c'


def test_no_home_predicate_is_invented_for_other_tasks():
    reward = SimpleNamespace(check_list=[[[('is_lift', {'z_threshold': .1})]]], final_check_list=[[]], query_list=[[]])
    assert completion_contract(reward)['success_stages'] == [
        {'and': [{'predicate': 'is_lift', 'parameters': {'z_threshold': .1}}]}]


def test_dynamic_bowl_label_is_described_without_resolving_live_state():
    def select_label_by_zmin(**kwargs):
        raise AssertionError('Describe must not evaluate native predicates')

    parameters = {'label': select_label_by_zmin,
                  'label_args': {'label_list': ['bowl0', 'bowl1', 'bowl2']},
                  'axis': np.array([0, 0, 1]), 'threshold': np.float32(7)}
    reward = SimpleNamespace(check_list=[[[('is_axis_up', parameters)]]], final_check_list=[[]], query_list=[[]])
    result = completion_contract(reward)['success_stages'][0]['and'][0]['parameters']
    assert result == {'label': {'dynamic': True, 'resolver': 'select_label_by_zmin'},
                      'label_args': {'label_list': ['bowl0', 'bowl1', 'bowl2']},
                      'axis': [0, 0, 1], 'threshold': 7}


def test_forbidden_lift_and_counted_presses_are_rules_not_live_counters():
    lift = ('is_lift', {'label': 't', 'z_threshold': .01})
    press = ('is_joint_position_ratio_change_from_above_to_below', {'label': 'button0', 'tag': 'press'})
    reward = SimpleNamespace(check_list=[[]], final_check_list=[[]],
                             query_list=[[[[lift], 0, 0], [[press], np.int64(9), 4]]])
    contract = completion_contract(reward)
    assert contract['counted_conditions'] == [
        {'condition': {'and': [{'predicate': 'is_lift', 'parameters': {'label': 't', 'z_threshold': .01}}]}, 'required_count': 0},
        {'condition': {'and': [{'predicate': press[0], 'parameters': press[1]}]}, 'required_count': 9}]
    reward.query_list[0][1][2] = 8
    lift[1]['z_threshold'] = .5
    assert contract['counted_conditions'][0]['condition']['and'][0]['parameters']['z_threshold'] == .01
    assert completion_contract(reward)['counted_conditions'][1] == contract['counted_conditions'][1]
