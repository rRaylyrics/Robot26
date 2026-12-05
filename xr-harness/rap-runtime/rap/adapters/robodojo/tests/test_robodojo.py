from rap.tests.support.client_helpers import collect_write, read_frame, write_batches
from rap.tests.support.client_helpers import control, get_env_state, reset_env
import asyncio
import base64
from contextlib import asynccontextmanager
import copy
import math
import threading
import time

import grpc
import pytest

from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.engine import pose_error, pose_wxyz, pose_xyzw, opening
from rap.adapters.robodojo.gripper import physical_targets
from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server


class FakeWorker:
    """No physics: exercises RAP framing/lifecycle only."""
    info = {"control_dt_s": .04, "arm_joint_counts": {"arm1": 6, "arm2": 6}, "devices": [
        {"instance_id": "robot", "type": "robot"},
        *[{"instance_id": arm, "type": "arm", "parent_id": "robot",
           "semantics": {"side": side}} for arm, side in (("arm1", "left"), ("arm2", "right"))],
        *[{"instance_id": f"gripper{i}", "type": "gripper", "parent_id": f"arm{i}",
           "semantics": {"side": side}} for i, side in ((1, "left"), (2, "right"))],
        {"instance_id": "cam", "type": "camera_group", "parent_id": "robot"},
        *[{"instance_id": camera, "type": "camera", "parent_id": "cam"} for camera in
          ("camera.front", "camera.wrist1", "camera.wrist2")],
    ], 'camera_calibration': {camera: {
        'optical_frame_id': native + '_optical', 'width': 640, 'height': 480,
        'K': [[400, 0, 320], [0, 400, 240], [0, 0, 1]],
        'distortion_model': 'none', 'distortion_coefficients': [],
        'mount': {'parent_frame': parent, 'T_parent_camera': [[1,0,0,0],[0,1,0,0],[0,0,1,.1],[0,0,0,1]]}}
        for camera, native, parent in [('camera.front', 'cam_head', 'environment_world'),
            ('camera.wrist1', 'cam_left_wrist', 'arm1.tcp'), ('camera.wrist2', 'cam_right_wrist', 'arm2.tcp')]},
        'tcp_frames': {arm: {'tcp_frame': arm+'.tcp', 'eef_link': 'link6', 'eef_frame':arm+'.eef',
            'T_eef_tcp':[[1,0,0,.1],[0,1,0,0],[0,0,1,0],[0,0,0,1]],
            'tcp_definition': 'grasp center from finger collision geometry'} for arm in ('arm1','arm2')}}

    def __init__(self, *, reached=True):
        self.steps = 0
        self.calls = []
        self.reached = reached
        self.episode = "e0"
        self.entered, self.release = threading.Event(), threading.Event()
        self.release.set()

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "prepare":
            self.executed = 0
            return {"required_steps": 2}
        elif method == "tick":
            self.entered.set()
            self.release.wait(2)
            self.steps += 1
            self.executed += 1
            return {"done": False, "action_complete": self.executed >= 2}
        elif method == "feedback":
            return {"episode_id": self.episode, "executed_steps": self.executed,
                    "target_reached": self.reached, "completion": "commands_sent",
                    "feedback": {arm: {"position_error_m": .001 if self.reached else .5,
                                       "orientation_error_rad": 0.0} for arm in ("arm1", "arm2")}}
        elif method == "snapshot":
            arm = {"end_pose": [0, 0, .5, 0, 0, 0, 1], "gripper": 1,
                   'T_world_tcp': [[1,0,0,0],[0,1,0,0],[0,0,1,.5],[0,0,0,1]], 'capture_id': str(self.steps),
                   'eef_pose':[-.1,0,.5,0,0,0,1], 'T_world_eef':[[1,0,0,-.1],[0,1,0,0],[0,0,1,.5],[0,0,0,1]],
                   "gripper_native": 1, "gripper_physical": {"joint_names": ["joint7", "joint8"],
                       "joint_positions_m": [.044, .044], "opening_normalized": 1},
                   "joints_pos": [0]*6, "episode_id": self.episode, "simulation_step": self.steps*10}
            return {"timestamp_unix_ns": time.time_ns(), "arms": {a: dict(arm, tcp_frame=a+'.tcp', eef_frame=a+'.eef') for a in ('left','right')},
                    'camera_geometry': {c: dict(v, episode_id=self.episode, simulation_step=self.steps*10,
                        capture_id=str(self.steps), T_world_camera=[[1,0,0,0],[0,1,0,0],[0,0,1,.6],[0,0,0,1]])
                        for c,v in self.info['camera_calibration'].items()},
                    "images": {c: base64.b64encode(b"test-jpeg").decode()
                               for c in ("camera.front", "camera.wrist1", "camera.wrist2")},
                    "jpeg_images": {c: base64.b64encode(b"test-jpeg").decode()
                               for c in ("camera.front", "camera.wrist1", "camera.wrist2")} if params.get('jpeg') else {}}
        elif method == "env_snapshot":
            value = {"ready": True, "episode_id": self.episode, "steps": self.steps}
            if params.get("include_score"):
                value["score"] = {"score": 0, "steps": self.steps, "episode_id": self.episode}
            return value
        elif method == "env_state":
            return {"ready": True, "episode_id": self.episode, "steps": self.steps}
        elif method == "score":
            return {"score": 0, "steps": self.steps, "episode_id": self.episode}
        elif method == "reset":
            self.episode = "e1"
            self.steps = 0
            return {"episode_id": self.episode, "steps": 0}
        return {}

    def close(self):
        self.calls.append(("close", {}))


