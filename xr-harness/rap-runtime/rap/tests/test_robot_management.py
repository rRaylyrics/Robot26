"""No runtime node: robot operations and peer environment, live Describe health."""
import asyncio

import grpc
import pytest

from rap.protocol import rap_pb2 as pb
from rap.tests.test_io import running


def test_peer_roots_and_removed_runtime_paths():
    async def scenario():
        async with running() as (_, _, _, client):
            desc = await client.describe()
            assert {d.instance_id for d in desc.devices if not d.parent_id} == {'robot', 'environment'}
            assert 'runtime' not in {d.instance_id for d in desc.devices}
            assert {c.capability for c in desc.capabilities if c.instance_id == 'robot'} == {'stop'}
            assert desc.status.healthy and not desc.status.busy
            assert {(s.instance_id, s.capability) for s in desc.status.capabilities} == {(c.instance_id, c.capability) for c in desc.capabilities}
            for capability in ('status', 'control', 'plan'):
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await client.describe(pb.DescribeRequest(targets=[pb.TargetRef(instance_id='runtime', capability=capability)]))
                assert error.value.code() == grpc.StatusCode.NOT_FOUND
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='runtime', capability='status')])).read()
            assert error.value.code() == grpc.StatusCode.NOT_FOUND
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='robot', capability='operations')])).read()
            assert error.value.code() == grpc.StatusCode.NOT_FOUND
    asyncio.run(scenario())


def test_describe_global_health_survives_filters_and_reports_peripheral_cleanup_failure():
    async def scenario():
        async with running() as (runtime, _, _, client):
            runtime.io.resource_errors['speaker'] = 'speaker drain failed'
            all_status = (await client.describe()).status
            assert not all_status.healthy and 'speaker drain failed' in all_status.control_error
            speaker = next(s for s in all_status.capabilities if s.instance_id == 'speaker')
            assert speaker.availability == 'unavailable' and speaker.reason == 'speaker drain failed'
            filtered = await client.describe(pb.DescribeRequest(targets=[pb.TargetRef(instance_id='camera')]))
            assert not filtered.status.healthy
            assert len(filtered.status.capabilities) == 1 and filtered.status.capabilities[0].instance_id == 'camera'
            empty = await client.describe(pb.DescribeRequest(profile='no-match'))
            assert empty.devices == filtered.devices and not empty.capabilities and not empty.status.capabilities
            assert not empty.status.healthy
    asyncio.run(scenario())
