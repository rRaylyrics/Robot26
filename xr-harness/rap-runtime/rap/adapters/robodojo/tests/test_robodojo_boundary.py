from rap.tests.support.client_helpers import collect_write, read_frame, read_stream
from rap.tests.support.client_helpers import control, describe_env, get_env_state, reset_env, set_recording, watch_status
"""Boundary regressions for the clean RoboDojo adapter (no Isaac physics)."""
import asyncio
from copy import deepcopy
import socket
import struct
from types import SimpleNamespace

import grpc
import numpy as np
import pytest

from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.engine import RoboDojoEngine
from rap.adapters.robodojo import camera_geometry, worker as worker_module
from rap.adapters.robodojo.transport import send, receive, MAX_MESSAGE, Channel
from rap.model import dictionary, validate_devices, struct as rap_struct
from rap.protocol import rap_pb2 as pb
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, move, running
from rap.adapters.robodojo.tests.test_robodojo_engine import engine


def test_loaded_asset_tree_and_dynamic_joint_contract():
    native = engine()
    native.robots[0].arm_joints_name.append('seventh')
    native.env.camera_manager = SimpleNamespace(camera_names=[['cam_head', 'cam_left_wrist', 'cam_right_wrist']])
    tree = native.devices()
    info = deepcopy(FakeWorker.info)
    info.update(devices=tree, arm_joint_counts={'arm1': 7, 'arm2': 6})
    adapter = RoboDojoAdapter(SimpleNamespace(info=info))
    validate_devices(adapter.devices, adapter.capabilities)
    assert len(tree) == 22  # root, 2 arms, 13 joints, 2 grippers, camera group, 3 cameras
    assert next(d for d in tree if d['instance_id'] == 'arm1.seventh')['parent_id'] == 'arm1'
    assert next(d for d in tree if d['instance_id'] == 'gripper1')['parent_id'] == 'arm1'
    assert not any(d['parent_id'].endswith('.gripper') for d in tree)
    assert not any(c.instance_id == 'arm1.seventh' for c in adapter.capabilities)
    async def scenario():
        worker = FakeWorker()
        worker.info = info
        async with running(worker) as (_, client):
            target = [{'instance_id': 'arm1', 'capability': 'move_joints', 'values': {'joint_positions': [0]*7}}]
            assert (await collect_write(client, target)).status == 'succeeded'
            target[0]['values']['joint_positions'] = [0]*6
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, target)
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    asyncio.run(scenario())


def test_owner_captures_rgbd_and_state_once_without_advancing_physics(monkeypatch):
    from rap.adapters.robodojo.constants import CAMERAS
    native = engine()
    native.control_dt_s = .04
    native.task, native.seed, native.instruction = 'test', 0, 'test'
    reads = []
    native.obs = SimpleNamespace(
        render_for_capture=lambda: reads.append('render'),
        get_obs=lambda **kw: reads.append('capture') or {0: {'vision': {
            name: {'color': np.zeros((8, 8, 3), np.uint8), 'depth': np.ones((8, 8), np.float32)}
            for name in CAMERAS.values()}}})
    monkeypatch.setattr(camera_geometry, 'camera_metadata', lambda *a, **kw: {'camera.front': dict(kw)})
    snapshot = native.snapshot()
    assert reads == ['render', 'capture']
    assert native.steps == native.physics_steps == 0
    assert set(snapshot['rgb']) == set(snapshot['depth']) == set(CAMERAS)
    assert int(snapshot['camera_geometry']['camera.front']['timestamp_unix_ns']) == snapshot['timestamp_unix_ns']
    assert snapshot['arms']['left']['capture_id'] == snapshot['camera_geometry']['camera.front']['capture_id']


def test_gripper_completion_ignores_unrequested_eef_pose():
    native = engine()
    native.prepare([dict(instance_id='gripper1', capability='set_gripper_position', action={'position': 1})])
    state = native.arms()
    state['left']['end_pose'][0] += .1
    native.arms = lambda: deepcopy(state)
    feedback = native.feedback()
    assert feedback['target_reached']
    assert feedback['feedback']['gripper1']['position_error_m'] == pytest.approx(.1)


def test_recording_start_failure_does_not_retry_or_fail_completed_motion():
    class BrokenVideo(FakeWorker):
        def call(self, method, **params):
            if method == 'start_action_recording':
                raise RuntimeError('disk full')
            return super().call(method, **params)
    async def scenario():
        worker = BrokenVideo()
        async with running(worker) as (_, client):
            first = await collect_write(client, move(), request_id='video-failure')
            assert first.status == 'succeeded'
            assert dictionary(first.result)['recording']['error'] == 'disk full'
            replay = await collect_write(client, move(), request_id='video-failure')
            assert first == replay and worker.steps == 2
    asyncio.run(scenario())


