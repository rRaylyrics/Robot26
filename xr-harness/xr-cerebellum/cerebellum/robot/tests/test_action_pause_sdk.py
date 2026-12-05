"""Pause/cancel and platform sentinels over a real native RAP connection."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import os
import runpy
import sys
import time
from unittest import mock
import pytest
from cerebellum_robot.robot_rpc import RobotRpc
from cerebellum_robot.rap_transport import trajectory_targets


def wait_for(predicate):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError("RAP progress timed out")


def test_paused_time_does_not_use_active_timeout(service):
    service.delay = .15
    paused = [True]
    with RobotRpc(service.address, motion_timeout_s=.3) as client, ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.execute_action_chunk, [[None] * 14], pause_check=lambda: paused[0])
        time.sleep(.35)
        assert not service.requests and not future.done()
        paused[0] = False
        wait_for(lambda: service.busy)
        paused[0] = True
        wait_for(lambda: service.paused)
        time.sleep(.35)
        assert not future.done()
        paused[0] = False
        assert future.result(3)["ok"]


def test_control_failure_cancels_owned_action(service):
    service.delay = 1
    control = service.transport.motion.Control
    def fail_pause(request, **kwargs):
        if request.WhichOneof('command') == 'pause':
            raise RuntimeError('control failed')
        return control(request, **kwargs)
    with mock.patch.object(service.transport.motion, "Control", side_effect=fail_pause):
        with pytest.raises(RuntimeError, match="control failed"):
            service.transport.execute(trajectory_targets({"steps": [[None] * 14], "control_dt_s": .02}),
                                      pause_check=lambda: service.busy)
    assert service.cancelled.is_set() and not service.busy


@pytest.mark.parametrize("rtc", [False, True])
def test_platform_loop_obeys_pause_file(service, tmp_path, rtc):
    service.delay = .35
    completed, logs = [], []
    with RobotRpc(service.address) as client, ThreadPoolExecutor(1) as pool:
        class Model:
            config = SimpleNamespace(vla_uri="")
            def __init__(self, config):
                self.client = SimpleNamespace(robot=client)
            def robot_obs(self):
                return {"rgb_paths": {}, "timestamp_unix_ms": int(time.time()*1000)}
            def robot_state(self):
                return client.get_state()
            def vla_infer(self, *args, **kwargs):
                return {"actions": [[None]*14]*20, "request_id": "model", "action_count": 20}
            def vla_execute_prepared(self, rows, instruction, **kwargs):
                result = client.execute_action_chunk(rows, control_dt_s=.02,
                    pause_check=kwargs["pause_check"], preempt_check=kwargs["preempt_check"])
                completed.append(result)
                return {"motion": result}
            def vla_infer_and_execute(self, instruction, views, state, **kwargs):
                vla = self.vla_infer()
                return {"vla": vla, **self.vla_execute_prepared(vla["actions"], instruction, **kwargs)}
        main = runpy.run_path(str(Path(__file__).resolve().parents[2]/"platform/motion_loop.py"))["main"]
        pause_file, stop_file = tmp_path/"pause", tmp_path/"stop"
        args = ["motion_loop.py", "pause test", "--cycles", "1", "--interpolation", "1",
                "--pause-file", str(pause_file), "--stop-file", str(stop_file), "--rtc-trigger-steps", "1"]
        if rtc:
            args.append("--vla-rtc")
        with mock.patch.dict(os.environ, {"CEREBELLUM_VLA_ASYNC_PREFETCH": "0", "CEREBELLUM_VLA_WARMUP": "0"}), \
             mock.patch.object(sys, "argv", args), mock.patch.dict(main.__globals__, {
                "ToolsetBridge": Model, "load_config": lambda: None,
                "log": lambda event, **kw: logs.append((event, kw)), "MAX_CONSECUTIVE_FAILURES": 1}):
            future = pool.submit(main)
            try:
                wait_for(lambda: service.busy)
                pause_file.touch()
                wait_for(lambda: service.paused)
                time.sleep(.1)
                assert not future.done()
                pause_file.unlink()
                assert future.result(3) == 0
                assert len(completed) == 1 and completed[0]["ok"]
            finally:
                stop_file.touch()
                future.result(3)
