"""Public read-only camera collection checks; never sends Write or fault injection."""
import argparse
import asyncio
import base64
import json
from pathlib import Path

import grpc
from jsonschema import Draft202012Validator

from .core import Run, sha256, suite_pin, validate_report
from ..client import Client
from ..contracts import Catalogue
from ..declarations import binding_digest
from ..model import dictionary
from ..protocol import rap_pb2 as pb
from ..verification import current_conditions


def require(condition, message):
    if not condition:
        raise ValueError(message)


async def once(client, targets, timeout):
    call = client.read(pb.ReadRequest(targets=targets), timeout=timeout)
    try:
        frame = await call.read()
        require(frame is not grpc.aio.EOF, 'ONCE returned no frame')
        require(await call.read() is grpc.aio.EOF, 'ONCE returned multiple frames')
        require(await call.code() == grpc.StatusCode.OK, 'ONCE did not complete successfully')
        return frame
    finally:
        call.cancel()


def validate_frame(frame, cap, members, *, with_leaves=False):
    # Decode with the same pinned runner in CLI and tests. Decoder availability
    # is mandatory: missing OpenCV is a failed case, never a skipped green.
    import cv2
    import numpy as np
    expected = {(cap.instance_id, cap.capability)}
    if with_leaves:
        expected.update((m.instance_id,m.capability) for m in members)
    samples = {(s.target.instance_id,s.target.capability): s for s in frame.samples}
    require(len(samples) == len(frame.samples) and set(samples) == expected, 'incomplete or duplicate response targets')
    sample = samples[cap.instance_id,cap.capability]
    require(sample.encoding == 'application/json', 'group encoding must be application/json')
    value = dictionary(sample.values)
    Draft202012Validator(dictionary(cap.definition.output)).validate(value)
    images = value['images']
    require(len(images) == len(members), 'missing or extra camera member')
    declared = {(m.instance_id,m.capability) for m in members}
    actual, stamps, clocks, decoded = set(), [], set(), []
    for image in images:
        key = (image['target']['instance_id'],image['target']['capability'])
        require(key not in actual and key in declared, 'duplicate or undeclared camera member')
        actual.add(key)
        stamp = int(image['timestamp_unix_ns'])
        require(stamp > 0 and str(stamp) == image['timestamp_unix_ns'], 'timestamp must be a positive decimal string')
        require(image['clock_id'] and image['timestamp_source'], 'missing source clock metadata')
        stamps.append(stamp)
        clocks.add(image['clock_id'])
        raw = base64.b64decode(image['data'],validate=True)
        encoding = image['encoding']
        require(encoding in ('png','image/png','jpeg','jpg','image/jpeg'), 'unsupported declared RGB encoding')
        signature = b'\x89PNG\r\n\x1a\n' if 'png' in encoding else b'\xff\xd8\xff'
        require(raw.startswith(signature), 'declared image encoding differs from its bytes')
        pixels = cv2.imdecode(np.frombuffer(raw,dtype=np.uint8),cv2.IMREAD_UNCHANGED)
        require(pixels is not None and pixels.size > 0 and pixels.ndim == 3 and pixels.shape[2] == 3,
                'RGB image cannot be decoded as three channels')
        if with_leaves:
            leaf = samples[key]
            require(leaf.data == raw, 'group bytes differ from same-request leaf')
            for field in ('encoding','frame_id','clock_id','timestamp_source'):
                require(getattr(leaf,field) == image[field], 'group/leaf metadata mismatch: '+field)
            require(leaf.timestamp_unix_ns == stamp, 'group/leaf source time differs')
        decoded.append(dict(target=image['target'],sha256=sha256(raw),shape=list(pixels.shape),
                            timestamp_unix_ns=str(stamp),clock_id=image['clock_id']))
    require(actual == declared and len(clocks) == 1, 'member identities or source clocks differ')
    require(sample.clock_id in clocks and sample.timestamp_unix_ns == min(stamps), 'group clock/time misrepresents members')
    skew_ms = (max(stamps)-min(stamps))/1e6
    if cap.contract.uri == 'rap://robodojo/rgb-group/v3':
        require(skew_ms == 0 and value['capture_id'] and value['episode_id'], 'same-capture group lacks capture identity or aligned times')
    else:
        require(skew_ms <= 100 and value['synchronization'] == 'bounded_skew', 'bounded-skew group violates timing contract')
        require(value['skew_ms'] == skew_ms, 'reported skew differs from actual source skew')
    return dict(images=decoded,skew_ms=skew_ms)


