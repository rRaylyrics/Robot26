"""Public Write batch construction and terminal cancellation assertions."""
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb


def batch(request_id, targets):
    return pb.WriteInput(request_id=request_id, sequence=1, targets=[pb.WriteTarget(**t) for t in targets])


async def cancelled_record(client, request_id):
    query = client.read(pb.ReadRequest(mode=pb.CONTINUOUS,
        operation=pb.OperationQuery(request_id=request_id)), timeout=5)
    try:
        async for frame in query:
            operation = dictionary(frame.operation)
    finally:
        query.cancel()
    assert operation['status'] == 'cancelled'
    return operation
