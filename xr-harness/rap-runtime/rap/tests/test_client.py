"""The public SDK has exactly three methods; single operations are one-item streams."""
import asyncio

from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.tests.test_runtime import running, wait_until


def test_only_three_public_client_operations():
    assert {name for name, value in vars(Client).items()
            if not name.startswith('_') and callable(value)} == {'describe', 'write', 'read'}


def test_single_and_continuous_operations_share_the_same_client_methods():
    def batch(request_id, sequence, position):
        return pb.WriteInput(request_id=request_id, sequence=sequence, targets=[
            pb.WriteTarget(instance_id=axis, capability='set_position',
                           values={'position': position, 'duration_s': .01})
            for axis in ('axis1', 'axis2')])

    async def scenario():
        async with running() as (runtime, backend, client):
            assert (await client.describe()).protocol_version == '3'
            events = [event async for event in client.write(iter([batch('single', 1, .1)]))]
            assert [e.type for e in events] == ['accepted', 'progress', 'completed']
            frames = [frame async for frame in client.read()]
            assert len(frames) == 1
            assert all(sample.values['position'] == .1 for sample in frames[0].samples)

            call = client.write()
            await call.write(batch('stream', 1, .2))
            assert (await call.read()).type == 'accepted'
            assert (await call.read()).operation.executed_sequence == 1
            await call.write(batch('stream', 2, .3))
            assert (await call.read()).operation.executed_sequence == 2
            call.cancel()
            await wait_until(lambda: runtime.active is None)
            frame = await client.read(pb.ReadRequest(
                operation=pb.OperationQuery(request_id='stream'))).read()
            assert dictionary(frame.operation)['status'] == 'cancelled'
            assert backend.executions == 3

            samples = client.read(pb.ReadRequest(mode=pb.CONTINUOUS, rate_hz=20))
            try:
                assert (await samples.read()).sequence == 1
                assert (await samples.read()).sequence == 2
            finally:
                samples.cancel()
    asyncio.run(scenario())