def test_cancel_before_execution_does_not_inherit_previous_recording_error():
    adapter = RoboDojoAdapter(FakeWorker())
    adapter.recording_error = ('old-action', 'old disk error')
    record = adapter.finish_action(SimpleNamespace(action_id='new-action'))['recording']
    assert record.get('error') != 'old disk error'


def test_worker_framing_and_invalid_size():
    a, b = socket.socketpair()
    try:
        send(a, {'method': 'snapshot', 'params': {'images': False}})
        assert receive(b) == {'method': 'snapshot', 'params': {'images': False}}
        a.sendall(struct.pack('!I', MAX_MESSAGE + 1))
        with pytest.raises(ValueError, match='32 MiB'):
            receive(b)
        with pytest.raises(ValueError):
            send(a, {'bad': float('nan')})
    finally:
        a.close()
        b.close()


def test_timed_out_worker_is_not_reused():
    from unittest.mock import Mock
    process = Channel.__new__(Channel)
    import threading
    process.lock = threading.Lock()
    process.closed = False
    process.error = ''
    process.socket = Mock()
    process.socket.recv.side_effect = TimeoutError('late reply')
    process.terminate = Mock()
    with pytest.raises(TimeoutError):
        process.call('tick')
    assert process.closed
    assert process.error == 'tick: TimeoutError: late reply'
    process.terminate.assert_called_once()
    process.socket.close.assert_called_once()
    with pytest.raises(RuntimeError, match='closed'):
        process.call('snapshot')


@pytest.mark.parametrize('closed,exit_code,reason', [
    (True, -15, 'plan: TimeoutError: late reply'),
    (False, -9, ''),
])
def test_control_failure_is_not_hidden_by_live_state_reader(closed, exit_code, reason):
    from rap.adapters.robodojo.transport import WorkerProcess
    native = WorkerProcess.__new__(WorkerProcess)
    native.info = deepcopy(FakeWorker.info)
    cached = FakeWorker()
    native.channels = {
        'control': SimpleNamespace(closed=closed, error=reason,
                                   process=SimpleNamespace(poll=lambda: exit_code)),
        'state': cached,
    }
    # Preserve the recorded episode/score for diagnosis, but report unavailable.
    state = native.call('env_snapshot', include_score=True)
    assert state['episode_id'] == 'e0' and state['steps'] == 0
    assert state['score']['score'] == 0
    assert not state['ready'] and state['error'] == (reason or 'control worker exited (-9)')
    assert cached.call('env_state')['ready']  # cached input was not mutated
    adapter = RoboDojoAdapter(native)
    assert all(v[0] == 'unavailable' for v in adapter.status().values())
    from rap.runtime import Runtime
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
    assert not asyncio.run(runtime.status()).healthy
    assert native.call('snapshot')['arms']['left']['episode_id'] == 'e0'


def test_unvalidated_isaac60_is_rejected_before_any_simulator_import(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_module.importlib.metadata, 'version', lambda _: '6.0.0.1')
    with pytest.raises(RuntimeError, match='5.1 or 6.1 required'):
        worker_module.launch('cuda:0', tmp_path)


@pytest.mark.parametrize('extra', [{'steps': 1}, {'duration': 1}, {'sources': []}, {'legacy': True}])
def test_obsolete_action_fields_are_not_silently_accepted(extra):
    async def scenario():
        worker = FakeWorker()
        async with running(worker) as (_, client):
            targets = move()
            targets[0]['values'].update(extra)
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, targets)
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert not any(name == 'prepare' for name, _ in worker.calls)
    asyncio.run(scenario())


