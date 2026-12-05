from rap.tests.support.client_helpers import collect_write, write_batches
from rap.tests.support.client_helpers import control, get_status
"""Real encoding through ExecuteAction lifecycle; physics/cameras are deterministic fakes."""
import asyncio
import gzip
import json
import pytest

cv2 = pytest.importorskip("cv2")

from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.adapters.robodojo.tests.test_recording import frames
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, move, running
from rap.adapters.robodojo.tests.test_robodojo_engine import engine
from rap.adapters.robodojo.tests.test_media import RawRing
from rap.adapters.robodojo.media import Recorder


class RecordingWorker(FakeWorker):
    def __init__(self, root):
        super().__init__()
        self.engine = engine()
        self.engine.output = root
        self.engine.control_dt_s = .04
        self.engine.step_limit = 100
        self.engine.camera_frames = frames
        self.ring = RawRing()
        self.recorder = Recorder(self.ring.frames, root / 'recordings')
        self.capture(False)
        self.engine.env.close = lambda: None

    def capture(self, recordable):
        raw = self.ring.raw(recordable=recordable)
        try:
            raw['rgb'] = self.engine.camera_frames()
        except Exception as exc:
            raw['camera_error'] = str(exc)
        self.ring.frames.publish(raw)
        self.recorder.drain()

    def call(self, method, **params):
        if 'recording' in method:
            return self.recorder.call(method, **params)
        if method in {'prepare', 'tick', 'feedback', 'hold'}:
            self.calls.append((method, params))
            if method == 'tick':
                self.entered.set()
                self.release.wait(2)
            result = getattr(self.engine, method)(**params)
            self.steps = self.engine.steps
            if method == 'tick':
                self.capture(True)
            return result
        return super().call(method, **params)

    def close(self):
        self.recorder.close()
        self.ring.close()
        self.engine.close()


def assert_video(recording, count):
    assert recording['status'] == 'saved'
    assert len(recording['files']) == 3
    for item in recording['files']:
        cap = cv2.VideoCapture(item['path'])
        try:
            assert cap.isOpened() and cap.read()[0]
            assert cap.get(cv2.CAP_PROP_FRAME_COUNT) == item['frames'] == count
            assert item['duration_s'] == count / 25
        finally:
            cap.release()


def test_stream_one_clip_replay_no_new_clip_and_manual_recording_survives(tmp_path):
    async def run():
        worker = RecordingWorker(tmp_path)
        async with running(worker) as (_, client):
            manual = worker.call('start_recording')
            async def batches():
                yield move()
                yield move()
            events = [e async for e in write_batches(client, batches(), request_id='stream-video')]
            action = events[-1].operation
            assert action.status == 'succeeded'
            recording = dictionary(action.result)['recording']
            assert recording['action_id'] == action.operation_id
            assert recording['recording_id'] != manual['recording_id']
            assert_video(recording, 6)
            trace = recording["state_trace"]
            assert trace["status"] == "saved" and trace["frames"] == 6
            with gzip.open(trace["path"], "rt") as stream:
                states = [json.loads(line) for line in stream]
            assert states[0]["action_id"] == action.operation_id
            assert [s["frame_index"] for s in states] == [None, 0, 1, 2, 3, 4, 5]
            assert [s["env"]["steps"] for s in states] == list(range(7))
            assert [s["env"]["physics_steps"] for s in states] == list(range(0, 61, 10))
            assert worker.recorder.recordings['manual'].active
            replay = [e async for e in write_batches(client, batches(), request_id='stream-video')]
            assert dictionary(replay[-1].operation.result)['recording'] == recording
            assert worker.steps == 6
            assert len(list(tmp_path.glob('recordings/*'))) == 2
            queried = await get_status(client, operation=pb.OperationQuery(request_id='stream-video'))
            assert dictionary(queried.result)['recording'] == recording
            manual = worker.call('stop_recording')
            assert_video(manual, 6)
            assert 'state_trace' not in manual
    asyncio.run(run())


@pytest.mark.parametrize('failure', ['tolerance', 'prepare', 'camera'])
def test_failure_preserves_motion_outcome_and_recording(tmp_path, failure):
    async def run():
        worker = RecordingWorker(tmp_path)
        targets = move()
        if failure == 'tolerance':
            targets[0]['values'].update(completion='target_reached', position_tolerance_m=.00001)
        elif failure == 'prepare':
            targets[0]['values']['target_pose'][0] = 100
        else:
            def fail():
                raise RuntimeError('camera offline')
            worker.engine.camera_frames = fail
        async with running(worker) as (_, client):
            result = await collect_write(client, targets)
            recording = dictionary(result.result)['recording']
            assert result.status == ('succeeded' if failure == 'camera' else 'failed')
            if failure == 'tolerance':
                assert_video(recording, 11)
            elif failure == 'prepare':
                assert recording['status'] == 'empty' and recording['files'] == []
                assert worker.steps == 0
            else:
                assert recording['status'] == 'failed'
                assert recording['error'] == 'camera offline' and worker.steps == 3
    asyncio.run(run())


