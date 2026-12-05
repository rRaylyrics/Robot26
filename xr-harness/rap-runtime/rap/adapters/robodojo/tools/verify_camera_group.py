"""Read-only native verification of cam.rgb, same-capture geometry and Read cancellation."""
import argparse
import asyncio
import base64
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb

CAMERAS = ('camera.front', 'camera.wrist1', 'camera.wrist2')


async def verify(address):
    async with Client(address) as client:
        desc = await client.describe(timeout=10)
        devices = {d.instance_id: d for d in desc.devices}
        assert devices['cam'].type == 'camera_group'
        assert all(devices[c].parent_id == 'cam' for c in CAMERAS)
        caps = {(c.instance_id, c.capability): c for c in desc.capabilities}
        assert ('cam', 'state') not in caps
        assert {d.target.instance_id for d in caps['cam', 'rgb'].dependencies} == set(CAMERAS)

        async def environment():
            frame = await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='environment', capability='state')]), timeout=10).read()
            return dictionary(frame.samples[0].values)

        before = await environment()
        targets = [('cam', 'rgb'), ('arm1', 'state'), ('arm2', 'state')]
        targets += [(c, k) for c in CAMERAS for k in ('rgb', 'camera_geometry')]
        frame = await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id=i, capability=k) for i, k in targets]), timeout=20).read()
        samples = {(s.target.instance_id, s.target.capability): s for s in frame.samples}
        group = dictionary(samples['cam', 'rgb'].values)
        assert len(group['images']) == 3
        assert {i['target']['instance_id'] for i in group['images']} == set(CAMERAS)
        assert len({s.timestamp_unix_ns for s in frame.samples}) == 1
        images = {}
        for image in group['images']:
            camera = image['target']['instance_id']
            data = base64.b64decode(image['data'], validate=True)
            assert data == samples[camera, 'rgb'].data
            assert image['timestamp_unix_ns'] == str(samples[camera, 'rgb'].timestamp_unix_ns)
            geometry = dictionary(samples[camera, 'camera_geometry'].values)
            assert geometry['capture_id'] == group['capture_id']
            pixels = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            assert pixels is not None and pixels.shape[:2] == (geometry['height'], geometry['width'])
            images[camera] = dict(shape=list(pixels.shape), png_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        residuals = {}
        matrix = lambda values: np.asarray(values).reshape(4, 4)
        head = dictionary(caps['camera.front', 'camera_geometry'].definition.semantics)['calibration']['mount']
        for arm in ('arm1', 'arm2'):
            state = dictionary(samples[arm, 'state'].values)
            assert state['capture_id'] == group['capture_id']
            camera = 'camera.' + arm + '_wrist'
            mount = dictionary(caps[camera, 'camera_geometry'].definition.semantics)['calibration']['mount']
            assert mount['parent_frame'] == arm + '.tcp' and head['parent_frame'] == 'environment_world'
            derived = np.linalg.inv(matrix(head['T_parent_camera'])) @ matrix(state['T_world_tcp']) @ matrix(mount['T_parent_camera'])
            direct = np.linalg.inv(matrix(dictionary(samples['camera.front', 'camera_geometry'].values)['T_world_camera'])) @ matrix(dictionary(samples[camera, 'camera_geometry'].values)['T_world_camera'])
            residuals[arm] = float(np.abs(derived - direct).max())
            assert residuals[arm] < 1e-5
        call = client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='cam', capability='rgb')], mode=pb.CONTINUOUS, rate_hz=5), timeout=15)
        try:
            frames = [await call.read() for _ in range(3)]
            assert [f.sequence for f in frames] == [1, 2, 3]
            assert all(len(dictionary(f.samples[0].values)['images']) == 3 for f in frames)
        finally:
            call.cancel()
        assert before == await environment(), 'Read changed environment state'
        return dict(runtime_id=desc.runtime_id, protocol=desc.protocol_version,
                    devices=len(desc.devices), capabilities=len(desc.capabilities),
                    capture_id=group['capture_id'], images=images,
                    transform_max_abs_error=residuals, continuous_frames=3,
                    cancelled_original_read=True, read_only=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', default='127.0.0.1:53178')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    result = json.dumps(asyncio.run(verify(args.address)), indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(result + '\n')
    print(result)