def test_robodojo_public_streams_and_env_recording(tmp_path):
    import grpc
    from rap.adapters.robodojo.tests.test_action_recording import RecordingWorker, assert_video
    async def scenario():
        worker = RecordingWorker(tmp_path)
        async with running(worker) as (_, client):
            await describe_env(client)
            watch = watch_status(client)
            reads = read_stream(client, targets=[pb.TargetRef(instance_id='arm1', capability='state')], rate_hz=20)
            try:
                assert (await watch.read()).runtime.healthy
                assert (await reads.read()).samples[0].target.instance_id == 'arm1'
                assert (await reads.read()).sequence == 2
            finally:
                watch.cancel()
                reads.cancel()
            await reset_env(client, request_id='public-reset')
            await get_env_state(client, include_score=True)
            manual = dictionary(await set_recording(client, True))
            assert dictionary(await set_recording(client, True)) == manual
            result = await collect_write(client, move())
            assert result.status == 'succeeded'
            auto = dictionary(result.result)['recording']
            manual = dictionary(await set_recording(client, False))
            assert_video(auto, 3)
            assert_video(manual, 3)
            assert auto['recording_id'] != manual['recording_id']
            assert dictionary(await set_recording(client, False)) == manual
            # Start another stream without finishing its input, then cancel it.
            call = client.write()
            await call.write(pb.WriteInput(request_id='open-stream', sequence=1, targets=[
                pb.WriteTarget(instance_id='gripper1', capability='set_gripper_position',
                    values=rap_struct({'position': 1}))]))
            action_id = (await call.read()).operation.operation_id
            with pytest.raises(grpc.aio.AioRpcError) as unsupported:
                await control(client, pause=pb.OperationQuery(operation_id=action_id))
            assert unsupported.value.code() == grpc.StatusCode.UNIMPLEMENTED
            cancelled = await control(client, cancel=pb.OperationQuery(operation_id=action_id))
            assert cancelled.operation.status == 'cancelled'
            call.cancel()
            assert (await control(client, stop=pb.StopRequest(reason='test completed'))).HasField('stopped')
    asyncio.run(scenario())


def test_missing_native_camera_rejects_false_discovery():
    native = engine()
    native.env.camera_manager = SimpleNamespace(camera_names=[['cam_head']])
    with pytest.raises(ValueError, match='missing cameras'):
        native.devices()


@pytest.mark.parametrize('field,value', [
    ('joint_positions', [0]*5), ('joint_positions', [float('nan')]*6),
    ('gripper', float('inf')), ('gripper', True), ('gripper', '1'),
])
def test_input_validation_happens_once_in_runtime_before_worker(field, value):
    async def scenario():
        worker = FakeWorker()
        async with running(worker) as (_, client):
            action = {'joint_positions': [0]*6, field: value}
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, [dict(instance_id='arm1', capability='move_joints', values=action)])
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert not any(name == 'prepare' for name, _ in worker.calls)
    asyncio.run(scenario())


def test_gripper_node_read_control_and_old_arm_route_rejected():
    async def scenario():
        worker = FakeWorker()
        async with running(worker) as (_, client):
            description = await client.describe(pb.DescribeRequest())
            caps = {(c.instance_id, c.capability) for c in description.capabilities}
            assert ('gripper1', 'state') in caps
            assert ('gripper1', 'set_gripper_position') in caps
            assert ('arm1', 'set_gripper_position') not in caps
            frame = await read_frame(client, targets=[{'instance_id':'gripper1','capability':'state'},
                                               {'instance_id':'arm1','capability':'state'}])
            gripper = dictionary(frame.samples[0].values)
            assert gripper['position'] == gripper['commanded_position'] == 1
            assert gripper['physical']['joint_names'] == ['joint7', 'joint8']
            assert frame.samples[0].timestamp_unix_ns == frame.samples[1].timestamp_unix_ns
            assert worker.steps == 0
            target = dict(instance_id='gripper1', capability='set_gripper_position', values={'position':.5})
            assert (await collect_write(client, [target])).status == 'succeeded'
            assert next(params['targets'][0] for name,params in worker.calls if name=='prepare') == {**{k: v for k, v in target.items() if k != 'values'}, 'action': target['values']}
            for targets,code in [([{**target,'instance_id':'arm1'}],grpc.StatusCode.NOT_FOUND),
                                 ([target,*move()],grpc.StatusCode.INVALID_ARGUMENT)]:
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await collect_write(client, targets)
                assert error.value.code() == code
            assert worker.steps == 2
    asyncio.run(scenario())


def test_gripper_native_route_holds_arm_and_reports_its_own_identity():
    native = engine()
    before = deepcopy(native.arms())
    native.prepare([dict(instance_id='gripper1', capability='set_gripper_position',
                         action={'position':.2})])
    assert native.pending['goals']['left']['joints_pos'] == before['left']['joints_pos']
    assert native.pending['goals']['right']['joints_pos'] == before['right']['joints_pos']
    assert native.pending['goals']['right']['gripper'] == before['right']['gripper_native']
    native.tick()
    assert set(native.feedback()['feedback']) == {'gripper1'}
    with pytest.raises(ValueError, match='not declared'):
        native.prepare([dict(instance_id='arm1', capability='set_gripper_position', action={'position':.2})])
