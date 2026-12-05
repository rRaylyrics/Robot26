"""Public RPC and actual adapter translation; physical transports remain fake."""

from rap.tests import ROOT
import asyncio
import math
import importlib.util

import pytest

from rap.adapters.common.arm_group import ArmGroup, config_template
from rap.adapters.common.pose import compose, inverse, errors
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.io import CapabilityIO
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
from rap.tests.test_runtime import running
from rap.tests.support.client_helpers import collect_write, read_frame

IDENTITY = [0,0,0,0,0,0,1]


def calibrated(adapter, platform):
    value = config_template(adapter, platform)
    value['calibration_id'] = 'offline-fixture-only'
    for entry in value['arms'].values():
        entry.update(task_from_native=IDENTITY.copy(), reported_to_tcp=IDENTITY.copy())
    return value


def test_pose_roundtrip_noncommuting_rotations_and_tool_offset():
    a = [1,-2,3,0,0,math.sin(.4),math.cos(.4)]
    b = [.1,.2,-.3,math.sin(.3),0,0,math.cos(.3)]
    p = [.3,-.2,.6,0,math.sin(.2),0,math.cos(.2)]
    transformed = compose(compose(a,p),b)
    restored = compose(compose(inverse(a),transformed),inverse(b))
    assert errors(p,restored) == pytest.approx((0,0),abs=1e-7)


def test_uncalibrated_has_state_but_no_policy_writer_and_templates_fail_closed():
    native = RoboDojoAdapter(FakeWorker())
    adapter = ArmGroup(native,'robodojo')
    assert not any(c.instance_id=='arm' and c.capability=='move_eef' for c in adapter.capabilities)
    state = dictionary(adapter.read([pb.TargetRef(instance_id='arm',capability='state')])[0].values)
    assert state['calibrated'] is False and 'pose' not in state['arms']['left']
    with pytest.raises(Exception):
        ArmGroup(native,'robodojo',config_template(native,'robodojo'))
    config = calibrated(native,'robodojo')
    config['arms']['left']['native_signature'] = 'changed'
    with pytest.raises(ValueError,match='contract changed'):
        ArmGroup(native,'robodojo',config)


def test_robodojo_policy_over_public_rpc():
    native = RoboDojoAdapter(FakeWorker())
    adapter = ArmGroup(native, 'robodojo', calibrated(native, 'robodojo'))
    async def run():
        async with running(adapter,env=adapter.env) as (_,_,client):
            desc = await client.describe()
            cap = next(c for c in desc.capabilities if c.instance_id=='arm' and c.capability=='move_eef')
            frame = await read_frame(client, targets=[dict(instance_id='arm',capability='state')])
            state = dictionary(frame.samples[0].values)
            values = dict(cmd_frame='workcell', arms={s:{'pose':state['arms'][s]['pose']} for s in ('left','right')},completion='commands_sent')
            result = await collect_write(client,[dict(instance_id='arm',capability='move_eef',values=values,
                expected_contract=cap.contract,expected_binding_digest=cap.binding_digest)],request_id='portable')
            assert result.status=='succeeded', result
            assert dictionary(result.result)['completion']=='commands_sent'
            assert 'native_result' in dictionary(result.result)
            spec=importlib.util.spec_from_file_location('portable_policy',
                ROOT/'tools/portable_dual_arm_policy.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            feedback=[]
            # Run the policy through the public RPC client.
            # A zero displacement tests confirmed holds without inventing fake physics.
            result=await module.policy(client,dx=0,execute=True,feedback=feedback.append)
            assert result['completion']=='target_reached'
            assert feedback[0]['type']=='accepted'
    asyncio.run(run())


def test_stale_feedback_rejected():
    native = RoboDojoAdapter(FakeWorker())
    read = native.read
    def stale(targets):
        samples=read(targets)
        samples[0].timestamp_unix_ns-=1_000_000_000
        return samples
    native.read=stale
    adapter = ArmGroup(native,'robodojo',calibrated(native,'robodojo'))
    with pytest.raises(ValueError,match='fresh'):
        adapter.read([pb.TargetRef(instance_id='arm',capability='state')])


def test_calibration_change_changes_binding_not_contract():
    native = RoboDojoAdapter(FakeWorker())
    pins=[]
    for x in (0.,.2):
        config = calibrated(native, 'robodojo')
        for arm in config['arms'].values():
            arm['task_from_native'][0] = x
        adapter=ArmGroup(native,'robodojo',config)
        io=CapabilityIO(Runtime(adapter.capabilities,adapter,adapter,devices=adapter.devices,env=adapter.env))
        pins.append(io.capabilities['arm.move_eef'])
    assert pins[0].contract==pins[1].contract
    assert pins[0].binding_digest!=pins[1].binding_digest
