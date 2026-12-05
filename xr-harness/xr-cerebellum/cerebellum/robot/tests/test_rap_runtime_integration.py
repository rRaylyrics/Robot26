"""Opt-in real RAP v2 runtime/adapter tests; all device I/O is simulated."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys

import grpc
import pytest

from cerebellum_robot.rap_transport import RapTransport, trajectory_targets
from cerebellum_robot.motion_pb2 import GetObsRequest, SafeStopRequest
from cerebellum_robot.rap_protocol import rap_pb2 as pb


ROBODOJO_SERVER = '''
import asyncio
import base64
import io
import numpy as np
from test_robodojo import FakeWorker
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.runtime import Runtime
from rap.server import start_server
class Worker(FakeWorker):
    def call(self, method, **params):
        if method == 'describe':
            return dict(tasks=['stack_blocks'], current_task='stack_blocks')
        if method == 'stop_action_recording':
            return dict(status='saved', files=[])
        value = super().call(method, **params)
        if method == 'snapshot':
            for arm in value['arms'].values():
                arm['gripper_native'] = .7
            if params.get('depth'):
                buffer = io.BytesIO()
                np.save(buffer, np.ones((2, 2), dtype='<f4'), allow_pickle=False)
                value['depth'] = {camera: base64.b64encode(buffer.getvalue()).decode()
                                  for camera in value['images']}
        return value
async def run():
    adapter = RoboDojoAdapter(Worker())
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
    server, port = await start_server(runtime)
    print(f'port {port}', flush=True)
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(0)
        await runtime.close()
asyncio.run(run())
'''


@contextmanager
def runtime(variable, *, robodojo=False, with_address=False):
    if not os.environ.get(variable):
        pytest.skip(f'set {variable} to a RAP v2 checkout')
    root = Path(os.environ[variable])
    command = ['-c', ROBODOJO_SERVER] if robodojo else ['-m', 'rap.server', '--adapter', 'mock', '--bind', '127.0.0.1:0']
    process = subprocess.Popen([sys.executable, '-u', *command],
        env={**os.environ, 'PYTHONPATH': os.pathsep.join([str(root/'src'), str(root/'tests')])},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(15), 'runtime startup timed out'
            line = process.stdout.readline()
        match = re.search(r'port (\d+)', line)
        assert match, f'no runtime port announced: {line}'
        address = f'127.0.0.1:{match[1]}'
        with grpc.insecure_channel(address) as channel:
            transport = RapTransport(channel)
            yield (transport, address) if with_address else transport
    finally:
        process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()


def test_desktop_v2_runtime_through_platform_transport():
    with runtime('RAP_RUNTIME_ROOT') as transport:
        assert transport.describe().protocol_version == '2'
        assert transport.status().healthy
        assert len(transport.GetState().left.end_pose) == 7
        assert transport.GetObs(GetObsRequest(rgb_only=True)).camera_front.data
        targets = trajectory_targets({'steps': [[0, 0, 0, 0, 0, 0, .5]*2], 'control_dt_s': .02})
        result, _, _ = transport.execute(targets, request_id='platform-integration')
        assert result.status == 'succeeded'
        query = pb.ActionQuery(request_id='platform-integration')
        assert transport.action_status(query).action_id == result.action_id
        assert transport.control('cancel', query).status == 'succeeded'
        assert transport.SafeStop(SafeStopRequest(reason='integration')).ok


def test_robodojo_v2_adapter_env_and_motion_through_platform_transport():
    with runtime('RAP_ROBODOJO_ROOT', robodojo=True) as transport:
        assert transport.describe().protocol_version == '2'
        assert len(transport.GetState().left.end_pose) == 7
        assert transport.GetObs(GetObsRequest(rgb_only=True)).camera_front.data == b'test-jpeg'
        before = transport.env_snapshot(include_score=True)
        assert before['state']['episode_id'] == before['score']['episode_id'] == 'e0'
        result, _, _ = transport.execute([dict(instance_id='left', capability='move_eef',
            action=dict(target_pose=[0, 0, .51, 0, 0, 0, 1], steps=2))])
        assert result.status == 'succeeded'
        after = transport.env_snapshot(include_score=True)
        assert after['state']['steps'] == after['score']['steps'] == 2
        assert transport.env_reset(seed=0, expected_episode_id='e0')['episode_id'] == 'e1'
        assert transport.env_snapshot()['state']['steps'] == 0
        assert transport.SafeStop(SafeStopRequest()).ok


def test_platform_mcp_domain_and_recording_use_v2_runtime(monkeypatch):
    """Exercise newly merged native tools against the real v2 wire service."""
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / 'platform'))
    monkeypatch.syspath_prepend(str(root))
    from domains import rap as domain
    from platform_recording import _ObservationStream

    with runtime('RAP_ROBODOJO_ROOT', robodojo=True, with_address=True) as (transport, address):
        # Use independent real channels just as each HTTP/MCP request does.
        connection = {'id': 'sim', 'motion_addr': address, 'selected': True}
        monkeypatch.setattr(domain, '_connections', lambda: [connection])
        monkeypatch.setattr(domain, '_CATALOG', {'at': 0.0, 'value': None, 'key': ''})
        body, code = domain.control_rap_operation('describe', {'runtime': 'sim'})
        assert code == 200 and body['description']['protocol_version'] == '2'
        body, code = domain.control_rap_operation('status', {'runtime': 'sim'})
        assert code == 200 and body['status']['healthy']
        body, code = domain.control_rap_operation('state', {'runtime': 'sim',
            'targets': [{'instance_id': 'left', 'capability': 'state'}],
            'max_age_ms': 1000, 'max_skew_ms': 200})
        assert code == 200, body
        assert body['frame']['samples'][0]['target']['instance_id'] == 'left'
        body, code = domain.control_rap_operation('obs', {'runtime': 'sim'})
        assert code == 200, body
        assert {(s['target']['instance_id'], s['target']['capability'])
                for s in body['frame']['samples']} == {
                    (camera, capability)
                    for camera in ('camera.front', 'camera.left_wrist', 'camera.right_wrist')
                    for capability in ('rgb', 'depth')}
        assert all('data' in sample for sample in body['frame']['samples'])
        body, code = domain.control_rap_operation('obs', {'runtime': 'sim', 'targets': [
            {'instance_id': camera, 'capability': 'rgb'}
            for camera in ('camera.front', 'camera.left_wrist', 'camera.right_wrist')]})
        assert code == 200 and len(body['frame']['samples']) == 3, body
        from contextlib import nullcontext
        from types import SimpleNamespace
        monkeypatch.setattr(domain, '_srv', lambda: SimpleNamespace(
            _control_guarded=lambda *a, **kw: nullcontext()))
        action = {'runtime': 'sim', 'request_id': 'native-v2', 'targets': [
            dict(instance_id='left', capability='move_eef',
                 action=dict(target_pose=[0, 0, .51, 0, 0, 0, 1], steps=2))]}
        preview, code = domain.control_rap_operation('call', action)
        assert code == 200 and preview['preview'] and not preview['executed']
        assert transport.env_snapshot()['state']['steps'] == 0
        result, code = domain.control_rap_operation('call', {**action, 'confirm': True})
        assert code == 200 and result['status'] == 'succeeded', result
        assert transport.env_snapshot()['state']['steps'] == 2
        body, code = domain.control_rap_operation('action_status', {'runtime': 'sim',
            'request_id': 'native-v2'})
        assert code == 200, body
        assert body['status']['action_id'] == result['action_id']
        stream = _ObservationStream(address, rate_hz=30, timeout_s=3).start()
        try:
            frame = stream.take(timeout=5)
            assert set(frame) == {'camera.front', 'camera.left_wrist', 'camera.right_wrist'}
            assert frame['camera.front'].data == b'test-jpeg'
        finally:
            stream.stop()
        assert not stream.thread.is_alive()


def test_native_joint_chunk_preserves_policy_rows_and_recording(monkeypatch):
    """Real RAP runtime, FakeWorker: no inference or simulation process."""
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / 'platform'))
    import rap_discovery
    from cerebellum_robot.robot_rpc import RobotRpc
    with runtime('RAP_ROBODOJO_ROOT', robodojo=True, with_address=True) as (transport, address):
        descriptor = rap_discovery.describe_input(dict(id='sim', motion_addr=address))
        assert rap_discovery.supports_vla(descriptor, {'transport': 'openpi-joint14'})
        assert not rap_discovery.supports_vla(descriptor, {'transport': 'harrix-msgpack'})
        with RobotRpc(address) as client:
            rows = [[.1] * 6 + [.2] + [-.1] * 6 + [.8] for _ in range(50)]
            result = client.execute_action_chunk(rows, control_dt_s=.04)
        assert result['ok'] and result['executed_steps'] == 50
        assert result['recording']['status'] == 'saved'
        assert transport.env_snapshot()['state']['steps'] == 50