@asynccontextmanager
async def running(worker):
    adapter = RoboDojoAdapter(worker)
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
    server, port = await start_server(runtime)
    async with Client(f"127.0.0.1:{port}") as client:
        try:
            yield runtime, client
        finally:
            worker.release.set()
            await server.stop(0)
            await runtime.close()


def test_native_recording_clock_is_declared_and_read_without_pixels_or_physics():
    class ClockWorker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.info = copy.deepcopy(self.info)
            self.info['simulation_clock'] = {'available': True}
        def call(self, method, **params):
            if method == 'world_clock_state':
                self.calls.append((method, params))
                return dict(episode_id=self.episode, physics_step=self.steps*10,
                    physics_dt_s=.004, decimation=10, simulation_time_s=self.steps*.04,
                    timestamp_unix_ns=str(time.time_ns()))
            return super().call(method, **params)
    async def run():
        worker = ClockWorker()
        async with running(worker) as (_, client):
            description = await client.describe(pb.DescribeRequest())
            assert any(d.instance_id=='simulation' and d.type=='simulation' for d in description.devices)
            cap = next(c for c in description.capabilities if c.instance_id=='simulation' and c.capability=='clock')
            assert dictionary(cap.definition.semantics)['recording_clock']['time_field']=='simulation_time_s'
            assert any(c.instance_id=='simulation' and c.capability=='recording_frame' for c in description.capabilities)
            worker.steps = 25
            frame = await read_frame(client, targets=[{'instance_id':'simulation','capability':'clock'}])
            value = dictionary(frame.samples[0].values)
            assert value['simulation_time_s']==1 and value['physics_step']==250
            assert worker.steps==25 and not any(m=='snapshot' for m,_ in worker.calls)
            worker.episode='new';worker.steps=0
            frame = await read_frame(client, targets=[{'instance_id':'simulation','capability':'clock'}])
            assert dictionary(frame.samples[0].values)['episode_id']=='new'
    asyncio.run(run())


def test_recording_stream_suppresses_idle_payloads_and_resumes_on_physics_progress():
    class Worker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.info = copy.deepcopy(self.info)
            self.info['simulation_clock'] = {'available': True}
            self.frame_reads = 0
        def call(self, method, **params):
            if method == 'recording_frame':
                if params.get('after') == [self.episode,self.steps*10]:
                    return None
                self.frame_reads += 1
                return dict(clock=dict(episode_id=self.episode, physics_step=self.steps*10),
                    images=[], states=[], capture_id=f'{self.episode}:{self.steps}',
                    timestamp_unix_ns=str(time.time_ns()), clock_id='native')
            return super().call(method, **params)
    async def run():
        worker = Worker()
        async with running(worker) as (_, client):
            frames = client.read(pb.ReadRequest(mode=pb.CONTINUOUS,rate_hz=25,
                targets=[pb.TargetRef(instance_id='simulation',capability='recording_frame')])).__aiter__()
            first = await anext(frames)
            pending = asyncio.create_task(anext(frames))
            await asyncio.sleep(.15)
            assert not pending.done() and worker.frame_reads == 1
            worker.steps = 1
            second = await asyncio.wait_for(pending, 1)
            assert dictionary(second.samples[0].values)['clock']['physics_step'] == 10
            assert worker.frame_reads == 2 and second.samples[0].frame_id != first.samples[0].frame_id
            await frames.aclose()
    asyncio.run(run())


