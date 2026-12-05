"""Production V3-only mode cannot silently reconnect using the old protocol."""
import grpc
import pytest

from cerebellum_robot.rap_connection import Connection
from cerebellum_robot.rap_protocol import rap_pb2 as pb


def test_v3_requirement_rejects_a_live_v2_endpoint(service):
    with grpc.insecure_channel(service.address) as channel:
        connection = Connection(channel, required_version='3')
        with pytest.raises(grpc.RpcError) as error:
            connection.state.Describe(pb.DescribeRequest(), timeout=2)
        assert error.value.code() == grpc.StatusCode.UNIMPLEMENTED
        assert connection.version is None


def test_invalid_protocol_setting_is_rejected_before_network():
    with pytest.raises(ValueError, match='auto or 3'):
        Connection(None, required_version='2')
