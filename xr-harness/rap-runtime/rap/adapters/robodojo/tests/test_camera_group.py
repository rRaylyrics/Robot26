"""Aggregate RGB uses one capture and leaves installation geometry independent of the tree."""
import asyncio
import base64

import grpc
from jsonschema import Draft202012Validator
import numpy as np
import pytest

from rap.tests.support.mock import PIXEL
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.constants import CAMERAS
from rap.adapters.robodojo.camera_geometry import pose_matrix
from rap.debug.server import plain, previews
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, running


class CameraWorker(FakeWorker):
    def call(self, method, **params):
        result = super().call(method, **params)
        if method == 'snapshot':
            result['images'] = {c: base64.b64encode(PIXEL).decode() for c in CAMERAS}
        return result


def test_group_contract_one_capture_and_unchanged_mounts():
    async def scenario():
        worker = CameraWorker()
        async with running(worker) as (_, client):
            desc = await client.describe()
            devices = {d.instance_id: d for d in desc.devices}
            assert devices['cam'].type == 'camera_group' and devices['cam'].parent_id == 'robot'
            assert all(devices[c].parent_id == 'cam' for c in CAMERAS)
            caps = {(c.instance_id, c.capability): c for c in desc.capabilities}
            aggregate = caps['cam', 'rgb']
            assert aggregate.definition.access == 'read' and not aggregate.resources
            assert {(d.target.instance_id, d.target.capability) for d in aggregate.dependencies} == {(c, 'rgb') for c in CAMERAS}
            assert ('cam', 'state') not in caps
            mount = dictionary(caps['camera.wrist1', 'camera_geometry'].definition.semantics)['calibration']['mount']
            assert mount['parent_frame'] == 'arm1.tcp'  # logical regrouping does not remount hardware
            targets = [('cam', 'rgb'), ('arm1', 'state'), ('arm2', 'state')]
            targets += [(c, cap) for c in CAMERAS for cap in ('rgb', 'camera_geometry')]
            frame = await client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id=i, capability=c) for i, c in targets])).read()
            assert len(frame.samples) == len(targets)
            assert len([call for call in worker.calls if call[0] == 'snapshot']) == 1
            by_id = {(s.target.instance_id, s.target.capability): s for s in frame.samples}
            sample = by_id['cam', 'rgb']; value = dictionary(sample.values)
            Draft202012Validator(dictionary(aggregate.definition.output)).validate(value)
            assert sample.encoding == 'application/json' and not sample.frame_id
            assert [i['target']['instance_id'] for i in value['images']] == list(CAMERAS)
            assert value['capture_id'] == dictionary(by_id['arm1', 'state'].values)['capture_id']
            for image in value['images']:
                c = image['target']['instance_id']
                assert base64.b64decode(image['data']) == by_id[c, 'rgb'].data == PIXEL
                assert image['timestamp_unix_ns'] == str(sample.timestamp_unix_ns)
                assert image['frame_id'] == by_id[c, 'rgb'].frame_id
                assert value['capture_id'] == dictionary(by_id[c, 'camera_geometry'].values)['capture_id']
            # Test Tool's HTTP receipt previews the collection as three source-labelled images.
            preview = previews({'messages': [plain(pb.DataFrame(samples=[sample]))]})
            assert len(preview) == 3
            assert {p['label'] for p in preview} == {c + '.rgb' for c in CAMERAS}
            assert worker.steps == 0
    asyncio.run(scenario())


@pytest.mark.parametrize('fault', ['missing', 'empty'])
def test_incomplete_group_fails_without_partial_delivery(fault):
    class Broken(CameraWorker):
        def call(self, method, **params):
            result = super().call(method, **params)
            if method == 'snapshot':
                if fault == 'missing': del result['images']['camera.wrist2']
                else: result['images']['camera.wrist2'] = ''
            return result
    async def scenario():
        async with running(Broken()) as (_, client):
            call = client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='cam', capability='rgb')]))
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await call.read()
            assert error.value.code() == grpc.StatusCode.UNAVAILABLE
    asyncio.run(scenario())


def test_group_continuous_read_cancellation_and_camera_health():
    async def scenario():
        worker = CameraWorker()
        async with running(worker) as (runtime, client):
            call = client.read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='cam', capability='rgb')], mode=pb.CONTINUOUS, rate_hz=20))
            try:
                frames = [await call.read() for _ in range(3)]
                assert [f.sequence for f in frames] == [1, 2, 3]
                assert all(len(dictionary(f.samples[0].values)['images']) == 3 for f in frames)
            finally: call.cancel()
            assert worker.steps == 0
        class Offline(CameraWorker):
            def call(self, method, **params):
                result = super().call(method, **params)
                if method == 'env_state': result['camera_error'] = 'camera capture failed'
                return result
        statuses = RoboDojoAdapter(Offline()).status()
        assert statuses['cam.rgb'] == ('unavailable', 'camera capture failed')
    asyncio.run(scenario())


    # The camera group has no physical frame; no T_world_cam is needed.