def move():
    return [{"instance_id": "arm1", "capability": "move_eef", "values": {
        "target_pose": [0, 0, .51, 0, 0, 0, 1]}}]


def test_rap_observe_move_feedback_score_reset_loop():
    async def run():
        worker = FakeWorker()
        async with running(worker) as (_, client):
            description = await client.describe(pb.DescribeRequest())
            tree = {d.instance_id: (d.type, d.parent_id) for d in description.devices}
            assert tree == {
                "robot": ("robot", ""), "arm": ("group", "robot"),
                "arm1": ("arm", "arm"), "arm2": ("arm", "arm"),
                "gripper1": ("gripper", "arm1"), "gripper2": ("gripper", "arm2"),

                "cam": ("camera_group", "robot"),
                "camera.front": ("camera", "cam"), "camera.wrist1": ("camera", "cam"),
                "camera.wrist2": ("camera", "cam"),
                "environment": ("environment", "")}
            assert all(c.instance_id in tree for c in description.capabilities)
            obs = await read_frame(client, targets=[{"instance_id": "arm1", "capability": "state"},
                                               {"instance_id": "camera.front", "capability": "rgb"}])
            assert obs.samples[1].data == b"test-jpeg"
            assert dictionary(obs.samples[0].values)["episode_id"] == "e0"
            result = await collect_write(client, move(), request_id="move1")
            assert result.status == "succeeded"
            assert dictionary(result.result)["feedback"]["arm1"]["position_error_m"] == .001
            assert worker.steps == 2
            # A replay must not submit another physical action.
            await collect_write(client, move(), request_id="move1")
            assert worker.steps == 2
            (await get_env_state(client, include_score=True)).score
            (await get_env_state(client, include_score=True)).score
            assert worker.steps == 2
            await reset_env(client)
            assert dictionary((await get_env_state(client)).state)["steps"] == 0
    asyncio.run(run())


def test_explicit_target_reached_preserves_measured_failure_feedback():
    async def run():
        async with running(FakeWorker(reached=False)) as (_, client):
            targets = move()
            targets[0]["values"]["completion"] = "target_reached"
            result = await collect_write(client, targets)
            assert result.status == "failed"
            assert dictionary(result.result)["feedback"]["arm1"]["position_error_m"] == .5
    asyncio.run(run())


def test_bad_batch_and_quaternion_never_reach_worker():
    async def run():
        worker = FakeWorker()
        async with running(worker) as (_, client):
            for bad in (move() + [{"instance_id": "arm2", "capability": "move_eef", "values": {**move()[0]["values"], "mode": "track"}}],
                        [{"instance_id": "arm1", "capability": "move_eef", "values": {"target_pose": [0]*7}}]):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await collect_write(client, bad)
                assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert not any(method == "prepare" for method, _ in worker.calls)
    asyncio.run(run())


def test_cancellation_waits_for_current_step_and_drops_remaining_rows():
    async def run():
        worker = FakeWorker()
        worker.release.clear()
        async with running(worker) as (runtime, client):
            task = asyncio.create_task(collect_write(client, move()))
            async with asyncio.timeout(2):
                while not worker.entered.is_set():
                    await asyncio.sleep(.005)
            action_id = runtime.active.status.operation_id
            cancel = asyncio.ensure_future(control(client, cancel=pb.OperationQuery(operation_id=action_id)))
            await asyncio.sleep(.03)
            assert not cancel.done()
            worker.release.set()
            assert (await cancel).operation.status == "cancelled"
            assert (await task).status == "cancelled"
            assert worker.steps == 1
    asyncio.run(run())