@pytest.mark.parametrize('disconnect', [False, True])
def test_cancel_or_disconnect_finalizes_partial_video(tmp_path, disconnect):
    async def run():
        worker = RecordingWorker(tmp_path)
        worker.release.clear()
        async with running(worker) as (runtime, client):
            task = asyncio.create_task(collect_write(client, move(), request_id='cancel-video'))
            async with asyncio.timeout(3):
                while not worker.entered.is_set():
                    await asyncio.sleep(.005)
            execution = runtime.active
            if disconnect:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                async with asyncio.timeout(3):
                    while not execution.context.cancelled.is_set():
                        await asyncio.sleep(.005)
            else:
                cancel = asyncio.ensure_future(control(client, cancel=pb.OperationQuery(request_id='cancel-video')))
                async with asyncio.timeout(3):
                    while not execution.context.cancelled.is_set():
                        await asyncio.sleep(.005)
            worker.release.set()
            await asyncio.wait_for(execution.done.wait(), 5)
            assert execution.status.status == 'cancelled' and worker.steps == 1
            assert_video(dictionary(execution.status.result)['recording'], 1)
            if not disconnect:
                assert (await cancel).operation.status == (await task).status == 'cancelled'
    asyncio.run(run())


def test_cancel_before_first_batch_does_not_return_previous_video(tmp_path):
    from rap.adapters.robodojo.adapter import RoboDojoAdapter
    from rap.model import struct
    from rap.runtime import Runtime

    async def run():
        worker = RecordingWorker(tmp_path)
        adapter = RoboDojoAdapter(worker)
        runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
        async def requests(request_id):
            yield pb.WriteInput(request_id=request_id, sequence=1, targets=[
                pb.WriteTarget(instance_id=t['instance_id'], capability=t['capability'],
                                values=struct(t['values'])) for t in move()])
        try:
            previous = [e async for e in runtime.execute(requests('previous'))]
            assert_video(dictionary(previous[-1].operation.result)['recording'], 3)
            stream = runtime.execute(requests('cancel-before-start'))
            await anext(stream)
            runtime._cancel(runtime.active)
            events = [e async for e in stream]
            video = dictionary(events[-1].operation.result)['recording']
            assert video['status'] == 'empty' and video['files'] == []
            assert 'recording_id' not in video
            assert worker.steps == 3
        finally:
            await runtime.close()
    asyncio.run(run())


def test_consecutive_execute_calls_link_to_previous_final_frame(tmp_path):
    async def run():
        worker = RecordingWorker(tmp_path)
        async with running(worker) as (_, client):
            first = dictionary((await collect_write(client, move())).result)['recording']
            second = dictionary((await collect_write(client, move())).result)['recording']
            with gzip.open(second['state_trace']['path'], 'rt') as stream:
                header = json.loads(next(stream))
            assert header['parent'] == dict(recording_id=first['recording_id'], frame_index=2)
    asyncio.run(run())


@pytest.mark.parametrize("capability,strict,status", [
    ("move_eef", False, "succeeded"), ("move_eef", True, "failed"),
    ("move_joints", False, "succeeded"), ("move_joints", True, "failed"),
    ("set_gripper_position", False, "failed"),
])
def test_arm_completion_with_unreached_gripper(tmp_path, capability, strict, status):
    async def run():
        worker = RecordingWorker(tmp_path)
        action = {"completion": "target_reached"}
        ident = "arm1"
        if capability == "set_gripper_position":
            ident = "gripper1"
            action["position"] = 0
        else:
            action["gripper"] = 0
            if strict:
                action["require_gripper_reached"] = True
            if capability == "move_joints":
                action["joint_positions"] = [0]*6
            else:
                action["target_pose"] = [0, 0, .50019, 0, 0, 0, 1]
        async with running(worker) as (_, client):
            outcome = await collect_write(client, [dict(instance_id=ident, capability=capability, values=action)])
            feedback = dictionary(outcome.result)["feedback"][ident]
            assert outcome.status == status
            assert feedback["gripper_reached"] is False
            assert feedback["grasp_status"] == "unknown"
            assert feedback.get("arm_reached") is (None if ident == "gripper1" else True)
    asyncio.run(run())
