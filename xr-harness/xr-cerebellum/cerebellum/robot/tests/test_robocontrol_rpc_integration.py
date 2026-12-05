"""Offline smoke test for the Robocontrol mock gRPC service."""

from __future__ import annotations

import json
import math
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import grpc


CLIENT_ROOT = Path(__file__).resolve().parents[1]
TOOLSET_ROOT = CLIENT_ROOT.parent
RPC_ROOT = Path(
    os.environ.get("CEREBELLUM_MOTION_ROOT", Path(__file__).resolve().parents[1] / "motion")
).expanduser().resolve()
sys.path.insert(0, str(CLIENT_ROOT / "src"))

from contextlib import nullcontext

from cerebellum_robot.robot_rpc import MotionFailed, RobotRpc  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_server(client: RobotRpc, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 10.0
    last_error = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise RuntimeError(
                f"server exited with {process.returncode}:\n{output}"
            )
        try:
            health = client.health()
            assert health["healthy"] and health["backend"] == "mock"
            return
        except grpc.RpcError as exc:
            last_error = exc
            time.sleep(0.05)
    raise TimeoutError(f"server health check timed out: {last_error}")


def main() -> None:
    if not (RPC_ROOT / "server.py").is_file():
        raise RuntimeError(
            "motion service checkout not found; set CEREBELLUM_MOTION_ROOT"
        )
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="robocontrol-rpc-test-") as temp_dir:
        temp = Path(temp_dir)
        config_path = temp / "config.json"
        log_path = temp / "commands.jsonl"
        vla_log_path = temp / "vla.jsonl"
        config_path.write_text(
            json.dumps(
                {
                    "control_dt_default_s": 0.005,
                    "control_dt_min_s": 0.001,
                    "interpolation_default": 2,
                    "hold_duration_s": 0.005,
                    "state_check_interval": 1,
                    "log_path": str(log_path),
                    "replay_autostart": True,
                    "replay_window_s": 30.0,
                    "replay_sample_hz": 20.0,
                    "replay_root": str(temp / "replay"),
                    "replay_max_disk_mb": 64.0,
                    "camera_calibration_date": "2026-08-04 16:48:26",
                    "camera_calibration_robot_sn": "MOCK-DESKTOP",
                    "left_neutral_from_head": [
                        1, 0, 0, 0,
                        0, 1, 0, 0,
                        0, 0, 1, 0,
                        0, 0, 0, 1,
                    ],
                    "right_neutral_from_head": [
                        1, 0, 0, 0,
                        0, 1, 0, 0,
                        0, 0, 1, 0,
                        0, 0, 0, 1,
                    ],
                    "left_tcp_offset": [0.1, 0, 0],
                    "right_tcp_offset": [0.1, 0, 0],
                }
            )
        )
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        process = subprocess.Popen(
            [
                sys.executable,
                str(RPC_ROOT / "server.py"),
                "--backend",
                "mock",
                "--port",
                str(port),
                "--config",
                str(config_path),
            ],
            cwd="/tmp",
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        def mock_vla_transport(uri, observation, timeout_s):
            assert uri == "ws://mock-vla:1166"
            assert timeout_s == 3.0
            assert observation["instruction"] == "Move both mock arms."
            assert set(observation["views"]) == {
                "camera_front",
                "camera_left",
                "camera_right",
            }
            left = list(observation["state"]["follow1_pos"])
            right = list(observation["state"]["follow2_pos"])
            left_early, left_1, left_2 = list(left), list(left), list(left)
            right_early, right_1, right_2 = list(right), list(right), list(right)
            left_early[0] = 0.03
            right_early[1] = -0.03
            left_1[0], left_2[0] = 0.01, 0.02
            right_1[1], right_2[1] = -0.01, -0.02
            return (
                {"model": "wall-x-mock", "env": "x2robot"},
                {
                    # The serving response prepends the measured agent state.
                    "follow1_pos": [left, left_early, left_1, left_2],
                    "follow2_pos": [right, right_early, right_1, right_2],
                    "server_timing": {"infer_ms": 1.25},
                },
            )

        client = RobotRpc(
            f"127.0.0.1:{port}",
            motion_timeout_s=10.0,
            record_timeout_s=10.0,
            vla_uri="ws://mock-vla:1166",
            vla_timeout_s=3.0,
            vla_log_path=str(vla_log_path),
            vla_transport=mock_vla_transport,
        )
        second = RobotRpc(
            f"127.0.0.1:{port}",
        )
        try:
            _wait_for_server(client, process)
            unauthenticated = RobotRpc(f"127.0.0.1:{port}")
            try:
                assert unauthenticated.get_state()["backend"] == "mock"
                assert unauthenticated.get_obs(decode=False)["rgb"]
                assert unauthenticated.camera_point_to_action(
                    [0.2, 0.02, 0.03]
                )["ok"]
            finally:
                unauthenticated.close()

            # 默认 rgb_only=True（2026-09-17）；本条专门验全量口径（含 depth），
            # 故显式 rgb_only=False。默认口径的单测见 test_mcp.py。
            observation = client.get_obs(decode=False, rgb_only=False)
            assert set(observation["rgb"]) == {
                "camera_front",
                "camera_left",
                "camera_right",
            }
            assert observation["rgb"]["camera_front"] == b"mock-front-jpeg"
            assert observation["depth"] == b"mock-depth-png"
            assert observation["metadata"]["depth"]["frame_id"] == "mock_depth"

            deadline = time.monotonic() + 2.0
            replay_status = client.get_replay_status()
            while replay_status["sample_count"] < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
                replay_status = client.get_replay_status()
            assert replay_status["running"]
            assert replay_status["sample_count"] >= 2
            assert replay_status["storage_path"] == str(
                (temp / "replay").resolve()
            )
            replay_frame = client.get_replay_frame(offset_ms=-20)
            assert replay_frame["images"]["camera_front"]["data"] == (
                b"mock-front-jpeg"
            )
            assert replay_frame["state"]["backend"] == "mock"
            replay_samples = list(
                client.stream_replay(
                    start_offset_ms=-1000,
                    duration_ms=1000,
                    max_samples=20,
                )
            )
            assert replay_samples
            assert all(
                sample["images"]["camera_left"]["data"]
                == b"mock-left-jpeg"
                for sample in replay_samples
            )
            stopped_replay = client.stop_replay(clear_buffer=False)
            assert not stopped_replay["running"]
            assert stopped_replay["sample_count"] >= 2
            restarted_replay = client.start_replay()
            assert restarted_replay["running"]

            state_before_plan = client.get_state()
            plan = client.camera_point_to_action(
                [0.2, 0.02, 0.03],
                arm="right",
            )
            assert plan["ok"]
            assert plan["robot_sn"] == "MOCK-DESKTOP"
            assert plan["calibration_date"] == "2026-08-04 16:48:26"
            assert plan["point_neutral_xyz"] == [0.2, 0.02, 0.03]
            assert len(plan["target_tcp_pose"]) == 7
            assert len(plan["target_flange_pose"]) == 7
            assert len(plan["action_14d"]) == 14
            assert abs(plan["target_flange_pose"][0] - 0.1) < 1e-9
            assert plan["action_14d"][:7] == [0, 0, 0, 0, 0, 0, 3.9]
            assert abs(plan["action_14d"][7] - 0.1) < 1e-9
            assert client.get_state()["right"]["end_pose"] == (
                state_before_plan["right"]["end_pose"]
            )

            explicit_plan = client.camera_point_to_action(
                [0.2, 0.02, 0.03],
                arm="right",
                orientation_mode="explicit_rpy",
                orientation_rpy=[0, 0, math.pi / 2],
                approach_offset_xyz=[0, 0, 0.01],
                gripper_command=2.5,
            )
            assert abs(explicit_plan["target_flange_pose"][0] - 0.2) < 1e-9
            assert abs(explicit_plan["target_flange_pose"][1] + 0.08) < 1e-9
            assert abs(explicit_plan["target_tcp_pose"][2] - 0.04) < 1e-9
            assert abs(explicit_plan["action_14d"][12] - math.pi / 2) < 1e-9
            assert explicit_plan["action_14d"][13] == 2.5

            with nullcontext():
                assert not client.health()["lease_held"]

                vla_result = client.infer_and_execute(
                    "Move both mock arms.",
                    {
                        "camera_front": b"mock-front-jpeg",
                        "camera_left": b"mock-left-jpeg",
                        "camera_right": b"mock-right-jpeg",
                    },
                    request_id="smoke-vla-action-1",
                    record=True,
                    bag_name="agenticVLA_RPC_mock_vla_call01",
                    topic_name="rpc_mock_vla",
                    correlation_id="rpc-smoke-vla-call01",
                    interpolation=1,
                )
                assert vla_result["ok"]
                assert vla_result["vla"]["action_count"] == 3
                # chunk 裁剪（对齐丢弃）已整链移除：推理出的 3 步原样执行，
                # 回执里不再有 execution_alignment。
                assert "execution_alignment" not in vla_result["vla"]
                assert all(
                    len(action) == 14
                    for action in vla_result["vla"]["actions"]
                )
                assert (
                    vla_result["record"]["stopped"]["status"]["status_name"]
                    == "IDLE"
                )
                assert abs(
                    vla_result["motion"]["final_state"]["left"]["end_pose"][0]
                    - 0.02
                ) < 1e-9

                record_started = client.start_record(
                    "agenticVLA_RPC_mock_call01",
                    "rpc_mock_motion",
                    instruction="Move both arms in the mock workspace.",
                    correlation_id="rpc-smoke-call01",
                    request_id="smoke-record-start-1",
                )
                assert record_started["ok"]
                assert record_started["status"]["status_name"] == "RECORDING"
                assert record_started["recording_token"]
                record_duplicate = client.start_record(
                    "agenticVLA_RPC_mock_call01",
                    "rpc_mock_motion",
                    instruction="Move both arms in the mock workspace.",
                    correlation_id="rpc-smoke-call01",
                    request_id="smoke-record-start-1",
                )
                assert record_duplicate["deduplicated"]
                assert (
                    record_duplicate["recording_token"]
                    == record_started["recording_token"]
                )

                single_target_state = client.get_state()
                single_target = [
                    *single_target_state["left"]["end_pose"][:6],
                    single_target_state["left"]["gripper"],
                    single_target_state["right"]["end_pose"][0] + 0.01,
                    *single_target_state["right"]["end_pose"][1:6],
                    single_target_state["right"]["gripper"],
                ]
                single_result = client.execute_action_chunk(
                    [single_target],
                    instruction="Move the mock right arm to one target pose.",
                    request_id="smoke-single-target-1",
                    interpolation=2,
                    interpolation_mode="smootherstep",
                )
                assert single_result["ok"]
                # measured state plus one target, with two interpolated steps
                assert single_result["interpolated_steps"] == 3
                assert abs(
                    single_result["final_state"]["right"]["end_pose"][0]
                    - single_target[7]
                ) < 1e-9

                actions = [
                    [0, 0, 0, 0, 0, 0, 3.9, 0, 0, 0, 0, 0, 0, 3.9],
                    [
                        0.02,
                        0,
                        0,
                        0,
                        0,
                        0,
                        3.5,
                        0,
                        -0.02,
                        0,
                        0,
                        0,
                        0,
                        3.4,
                    ],
                ]
                result = client.execute_action_chunk(
                    actions,
                    instruction="Move both arms in the mock workspace.",
                    request_id="smoke-action-1",
                    interpolation=2,
                )
                assert result["ok"]
                # measured state + two raw actions, with two transitions each
                assert result["interpolated_steps"] == 5
                assert result["executed_steps"] == 5
                assert result["final_state"]["busy"] is False
                assert abs(result["final_state"]["left"]["end_pose"][0] - 0.02) < 1e-9

                duplicate = client.execute_action_chunk(
                    actions,
                    instruction="Move both arms in the mock workspace.",
                    request_id="smoke-action-1",
                    interpolation=2,
                )
                assert duplicate["deduplicated"]
                assert duplicate["executed_steps"] == result["executed_steps"]

                # SafeStop is intentionally lease-free and must interrupt a
                # currently executing chunk from another RPC worker.
                long_actions = []
                for index in range(20):
                    left_x = 0.02 if index % 2 == 0 else 0.03
                    right_y = -0.02 if index % 2 == 0 else -0.03
                    long_actions.append(
                        [
                            left_x,
                            0,
                            0,
                            0,
                            0,
                            0,
                            3.5,
                            0,
                            right_y,
                            0,
                            0,
                            0,
                            0,
                            3.4,
                        ]
                    )
                interrupted = {}

                def run_long_action():
                    try:
                        client.execute_action_chunk(
                            long_actions,
                            instruction="Long mock action for SafeStop.",
                            request_id="smoke-interrupt-1",
                            interpolation=10,
                        )
                    except MotionFailed as exc:
                        interrupted["result"] = exc.result

                motion_thread = threading.Thread(target=run_long_action)
                motion_thread.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not client.health()["busy"]:
                    time.sleep(0.01)
                assert client.health()["busy"]
                stop_during_motion = second.safe_stop("offline interrupt test")
                motion_thread.join(timeout=5)
                assert not motion_thread.is_alive()
                assert stop_during_motion["ok"]
                assert interrupted["result"]["executed_steps"] < (
                    1 + len(long_actions) * 10
                )

                # Routine instruction correction uses scoped cancellation of
                # only this ExecuteActionChunk RPC, not the global SafeStop
                # control path. The client waits until the server has observed
                # context cancellation, held measured pose and become idle.
                cancel_after = time.monotonic() + 0.05
                preempted = client.execute_action_chunk(
                    long_actions,
                    instruction="Stale instruction to preempt.",
                    request_id="smoke-preempt-1",
                    interpolation=10,
                    preempt_check=(
                        lambda: "test_instruction_changed"
                        if time.monotonic() >= cancel_after else None
                    ),
                    preempt_poll_s=0.01,
                )
                assert preempted["preempted"] is True
                assert preempted["preempt_reason"] == "test_instruction_changed"
                assert preempted["execution_started"] is True
                assert preempted["idle_confirmed"] is True
                assert client.health()["busy"] is False

                grip = client.set_grippers(
                    2.0,
                    2.5,
                    duration_s=0.05,
                    request_id="smoke-gripper-1",
                )
                assert grip["ok"] and not grip["final_state"]["busy"]
                assert abs(grip["final_state"]["left"]["gripper"] - 2.0) < 1e-9

                home = client.return_home(
                    duration_s=1.0,
                    gripper_open_position=3.9,
                    gripper_open_duration_s=0.2,
                    request_id="smoke-home-1",
                )
                assert home["ok"]
                assert abs(home["final_state"]["left"]["end_pose"][0]) < 0.002

            health = client.health()
            assert not health["lease_held"]
            assert health["record_status_name"] == "RECORDING"

            # The recording token remains valid after the control lease is
            # released, so recording can always be cleanly finalized.
            record_stopped = client.stop_record(
                record_started["recording_token"],
                request_id="smoke-record-stop-1",
            )
            assert record_stopped["ok"]
            assert record_stopped["compression_observed"]
            assert record_stopped["status"]["status_name"] == "IDLE"
            record_stop_duplicate = client.stop_record(
                record_started["recording_token"],
                request_id="smoke-record-stop-1",
            )
            assert record_stop_duplicate["deduplicated"]
            assert client.get_record_status()["bag_num"] == 2

            stop = client.safe_stop("offline smoke complete")
            assert stop["ok"]

            records = [
                json.loads(line)
                for line in log_path.read_text().splitlines()
                if line.strip()
            ]
            camera_plans = [
                item
                for item in records
                if item["event"] == "camera_point_to_action"
            ]
            assert len(camera_plans) == 3
            assert camera_plans[0]["arm"] == "right"
            assert len(camera_plans[0]["action_14d"]) == 14
            starts = [
                item
                for item in records
                if item["event"] == "action_start"
                and item.get("request_id") == "smoke-action-1"
            ]
            commands = [
                item
                for item in records
                if item["event"] == "command"
                and item.get("request_id") == "smoke-action-1"
            ]
            ends = [
                item
                for item in records
                if item["event"] == "action_end"
                and item.get("request_id") == "smoke-action-1"
            ]
            assert len(starts) == 1
            assert len(ends) == 1
            assert starts[0]["action_chunk_length"] == len(actions)
            assert ends[0]["action_chunk_length"] == len(actions)
            assert starts[0]["instruction"] == (
                "Move both arms in the mock workspace."
            )
            assert len(commands) == result["executed_steps"]
            assert all(
                command["instruction"]
                == "Move both arms in the mock workspace."
                for command in commands
            )
            vla_action_starts = [
                item
                for item in records
                if item["event"] == "action_start"
                and item.get("request_id") == "smoke-vla-action-1"
            ]
            assert len(vla_action_starts) == 1
            # chunk 裁剪（对齐丢弃）已整链移除：action_start 不再携带
            # action_chunk_alignment 元数据。
            assert "action_chunk_alignment" not in vla_action_starts[0]
            record_starts = [
                item
                for item in records
                if item["event"] == "record_start"
                and item.get("request_id") == "smoke-record-start-1"
            ]
            record_stops = [
                item
                for item in records
                if item["event"] == "record_stop"
                and item.get("request_id") == "smoke-record-stop-1"
            ]
            assert len(record_starts) == 1
            assert record_starts[0]["instruction"] == (
                "Move both arms in the mock workspace."
            )
            assert len(record_stops) == 1
            assert record_stops[0]["compression_observed"]
            vla_records = [
                json.loads(line)
                for line in vla_log_path.read_text().splitlines()
                if line.strip()
            ]
            inference_records = [
                item
                for item in vla_records
                if item["event"] == "vla_inference"
                and item["request_id"] == "smoke-vla-action-1-vla"
            ]
            execute_records = [
                item
                for item in vla_records
                if item["event"] == "vla_execute_end"
                and item["request_id"] == "smoke-vla-action-1"
            ]
            assert len(inference_records) == 1
            assert inference_records[0]["instruction"] == "Move both mock arms."
            assert inference_records[0]["action_count"] == 3
            assert len(execute_records) == 1
            # chunk 裁剪已整链移除：3 步全部执行，且不再记 discarded_action_count。
            assert execute_records[0]["execution_action_count"] == 3
            assert "discarded_action_count" not in execute_records[0]
            assert execute_records[0]["record_status"] == "IDLE"
            print("Robocontrol mock gRPC smoke test passed")
        finally:
            client.close()
            second.close()
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if process.returncode not in (0, -signal.SIGTERM):
                output = process.stdout.read() if process.stdout else ""
                raise RuntimeError(
                    f"server exited with {process.returncode}:\n{output}"
                )


if __name__ == "__main__":
    main()
