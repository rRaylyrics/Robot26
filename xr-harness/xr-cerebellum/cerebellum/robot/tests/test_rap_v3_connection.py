"""Exercise the actual v3 server through the platform's existing client model.

Run against an explicitly selected independent RAP v3 checkout.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import grpc
import pytest
from google.protobuf.empty_pb2 import Empty

from cerebellum_robot.rap_connection import Connection
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct


RUNTIME_ROOT = Path(os.environ.get('RAP_RUNTIME_SOURCE',
    str(Path(__file__).resolve().parents[3].parent / 'rap-runtime'))).resolve()
RUNTIME_PYTHON_ROOT = RUNTIME_ROOT if (RUNTIME_ROOT / 'rap/server.py').is_file() else RUNTIME_ROOT / 'src'
if not (RUNTIME_PYTHON_ROOT / 'rap/server.py').is_file():
    raise RuntimeError('Set RAP_RUNTIME_SOURCE to the unified RAP V3 checkout for integration tests')
RUNTIME_ENV = {**os.environ, 'RAP_RUNTIME_SOURCE': str(RUNTIME_ROOT), 'PYTHONPATH': os.pathsep.join([
    str(RUNTIME_PYTHON_ROOT), os.environ.get('PYTHONPATH', '')])}


def test_serial_pose_writer_uses_real_v3_capabilities_and_one_ordered_operation():
    subprocess.run([sys.executable,'-c',"""
import asyncio,copy,subprocess,sys
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.policy import opening_interface
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
from rap.runtime import Runtime
from rap.server import start_server

async def main():
    worker=FakeWorker();worker.info=copy.deepcopy(worker.info)
    worker.info['gripper_opening_maps']={arm:dict(state_closed=0,state_open=1,command_closed=.01/.054,
        command_open=1,closing_preload=0,source='offline fixture loaded joint endpoints') for arm in ('arm1','arm2')}
    adapter=opening_interface(RoboDojoAdapter(worker))
    runtime=Runtime(adapter.capabilities,adapter,adapter,devices=adapter.devices,env=adapter.env)
    server,port=await start_server(runtime)
    try:
        code="from cerebellum_robot.robot_rpc import RobotRpc; import sys; client=RobotRpc('127.0.0.1:'+sys.argv[1]); result=client.execute_action_chunk([[.1,.2,.3,0,0,0,.5]*2,[.2,.1,.3,0,0,0,.75]*2],request_id='generic-eef',control_dt_s=.0337); client.close(); assert result['ok'] and result['executed_steps']==2,result"
        await asyncio.to_thread(subprocess.run,[sys.executable,'-c',code,str(port)],check=True)
        prepared=[v['targets'] for m,v in worker.calls if m=='prepare']
        assert len(prepared)==2
        assert [t['instance_id'] for t in prepared[0]]==['arm1','arm2']
        assert all(t['capability']=='move_eef' and t['action']['mode']=='track' and 'steps' not in t['action'] for t in prepared[0])
        assert abs(prepared[0][0]['action']['gripper']-.032/.054)<1e-8
        assert len([m for m,v in worker.calls if m=='start_action_recording'])==1
    finally:
        await server.stop(0);await runtime.close()
asyncio.run(main())
"""],check=True,env=RUNTIME_ENV)


@pytest.mark.skipif(not (RUNTIME_PYTHON_ROOT / "rap/adapters/x2real").is_dir(), reason="X2Real adapter unavailable")
def test_x2real_v3_synchronized_arms_have_disjoint_resources():
    # Real V3 declaration builder with a fake SDK, in a separate proto process.
    subprocess.run([sys.executable, '-c', """
import pytest
from rap.adapters.x2real.engine import X2RealOfficial
from rap.adapters.x2real.tests.test_x2real_official import FakeWorker, info_for
from rap.declarations import validate_action_declarations
from rap.model import RapError, capability_key
from rap.protocol import rap_pb2 as v3
adapter = X2RealOfficial(FakeWorker(info_for(('artixon_arm6a', 'G'))))
caps = {capability_key(c): c for c in adapter.capabilities}
targets = [v3.WriteTarget(instance_id=ident, capability='follow_trajectory') for ident in ('arm1','arm2')]
validate_action_declarations(caps, targets)
with pytest.raises(RapError, match='two batch writers'):
    validate_action_declarations(caps, targets + [v3.WriteTarget(instance_id='gripper1', capability='set_gripper_position')])
