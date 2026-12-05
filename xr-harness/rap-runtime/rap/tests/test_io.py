from rap.tests.support.client_helpers import collect_write, read_frame, read_stream
from rap.tests.support.client_helpers import get_status, reset_env
"""Three RPCs exercised directly, including binary non-motion providers."""
import asyncio
from contextlib import asynccontextmanager

import grpc
import pytest

from rap.tests.support.mock.audio import MockAudio, PCM
from rap.tests.support.mock import MockAdapter
from rap.client import Client
from rap.model import dictionary, struct
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server
from rap.tests.test_runtime import action, wait_until


@asynccontextmanager
async def running(audio=None, limit=256):
    adapter, audio = MockAdapter(), audio or MockAudio()
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter,
                      io_providers=[audio], history_limit=limit)
    server, port = await start_server(runtime)
    try:
        async with Client(f"127.0.0.1:{port}") as client:
            yield runtime, adapter, audio, client
    finally:
        await server.stop(0)
        await runtime.close()


def audio_input(request_id="audio", sequence=1, data=b"\0\0" * 320, encoding=PCM, pin=""):
    return pb.WriteInput(request_id=request_id, sequence=sequence, input_timeout_ms=500,
        targets=[pb.WriteTarget(instance_id="speaker", capability="audio", data=data,
                               encoding=encoding, expected_binding_digest=pin)])


def test_exactly_three_rpcs_and_old_paths_are_absent():
    assert pb.DESCRIPTOR.package == "rap.v3"
    assert not ({"ActionInput", "ActionTarget", "ActionStatus", "ActionEvent", "StatusRequest", "StatusResponse"}
                & set(pb.DESCRIPTOR.message_types_by_name))
    assert {k: [m.name for m in s.methods] for k, s in pb.DESCRIPTOR.services_by_name.items()} == {
        "RAP": ["Describe", "Write", "Read"]}
    async def scenario():
        async with running() as (_, _, _, client):
            for path in ("/rap.v2.State/Describe", "/rap.v2.Env/Reset", "/rap.core.v1.Core/Map"):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await client.channel.unary_unary(path)(b"")
                assert exc.value.code() == grpc.StatusCode.UNIMPLEMENTED
            desc = await client.describe()
            caps = {(c.instance_id, c.capability): c for c in desc.capabilities}
            assert caps["microphone", "audio"].definition.access == "read"
            assert caps["speaker", "audio"].definition.access == "write"
            assert caps["speaker", "audio"].verification == "simulated"
            assert ("environment", "recording") not in caps
            assert ("robot", "plan") not in caps
    asyncio.run(scenario())


def test_audio_binary_roundtrip_and_native_motion_can_run_concurrently():
    async def scenario():
        async with running() as (_, backend, audio, client):
            mic = read_stream(client, targets=[pb.TargetRef(instance_id="microphone", capability="audio")], rate_hz=50)
            first, second = await mic.read(), await mic.read()
            assert second.sequence == first.sequence + 1
            assert second.samples[0].timestamp_unix_ns > first.samples[0].timestamp_unix_ns
            assert len(first.samples[0].data) == 640 and first.samples[0].encoding == PCM
            call = client.write()
            await call.write(audio_input(data=first.samples[0].data))
            assert (await call.read()).type == "accepted"
            assert (await call.read()).operation.result["accepted_bytes"] == 640
            assert (await get_status(client)).busy
            assert (await collect_write(client, action())).status == "succeeded"
            await call.write(audio_input(sequence=2, data=second.samples[0].data))
            assert (await call.read()).operation.executed_sequence == 2
            await call.done_writing()
            terminal = await call.read()
            assert terminal.type == "completed" and terminal.operation.status == "succeeded"
            assert audio.accepted_bytes == 1280 and audio.completed == ["audio"]
            assert backend.executions == 1
            assert await call.read() is grpc.aio.EOF
            result = await get_status(client, operation=pb.OperationQuery(request_id="audio"))
            assert result.status == "succeeded" and result.result["accepted_bytes"] == 1280
            mic.cancel()
    asyncio.run(scenario())


@pytest.mark.parametrize("bad", [audio_input(encoding="wrong"), audio_input(data=b"x"*4098),
                                    audio_input(pin="sha256:old")])
def test_bad_audio_rejected_before_consumption(bad):
    async def scenario():
        async with running() as (_, _, audio, client):
            async def inputs():
                yield bad
            with pytest.raises(grpc.aio.AioRpcError):
                async for _ in client.write(inputs()):
                    pass
            assert audio.accepted_bytes == 0 and not audio.completed
    asyncio.run(scenario())


