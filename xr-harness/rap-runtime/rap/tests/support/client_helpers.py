"""Test shorthand for management capabilities; all requests use the public v3 RPCs.

These functions keep backend lifecycle assertions concise. They are not shipped in
rap.client and do not implement a compatibility transport.
"""
from google.protobuf.json_format import ParseDict
import asyncio
import grpc
import uuid
from types import SimpleNamespace
from rap.model import dictionary, struct
from rap.protocol import rap_pb2 as pb

class ReadValues:
    """Decode management payloads for test assertions; cancellation uses the real Read call."""
    def __init__(self, call, decode):
        self.call, self.decode = call, decode

    async def read(self):
        value = await self.call.read()
        return value if value is grpc.aio.EOF else self.decode(value)

    def cancel(self):
        return self.call.cancel()

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.read()
        if value is grpc.aio.EOF:
            raise StopAsyncIteration
        return value


class DescribePoll:
    """Test-only polling of unary Describe; the SDK has no status/watch method."""
    def __init__(self, client, request, options):
        self.client, self.request, self.options = client, request, options
        self.previous, self.done = None, asyncio.Event()

    def cancel(self):
        self.done.set()

    async def read(self):
        while not self.done.is_set():
            targets = [pb.TargetRef(**t) for t in dictionary(self.request.options).get('targets', [])]
            value = (await self.client.describe(pb.DescribeRequest(targets=targets), **self.options)).status
            if value != self.previous:
                self.previous = value
                if self.request.mode == pb.ONCE:
                    self.done.set()
                return SimpleNamespace(runtime=value)
            try:
                await asyncio.wait_for(self.done.wait(), .02)
            except TimeoutError:
                pass
        return grpc.aio.EOF


async def _invoke(client, device, capability, values, **options):
    result = await collect_write(client, [dict(instance_id=device, capability=capability, values=values)], **options)
    return result.result

async def plan_action(client, targets, *, expected_episode_id=''):
    return await _invoke(client, 'robot', 'plan', {'targets': [dict(instance_id=t['instance_id'],
        capability=t['capability'], values=t['values'], expected_binding_digest=t.get('expected_binding_digest', ''))
        for t in targets], 'expected_episode_id': expected_episode_id})

async def control(client, request=None, **commands):
    value = dictionary(request if request is not None else pb.ControlRequest(**commands))
    if 'stop' in value:
        return ParseDict(dictionary(await _invoke(client, 'robot', 'stop', value['stop'])), pb.ControlResponse())
    call = client.write(iter([pb.WriteInput(request_id=uuid.uuid4().hex, sequence=1,
        control=ParseDict(value, pb.OperationControl()))]))
    try:
        async for event in call:
            result = event.operation.control
        return result
    finally:
        call.cancel()

def status_stream(client, request=None, *, targets=(), operation=None, mode=None, **rpc_options):
    request = request or pb.ReadRequest()
    if mode is not None:
        request.mode = mode
    if operation is None:
        if targets:
            request.options.update({"targets": [dictionary(t) for t in targets]})
        return DescribePoll(client, request, rpc_options)
    request.operation.CopyFrom(operation)
    return ReadValues(client.read(request, **rpc_options), lambda frame: SimpleNamespace(operation=frame.operation))

async def get_status(client, request=None, *, targets=(), operation=None, **rpc_options):
    response = await first(status_stream(client, request, targets=targets, operation=operation,
                                                mode=pb.ONCE, **rpc_options))
    return next(iter(vars(response).values()))

def watch_status(client, request=None, *, targets=(), operation=None, **rpc_options):
    return status_stream(client, request, targets=targets, operation=operation, mode=pb.CONTINUOUS, **rpc_options)

async def _read_value(client, device, capability, **options):
    frame = await read_frame(client, targets=[pb.TargetRef(instance_id=device, capability=capability)],
                            options=struct(options))
    return frame.samples[0].values

async def describe_env(client):
    return await _read_value(client, 'environment', 'description')

async def get_env_state(client, *, include_score=False):
    value = await _read_value(client, 'environment', 'state', include_score=include_score)
    return ParseDict(dictionary(value), pb.EnvState())

async def reset_env(client, *, seed=None, task='', expected_episode_id='', request_id=None, options=None):
    value = dict(task=task, expected_episode_id=expected_episode_id, options={} if options is None else options)
    if seed is not None:
        value['seed'] = seed
    result = await _invoke(client, 'environment', 'reset', value, request_id=request_id)
    return ParseDict(dictionary(result), pb.EnvState())

async def set_recording(client, enabled):
    return await _invoke(client, 'environment', 'recording', {'enabled': enabled})


async def first(call):
    try:
        return await call.read()
    finally:
        call.cancel()


async def read_frame(client, **fields):
    return await first(client.read(pb.ReadRequest(**fields)))


def read_stream(client, **fields):
    return client.read(pb.ReadRequest(mode=pb.CONTINUOUS, **fields))


def write_batches(client, batches, *, request_id=None, input_timeout_ms=2000):
    request_id = uuid.uuid4().hex if request_id is None else request_id
    async def requests():
        sequence = 0
        async for targets in batches:
            sequence += 1
            yield pb.WriteInput(request_id=request_id, sequence=sequence,
                input_timeout_ms=input_timeout_ms, targets=[pb.WriteTarget(**t) for t in targets])
    return client.write(requests())


async def collect_write(client, targets, **options):
    async def batch():
        yield targets
    call = write_batches(client, batch(), **options)
    try:
        async for event in call:
            result = event.operation
        return result
    finally:
        call.cancel()


async def read_failed_write(call):
    """A rejection emits a terminal, followed by the original gRPC status."""
    terminal = await call.read()
    assert terminal.type == 'failed' and terminal.operation.status == 'failed'
    assert terminal.operation.error
    return await call.read()  # raises the original rejection code