"""], check=True, env=RUNTIME_ENV)


def run_client(check, *, native=False, desktop=False, recording_dir=None):
    if (RUNTIME_PYTHON_ROOT / 'rap/tests/support/mock/__main__.py').is_file():
        command = [sys.executable, '-m', 'rap.tests.support.mock']
    else:
        command = [sys.executable, '-m', 'rap.server', '--adapter', 'mock', '--bind', '127.0.0.1:0']
    if desktop:
        if not (RUNTIME_PYTHON_ROOT / 'rap/adapters/desktop').is_dir():
            pytest.skip('Desktop adapter unavailable')
        command = [sys.executable, '-c', '''
import asyncio, runpy, os
from pathlib import Path
import rap
from rap.adapters.desktop.adapter import Desktop
from rap.adapters.desktop.driver.controller import ActionController, SafetyConfig
from rap.runtime import Runtime
from rap.server import start_server
async def main():
    fixture = Path(os.environ['RAP_RUNTIME_SOURCE']) / 'rap/adapters/desktop/tests/fake_native.py'
    backend = runpy.run_path(str(fixture))['MockBackend']()
    backend.get_master_state = backend.get_state
    backend.send_master_poses = lambda left, right: None
    adapter = Desktop(ActionController(backend, SafetyConfig(log_path='', hold_duration_s=.001)),
                      recording_dir=os.environ.get("TEST_RECORDING_DIR"))
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices)
    server, port = await start_server(runtime)
    print(f'port {port}', flush=True)
    await server.wait_for_termination()
asyncio.run(main())
''']
    if native:
        fixture = RUNTIME_ROOT / 'rap/adapters/robodojo/tests/test_robodojo.py'
        command = [sys.executable, '-c', '''
import asyncio, runpy, sys
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.runtime import Runtime
from rap.server import start_server
async def main():
    worker = runpy.run_path(sys.argv[1])['FakeWorker']()
    adapter = RoboDojoAdapter(worker)
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
    server, port = await start_server(runtime)
    print(f'port {port}', flush=True)
    await server.wait_for_termination()
asyncio.run(main())
''', str(fixture)]
    process = subprocess.Popen(command,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env={**RUNTIME_ENV,'PYTHONUNBUFFERED':'1', **({'TEST_RECORDING_DIR': str(recording_dir)} if recording_dir else {})})
    try:
        line=process.stdout.readline()
        match=re.search(r'port (\d+)',line)
        if not match:
            raise RuntimeError(process.stderr.read())
        check(f'127.0.0.1:{match[1]}',None)
    finally:
        process.terminate()
        process.wait(timeout=10)


def move(request_id='move', duration=.01):
    return pb.ActionInput(request_id=request_id,sequence=1,targets=[pb.ActionTarget(
        instance_id=side,capability='set_position',action=struct({'position':.5,'duration_s':duration}))
        for side in ('axis1','axis2')])


def test_native_desktop_v3_trajectory_uses_pinned_original_contract():
    def check(address, _):
        from cerebellum_robot.rap_transport import RapTransport
        with grpc.insecure_channel(address) as channel:
            transport = RapTransport(channel)
            desc = transport.describe()
            cap = next(c for c in desc.capabilities if c.instance_id == 'arm1'
                       and c.capability == 'follow_trajectory')
            assert cap.definition.profile in (
                'rap://desktop/motion/arm-ee-trajectory/slave/v1',
                'rap://desktop/motion/arm-ee-trajectory/slave/v2',
                'rap://desktop/motion/arm-ee-trajectory/v3',
                'rap://desktop/motion/arm-ee-trajectory/follower/v2',
                'rap://desktop/motion/arm-ee-trajectory/follower/v4',
                'rap://desktop/motion/arm-ee-trajectory/follower/row-timing/v1')
            assert [t.instance_id for t in transport.arm_targets()] == ['arm1', 'arm2']
            state = transport.GetState()
            assert state.left.end_pose == [0, 0, 0, 0, 0, 0, 1]
            request = pb.ActionInput(request_id='native-desktop', sequence=1,
                targets=[pb.ActionTarget(instance_id=side, capability='follow_trajectory',
                    action=struct(dict(steps=[[.001,0,0,0,0,0,None]], control_dt_s=.005,
                                       interpolation=1, completion='commands_sent')))
                         for side in ('arm1', 'arm2')])
            events = list(transport.motion.ExecuteAction(iter([request]), timeout=5))
            assert events[-1].action.status == 'succeeded'
            assert events[-1].action.result['executed_steps'] > 0
        # A hardware endpoint has no simulation environment. This must not
        # prevent the same platform Robot MCP from discovering the device.
        from tempfile import TemporaryDirectory
        from robot_toolset_mcp.rap_client import RapClient
        with TemporaryDirectory() as output:
            client = RapClient(address, artifact_dir=Path(output), connection_factory=Connection)
            try:
                assert client.description['protocol_version'] == '3'
                assert client.environment is None
            finally:
                client.close()
    run_client(check, desktop=True)


def test_discovery_motion_score_reset_and_idempotency():
    def check(address,backend):
        with grpc.insecure_channel(address) as channel:
            c = Connection(channel)
            assert c.state.Describe(pb.DescribeRequest(),timeout=3).protocol_version == '3'
            assert c.env.Describe(Empty(),timeout=3)['backend'] == 'mock'
            initial = c.env.GetState(pb.EnvStateRequest(include_score=True),timeout=3)
            frames = list(c.state.Read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='camera',capability='rgb')]),timeout=3))
            assert frames[0].samples[0].data.startswith(b'\x89PNG')
            assert c.env.GetState(pb.EnvStateRequest(),timeout=3).state['steps'] == 0
            events = list(c.motion.ExecuteAction(iter([move()]),timeout=3))
            assert events[-1].action.status == 'succeeded'
            assert events[0].action.action_id == events[-1].action.action_id
            assert c.env.GetState(pb.EnvStateRequest(include_score=True),timeout=3).score['success']
            assert list(c.motion.ExecuteAction(iter([move()]),timeout=3))[-1].action.status == 'succeeded'
            assert c.env.GetState(pb.EnvStateRequest(),timeout=3).state['steps'] == 1
            call = c.state.GetStatus(pb.StatusRequest(action=pb.ActionQuery(request_id='move')),timeout=3)
            assert next(call).action.status == 'succeeded'
            call.cancel()
            status = c.state.GetStatus(pb.StatusRequest(),timeout=3)
            assert not next(status).runtime.busy
            status.cancel()
            c.motion.Control(pb.ControlRequest(stop=pb.StopRequest(reason='test')),timeout=3)
            reset = pb.EnvResetRequest(request_id='reset',seed=0,expected_episode_id=initial.episode_id)
            new = c.env.Reset(reset,timeout=3)
            assert new.episode_id != initial.episode_id
            assert c.env.Reset(reset,timeout=3).episode_id == new.episode_id
    run_client(check)


def test_admitted_source_pin_against_actual_v3_mock_runtime():
    """Real RAP runtime with mock hardware; source rejection sends no action."""
    import copy
    from cerebellum_robot.rap_connection import SourceChanged
    import pytest

    def check(address, _):
        with grpc.insecure_channel(address) as channel:
            client = Connection(channel)
            client.state.Describe(pb.DescribeRequest(), timeout=3)
            native = client.state.RawDescription()
            source = {'pin': {'runtime_id': native.runtime_id}, 'bindings': [
                {'instance_id': cap.instance_id, 'capability': cap.capability,
                 'binding_digest': cap.binding_digest} for cap in native.capabilities]}
            for change in ('runtime', 'binding'):
                invalid = copy.deepcopy(source)
                if change == 'runtime':
                    invalid['pin']['runtime_id'] = 'other-runtime'
                else:
                    invalid['bindings'][0]['binding_digest'] = 'other-binding'
                with pytest.raises(SourceChanged):
                    list(client.motion.ExecuteAction(iter([move('rejected-' + change)]),
                         expected_source=invalid, timeout=3))
                state = client.env.GetState(pb.EnvStateRequest(), timeout=3)
                assert state.state['steps'] == 0
            events = list(client.motion.ExecuteAction(iter([move('pinned-move')]),
                          expected_source=source, timeout=3))
            assert events[-1].action.status == 'succeeded'
            assert client.env.GetState(pb.EnvStateRequest(), timeout=3).state['steps'] == 1
    run_client(check)


def test_cancel_transport_stops_execution():
    def check(address, backend):
        with grpc.insecure_channel(address) as channel:
            c = Connection(channel)
            stream = c.motion.ExecuteAction(iter([move('disconnect', 2)]), timeout=5)
            accepted = next(stream)
            stream.cancel()
            end = time.monotonic() + 2
            while time.monotonic() < end:
                status = next(c.state.GetStatus(pb.StatusRequest(action=pb.ActionQuery(
                    action_id=accepted.action.action_id)), timeout=3)).action
                if status.status == 'cancelled':
                    break
                time.sleep(.01)
            assert status.status == 'cancelled'
            assert not next(c.state.GetStatus(pb.StatusRequest(), timeout=3)).runtime.busy
    run_client(check)


def test_new_intents_refresh_stale_binding_pins_without_retrying_motion():
    def check(address, backend):
        with grpc.insecure_channel(address) as channel:
            c = Connection(channel)
            c.negotiate()
            c.capabilities[('axis1', 'set_position')].binding_digest = 'old-deployment'
            events = list(c.motion.ExecuteAction(iter([move('after-deployment')]), timeout=3))
            assert events[-1].action.status == 'succeeded'
            c.capabilities[(c.robot, 'stop')].binding_digest = 'old-deployment'
            c.motion.Control(pb.ControlRequest(stop=pb.StopRequest(reason='test')), timeout=3)
            assert c.env.GetState(pb.EnvStateRequest(), timeout=3).state['steps'] == 1
    run_client(check)


def test_stop_does_not_wait_for_describe_after_connection():
    def check(address, backend):
        with grpc.insecure_channel(address) as channel:
            c = Connection(channel)
            c.negotiate()
            def unavailable(*args, **kwargs):
                raise AssertionError('Stop must reach the server before any Describe refresh')
            c.state.Describe = unavailable
            c.motion.Control(pb.ControlRequest(stop=pb.StopRequest(reason='test')), timeout=3)
    run_client(check)


def test_existing_native_backend_motion_plan_and_environment_future():
    def check(address, backend):
        with grpc.insecure_channel(address) as channel:
            c = Connection(channel)
            before = c.env.GetState(pb.EnvStateRequest(), timeout=3)
            target = pb.ActionTarget(instance_id='arm1', capability='move_eef',
                action=struct({'target_pose':[0,0,.51,0,0,0,1]}))
            c.motion.PlanAction(pb.PlanRequest(targets=[target], expected_episode_id=before.episode_id), timeout=3)
            assert c.env.GetState(pb.EnvStateRequest(), timeout=3).state['steps'] == 0
            stream = c.motion.ExecuteAction(iter([pb.ActionInput(request_id='native', sequence=1, targets=[target])]),timeout=3)
            result = list(stream)[-1].action
            assert result.status == 'succeeded', result.error
            assert result.result['executed_steps'] == 2
            assert 'recording' in result.result
            c.env.SetRecording.future(pb.RecordingRequest(enabled=True), timeout=3).result()
            c.env.SetRecording.future(pb.RecordingRequest(enabled=False), timeout=3).result()
            assert c.env.Reset.future(pb.EnvResetRequest(seed=21),timeout=3).result().episode_id != before.episode_id
    run_client(check, native=True)


def test_cancel_original_stream_and_query_terminal():
    def check(address,backend):
        with grpc.insecure_channel(address) as channel:
            c=Connection(channel)
            stream=c.motion.ExecuteAction(iter([move('cancelled',1)]),timeout=5)
            accepted=next(stream)
            result=c.motion.Control(pb.ControlRequest(cancel=pb.ActionQuery(action_id=accepted.action.action_id)),timeout=3)
            assert result.action.status == 'cancelled'
            assert list(stream)[-1].type == 'cancelled'
            assert not next(c.state.GetStatus(pb.StatusRequest(),timeout=3)).runtime.busy
    run_client(check)


def test_robot_mcp_uses_same_connection_and_keeps_output_contract(tmp_path):
    from robot_toolset_mcp.rap_client import RapClient
    def check(address,backend):
        client=RapClient(address,artifact_dir=tmp_path,connection_factory=Connection)
        try:
            assert client.description['protocol_version'] == '3'
            assert client.environment['backend'] == 'mock'
        finally:
            client.close()
    run_client(check)


def test_native_desktop_v3_continuous_rtc_load_evidence_and_handoff():
    def check(address, _):
        from cerebellum_robot.rap_transport import RapTransport
        with grpc.insecure_channel(address) as channel:
            transport = RapTransport(channel)
            anchor = [0, 0, 0, 0, 0, 0, 3.9] * 2
            rows = [[index * .0001, 0, 0, 0, 0, 0, 3.9] * 2 for index in range(1, 81)]
            receipt = transport.submit_rtc_chunk(rows, anchor=anchor,
                session_id='v3-sdk-rtc', request_id='chunk-1', first_chunk=True,
                control_dt_s=.005, interpolation=1)
            assert receipt['ok'], receipt
            assert receipt['load_authoritative'], receipt
            assert receipt['accepted_start'] == 1 and receipt['accepted_end'] == 81
            deadline = time.monotonic() + 3
            while True:
                state = transport.get_rtc_state(session_id='v3-sdk-rtc')
                if state['published_steps'] >= 3:
                    break
                assert time.monotonic() < deadline, state
                time.sleep(.005)
            receipt = transport.submit_rtc_chunk(rows,
                session_id='v3-sdk-rtc', request_id='chunk-2',
                origin_published_steps=0, prefix_steps=60,
                control_dt_s=.005, interpolation=1)
            assert receipt['ok'] and receipt['load_authoritative'], receipt
            assert receipt['accepted_start'] == receipt['load_published_steps'] + 1
            result = transport.finish_rtc_stream('v3-sdk-rtc', drain=True)
            assert result['ok'] and result['published_steps'] == 80, result
    run_client(check, desktop=True)


def test_prepared_model_trajectory_returns_background_recording_receipt(tmp_path):
    from cerebellum_robot.robot_rpc import RobotRpc

    def check(address, _):
        client = RobotRpc(address, vla_profile={"pose_reference": "native"})
        try:
            rows = [[0, 0, 0, 0, 0, 0, .5] * 2] * 3
            result = client.execute_prepared_chunk(rows, instruction="hold", control_dt_s=.00674)
            motion = result["motion"]
            assert motion["ok"] and motion["last_command_unix_ms"] >= motion["first_command_unix_ms"] > 0
            receipt = motion["recording"]
            assert receipt["status"] == "finalizing" and receipt["recording_id"]
            assert receipt["action_id"] == motion["action_id"]
            # Direct API callers retain terminal recording semantics.
            direct = client.execute_action_chunk(rows, control_dt_s=.00674)
            assert direct["ok"] and direct["recording"]["status"] in ("saved", "empty", "failed")
        finally:
            client.close()
    run_client(check, desktop=True, recording_dir=tmp_path)


def test_robot_rpc_adapts_desktop_row_ticks_at_nonzero_origin():
    from cerebellum_robot.robot_rpc import RobotRpc

    def check(address, _):
        client = RobotRpc(address, vla_profile={"pose_reference": "native"})
        try:
            assert client.supports_continuous_rtc() and client.rtc_row_tick_limit >= 4
            anchor = [0, 0, 0, 0, 0, 0, 1] * 2
            rows = [anchor] * 32
            opts = dict(session_id="adaptive", instruction="hold", anchor=anchor,
                        interpolation=2, control_dt_s=.005)
            first = client.submit_rtc_chunk(rows, request_id="first", first_chunk=True,
                                            row_ticks=[2, 3] * 16, **opts)
            assert first["ok"] and first["accepted_end"] == 81, first
            cursor = 0
            deadline = time.monotonic() + 2
            while cursor < 8:
                state = client.wait_rtc_progress("adaptive", first["sequence"], cursor)
                assert state["active"] and time.monotonic() < deadline, state
                cursor = state["published_steps"]
            # Origin 5 is the second model boundary. Pin ten original rows.
            second = client.submit_rtc_chunk(rows, request_id="second", first_chunk=False,
                source_request_id="first", origin_published_steps=5, prefix_steps=25,
                row_ticks=[2, 3] * 5 + [4] * 22, **opts)
            assert second["ok"] and second["accepted_end"] == 114, second
            assert second["accepted_start"] == second["load_published_steps"] - 5 + 1
            result = client.finish_rtc_stream("adaptive", drain=True)
            assert result["ok"] and result["published_steps"] == 118, result
        finally:
            client.close()

    run_client(check, desktop=True)


def test_recovered_receipt_survives_legacy_status_projection():
    from cerebellum_robot.rap_connection import operation
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3

    wire = v3.OperationStatus(operation_id='op', request_id='request', status='unknown',
        executed_sequence=2, receipt=v3.OperationReceipt(boot_id='previous-boot',
            recovered=True, outcome_unknown=True, cleanup_unconfirmed=True))
    projected = operation(wire)
    assert projected.status == 'unknown' and projected.executed_sequence == 2
    assert projected.result['receipt']['boot_id'] == 'previous-boot'
    assert projected.result['receipt']['cleanup_unconfirmed'] is True
    assert not wire.HasField('result')


def test_native_desktop_takeover_replay_uses_measured_feedback_and_pinned_gateway(tmp_path, monkeypatch):
    import copy
    from types import SimpleNamespace

    import trajectory_replay as replay
    from cerebellum_robot.rap_control import plan
    from data_sources.run_source import RunSource
    from data_sources.system0_registry import Registry
    from domains import takeover
    from execution.gateway import Gateway
    from execution.ipc import Server

    def check(address, _backend):
        connection = {"id": "desk", "motion_addr": address}
        profile = Registry.probe(connection)
        assert profile["takeover_replay_available"]
        spec = profile["native_replay_contract"]
        assert spec["action_layout"] == replay.EE_LAYOUT
        # Raw native feedback just below closed remains observable. A replay
        # of that sample holds closed instead of commanding negative preload.
        sample = {"timestamp_unix_ms": int(time.time() * 1000)}
        for side in ("left", "right"):
            sample[side] = {"end_pose": [0, 0, 0, 0, 0, 0, 1], "gripper": -.019}
        point = replay.state_point(sample, replay.EE_LAYOUT,
                                   state_gripper_range=spec["state_gripper_range"],
                                   action_gripper_range=spec["action_gripper_range"])
        assert point["left_gripper_measured"] == -.019
        assert point["actions"][6] == point["actions"][13] == 0
        bad = copy.deepcopy(profile["descriptor"])
        next(c for c in bad["rap_capabilities"]
             if c["instance_id"] == "arm2" and c["capability"] == "follow_trajectory"
             )["definition"]["semantics"]["reference_frame"] = "different_frame"
        assert replay.native_replay_contract(bad) is None

        source = RunSource.capture(task_id="replay-test", machine_id="desk",
                                   motion_addr=address, media_stream_base="", profile=profile)
        gateway = Gateway(lambda: [address])
        for var in ("CEREBELLUM_COMMAND_ENDPOINT", "CEREBELLUM_CONTROL_ENDPOINT", "CEREBELLUM_ENV_ENDPOINT"):
            monkeypatch.delenv(var, raising=False)
        service = Server(gateway).start()
        identity = service.worker_environment([address], task_id=source.task_id,
                                              expected_sources=source.command_sources())
        owner = identity["CEREBELLUM_COMMAND_OWNER"]
        service.reserve_worker(owner)
        history = replay.begin(source.task_id, address, spec["action_layout"], tmp_path,
                               stream_state_available=spec["stream_state_available"],
                               state_gripper_range=spec["state_gripper_range"],
                               action_gripper_range=spec["action_gripper_range"],
                               execution_source=source)
        follow = plan(source.control_profile(), source.control_profile(), follow=True)
        follow["expected_sources"] = source.command_sources()
        monkeypatch.setattr(takeover, "_srv", lambda: SimpleNamespace(
            _command_service=service, _rap_control_plan=lambda **kwargs: follow))
        monkeypatch.setattr(takeover, "_platform_trajectory", lambda: history)
        dispatched = []
        gateway.add_action_observer(lambda addr, direction, packet:
                                    dispatched.append(packet) if direction == "publish" else None)
        try:
            deadline = time.monotonic() + 4
            while len(history.points) < 3 and time.monotonic() < deadline:
                time.sleep(.015)
            assert len(history.points) >= 3, history.error
            assert history.points[-1]["left_gripper"] > 1
            takeover._platform_replay_follow(True)
            assert takeover._platform_replay_control_start()["active"]
            assert gateway.snapshot(address)["holder"] == history.client.command_owner
            assert service.expected_sources[history.client.command_owner] == source.command_sources()
            deadline = time.monotonic() + 5
            while not dispatched and not history.error and time.monotonic() < deadline:
                history.update(-1)
                time.sleep(.025)
            assert dispatched, history.error
            assert {t.instance_id for t in dispatched[0].targets} == {"arm1", "arm2", "arm3", "arm4"}
            assert all(len(t.action["steps"]) == replay.REPLAY_COMMAND_STEPS for t in dispatched[0].targets)
            deadline = time.monotonic() + 4
            while history.cursor >= len(history.snapshot) - 1 and not history.error and time.monotonic() < deadline:
                history.update(-1)
                time.sleep(.025)
            assert not history.error
            assert history.cursor < len(history.snapshot) - 1
            takeover._platform_replay_control_stop("test")
            assert gateway.snapshot(address)["holder"] == owner
            assert history.client.command_owner not in service.expected_sources
        finally:
            replay.finish(source.task_id)
            service.close()

    run_client(check, desktop=True)
