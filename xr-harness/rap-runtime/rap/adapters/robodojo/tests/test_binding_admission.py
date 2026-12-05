"""RoboDojo binding pins, resource conflicts and pre-effect admission."""
import asyncio
from copy import deepcopy
import grpc
import pytest
from rap.declarations import device_view
from rap.protocol import rap_pb2 as pb
from rap.tests.support.client_helpers import collect_write, read_frame, plan_action, get_status
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, move, running as running_robodojo

def test_describe_hardware_attributes_and_pinned_execute_replay_over_grpc():
    async def scenario():
        worker = FakeWorker()
        async with running_robodojo(worker) as (_, client):
            view = device_view(await client.describe())
            devices = {d["instance_id"]: d for d in view["devices"]}
            assert set(devices) == {d["instance_id"] for d in worker.info["devices"]} | {"environment", "arm"}
            left = devices["arm1"]["capabilities"]
            cap = left["move_eef"]
            assert cap["resources"] == ["arm1", "gripper1"]
            assert cap["dependencies"][0]["target"] == {"instance_id": "arm1", "capability": "state"}
            assert not cap.get("dependencies_complete", False)
            assert not left["state"].get("resources")
            payload = move()
            payload[0]["expected_binding_digest"] = cap["binding_digest"]
            result = await collect_write(client, payload, request_id="pinned")
            assert result.status == "succeeded" and "recording" in result.result
            steps = worker.steps
            assert await collect_write(client, payload, request_id="pinned") == result
            assert worker.steps == steps
            assert (await get_status(client, operation=pb.OperationQuery(request_id="pinned"))).status == "succeeded"
            frame = await read_frame(client, targets=[pb.TargetRef(instance_id="arm1", capability="state")])
            assert frame.samples[0].target.instance_id == "arm1"
            # Dependencies are descriptive; no recursive public State.Read call.
            assert sum(name == "prepare" for name, _ in worker.calls) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["write", "plan_action"])
def test_stale_contract_rejected_before_worker_side_effects(method):
    async def scenario():
        worker = FakeWorker()
        async with running_robodojo(worker) as (_, client):
            payload = move()
            payload[0]["expected_binding_digest"] = "sha256:stale"
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await (plan_action(client, payload) if method == "plan_action" else collect_write(client, payload))
            assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert not worker.calls and worker.steps == 0
    asyncio.run(scenario())


def test_robodojo_arm_and_own_gripper_conflict_but_dual_arm_batch_works():
    async def scenario():
        worker = FakeWorker()
        async with running_robodojo(worker) as (_, client):
            payload = move() + [{"instance_id": "gripper1", "capability": "set_gripper_position",
                                  "values": {"position": 0}}]
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await collect_write(client, payload)
            assert "resource gripper1" in exc.value.details()
            assert not worker.calls
            payload = move()
            payload.append({**deepcopy(payload[0]), "instance_id": "arm2"})
            assert (await collect_write(client, payload)).status == "succeeded"
    asyncio.run(scenario())
