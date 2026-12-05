from unittest.mock import patch

from cerebellum_robot import platform_observations as client
from cerebellum_robot.rap_protocol import rap_pb2 as pb


def test_once_native_acquisition_receives_the_callers_whole_budget():
    request = pb.ReadRequest(mode=pb.ONCE, targets=[pb.TargetRef(instance_id='camera', capability='rgb')])
    with patch.object(client, '_invoke', return_value=pb.DataFrame().SerializeToString()) as invoke:
        reader = client._Read('sim', request, timeout=3)
        next(reader)
        assert 2.5 < invoke.call_args.kwargs['timeout'] <= 3
        assert reader.done


def test_continuous_cached_polling_stays_short_and_cancellable():
    request = pb.ReadRequest(mode=pb.CONTINUOUS, targets=[pb.TargetRef(instance_id='arm', capability='state')])
    with patch.object(client, '_invoke', return_value=pb.DataFrame().SerializeToString()) as invoke:
        reader = client._Read('sim', request, timeout=3)
        next(reader)
        assert invoke.call_args.kwargs['timeout'] <= .5
        assert not reader.done
        reader.cancel()
        import pytest
        with pytest.raises(StopIteration):next(reader)
