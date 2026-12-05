"""Write three dual-arm batches, receive feedback, then cancel the original stream.

Uses current measured joint positions as targets. Requires a RoboDojo endpoint;
this is a control operation, not a read-only probe.
"""
import argparse
import asyncio
import uuid

from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb


async def demo(address):
    async with Client(address) as client:
        if not (await client.describe()).execution.query:
            raise RuntimeError("server requires the protocol execution-management upgrade")
        frame = await client.read(pb.ReadRequest(targets=[
            pb.TargetRef(instance_id=arm, capability='state') for arm in ('arm1', 'arm2')])).read()
        states = {s.target.instance_id: dictionary(s.values) for s in frame.samples}
        targets = [pb.WriteTarget(instance_id=arm, capability='move_joints', values={
            'joint_positions': states[arm]['joints_pos'], 'completion': 'commands_sent'})
            for arm in ('arm1', 'arm2')]
        request_id = uuid.uuid4().hex
        call = client.write()
        try:
            await call.write(pb.WriteInput(request_id=request_id, sequence=1, targets=targets))
            async for event in call:
                operation = event.operation
                print(event.type, operation.executed_sequence, dictionary(operation.result))
                if event.type == 'progress':
                    if operation.executed_sequence == 3:
                        call.cancel()
                        break
                    await call.write(pb.WriteInput(request_id=request_id,
                        sequence=operation.executed_sequence + 1, targets=targets))
        finally:
            call.cancel()
        # The cancelled Write cannot deliver its final event. Read waits for cleanup.
        status = client.read(pb.ReadRequest(mode=pb.CONTINUOUS,
            operation=pb.OperationQuery(request_id=request_id)))
        try:
            async for frame in status:
                print('status:', dictionary(frame.operation))
        finally:
            status.cancel()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', default='127.0.0.1:50056')
    asyncio.run(demo(parser.parse_args().address))
