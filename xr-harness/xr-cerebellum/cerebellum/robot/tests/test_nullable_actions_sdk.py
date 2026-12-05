"""Nullable action values cross RAP unchanged; the runtime resolves holds."""
import grpc
import pytest
from unittest import mock
from cerebellum_robot.robot_rpc import RobotRpc


def test_generators_preserve_every_row_and_null(service):
    rows = ((None if i == j else 0.0 for i in range(14)) for j in range(3))
    with RobotRpc(service.address) as client:
        result = client.execute_action_chunk(rows)
    targets = service.requests[0].targets
    values = [list(left) + list(right) for left, right in
              zip(targets[0].action["steps"], targets[1].action["steps"])]
    assert result["requested_steps"] == 3
    assert len(values) == 3
    for j, row in enumerate(values):
        assert len(row) == 14 and row[j] is None and row[(j+1) % 14] == 0


def test_numeric_matrix_uses_the_same_rap_schema(service):
    rows = [[0.0] * 14, [.1] * 14]
    with RobotRpc(service.address) as client:
        client.execute_action_chunk(rows)
    for target, offset in zip(service.requests[0].targets, (0, 7)):
        assert [list(row) for row in target.action["steps"]] == [row[offset:offset + 7] for row in rows]


def test_send_failure_is_not_retried_or_filled_from_state(service):
    with RobotRpc(service.address) as client, \
         mock.patch.object(client._stub.motion, "ExecuteAction", side_effect=grpc.RpcError("unavailable")) as send, \
         mock.patch.object(client, "get_state") as read:
        with pytest.raises(grpc.RpcError):
            client.execute_action_chunk([[None] * 14])
        send.assert_called_once()
        read.assert_not_called()
