"""Check the owned RAP endpoint only; never Read sensors or Write actuators."""
import json
import os
import grpc
from rap.protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def check(address, runtime_id, revision):
    if not address or not runtime_id or not revision:
        raise ValueError('missing_health_identity')
    with grpc.insecure_channel(address) as channel:
        d = rpc.RAPStub(channel).Describe(pb.DescribeRequest(), timeout=4)
    if d.runtime_id != runtime_id:
        raise ValueError('runtime_id_mismatch')
    if d.protocol_version != '3' or not d.status.healthy or not d.capabilities:
        raise ValueError('runtime_not_healthy_v3')
    if any(c.binding.revision != revision for c in d.capabilities):
        raise ValueError('revision_mismatch')
    return {'ok': True, 'runtime_id': d.runtime_id, 'scope': 'Describe only'}


if __name__ == '__main__':
    try:
        result = check(os.environ.get('RAP_HEALTH_ADDRESS'), os.environ.get('RAP_HEALTH_ID'),
                       os.environ.get('RAP_REVISION'))
    except (ValueError, grpc.RpcError) as exc:
        code = exc.code().name if isinstance(exc, grpc.RpcError) else str(exc)
        print(json.dumps({'ok': False, 'error': code}))
        raise SystemExit(2)
    print(json.dumps(result))
