"""Read-only RAP probe; --exercise resets and moves a dedicated RoboDojo worker."""
import argparse
import asyncio
import json
import uuid
from pathlib import Path

from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def read_value(client, device, capability, **options):
    frame = await client.read(pb.ReadRequest(
        targets=[pb.TargetRef(instance_id=device, capability=capability)], options=options)).read()
    return dictionary(frame.samples[0].values)


async def write_value(client, device, capability, **values):
    request = pb.WriteInput(request_id=uuid.uuid4().hex, sequence=1,
        targets=[pb.WriteTarget(instance_id=device, capability=capability, values=values)])
    async for event in client.write(iter([request])):
        operation = event.operation
    return dictionary(operation.result)


async def probe(address, *, health=False, exercise=False):
    async with Client(address) as client:
        state = await read_value(client, 'environment', 'state')
        require(state['state']['ready'], 'environment is not ready')
        if health:
            return {'ready': True, 'episode_id': state['episode_id']}
        desc = await client.describe()
        require(desc.protocol_version == '3', 'expected RAP v3')
        env = await read_value(client, 'environment', 'description')
        require(env['backend'] == 'robodojo', 'probe requires a RoboDojo endpoint')
        require(desc.status.healthy, 'service unhealthy')
        if exercise:
            await write_value(client, 'environment', 'reset', expected_episode_id=state['episode_id'])
        before = await read_value(client, 'environment', 'state', include_score=True)
        # Only the native state/image provider shares a snapshot. Management reads are separate.
        targets = [pb.TargetRef(instance_id=c.instance_id, capability=c.capability)
                   for c in desc.capabilities if c.definition.kind in ('state', 'observation')]
        frames = [await client.read(pb.ReadRequest(targets=targets)).read() for _ in range(2)]
        after = await read_value(client, 'environment', 'state', include_score=True)
        require(before == after, 'reads changed environment or score')
        require(len(frames[0].samples) == len(targets), 'missing samples')
        require(all(s.data for s in frames[0].samples if s.target.capability == 'rgb' and s.target.instance_id != 'cam'), 'empty RGB')
        group = next((dictionary(s.values) for s in frames[0].samples if s.target.instance_id == 'cam'), None)
        if group is not None:
            require({i['target']['instance_id'] for i in group['images']} == {'camera.front', 'camera.wrist1', 'camera.wrist2'}, 'incomplete RGB group')
            require(all(i['data'] for i in group['images']), 'empty aggregate RGB')
        report = dict(protocol=desc.protocol_version, runtime_id=desc.runtime_id,
                      devices=len(desc.devices), capabilities=len(desc.capabilities),
                      episode_id=after['episode_id'], read_only=True,
                      native_revision=env.get('upstream_revision'))
        if exercise:
            manual = await write_value(client, 'environment', 'recording', enabled=True)
            require(manual['status'] == 'recording', 'manual recording failed to start')
            try:
                samples = {s.target.instance_id: dictionary(s.values) for s in frames[-1].samples
                           if s.target.capability == 'state'}
                targets = []
                for arm in ('arm1', 'arm2'):
                    positions = samples[arm]['joints_pos'][:]
                    positions[0] += .002
                    targets.append(dict(instance_id=arm, capability='move_joints',
                                        values=dict(joint_positions=positions)))
                request = pb.WriteInput(request_id=uuid.uuid4().hex, sequence=1,
                    targets=[pb.WriteTarget(**target) for target in targets])
                async for event in client.write(iter([request])):
                    result = event.operation
                report['action_status'] = result.status
                report['result'] = dictionary(result.result)
                require(result.status == 'succeeded', result.error)
                video = report['result']['recording']
                require(video['status'] == 'saved' and len(video['files']) == 3, 'automatic video not saved')
                require(video.get('keyframes') and not video.get('keyframe_error'), 'missing visual feedback')
            finally:
                report['manual_recording'] = await write_value(client, 'environment', 'recording', enabled=False)
                await write_value(client, 'robot', 'control', stop={'reason': 'probe completed'})
            require(report['manual_recording']['status'] == 'saved', 'manual video not saved')
            report['read_only'] = False
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', default='127.0.0.1:50056')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--health', action='store_true')
    mode.add_argument('--exercise', action='store_true')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()

    async def run():
        async with asyncio.timeout(600 if args.exercise else 10):
            return await probe(args.address, health=args.health, exercise=args.exercise)
    result = json.dumps(asyncio.run(run()), indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(result + '\n')
    print(result)


if __name__ == '__main__':
    main()