def test_pose_and_gripper_conventions_roundtrip():
    from types import SimpleNamespace
    pose = [.2, -.1, .4, .2, .3, .4, .5]
    converted = pose_xyzw(pose_wxyz(pose))
    assert pose_error(converted, pose) == pytest.approx((0, 0), abs=1e-7)
    negated = pose[:3] + [-v for v in pose[3:]]
    assert pose_error(converted, negated) == pytest.approx((0, 0), abs=1e-7)
    for sign in (-1, 1):
        robot = SimpleNamespace(gripper_scale=[-.04, .04], gripper_move={"sign": sign, "mimic": [0, -1, .01]})
        for value in (0, .25, 1):
            physical = physical_targets(robot, value)
            assert opening(robot, physical[0]) == pytest.approx(value)
            assert physical[1] == pytest.approx(-physical[0] + .01)


def test_default_eef_not_reached_stops_stream_and_preserves_feedback():
    async def run():
        worker = FakeWorker(reached=False)
        async with running(worker) as (_, client):
            description = await client.describe(pb.DescribeRequest())
            cap = next(c for c in description.capabilities if c.instance_id == "arm1" and c.capability == "move_eef")
            assert dictionary(cap.definition.semantics)["default_completion"] == "target_reached"
            assert dictionary(cap.definition.input)["properties"]["completion"]["default"] == "target_reached"
            async def batches():
                yield move()
                yield move()
            events = [event async for event in write_batches(client, batches())]
            result = dictionary(events[-1].operation.result)
            assert events[-1].operation.status == "failed"
            assert worker.steps == 2  # batch two must never execute
            assert result["completion"] == "target_reached"
            assert result["failed_stage"] == "completion"
            assert result["target_reached"] is False
            assert result["feedback"]["arm1"]["position_error_m"] == .5
    asyncio.run(run())


def test_mixed_omitted_and_explicit_eef_completion_defaults_match():
    adapter = RoboDojoAdapter(FakeWorker())
    targets = move() + [{"instance_id": "arm2", "capability": "move_eef",
                         "values": {**move()[0]["values"], "completion": "target_reached"}}]
    adapter.validate([dict(instance_id=t["instance_id"], capability=t["capability"], action=t["values"]) for t in targets])


def test_joint_capability_and_bimanual_stream():
    async def run():
        worker = FakeWorker()
        async with running(worker) as (_, client):
            description = await client.describe(pb.DescribeRequest())
            caps = [c for c in description.capabilities if c.capability == "move_joints"]
            assert {c.instance_id for c in caps} == {"arm1", "arm2"}
            assert all(dictionary(c.definition.semantics)["joint_unit"] == "rad" for c in caps)
            targets = [{"instance_id": arm, "capability": "move_joints", "values": {
                "joint_positions": [.1]*6, "completion": "commands_sent"}}
                for arm in ("arm1", "arm2")]

            async def batches():
                yield targets
                yield targets

            events = [event async for event in write_batches(client, batches())]
            assert events[-1].operation.status == "succeeded"
            assert events[-1].operation.executed_sequence == 2 and worker.steps == 4
            prepares = [params for method, params in worker.calls if method == "prepare"]
            assert len(prepares) == 2
            assert all(len(params["targets"]) == 2 for params in prepares)
    asyncio.run(run())


@pytest.mark.parametrize('capability, action', [
    ('move_eef', {'target_pose': [0, 0, .5, 0, 0, 0, 1], 'gripper': 1.2}),
    ('move_joints', {'joint_positions': [.1]*6, 'gripper': -.2}),
    ('set_gripper_position', {'position': 1.2}),
])
def test_arm_arrival_and_gripper_contact_defaults_accept_finite_gripper(capability, action):
    async def run():
        worker = FakeWorker(reached=False)
        async with running(worker) as (_, client):
            description = await client.describe(pb.DescribeRequest())
            ident = 'gripper1' if capability == 'set_gripper_position' else 'arm1'
            cap = next(c for c in description.capabilities if c.instance_id == ident and c.capability == capability)
            semantics = dictionary(cap.definition.semantics)
            default = 'commands_sent' if capability == 'set_gripper_position' else 'target_reached'
            assert semantics['default_completion'] == default
            assert semantics['gripper_out_of_range'] == 'clamp'
            targets = [{'instance_id': ident, 'capability': capability, 'values': dict(action)}]
            result = await collect_write(client, targets)
            assert result.status == ('succeeded' if capability == 'set_gripper_position' else 'failed')
            assert dictionary(result.result)['completion'] == default
            assert dictionary(result.result)['target_reached'] is False
            targets[0]['values']['completion'] = 'target_reached'
            strict = await collect_write(client, targets)
            assert strict.status == 'failed'
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["plan", "track"])
def test_explicit_dispatch_and_implicit_track_do_not_require_arrival(mode):
    async def run():
        worker = FakeWorker(reached=False)
        async with running(worker) as (_, client):
            targets = move()
            targets[0]["values"]["mode"] = mode
            if mode == "plan":
                targets[0]["values"]["completion"] = "commands_sent"
            result = await collect_write(client, targets)
            assert result.status == "succeeded"
            assert dictionary(result.result)["completion"] == "commands_sent"
            assert dictionary(result.result)["target_reached"] is False
    asyncio.run(run())


