"""Protocol execution management. No device nodes or capability bindings."""
import asyncio
from copy import deepcopy
import math
import time

from .io import error, joined
from .protocol import rap_pb2 as pb
from .model import RapError
import grpc


def lookup(io, query):
    identifier = query.WhichOneof('identifier')
    if not identifier or not 1 <= len(getattr(query, identifier)) <= 128:
        raise error('INVALID_ARGUMENT', 'nonempty operation_id or request_id (max 128 chars) required')
    for _, status, _ in io.history.values():
        if getattr(status, identifier) == getattr(query, identifier):
            return status
    return io.runtime.lookup(query).status


async def operation_read(io, request):
    if request.targets or request.options or request.max_age_ms or request.max_skew_ms:
        raise error('INVALID_ARGUMENT', 'operation query cannot include device targets/options/sample constraints')
    rate = request.rate_hz or 5
    if request.mode == pb.CONTINUOUS and (not math.isfinite(rate) or not 0 < rate <= 20):
        raise error('INVALID_ARGUMENT', 'operation rate_hz must be in (0, 20]')
    with io.admit_read(operation=True):
        try:
            operation = lookup(io, request.operation)
        except RapError as exc:
            if exc.code != grpc.StatusCode.NOT_FOUND or io.runtime.journal is None:
                raise
            operation = await asyncio.to_thread(io.runtime.journal.lookup, request.operation)
            if operation is None:
                raise
        previous, sequence = None, 0
        while True:
            snapshot = deepcopy(operation)
            if snapshot != previous:
                sequence += 1
                frame = pb.DataFrame(sequence=sequence, emitted_at_unix_ns=time.time_ns(), operation=snapshot)
                with io.snapshots.operation_delivery.hold(frame.ByteSize() + 16):
                    try:
                        yield frame
                    finally:
                        del frame
                previous = snapshot
            # Check the delivered snapshot, never the mutable live record.
            if request.mode == pb.ONCE or snapshot.status != 'running':
                return
            await asyncio.sleep(1 / rate)


async def control_write(io, first, iterator):
    if io.runtime.read_only:
        raise error('PERMISSION_DENIED', 'execution control disabled on read-only deployment', reason='read_only')
    if first.targets or first.HasField('chunk') or first.sequence != 1 or not 1 <= len(first.request_id) <= 128:
        raise error('INVALID_ARGUMENT', 'control requires request_id, sequence=1 and no device targets')
    if not 100 <= (first.input_timeout_ms or 2000) <= 60000:
        raise error('INVALID_ARGUMENT', 'input_timeout_ms must be 100..60000')
    command = first.control.WhichOneof('command')
    if not command:
        raise error('INVALID_ARGUMENT', 'cancel, pause or resume is required')
    query = getattr(first.control, command)
    identifier = query.WhichOneof('identifier')
    if not identifier or not 1 <= len(getattr(query, identifier)) <= 128:
        raise error('INVALID_ARGUMENT', 'nonempty operation_id or request_id (max 128 chars) required')
    if identifier == 'request_id' and query.request_id == first.request_id:
        raise error('INVALID_ARGUMENT', 'control request_id must differ from the controlled request')

    async def invoke(status):
        operation = lookup(io, query)
        if operation.request_id in io.runtime.actions:
            response = await io.runtime.control(pb.ControlRequest(**{command: query}))
            status.control.CopyFrom(response)
            return
        if command != 'cancel':
            raise error('UNIMPLEMENTED', 'pause/resume is only supported by pausable actuator operations')
        if operation.status == 'running':
            task = io.active_tasks.get(operation.operation_id)
            if task is None:
                raise error('FAILED_PRECONDITION', 'this operation cannot be cancelled (single-request/finalization)')
            task.cancel()
            # Wait for the stream's finish handler and resource release, even
            # if the caller disconnects from this control Write.
            await joined(asyncio.gather(task, return_exceptions=True))
            if operation.status == 'running':
                raise error('UNAVAILABLE', 'cancel did not finish operation cleanup')
        status.control.operation.CopyFrom(operation)

    # Shared identity cache; control takes no device resources so it can reach
    # an active operation while its devices are exclusively claimed.
    async for event in io.unary_write(first, iterator, invoke):
        yield event
