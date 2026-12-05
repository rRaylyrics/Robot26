from rap.tests.support.client_helpers import collect_write, read_frame
from rap.tests.support.client_helpers import control, describe_env, get_env_state, get_status, reset_env, set_recording
import asyncio
from contextlib import asynccontextmanager
import threading

import grpc
import pytest
from google.protobuf.empty_pb2 import Empty

from rap.tests.support.mock import MockAdapter
from rap.client import Client
from rap.model import dictionary as struct_dictionary


from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server
from rap.tests.test_runtime import action

def dictionary(value):
    if isinstance(value, pb.EnvState):
        return {"episode_id": value.episode_id, **struct_dictionary(value.state)}
    return struct_dictionary(value)


class Environment:
    def __init__(self):
        self.resets = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def describe_env(self):
        return {"backend": "test"}

    def get_env_state(self, include_score=False):
        value = {"episode_id": str(self.resets), "steps": 0}
        if include_score:
            value["score"] = self.get_score()
        return value

    def get_score(self):
        return {"score": 0, "episode_id": str(self.resets)}

    def reset_env(self, *, seed, task, expected_episode_id, options):
        self.entered.set()
        self.release.wait(3)
        if expected_episode_id and expected_episode_id != str(self.resets):
            raise ValueError("wrong episode")
        self.resets += 1
        return {"episode_id": str(self.resets), "seed": seed or 0, "task": task}


@asynccontextmanager
async def running(env=None):
    adapter = MockAdapter()
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=env)
    server, port = await start_server(runtime)
    async with Client(f"127.0.0.1:{port}") as client:
        try:
            yield runtime, client
        finally:
            if isinstance(env, Environment):
                env.release.set()
            await server.stop(0)
            await runtime.close()


async def entered(env):
    async with asyncio.timeout(2):
        while not env.entered.is_set():
            await asyncio.sleep(.005)


def test_hardware_env_is_explicitly_unimplemented():
    async def run():
        async with running() as (_, client):
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await describe_env(client)
            assert exc.value.code() == grpc.StatusCode.NOT_FOUND
    asyncio.run(run())


def test_env_reset_idempotency_and_read_only_score():
    async def run():
        env = Environment()
        async with running(env) as (_, client):
            first = await reset_env(client, seed=0, request_id="reset-1")
            second = await reset_env(client, seed=0, request_id="reset-1")
            assert first == second and env.resets == 1
            for _ in range(3):
                assert dictionary((await get_env_state(client, include_score=True)).score)["score"] == 0
            assert dictionary((await get_env_state(client)).state)["steps"] == 0
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, seed=1, request_id="reset-1")
            assert exc.value.code() == grpc.StatusCode.ALREADY_EXISTS
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, expected_episode_id="old")
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert env.resets == 1
    asyncio.run(run())


def test_reset_excludes_motion_and_other_resets_but_survives_disconnect():
    async def run():
        env = Environment()
        env.release.clear()
        async with running(env) as (runtime, client):
            call = asyncio.create_task(reset_env(client, request_id="reset-owner"))
            await entered(env)
            assert (await get_status(client, pb.ReadRequest())).busy
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, request_id="reset-contender")
            assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await collect_write(client, action())
            assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            call.cancel()
            retry = asyncio.create_task(reset_env(client, request_id="reset-owner"))
            await asyncio.sleep(.02)
            assert runtime.env_busy and not retry.done()
            env.release.set()
            assert dictionary(await retry)["episode_id"] == "1"
            assert env.resets == 1 and not runtime.env_busy
    asyncio.run(run())


def test_reset_during_motion_rejected():
    async def run():
        env = Environment()
        async with running(env) as (runtime, client):
            execution = asyncio.create_task(collect_write(client, action(duration=1)))
            async with asyncio.timeout(2):
                while runtime.active is None:
                    await asyncio.sleep(.005)
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client)
            assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED and env.resets == 0
            await control(client, stop=pb.StopRequest())
            assert (await execution).status == "cancelled"
    asyncio.run(run())


def test_all_env_methods_without_backend_are_unimplemented():
    async def run():
        async with running() as (_, client):
            for method in ((lambda: describe_env(client)), (lambda: get_env_state(client)),
                           lambda: get_env_state(client, include_score=True), (lambda: reset_env(client)),
                           lambda: set_recording(client, True), lambda: set_recording(client, False)):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await method()
                assert exc.value.code() == grpc.StatusCode.NOT_FOUND
    asyncio.run(run())


