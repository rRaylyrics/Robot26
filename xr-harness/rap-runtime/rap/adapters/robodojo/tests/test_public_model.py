"""RoboDojo contract identity, public graph and native stream descriptors."""
import asyncio
from copy import deepcopy
import grpc
import pytest
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.contracts import Catalogue, expand
from rap.model import dictionary, struct
from rap.protocol import rap_pb2 as pb
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, running

def test_dual_arm_contract_identity_survives_different_joint_counts():
    worker = FakeWorker()
    worker.info = deepcopy(worker.info)
    worker.info['arm_joint_counts']['arm2'] = 7
    adapter = RoboDojoAdapter(worker)
    caps = {(c.instance_id, c.capability): c for c in adapter.capabilities}
    left, right = caps['arm1', 'move_joints'], caps['arm2', 'move_joints']
    assert left.contract == right.contract
    assert left.parameters['joint_count'] == 6
    assert right.parameters['joint_count'] == 7
    catalogue = Catalogue()
    for body in adapter.contracts:
        catalogue.add(body)
    for cap in adapter.capabilities:
        catalogue.validate(cap)
    right.definition.semantics['joint_unit'] = 'degrees'
    with pytest.raises(ValueError, match='specialization'):
        catalogue.validate(right)


def test_describe_public_graph_and_contract_pin_before_native_effect():
    async def scenario():
        worker = FakeWorker()
        async with running(worker) as (runtime, client):
            desc = await client.describe()
            caps = {(c.instance_id, c.capability): c for c in desc.capabilities}
            left, right = caps['arm1', 'move_eef'], caps['arm2', 'move_eef']
            assert left.contract == right.contract
            assert left.binding_digest != right.binding_digest
            assert left.binding.revision
            assert not left.evidence  # simulated is not a conformance verdict
            camera = next(d for d in desc.devices if d.instance_id == 'camera.wrist1')
            edges = [r for r in desc.relations if r.child == camera.identity]
            assert {r.kind for r in edges} == {'member_of', 'mounted_on'}
            assert any(t.dynamic.field == 'T_world_eef' for t in desc.transforms)
            for cap in desc.capabilities:
                body = next(c for c in desc.contracts if c.identity == cap.contract)
                assert expand(dictionary(body.template), dictionary(cap.parameters)) == dictionary(cap.definition)
            async def request():
                yield pb.WriteInput(request_id='bad-type-pin', sequence=1, targets=[pb.WriteTarget(
                    instance_id='arm1', capability='move_eef',
                    values=struct({'target_pose': [0, 0, .51, 0, 0, 0, 1]}),
                    expected_contract=pb.ContractRef(uri=left.contract.uri, digest='sha256:stale'))])
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                async for event in client.write(request()):
                    assert event.type == 'failed' and event.operation.status == 'failed'
            assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert worker.steps == 0
    asyncio.run(scenario())


def test_camera_stream_group_reads_descriptors_without_snapshot():
    worker = FakeWorker()
    worker.info = deepcopy(worker.info)
    cameras = ('camera.front', 'camera.wrist1', 'camera.wrist2')
    worker.info['rgb_streams'] = {c: {'url': 'http://localhost/' + c, 'instance_id': c,
        'transport': 'http', 'encoding': 'mjpeg', 'media_type': 'multipart/x-mixed-replace',
        'max_rate_hz': 25} for c in cameras}
    adapter = RoboDojoAdapter(worker)
    sample, = adapter.read([pb.TargetRef(instance_id='cam', capability='rgb_stream')])
    assert len(sample.values['streams']) == 3
    assert worker.calls == []
    assert any(c.instance_id == 'cam' and c.capability == 'rgb_stream' for c in adapter.capabilities)
