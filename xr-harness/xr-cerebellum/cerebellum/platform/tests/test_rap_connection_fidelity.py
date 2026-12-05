"""V3 translation keeps application roles and completion requests explicit."""
from unittest.mock import MagicMock
from google.protobuf.json_format import ParseDict, MessageToDict
from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb
from cerebellum_robot.rap_connection import Connection


def connection():
    c = Connection(MagicMock())
    c.pb = pb
    c.description = ParseDict({'devices': [
        {'instance_id': f'arm{i}', 'type': 'arm',
         'semantics': {'side': s, 'class': k}}
        for i, s, k in [(1, 'left', 'follower'), (2, 'right', 'follower'),
                         (3, 'left', 'haptic'), (4, 'right', 'haptic')]],
        'capabilities': [
            {'instance_id': f'arm{i}', 'capability': cap,
             'definition': {'kind': kind, 'input': {'properties': {
                 'completion': {'enum': ['target_reached']}}}}}
            for i in range(1, 5) for cap, kind in [('state', 'state'), ('follow_trajectory', 'action')]]},
        pb.Description())
    c.capabilities = {(x.instance_id, x.capability): x for x in c.description.capabilities}
    c.aliases = {}
    return c


def test_target_never_silently_rewrites_completion():
    c = connection()
    values = {'steps': [[0]*7], 'completion': 'commands_sent'}
    assert MessageToDict(c.target('arm1', 'follow_trajectory', values).values) == values


def test_legacy_aliases_keep_distinct_application_arm_groups():
    c = connection()
    c.update_description(c.description)
    assert c.aliases['master_left'] == 'arm3'
    assert c.aliases['master_right'] == 'arm4'
    assert c.aliases['slave_left'] == 'arm1'
    assert c.aliases['slave_right'] == 'arm2'


def test_wire_target_does_not_get_rewritten_when_its_id_looks_like_an_alias():
    c = connection()
    c.description.protocol_version = '3'
    c.description.devices[1].instance_id = 'left'
    for cap in c.description.capabilities:
        if cap.instance_id == 'arm2':
            cap.instance_id = 'left'
    c.update_description(c.description)
    assert c.target('left', 'follow_trajectory', {}).instance_id == 'left'
    assert c.target('slave_left', 'follow_trajectory', {}).instance_id == 'arm1'