def test_mock_episode_score_and_reset():
    async def run():
        adapter = MockAdapter()
        runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter.env)
        server, port = await start_server(runtime)
        try:
            async with Client(f"127.0.0.1:{port}") as client:
                assert dictionary(await describe_env(client))["verification"] == "simulated"
                initial = dictionary(await get_env_state(client))
                assert initial["steps"] == 0 and not initial["done"]
                await collect_write(client, action(position=.5)[:1])
                assert dictionary((await get_env_state(client, include_score=True)).score)["score"] == .5
                await collect_write(client, action(position=.5)[1:])
                before = await get_env_state(client)
                assert dictionary(before)["steps"] == 2 and dictionary(before)["success"]
                for _ in range(3):
                    score = dictionary((await get_env_state(client, include_score=True)).score)
                    assert score["score"] == 1 and score["episode_id"] == initial["episode_id"]
                    await read_frame(client)
                    await read_frame(client, targets=[pb.TargetRef(instance_id="camera", capability="rgb")])
                assert before == await get_env_state(client)
                for options in ({"task": "unknown"}, {"seed": 1}, {"expected_episode_id": "stale"}):
                    with pytest.raises(grpc.aio.AioRpcError) as exc:
                        await reset_env(client, **options)
                    assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
                    assert before == await get_env_state(client)
                options = dict(seed=0, task="reach_target", request_id="mock-reset",
                               expected_episode_id=initial["episode_id"])
                reset = await reset_env(client, **options)
                assert reset == await reset_env(client, **options)
                state = dictionary(reset)
                assert state["episode_id"] != initial["episode_id"]
                assert state["steps"] == 0 and not state["done"]
                assert dictionary((await get_env_state(client, include_score=True)).score)["score"] == 0
                assert all(dictionary(s.values)["position"] == 0 for s in (await read_frame(client)).samples)
        finally:
            await server.stop(0)
            await runtime.close()
    asyncio.run(run())


@pytest.mark.parametrize("reset_request", [pb.EnvResetRequest(), pb.EnvResetRequest(request_id="x"*129),
                                     pb.EnvResetRequest(request_id="negative", seed=-1)])
def test_invalid_reset_is_rejected_before_backend(reset_request):
    async def run():
        env = Environment()
        async with running(env) as (_, client):
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, **{**struct_dictionary(reset_request), "request_id": reset_request.request_id})
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert not env.entered.is_set()
    asyncio.run(run())


def test_failed_reset_is_replayed_and_new_request_can_recover():
    class Failing(Environment):
        def reset_env(self, **options):
            self.resets += 1
            if self.resets == 1:
                raise RuntimeError("initialization failed")
            return {"episode_id": str(self.resets)}
    async def run():
        env = Failing()
        async with running(env) as (runtime, client):
            for _ in range(2):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await reset_env(client, request_id="failure")
                assert exc.value.code() == grpc.StatusCode.INTERNAL
                assert "initialization failed" in exc.value.details()
                assert not runtime.env_busy
            assert env.resets == 1
            assert dictionary(await reset_env(client, request_id="recovery"))["episode_id"] == "2"
    asyncio.run(run())


def test_reset_blocks_reads_and_stop_and_close_waits():
    async def run():
        env = Environment()
        env.release.clear()
        async with running(env) as (runtime, client):
            call = asyncio.create_task(reset_env(client, request_id="blocking"))
            await entered(env)
            try:
                for method in ((lambda: describe_env(client)), (lambda: get_env_state(client)),
                               lambda: get_env_state(client, include_score=True), lambda: read_frame(client),
                               lambda: read_frame(client, targets=[pb.TargetRef(instance_id="camera", capability="rgb")])):
                    with pytest.raises(grpc.aio.AioRpcError) as exc:
                        await method()
                    assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await control(client, stop=pb.StopRequest())
                assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
                closing = asyncio.create_task(runtime.close())
                await asyncio.sleep(.02)
                assert runtime.closing and not closing.done()
            finally:
                env.release.set()
            await call
            await closing
            assert not runtime.env_busy
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, request_id="after-close")
            assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
    asyncio.run(run())


def test_mock_does_not_advertise_or_fake_video_recording():
    async def run():
        adapter = MockAdapter()
        async with running(adapter.env) as (_, client):
            assert not dictionary(await describe_env(client)).get("recording", {}).get("supported")
            for enabled in (True, False):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await set_recording(client, enabled)
                assert exc.value.code() == grpc.StatusCode.NOT_FOUND
    asyncio.run(run())


def test_reset_options_validate_before_mutation_and_participate_in_dedup():
    class Configurable(Environment):
        def describe_env(self):
            return {"reset_options": {"type": "object", "properties": {
                "randomize": {"type": "boolean"}}, "additionalProperties": False}}

        def reset_env(self, **kwargs):
            return {**super().reset_env(**kwargs), "options": kwargs["options"]}

    async def run():
        env = Configurable()
        async with running(env) as (_, client):
            options = {"randomize": True}
            result = await reset_env(client, options=options, request_id="configured")
            assert dictionary(result)["options"] == options
            assert await reset_env(client, options=options, request_id="configured") == result
            for invalid in ({"randomize": "true"}, {"typo": True}):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await reset_env(client, options=invalid)
                assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, options={"randomize": False}, request_id="configured")
            assert exc.value.code() == grpc.StatusCode.ALREADY_EXISTS
            assert env.resets == 1
        env = Environment()
        async with running(env) as (_, client):
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await reset_env(client, options={"randomize": True})
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert env.resets == 0
    asyncio.run(run())