@pytest.mark.parametrize("half_close", [False, True])
def test_cancel_waits_for_cleanup_and_resource_conflicts_do_not_stop_owner(half_close):
    class SlowAudio(MockAudio):
        def __init__(self):
            super().__init__()
            self.entered, self.release = asyncio.Event(), asyncio.Event()

        async def finish(self, status, cancelled):
            self.entered.set()
            await asyncio.wait_for(self.release.wait(), 3)
            await super().finish(status, cancelled)

    async def scenario():
        audio = SlowAudio()
        async with running(audio) as (runtime, _, audio, client):
            owner = client.write()
            await owner.write(audio_input())
            await owner.read(); await owner.read()
            if half_close:
                await owner.done_writing()
                await asyncio.wait_for(audio.entered.wait(), 2)
            owner.cancel()
            await asyncio.wait_for(audio.entered.wait(), 2)
            contender = client.write()
            await contender.write(audio_input(request_id="contender"))
            rejected = await contender.read()
            assert rejected.type == 'failed' and rejected.operation.status == 'failed'
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await contender.read()
            assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            assert "speaker" in runtime.io.claims and not audio.cancelled
            assert (await get_status(client, operation=pb.OperationQuery(request_id="audio"))).status == "running"
            assert (await get_status(client)).busy
            audio.release.set()
            await wait_until(lambda: "speaker" not in runtime.io.claims)
            assert audio.cancelled == ["audio"], (audio.completed, runtime.io.resource_errors)
            assert (await get_status(client, operation=pb.OperationQuery(request_id="audio"))).status == "cancelled"
    asyncio.run(scenario())


def test_resource_stream_requires_cleanup_handler():
    from rap.io import CapabilityIO
    adapter, audio = MockAdapter(), MockAudio()
    audio.bindings[1].finish = None
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices)
    with pytest.raises(ValueError, match="finish handler"):
        CapabilityIO(runtime, [audio])


def test_cleanup_failure_fences_resource_and_retains_failed_status():
    class BrokenAudio(MockAudio):
        async def finish(self, status, cancelled):
            raise RuntimeError("simulated drain failed")
    async def scenario():
        async with running(BrokenAudio()) as (_, _, audio, client):
            async def inputs():
                yield audio_input()
            with pytest.raises(grpc.aio.AioRpcError):
                async for _ in client.write(inputs()):
                    pass
            status = await get_status(client, operation=pb.OperationQuery(request_id="audio"))
            assert status.status == "failed" and "drain failed" in status.error
            assert not (await get_status(client)).healthy
            call = client.write()
            await call.write(audio_input(request_id="next"))
            rejected = await call.read()
            assert rejected.type == 'failed' and rejected.operation.status == 'failed'
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await call.read()
            assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert audio.accepted_bytes == 640
    asyncio.run(scenario())


def test_unary_capability_rejects_extra_batch_before_side_effect_and_replays_result():
    async def scenario():
        async with running() as (_, adapter, _, client):
            target = pb.WriteTarget(instance_id="environment", capability="reset", values=struct({}))
            async def invalid():
                yield pb.WriteInput(request_id="reset", sequence=1, targets=[target])
                yield pb.WriteInput(request_id="reset", sequence=2, targets=[target])
            before = adapter.episode_id
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                async for _ in client.write(invalid()):
                    pass
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert adapter.episode_id == before
            args = [dict(instance_id="environment", capability="reset", values={})]
            first = await collect_write(client, args, request_id="reset")
            assert first.status == "succeeded" and adapter.episode_id != before
            assert await collect_write(client, args, request_id="reset") == first
            assert adapter.episode_id == first.result["episode_id"]
    asyncio.run(scenario())


def test_sequence_timeout_empty_payload_and_read_direction():
    async def scenario():
        async with running() as (_, _, audio, client):
            async def bad_sequence():
                yield audio_input()
                yield audio_input(sequence=3)
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                async for _ in client.write(bad_sequence()):
                    pass
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert audio.accepted_bytes == 640 and audio.cancelled == ["audio"]
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await read_frame(client, targets=[pb.TargetRef(instance_id="speaker", capability="audio")])
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            call = client.write()
            msg = audio_input(request_id="timeout")
            msg.input_timeout_ms = 100
            await call.write(msg)
            await call.read(); await call.read()
            rejected = await call.read()
            assert rejected.type == 'failed' and rejected.operation.status == 'failed'
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await call.read()
            assert exc.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
            assert audio.cancelled[-1] == "timeout"
    asyncio.run(scenario())


def test_history_saturation_does_not_start_untracked_side_effect():
    async def scenario():
        async with running(limit=1) as (runtime, adapter, _, client):
            call = client.write()
            await call.write(audio_input())
            await call.read(); await call.read()
            before = adapter.episode_id
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client)
            assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            assert before == adapter.episode_id
            call.cancel()
            await wait_until(lambda: not runtime.io.claims)
    asyncio.run(scenario())
