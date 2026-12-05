#!/usr/bin/env python3
"""Describe and Read only; never submit Write, Stop, Reset or home."""
import argparse
import hashlib
import json
from pathlib import Path
import time

import grpc
import rap
from rap.protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def require(condition, message):
    if not condition:
        raise ValueError(message)


def probe(address, revision=None, max_age_ms=2000):
    manifest = Path(__file__).with_name('source-manifest.json')
    source_files = None
    if manifest.exists():
        expected = json.loads(manifest.read_text())
        if revision is not None:
            require(expected['revision'] == revision, 'image source manifest revision differs')
        revision = expected['revision']
        root = Path(rap.__file__).resolve().parent
        for name, digest in expected['files'].items():
            path = root / name
            require(path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest, f'installed RAP source differs: {name}')
        source_files = len(expected['files'])
    with grpc.insecure_channel(address) as channel:
        client = rpc.RAPStub(channel)
        deadline = time.monotonic() + 30
        while True:
            try:
                description = client.Describe(pb.DescribeRequest(), timeout=5)
                break
            except grpc.RpcError as exc:
                if exc.code() != grpc.StatusCode.UNAVAILABLE or time.monotonic() >= deadline:
                    raise
                time.sleep(.5)
        require(description.protocol_version == '3' and description.status.healthy, 'RAP v3 not healthy')
        revisions = sorted({cap.binding.revision for cap in description.capabilities})
        if revision is not None:
            require(revisions == [revision], f'RAP revision differs: {revisions}')
        kinds = {device.instance_id: device.type for device in description.devices}
        caps = [cap for cap in description.capabilities if cap.definition.access == 'read'
                and ((cap.capability == 'state' and kinds.get(cap.instance_id) == 'arm')
                     or (cap.capability == 'rgb' and kinds.get(cap.instance_id) == 'camera'))]
        if not caps:
            caps = [cap for cap in description.capabilities if cap.definition.access == 'read'][:1]
        require(caps, 'no readable capabilities')
        request = pb.ReadRequest(mode=pb.ONCE, targets=[pb.TargetRef(
            instance_id=cap.instance_id, capability=cap.capability) for cap in caps])
        # A second diagnostics client can meet the runtime's stream limit.
        # Retry this read only, and always release its stream explicitly.
        for attempt in range(6):
            call = client.Read(request, timeout=20)
            try:
                frame = next(call)
                break
            except grpc.RpcError as exc:
                if exc.code() != grpc.StatusCode.RESOURCE_EXHAUSTED or attempt == 5:
                    raise
                time.sleep(.25 * (attempt + 1))
            finally:
                call.cancel()
        rows = [dict(instance=sample.target.instance_id, capability=sample.target.capability,
                     age_ms=round((time.time_ns() - sample.timestamp_unix_ns) / 1e6, 1), bytes=len(sample.data))
                for sample in frame.samples]
        expected = {(cap.instance_id, cap.capability) for cap in caps}
        require({(row['instance'], row['capability']) for row in rows} == expected, 'incomplete Read')
        require(all(-1000 <= row['age_ms'] <= max_age_ms for row in rows), 'stale sensor data or clock skew')
        return dict(runtime_id=description.runtime_id, revision=revisions[0] if len(revisions) == 1 else None,
                    revisions=revisions, healthy=True,
                    busy=description.status.busy, devices=len(description.devices),
                    capabilities=len(description.capabilities), reads=rows, source_files_matched=source_files,
                    scope='Describe/Read only; not physical motion or WHEP playback acceptance')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', required=True)
    parser.add_argument('--revision', help='Require this source revision when checking a managed image')
    parser.add_argument('--max-age-ms', type=float, default=2000)
    args = parser.parse_args()
    print(json.dumps(probe(args.address, args.revision, args.max_age_ms), indent=2))
