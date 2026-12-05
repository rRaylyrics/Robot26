"""Verify public model and optional dual-arm cancellation on an isolated RoboDojo.

--exercise sends three measured-position batches and cancels the original Write.
No reset, remote control Write, or physical hardware fallback is used.
"""
import argparse
import asyncio
import json
from pathlib import Path
import uuid

from rap.client import Client
from rap.contracts import Catalogue
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb


async def verify(address, runtime_id, exercise=False):
    async with Client(address) as client:
        desc = await client.describe(timeout=20)
        assert desc.execution.query, "upgrade server before running this verifier"
        if desc.runtime_id != runtime_id:
            raise ValueError(f"Expected isolated RoboDojo runtime {runtime_id!r}, got {desc.runtime_id!r}")
        assert desc.status.healthy and not desc.status.busy
        assert len(desc.contracts) > 0
        catalogue = Catalogue()
        for body in desc.contracts:
            catalogue.add(body)
        caps = {(c.instance_id, c.capability): c for c in desc.capabilities}
        for cap in desc.capabilities:
            catalogue.validate(cap)
        for name in ('move_joints', 'move_eef', 'state'):
            assert caps['arm1', name].contract == caps['arm2', name].contract
            assert caps['arm1', name].binding_digest != caps['arm2', name].binding_digest
        assert all(d.identity.scope and d.identity.local_id for d in desc.devices)
        camera = next(d for d in desc.devices if d.instance_id == 'camera.wrist1')
        assert {r.kind for r in desc.relations if r.child == camera.identity} == {'member_of', 'mounted_on'}
        assert any(t.dynamic.field == 'T_world_eef' for t in desc.transforms)
        report = dict(runtime_id=desc.runtime_id, devices=len(desc.devices), capabilities=len(desc.capabilities),
            contracts=len(desc.contracts), frames=len(desc.frames), transforms=len(desc.transforms),
            contract_validation='passed', exercised=exercise)
        if ('cam', 'rgb_stream') in caps:
            frame = await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='cam', capability='rgb_stream')])).read()
            report['video'] = dictionary(frame.samples[0].values)
            assert len(report['video']['streams']) == 3
        if not exercise:
            return report
        frame = await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id=a, capability='state')
                                                       for a in ('arm1','arm2')])).read()
        positions = {s.target.instance_id: dictionary(s.values)['joints_pos'] for s in frame.samples}
        targets = [pb.WriteTarget(instance_id=a, capability='move_joints',
            expected_contract=caps[a,'move_joints'].contract,
            expected_binding_digest=caps[a,'move_joints'].binding_digest,
            values={'joint_positions': positions[a], 'completion': 'commands_sent'}) for a in ('arm1','arm2')]
        request_id = 'public-model-' + uuid.uuid4().hex
        events = []
        call = client.write(timeout=90)
        try:
            await call.write(pb.WriteInput(request_id=request_id, sequence=1, targets=targets))
            async for event in call:
                events.append({'type': event.type, 'sequence': event.operation.executed_sequence})
                if event.type == 'progress':
                    assert set(dictionary(event.operation.result)['feedback']) == {'arm1', 'arm2'}
                    if event.operation.executed_sequence == 3:
                        call.cancel()
                        break
                    await call.write(pb.WriteInput(request_id=request_id,
                        sequence=event.operation.executed_sequence + 1, targets=targets))
        finally:
            call.cancel()
        operation = None
        query = client.read(pb.ReadRequest(mode=pb.CONTINUOUS,
            operation=pb.OperationQuery(request_id=request_id)), timeout=60)
        try:
            async for frame in query:
                operation = dictionary(frame.operation)
        finally:
            query.cancel()
        assert operation and operation['status'] == 'cancelled', operation
        assert int(operation['executed_sequence']) == 3
        recording = operation['result']['recording']
        assert recording['status'] == 'saved' and len(recording['files']) == 3
        report.update(request_id=request_id, events=events, terminal=operation['status'],
            executed_sequence=operation['executed_sequence'], recording={k:v for k,v in recording.items()
                                                                       if k != 'keyframes'})
        final = await client.describe()
        assert final.status.healthy and not final.status.busy
        report['final_healthy_idle'] = True
        return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', required=True)
    parser.add_argument('--runtime-id', required=True, help='Expected runtime ID of the isolated simulator')
    parser.add_argument('--exercise', action='store_true')
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(verify(args.address, args.runtime_id, args.exercise))
    args.report.write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    print(json.dumps({k:v for k,v in result.items() if k not in ('recording','video')}, ensure_ascii=False))