async def run(client, *, instance_id='cam', capability='rgb', timeout=15, valid_for_s=3600):
    description = await client.describe(timeout=timeout)
    found = [c for c in description.capabilities if (c.instance_id,c.capability) == (instance_id,capability)]
    require(len(found) == 1, 'expected one declared RGB collection capability')
    cap = found[0]
    catalogue = Catalogue()
    for body in description.contracts:
        catalogue.add(body)
    catalogue.validate(cap)
    require(cap.binding_digest == binding_digest(cap), 'invalid binding pin')
    require(catalogue.contracts[cap.contract.uri].conformance_suite == suite_pin(), 'contract does not declare this pinned suite')
    require(cap.definition.access == 'read', 'suite accepts read capabilities only')
    members = [pb.TargetRef(**m) for m in dictionary(cap.definition.semantics)['members']]
    require(members and len({(m.instance_id,m.capability) for m in members}) == len(members), 'invalid member declaration')
    require(all(m.instance_id != instance_id and m.capability == 'rgb' for m in members), 'invalid RGB leaf reference')
    target = pb.TargetRef(instance_id=instance_id,capability=capability)
    assessment = Run(cap,valid_for_s=valid_for_s)

    async def grouped():
        frame = await once(client,[target,*members],timeout)
        return validate_frame(frame,cap,members,with_leaves=True)

    async def continuous():
        rate = min(5, dictionary(cap.definition.semantics).get('max_rate_hz',20))
        call = client.read(pb.ReadRequest(targets=[target],mode=pb.CONTINUOUS,rate_hz=rate),timeout=timeout)
        previous, frames = {}, []
        try:
            for _ in range(3):
                frame = await call.read()
                require(frame is not grpc.aio.EOF, 'continuous stream ended before three frames')
                detail = validate_frame(frame,cap,members)
                for image in detail['images']:
                    key = image['target']['instance_id']
                    stamp = int(image['timestamp_unix_ns'])
                    require(stamp >= previous.get(key,0), 'source timestamp moved backwards')
                    previous[key] = stamp
                frames.append(detail)
            call.cancel()
            require(await call.code() == grpc.StatusCode.CANCELLED, 'original Read was not cancelled')
        finally:
            call.cancel()
        validate_frame(await once(client,[target],timeout),cap,members)
        return dict(frames=frames,cancel_status='CANCELLED',subsequent_read='completed')

    async def reject(request):
        call = client.read(request,timeout=timeout)
        try:
            try:
                await call.read()
            except grpc.aio.AioRpcError as exc:
                require(exc.code() == grpc.StatusCode.INVALID_ARGUMENT, 'wrong error status: '+exc.code().name)
                return dict(code=exc.code().name,detail=exc.details())
            raise ValueError('invalid request returned data or completed without rejection')
        finally:
            call.cancel()

    async def stable():
        after = await client.describe(timeout=timeout)
        current = [c for c in after.capabilities if c.identity == cap.identity]
        require(len(current) == 1, 'capability identity changed during suite')
        latest = current[0]
        require(latest.binding_digest == cap.binding_digest == binding_digest(latest), 'binding changed during suite')
        require(current_conditions(latest) == current_conditions(cap), 'conditions changed during suite')
        return dict(binding_digest=cap.binding_digest)

    await assessment.case('group_and_leaf',grouped)
    await assessment.case('continuous_cancel',continuous)
    await assessment.case('invalid_options',lambda: reject(pb.ReadRequest(targets=[target],options={'__invalid_suite_option__':True})))
    await assessment.case('duplicate_targets',lambda: reject(pb.ReadRequest(targets=[target,target])))
    await assessment.case('invalid_rate',lambda: reject(pb.ReadRequest(targets=[target],mode=pb.CONTINUOUS,rate_hz=-1)))
    await assessment.case('binding_stable',stable)
    return validate_report(assessment.report())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address',required=True)
    parser.add_argument('--instance-id',default='cam')
    parser.add_argument('--capability',default='rgb')
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--timeout',type=float,default=15)
    parser.add_argument('--valid-for-s',type=int,default=3600)
    args = parser.parse_args()
    async def execute():
        async with Client(args.address) as client:
            return await run(client,instance_id=args.instance_id,capability=args.capability,
                             timeout=args.timeout,valid_for_s=args.valid_for_s)
    report = asyncio.run(execute())
    # Never silently replace the artifact to which an existing evidence hash refers.
    with args.output.open('x') as output:
        output.write(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    print(json.dumps(dict(verdict=report['verdict'],cases=len(report['cases']),
                         suite=report['suite'],report=str(args.output))))
    return 0 if report['verdict'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
