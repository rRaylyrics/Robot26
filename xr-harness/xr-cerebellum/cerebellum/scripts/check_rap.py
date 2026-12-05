"""Read-only RAP smoke test; motion checks require a simulated runtime."""
import argparse
import json
import time

import grpc
from cerebellum_robot.motion_pb2 import GetObsRequest, StreamStateRequest
from cerebellum_robot.rap_transport import RapTransport
from cerebellum_robot.robot_rpc import RobotRpc


def check(address, mock_motion=False):
    with grpc.insecure_channel(address) as channel:
        transport = RapTransport(channel)
        description = transport.describe()
        health = transport.Health()
        assert health.healthy, health.error
        state = transport.GetState()
        assert len(state.left.end_pose) == len(state.right.end_pose) == 7
        obs = transport.GetObs(GetObsRequest(rgb_only=True))
        images = {name: len(getattr(obs, name).data) for name in
                  ("camera_front", "camera_left", "camera_right")}
        assert all(images.values())
        stream = transport.StreamState(StreamStateRequest(rate_hz=20), timeout=3)
        started = time.monotonic()
        stamps = []
        try:
            for frame in stream:
                stamps.append(frame.timestamp_unix_ms)
                if len(stamps) == 10:
                    break
        finally:
            stream.close()
        assert stamps == sorted(stamps) and stamps[-1] > stamps[0]
        result = {"address": address, "runtime": description.runtime_id,
                  "capabilities": len(description.capabilities), "images_bytes": images,
                  "state_rate_hz": round(9 / (time.monotonic() - started), 2), "motion": []}
        if mock_motion:
            assert all(cap.verification == "simulated" for cap in description.capabilities), \
                "Motion checks are restricted to a fully simulated runtime"
            with RobotRpc(address) as robot:
                row = [None] * 14
                row[0] = .1
                assert robot.execute_action_chunk([row], control_dt_s=.01)["ok"]
                started = time.monotonic()
                assert robot.execute_action_chunk([row] * 20, control_dt_s=.02,
                    pause_check=lambda: .08 < time.monotonic() - started < .2)["ok"]
                started = time.monotonic()
                cancelled = robot.execute_action_chunk([row] * 100, control_dt_s=.02,
                    preempt_check=lambda: "test cancellation" if time.monotonic() - started > .1 else None)
                assert cancelled["preempted"] and not transport.status().busy
                assert robot.return_home()["ok"]
                assert abs(transport.GetState().left.end_pose[0]) < 1e-6
            result["motion"] = ["chunk", "pause/resume", "scoped cancel", "return_home"]
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True)
    parser.add_argument("--mock-motion", action="store_true")
    args = parser.parse_args()
    print(json.dumps(check(args.address, args.mock_motion), ensure_ascii=False, indent=2))
