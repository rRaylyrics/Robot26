"""Public contracts and real adapter translation; transports here are fake."""
import asyncio
from copy import deepcopy

import pytest

from rap.adapters.common.opening import OpeningMap
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.policy import opening_interface as robodojo_opening
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
from rap.model import ActionContext, dictionary, struct
from rap.protocol import rap_pb2 as pb
from rap.tests.test_runtime import running
from rap.tests.support.client_helpers import collect_write, read_frame


def dojo():
    worker = FakeWorker()
    worker.info = deepcopy(worker.info)
    worker.info['gripper_opening_maps'] = {arm: dict(state_closed=0, state_open=1,
        command_closed=.01/.054, command_open=1, closing_preload=0,
        tool_type='offline-X5-fixture', source='offline fixture physical joint endpoints')
        for arm in ('arm1', 'arm2')}
    return worker, robodojo_opening(RoboDojoAdapter(worker))


def test_calibration_direction_preload_and_finite_validation():
    mapping = OpeningMap(4, 0, 10, -2, 'reversed native actuator')
    assert mapping.state(3) == (.25, .25)
    assert mapping.command(.25) == 7
    assert mapping.state(5) == (0, -.25)
    mapping = OpeningMap(0, 1, .01/.054, 1, 'loaded X5 physical limits', closing_preload=0)
    assert mapping.command(0) == 0
    assert mapping.command(.5) == pytest.approx(.032/.054)
    for bad in (True, float('nan'), float('inf'), -.1, 1.1):
        with pytest.raises(ValueError):
            mapping.command(bad)
    with pytest.raises(ValueError):
        OpeningMap(0, 0, 0, 1, 'bad calibration')


def test_robodojo_half_opening_is_physical_half_not_native_half_and_omission_retained():
    worker, wrapped = dojo()
    targets = [dict(instance_id='arm1', capability='move_eef', action={
        'target_pose': [0, 0, .3, 0, 0, 0, 1], 'mode': 'track', 'gripper': .5})]
    translated = wrapped._translate(targets)
    assert translated[0]['action']['gripper'] == pytest.approx(.032/.054)
    del targets[0]['action']['gripper']
    assert 'gripper' not in wrapped._translate(targets)[0]['action']


def test_robodojo_live_budget_is_a_separate_public_write():
    from rap.adapters.common.episode_budget import TARGET

    worker = FakeWorker()
    worker.info = deepcopy(worker.info)
    worker.info['episode_budget'] = {'live_target': TARGET}
    native_call = worker.call
    calls = []

    def call(method, **params):
        if method == 'set_episode_budget':
            calls.append(params)
            return {'episode_id': 'episode-a', 'steps': 12, 'step_limit': None}
        return native_call(method, **params)

    worker.call = call
    adapter = RoboDojoAdapter(worker)

    async def run():
        async with running(adapter, env=adapter.env) as (_, _, client):
            description = await client.describe()
            cap = next(c for c in description.capabilities if c.capability == TARGET['capability'])
            assert cap.instance_id == TARGET['instance_id']
            operation = await collect_write(client, [{**TARGET, 'values': {
                'expected_episode_id': 'episode-a', 'disable_step_limit': True},
                'expected_binding_digest': cap.binding_digest}])
            assert operation.status == 'succeeded'
            assert dictionary(operation.result) == {'episode_id': 'episode-a', 'steps': 12, 'step_limit': None}

    asyncio.run(run())
    assert calls == [{'expected_episode_id': 'episode-a', 'disable_step_limit': True}]


def test_real_public_read_and_contract_registration():
    _, adapter = dojo()
    async def run():
        async with running(adapter, env=adapter.env) as (_, _, client):
            description = await client.describe()
            cap = next(c for c in description.capabilities if c.instance_id == 'arm1' and c.capability == 'state')
            assert cap.contract.uri.endswith('/opening/v1')
            semantics = dictionary(cap.definition.semantics)
            assert semantics['gripper_unit'] == 'normalized_0_1'
            assert semantics['gripper_range'] == [0, 1]
            assert semantics['opening_mapping']['source']
            frame = await read_frame(client, targets=[pb.TargetRef(instance_id='arm1', capability='state')])
            sample = frame.samples[0]
            assert 0 <= dictionary(sample.values)['gripper'] <= 1
    asyncio.run(run())


def test_public_write_translates_physical_opening_once_and_preserves_native_evidence():
    worker, adapter = dojo()
    async def run():
        async with running(adapter, env=adapter.env) as (_, _, client):
            desc = await client.describe()
            cap = next(c for c in desc.capabilities if c.instance_id=='arm1' and c.capability=='move_eef')
            operation = await collect_write(client, [dict(instance_id='arm1',capability='move_eef',
                values={'target_pose':[0,0,.5,0,0,0,1], 'mode':'track','gripper':.5},
                expected_contract=cap.contract,expected_binding_digest=cap.binding_digest)])
            assert operation.status=='succeeded'
            result=dictionary(operation.result)
            assert 'native_feedback' in result and 'feedback' not in result
            sent=next(params['targets'] for method,params in worker.calls if method=='prepare')
            assert sent[0]['action']['gripper']==pytest.approx(.032/.054)
    asyncio.run(run())


def test_describe_cached_health_is_independent_of_busy_image_read_slots():
    worker, adapter=dojo()
    worker.cached_health=lambda: {'ready':True}
    async def run():
        async with running(adapter,env=adapter.env) as (runtime,_,client):
            for _ in range(4):await runtime.read_slots.acquire()
            try:
                description=await client.describe(timeout=.5)
                assert description.status.healthy
                assert not any(method=='env_state' for method,_ in worker.calls)
            finally:
                for _ in range(4):runtime.read_slots.release()
    asyncio.run(run())