class EndingWorker(FakeWorker):
    def __init__(self, *, end_step, success, reached):
        super().__init__(reached=reached)
        self.end_step, self.success = end_step, success

    def call(self, method, **params):
        if method == "prepare" and self.steps >= self.end_step:
            raise ValueError("episode is finished; reset required")
        value = super().call(method, **params)
        if method in ("tick", "feedback"):
            value.update(done=self.steps >= self.end_step, episode_success=self.success)
        if method == "feedback" and self.steps < self.end_step:
            value["target_reached"] = True
        return value


@pytest.mark.parametrize("end_step", [11, 12])  # mid-batch or exactly its last tick
@pytest.mark.parametrize("success", [False, True])
@pytest.mark.parametrize("completion", ["commands_sent", "target_reached"])
def test_episode_end_stops_stream_without_dispatching_remaining_targets(end_step, success, completion):
    async def run():
        worker = EndingWorker(end_step=end_step, success=success, reached=False)
        async with running(worker) as (runtime, client):
            # Send only the prefix that can reach the terminal, then leave the
            # input open. Pre-queuing past the terminal races grpc's in-flight
            # send against the server's early close (INTERNAL SendMessageOperation).
            needed = (end_step + 1) // 2
            call = client.write()
            events = []
            try:
                for sequence in range(1, needed + 1):
                    targets = move()
                    targets[0]["values"]["completion"] = completion
                    await call.write(pb.WriteInput(request_id="ending", sequence=sequence,
                        input_timeout_ms=2000, targets=[pb.WriteTarget(**t) for t in targets]))
                async def consume():
                    async for event in call:
                        events.append(event)
                await asyncio.wait_for(consume(), 5)
            finally:
                call.cancel()
            final = events[-1].operation
            assert final.status == ("succeeded" if success else "failed")
            assert final.error == ("" if success else "episode ended without success")
            result = dictionary(final.result)
            assert result["episode_success"] == success
            assert result["target_reached"] is False
            assert result["completion"] == completion
            assert result.get("stream_end_reason") == ("episode_succeeded" if success else None)
            assert worker.steps == end_step
            methods = [name for name, _ in worker.calls]
            assert methods.count("prepare") == 6
            assert methods.count("stop_action_recording") == 1
            assert "recording" in result
            assert runtime.active is None
            if success:
                assert final.executed_sequence == 6
                assert "hold" not in methods
                # Early termination does not enable replay of an unread stream tail.
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await collect_write(client, move(), request_id="ending")
                assert error.value.code() == grpc.StatusCode.ALREADY_EXISTS
            # A new action in the finished episode must still fail without motion.
            rejected = await collect_write(client, move(), request_id="after-end")
            assert rejected.status == "failed" and "episode is finished" in rejected.error
            assert worker.steps == end_step
    asyncio.run(run())


