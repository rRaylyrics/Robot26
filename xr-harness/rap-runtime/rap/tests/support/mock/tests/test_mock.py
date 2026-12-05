from rap.tests.support.client_helpers import collect_write, read_frame
from rap.tests.support.client_helpers import control, get_status
import asyncio

import grpc
import pytest

from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.tests.test_runtime import action, running, request


def test_mock_discovery_and_reads():
    async def scenario():
        async with running() as (_, _, client):
            desc = await client.describe(pb.DescribeRequest())
            assert len(desc.capabilities) == 6
            assert all(c.verification == "simulated" for c in desc.capabilities if c.instance_id != "robot")
            selected = await client.describe(pb.DescribeRequest(targets=[pb.TargetRef(instance_id="axis1")]))
            assert {c.capability for c in selected.capabilities} == {"state", "set_position"}
            status = await get_status(client, pb.ReadRequest(options={'targets': [{'instance_id': 'camera'}]}))
            assert status.healthy and len(status.capabilities) == 1
            frame = await read_frame(client)
            assert [s.target.instance_id for s in frame.samples] == ["axis1", "axis2"]
            assert all(dictionary(s.values)["position"] == 0 for s in frame.samples)
            obs = await read_frame(client, targets=[pb.TargetRef(instance_id="axis1", capability="state"),
                                              pb.TargetRef(instance_id="camera", capability="rgb")])
            assert len(obs.samples) == 2 and obs.skew_ms == 0
            assert obs.samples[1].data.startswith(b"\x89PNG")
    asyncio.run(scenario())


def test_single_target_and_synchronized_batch():
    async def scenario():
        async with running() as (_, backend, client):
            assert (await collect_write(client, action()[:1])).status == "succeeded"
            result = await collect_write(client, action(position=.2))
            assert result.status == "succeeded" and len(result.targets) == 2
            assert backend.executions == 2
            assert all(dictionary(s.values)["position"] == .2 for s in (await read_frame(client)).samples)
            targets = action()
            targets[1]["values"]["duration_s"] = .02
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, targets)
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert backend.executions == 2
    asyncio.run(scenario())


def test_resume_completes_a_paused_action():
    async def scenario():
        async with running() as (_, _, client):
            call = client.write()
            await call.write(request(action(duration=.1)))
            await call.done_writing()
            action_id = (await call.read()).operation.operation_id
            (await control(client, pause=pb.OperationQuery(operation_id=action_id))).operation
            await asyncio.sleep(.15)
            assert (await get_status(client, operation=pb.OperationQuery(operation_id=action_id))).status == "running"
            (await control(client, resume=pb.OperationQuery(operation_id=action_id))).operation
            async with asyncio.timeout(1):
                while True:
                    event = await call.read()
                    if event.type == "completed":
                        break
                    assert event.type == "progress"
            assert event.operation.status == "succeeded"
    asyncio.run(scenario())
