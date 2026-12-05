"""The same policy on RoboDojo/X2Real/Desktop/EX002; calibration stays on the server.

Default: Describe + Read only. --execute sends one explicitly requested waypoint.
Ctrl-C cancels the original Write, not a second control RPC.
"""
import argparse
import asyncio
import json
import uuid

from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb

# Reviewed by this example's author, not learned from an arbitrary server URI.
CONTRACTS = {
    'state':pb.ContractRef(uri='rap://draft/arm-group/state/v3',
        digest='sha256:fe42c20fc5a66db811b33dd11a60dce76ca8be4c798c28d56d8296ef330f3166'),
    'move_eef':pb.ContractRef(uri='rap://draft/arm-group/move-eef/v3',
        digest='sha256:2b07e9405d42a4df2b683fb26bfcac67615eaebd9b4c1ab0b5fe19d3bdf9c6c6'),
}


async def policy(client, *, task_frame='workcell', dx=.005, execute=False, feedback=print):
    description = await client.describe()
    caps = {c.capability:c for c in description.capabilities if c.instance_id=='arm'}
    for name in ('state','move_eef'):
        if name not in caps or caps[name].contract != CONTRACTS[name]:
            raise ValueError('backend does not provide the pinned calibrated arm.'+name+' contract')
    binding = dictionary(caps['move_eef'].definition.semantics)['binding']
    if binding['calibration']['task_frame'] != task_frame:
        raise ValueError('deployment task frame does not match this policy')
    read = client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='arm',capability='state')],max_age_ms=500))
    try:
        observed = dictionary((await read.read()).samples[0].values)
    finally:
        read.cancel()
    # This policy contains no platform IDs, native RPY, joint counts or gripper units.
    goals = {side:{'pose':list(observed['arms'][side]['pose'])} for side in ('left','right')}
    for goal in goals.values():
        goal['pose'][0] += dx
    values = {'cmd_frame':task_frame, 'arms':goals, 'completion':'target_reached'}
    if not execute:
        return values
    cap = caps['move_eef']
    call = client.write(iter([pb.WriteInput(request_id=uuid.uuid4().hex,sequence=1,targets=[
        pb.WriteTarget(instance_id='arm',capability='move_eef',values=values,
            expected_contract=CONTRACTS['move_eef'],expected_binding_digest=cap.binding_digest)])]))
    terminal = None
    try:
        async for event in call:
            feedback(dictionary(event))
            terminal = event.operation
    finally:
        if not call.done():
            call.cancel()
    if terminal is None or terminal.status!='succeeded':
        raise RuntimeError(terminal.error if terminal is not None else 'Write ended without a result')
    return dictionary(terminal.result)


async def main(args):
    async with Client(args.address) as client:
        result = await policy(client,task_frame=args.task_frame,dx=args.dx,execute=args.execute)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address',required=True)
    parser.add_argument('--task-frame',default='workcell')
    parser.add_argument('--dx',type=float,default=.005,help='TCP displacement along task-frame X in metres')
    parser.add_argument('--execute',action='store_true')
    asyncio.run(main(parser.parse_args()))