@pytest.mark.parametrize("end_step", [11, 12])
@pytest.mark.parametrize("success", [False, True])
def test_runtime_prequeued_tail_is_never_dispatched(end_step, success):
    """Runtime-only: 20 prequeued batches, no gRPC sender, tail stays unread."""
    async def run():
        worker = EndingWorker(end_step=end_step, success=success, reached=False)
        adapter = RoboDojoAdapter(worker)
        runtime = Runtime(adapter.capabilities, adapter, adapter,
                          devices=adapter.devices, env=adapter)
        preloaded = asyncio.Queue()
        for sequence in range(1, 21):
            targets = move()
            preloaded.put_nowait(pb.WriteInput(request_id="preloaded", sequence=sequence,
                input_timeout_ms=2000, targets=[pb.WriteTarget(**t) for t in targets]))

        async def requests():
            while True:
                yield await preloaded.get()

        events = []
        async def consume():
            async for event in runtime.execute(requests()):
                events.append(event)
        try:
            await asyncio.wait_for(consume(), 2)
            final = events[-1].operation
            methods = [name for name, _ in worker.calls]
            steps = worker.steps
            active = runtime.active
            remaining = preloaded.qsize()
        finally:
            await runtime.close()
        assert final.status == ("succeeded" if success else "failed")
        assert steps == end_step
        assert methods.count("prepare") == 6
        assert methods.count("tick") == end_step
        assert remaining > 0
        assert active is None
        if success:
            assert "hold" not in methods
    asyncio.run(run())


def test_success_does_not_wait_for_an_open_input_stream():
    async def run():
        worker = EndingWorker(end_step=1, success=True, reached=False)
        async with running(worker) as (_, client):
            async def batches():
                yield move()
                await asyncio.Event().wait()
            async def consume():
                return [event async for event in write_batches(client,
                    batches(), request_id="open-stream", input_timeout_ms=10000)]
            events = await asyncio.wait_for(consume(), 2)
            assert events[-1].type == "completed"
            assert worker.steps == 1
            assert dictionary(events[-1].operation.result)["target_reached"] is False
    asyncio.run(run())


def test_guarded_track_stops_on_persistent_measured_error_and_resets_per_operation():
    from rap.model import ActionContext, ActionFailed

    feedback = {'position_error_m': .1, 'orientation_error_rad': .01}
    class TrackingWorker(FakeWorker):
        def call(self, method, **params):
            if method == 'prepare':
                return {'required_steps': 1}
            if method == 'tick':
                return {'done': False, 'action_complete': True,
                        'feedback': {'feedback': {'arm1': feedback}}}
            if method == 'feedback':
                raise AssertionError('the terminal tick already supplied same-step feedback')
            return super().call(method, **params)

    adapter = RoboDojoAdapter(TrackingWorker())
    targets = [dict(instance_id='arm1', capability='move_eef',
                    action={'mode': 'track', 'stop_on_tracking_loss': True})]
    context = ActionContext('first')
    for seq, distance in enumerate([.1, .01, .1, .1, .1], 1):
        context.sequence = seq
        feedback['position_error_m'] = distance
        if seq < 5:
            adapter.execute(targets, context)
        else:
            with pytest.raises(ActionFailed) as exc:
                adapter.execute(targets, context)
            assert exc.value.result['failed_stage'] == 'tracking_lost'
            assert exc.value.result['applied_sequence'] == 5
    adapter.execute(targets, ActionContext('second', sequence=1))
    targets[0]['action'].pop('stop_on_tracking_loss')
    for i in range(2, 7):
        context.sequence = i
        adapter.execute(targets, context)

def test_measured_tracking_waits_for_arrival_and_checks_every_interval():
    from rap.model import ActionContext, ActionFailed

    class PacedWorker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.errors = iter([.04, .025, .009])

        def call(self, method, **params):
            if method == 'prepare':
                return {'required_steps': 10}
            if method == 'tick':
                error = next(self.errors)
                return {'done': False, 'action_complete': False,
                        'feedback': {'target_reached': error <= .02,
                                     'feedback': {'arm1': {'position_error_m': error, 'orientation_error_rad': 0.}}}}
            return super().call(method, **params)

    worker = PacedWorker()
    adapter = RoboDojoAdapter(worker)
    targets = [dict(instance_id='arm1', capability='move_eef',
                    action={'mode': 'track', 'completion': 'target_reached', 'stop_on_tracking_loss': True})]
    assert adapter.execute(targets, ActionContext('arrive', sequence=1))['target_reached']
    worker.errors = iter([.09, .09, .09])
    with pytest.raises(ActionFailed, match='lost TCP tracking for 3 steps'):
        adapter.execute(targets, ActionContext('lost', sequence=1))
