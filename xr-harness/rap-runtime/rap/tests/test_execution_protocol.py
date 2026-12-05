from rap.tests.support.client_helpers import read_failed_write
"""Execution lifecycle uses typed protocol fields, independent of device routes."""
import asyncio

import grpc
import pytest

from rap.tests.support.mock.audio import MockAudio
from rap.protocol import rap_pb2 as pb
from rap.tests.test_io import running, audio_input
from rap.tests.test_runtime import request, action, wait_until


def control_request(command='cancel', query=None, **fields):
    return pb.WriteInput(request_id='control', sequence=1,
        control=pb.OperationControl(**{command: query or pb.OperationQuery(request_id='motion')}), **fields)


async def send(client, value):
    call = client.write(iter([value]), timeout=5)
    try:
        async for event in call:
            result = event.operation
        return result
    finally:
        call.cancel()


def test_typed_control_pause_resume_cancel_replay_and_distinct_subject():
    async def scenario():
        async with running() as (runtime, backend, _, client):
            description = await client.describe()
            assert description.execution.query and description.execution.control
            assert not any(c.capability in ('operations', 'control') for c in description.capabilities)
            motion = client.write()
            await motion.write(request(action(duration=3), request_id='motion'))
            accepted = await motion.read()
            query = pb.OperationQuery(operation_id=accepted.operation.operation_id)
            for command in ('pause', 'resume'):
                value = control_request(command, query)
                value.request_id = command
                result = await send(client, value)
                assert result.status == 'succeeded' and not result.targets
                assert result.control.operation.pause_requested == (command == 'pause')
                assert result.control.operation.operation_id == query.operation_id
            value = control_request(query=query)
            result = await send(client, value)
            assert result.operation_id != query.operation_id
            assert result.control.operation.status == 'cancelled'
            assert runtime.active is None
            assert await send(client, value) == result
            frame = await client.read(pb.ReadRequest(operation=pb.OperationQuery(request_id='control'))).read()
            assert not frame.samples and frame.operation == result
            value.control.CopyFrom(pb.OperationControl(resume=query))
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await send(client, value)
            assert exc.value.code() == grpc.StatusCode.ALREADY_EXISTS
            motion.cancel()
    asyncio.run(scenario())


def test_control_waits_for_peripheral_cleanup_and_releases_claims():
    class SlowAudio(MockAudio):
        async def finish(self, status, cancelled):
            self.cleaning.set()
            await self.release.wait()
            await super().finish(status, cancelled)

    async def scenario():
        audio = SlowAudio()
        audio.cleaning, audio.release = asyncio.Event(), asyncio.Event()
        async with running(audio) as (runtime, _, _, client):
            call = client.write()
            await call.write(audio_input())
            await call.read()
            await call.read()
            value = control_request(query=pb.OperationQuery(request_id='audio'))
            pending = asyncio.create_task(send(client, value))
            await asyncio.wait_for(audio.cleaning.wait(), 2)
            assert not pending.done() and 'speaker' in runtime.io.claims
            frame = await client.read(pb.ReadRequest(operation=pb.OperationQuery(request_id='audio'))).read()
            assert frame.operation.status == 'running'
            audio.release.set()
            result = await pending
            assert result.control.operation.status == 'cancelled'
            assert audio.cancelled == ['audio'] and not runtime.io.claims
            call.cancel()
    asyncio.run(scenario())


@pytest.mark.parametrize('fields', [
    {'targets': [pb.TargetRef(instance_id='axis1', capability='state')]},
    {'options': {'query': {}}}, {'max_age_ms': 1}, {'max_skew_ms': 1},
    {'mode': pb.CONTINUOUS, 'rate_hz': float('nan')},
    {'mode': pb.CONTINUOUS, 'rate_hz': 21},
])
def test_operation_read_rejects_mixed_device_semantics(fields):
    async def scenario():
        async with running() as (_, _, _, client):
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await client.read(pb.ReadRequest(operation=pb.OperationQuery(request_id='unknown'), **fields)).read()
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    asyncio.run(scenario())


def test_control_requires_single_half_closed_message_and_no_device_targets():
    async def scenario():
        async with running() as (runtime, backend, _, client):
            value = control_request(targets=request().targets)
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await send(client, value)
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            call = client.write()
            await call.write(control_request(input_timeout_ms=100))
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await read_failed_write(call)
            assert exc.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
            call = client.write(iter([control_request(), control_request()]))
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await read_failed_write(call)
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert not runtime.io.history and backend.executions == 0
    asyncio.run(scenario())


def test_read_only_blocks_protocol_control_before_backend():
    async def scenario():
        async with running() as (runtime, _, _, client):
            runtime.read_only = True
            assert not (await client.describe()).execution.control
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await send(client, control_request())
            assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
            assert not runtime.io.history
    asyncio.run(scenario())
