"""gRPC transport only; execution and data semantics live in Runtime."""
from contextlib import aclosing
from functools import wraps
import asyncio
import inspect
import uuid

import grpc

from .model import RapError, struct
from .protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


async def abort(context, error):
    code = error.code if isinstance(error, RapError) else grpc.StatusCode.INTERNAL
    if isinstance(error, RapError) and error.reason:
        await context.abort(code, str(error), trailing_metadata=(("rap-error-reason", error.reason),))
    else:
        await context.abort(code, str(error))


def endpoint(method):
    if inspect.isasyncgenfunction(method):
        @wraps(method)
        async def stream(self, request, context):
            try:
                async with aclosing(method(self, request, context)) as response:
                    async for value in response:
                        yield value
            except Exception as error:
                await abort(context, error)
        return stream

    @wraps(method)
    async def unary(self, request, context):
        try:
            return await method(self, request, context)
        except Exception as error:
            await abort(context, error)
    return unary


class RAPService(rpc.RAPServicer):
    def __init__(self, io):
        self.io = io

    @endpoint
    async def Describe(self, request, context):
        return await self.io.describe(request)

    @endpoint
    async def Write(self, requests, context):
        first, last = None, None
        # A rejected retry must never borrow the original request's successful
        # terminal. Only operations created by this call can provide a result.
        known = {s.status.operation_id for s in self.io.runtime.actions.values()}
        known.update(s.operation_id for _, s, _ in self.io.history.values())
        async def observed():
            nonlocal first
            async for item in requests:
                if first is None:
                    first = item
                yield item
        try:
            async with aclosing(self.io.write(observed(), context)) as events:
                async for event in events:
                    last = pb.WriteEvent.FromString(event.SerializeToString())
                    yield event
        except Exception as error:
            # io.write cleanup has finished before this handler runs. Preserve
            # its measured prefix, error and stop uncertainty; emitting an error
            # event does not itself assert that a physical stop was confirmed.
            if last is None or last.type not in ('completed', 'failed', 'cancelled'):
                status = None
                if first is not None:
                    execution = self.io.runtime.actions.get(first.request_id)
                    record = self.io.history.get(first.request_id)
                    candidate = execution.status if execution else record[1] if record else None
                    if candidate is not None and candidate.operation_id not in known:
                        status = pb.OperationStatus.FromString(candidate.SerializeToString())
                if status is None:
                    status = pb.OperationStatus(operation_id=uuid.uuid4().hex,
                        request_id=first.request_id if first is not None else '', status='failed',
                        result=struct({'failure_stage': 'admission', 'may_have_executed': False}))
                status.status, status.error = 'failed', str(error)
                yield pb.WriteEvent(type='failed', operation=status)
            # Retain the precise gRPC rejection code for existing callers.
            raise

    @endpoint
    async def Read(self, request, context):
        async with aclosing(self.io.read(request)) as frames:
            async for frame in frames:
                try:
                    async with asyncio.timeout(self.io.runtime.read_capacity.send_timeout_s):
                        await context.write(frame)
                except TimeoutError as exc:
                    raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                   'Read receiver exceeded send timeout', reason='read_send_timeout') from exc
                finally:
                    del frame
