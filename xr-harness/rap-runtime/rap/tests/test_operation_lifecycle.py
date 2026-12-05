"""Current v3 contract, lifecycle and snapshot subscription regressions."""
from rap.tests.support.client_helpers import collect_write, read_frame
from rap.tests.support.client_helpers import _invoke, control, get_env_state, get_status, plan_action, set_recording, status_stream, watch_status
import asyncio

import grpc
import pytest

from rap.tests.support.mock import MockAdapter as Mock
from rap.model import capability_key, dictionary
from rap.protocol import rap_pb2 as pb
from rap.read_capacity import ReadCapacity
from rap.tests.test_runtime import action, request, running, wait_until


def test_v3_surface_and_single_status_frame():
    assert pb.DESCRIPTOR.package == "rap.v3"
    assert {s.name: [m.name for m in s.methods] for s in pb.DESCRIPTOR.services_by_name.values()} == {
        "RAP": ["Describe", "Write", "Read"],
    }

    async def run():
        async with running() as (_, _, client):
            call = status_stream(client, pb.ReadRequest())
            assert (await call.read()).runtime.healthy
            assert await call.read() is grpc.aio.EOF
            assert (await client.describe(pb.DescribeRequest())).protocol_version == "3"
            for query in (pb.ReadRequest(operation=pb.OperationQuery()), pb.ReadRequest(mode=99)):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await client.read(query).read()
                assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await get_status(client, operation=pb.OperationQuery(request_id="unknown"))
            assert exc.value.code() == grpc.StatusCode.NOT_FOUND
    asyncio.run(run())


def test_watch_initial_snapshot_dedup_busy_and_terminal_action():
    async def run():
        async with running() as (runtime, backend, client):
            watch = watch_status(client)
            assert not (await watch.read()).runtime.busy
            pending = asyncio.create_task(watch.read())
            await asyncio.sleep(.03)
            assert not pending.done()
            call = client.write()
            await call.write(request(action()))
            accepted = await call.read()
            assert (await asyncio.wait_for(pending, 2)).runtime.busy
            query = pb.OperationQuery(request_id=accepted.operation.request_id)
            actions = watch_status(client, operation=query)
            assert (await actions.read()).operation.status == "running"
            cancelled = await control(client, pb.ControlRequest(cancel=query))
            assert cancelled.operation.status == "cancelled"
            async with asyncio.timeout(2):
                while True:
                    update = await actions.read()
                    if update.operation.status != "running":
                        assert update.operation == cancelled.operation
                        break
                assert await actions.read() is grpc.aio.EOF
                while (await watch.read()).runtime.busy:
                    pass
            backend.available = False
            async with asyncio.timeout(2):
                assert not (await watch.read()).runtime.healthy
            watch.cancel()
            call.cancel()
            await wait_until(lambda: not runtime.io.read_count)
    asyncio.run(run())


def test_status_filter_does_not_hide_global_health_and_action_lookup_is_independent():
    class Partial(Mock):
        fail = False

        def status(self):
            if self.fail:
                raise RuntimeError("device disconnected")
            states = super().status()
            states[capability_key(self.capabilities[0])] = ("unavailable", "offline")
            return states

    async def run():
        async with running(Partial()) as (_, backend, client):
            target = backend.capabilities[-1]
            status = await get_status(client, targets=[pb.TargetRef(
                instance_id=target.instance_id, capability=target.capability)])
            assert len(status.capabilities) == 1
            assert status.capabilities[0].availability == "available"
            assert not status.healthy
            result = await collect_write(client, action())
            backend.fail = True
            assert await get_status(client, operation=pb.OperationQuery(operation_id=result.operation_id)) == result
    asyncio.run(run())


@pytest.mark.parametrize('limit', [4, 32])
def test_operation_watch_limits_subscriptions(limit):
    async def run():
        async with running(read_capacity=ReadCapacity.resolve(operation_reserve=limit)) as (runtime, backend, client):
            call = client.write()
            await call.write(request(action(), timeout=5000))
            accepted = await call.read()
            query = pb.OperationQuery(request_id=accepted.operation.request_id)
            streams = [watch_status(client, operation=query) for _ in range(limit)]
            try:
                for stream in streams:
                    assert (await stream.read()).operation.status == "running"
                extra = watch_status(client, operation=query)
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await extra.read()
                assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            finally:
                for stream in streams:
                    stream.cancel()
                call.cancel()
                await wait_until(lambda: not runtime.io.read_count)
    asyncio.run(run())


@pytest.mark.parametrize("active", [False, True])
def test_stop_failure_is_reported_and_latched_until_recovery(active):
    class Broken(Mock):
        broken = True

        def stop(self, reason):
            if self.broken:
                raise RuntimeError("driver stop failed")
            super().stop(reason)

    async def run():
        backend = Broken()
        async with running(backend) as (runtime, _, client):
            call = None
            try:
                if active:
                    call = client.write()
                    await call.write(request(action()))
                    await call.read()
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await control(client, stop=pb.StopRequest())
                assert exc.value.code() == grpc.StatusCode.UNAVAILABLE
                assert runtime.control_error
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await collect_write(client, action())
                assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            finally:
                backend.broken = False
                assert (await control(client, stop=pb.StopRequest())).WhichOneof("result") == "stopped"
                assert not runtime.control_error
                if call:
                    call.cancel()
    asyncio.run(run())


def test_invalid_controls_and_pause_by_request_id():
    async def run():
        async with running() as (_, _, client):
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await control(client)
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            call = client.write()
            await call.write(request(action()))
            accepted = await call.read()
            query = pb.OperationQuery(request_id=accepted.operation.request_id)
            assert (await control(client, pause=query)).operation.pause_requested
            assert not (await control(client, resume=query)).operation.pause_requested
            assert (await control(client, cancel=query)).operation.status == "cancelled"
            # Cancelling an old action cannot cancel its successor.
            next_call = client.write()
            await next_call.write(request(action(), request_id="next"))
            next_id = (await next_call.read()).operation.operation_id
            assert (await control(client, cancel=query)).operation.status == "cancelled"
            assert (await get_status(client, operation=pb.OperationQuery(operation_id=next_id))).status == "running"
            await control(client, stop=pb.StopRequest())
            call.cancel()
            next_call.cancel()
    asyncio.run(run())


def test_unified_read_mixes_binary_and_values_and_defaults_to_state():
    async def run():
        async with running() as (_, backend, client):
            states = [c for c in backend.capabilities if c.definition.kind == "state"]
            observations = [c for c in backend.capabilities if c.definition.kind == "observation"]
            targets = [pb.TargetRef(instance_id=c.instance_id, capability=c.capability)
                       for c in (states[0], observations[0])]
            frame = await read_frame(client, targets=targets)
            assert [s.WhichOneof("payload") for s in frame.samples] == ["values", "data"]
            assert len((await read_frame(client)).samples) == len(states)
            # A rate has no meaning for ONCE.
            assert (await read_frame(client, rate_hz=float("nan"))).samples
    asyncio.run(run())


def test_env_score_is_a_single_backend_snapshot_and_validates_episode():
    class Environment:
        calls = 0
        mismatched = False

        def get_env_state(self, include_score=False):
            self.calls += 1
            result = {"episode_id": "e1", "steps": 5}
            if include_score:
                result["score"] = {"episode_id": "other" if self.mismatched else "e1", "score": .5}
            return result

    async def run():
        env = Environment()
        async with running(env=env) as (runtime, _, client):
            value = await get_env_state(client, include_score=True)
            assert value.episode_id == value.score["episode_id"] == "e1"
            assert dictionary(value)["episode_id"] == "e1"
            assert dictionary(value.state) == {"steps": 5}
            assert env.calls == 1
            assert not (await get_env_state(client)).HasField("score")
            env.mismatched = True
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await get_env_state(client, include_score=True)
            assert exc.value.code() == grpc.StatusCode.UNAVAILABLE
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await _invoke(client, 'environment', 'recording', {})
            assert exc.value.code() == grpc.StatusCode.NOT_FOUND
            for enabled in (True, False):
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await set_recording(client, enabled)
                assert exc.value.code() == grpc.StatusCode.NOT_FOUND
    asyncio.run(run())


def test_cancelling_status_watch_does_not_cancel_motion():
    async def run():
        async with running() as (runtime, _, client):
            call = client.write()
            await call.write(request(action()))
            accepted = await call.read()
            query = pb.OperationQuery(operation_id=accepted.operation.operation_id)
            watch = watch_status(client, operation=query)
            assert (await watch.read()).operation.status == "running"
            watch.cancel()
            await wait_until(lambda: not runtime.io.read_count)
            assert (await get_status(client, operation=query)).status == "running"
            await control(client, cancel=query)
            call.cancel()
    asyncio.run(run())


def test_describe_reports_backend_failure_and_control_has_no_read_dependency():
    class Broken(Mock):
        broken = False

        def status(self):
            if self.broken:
                raise RuntimeError("status transport down")
            return super().status()

    async def run():
        async with running(Broken()) as (runtime, backend, client):
            watch = watch_status(client)
            assert (await watch.read()).runtime.healthy
            backend.broken = True
            failed = (await watch.read()).runtime
            assert not failed.healthy and 'status transport down' in failed.control_error
            assert (await client.describe()).devices
            watch.cancel()
            assert (await control(client, stop=pb.StopRequest())).WhichOneof("result") == "stopped"
            backend.broken = False
            again = watch_status(client)
            assert (await again.read()).runtime.healthy
            again.cancel()
    asyncio.run(run())


def test_plan_rpc_validates_targets_and_never_starts_execution():
    async def run():
        backend = Mock()
        backend.plan = lambda targets, episode: {'ok': False, 'required_steps': 20,
            'remaining_steps': None, 'reason': 'budget', 'episode_id': episode}
        async with running(backend) as (runtime, backend, client):
            target = request()
            result = await plan_action(client, action(), expected_episode_id='test')
            assert dictionary(result) == {'ok': False, 'required_steps': 20, 'remaining_steps': None,
                                           'reason': 'budget', 'episode_id': 'test'}
            assert not runtime.actions and not runtime.active
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await plan_action(client, [])
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    asyncio.run(run())


def test_native_receipt_survives_restart_and_rejects_duplicate(tmp_path):
    async def run():
        journal = tmp_path / 'receipts.sqlite'
        async with running(operation_journal=journal) as (_, _, client):
            first = await client.describe()
            result = await collect_write(client, action(), request_id='recorded')
            assert first.execution.native_write_receipts
            assert result.receipt.boot_id == first.boot_id
            assert result.receipt.terminal_recorded
        async with running(operation_journal=journal) as (_, backend, client):
            current = await client.describe()
            assert current.boot_id != first.boot_id
            query = pb.OperationQuery(operation_id=result.operation_id)
            receipt = await get_status(client, operation=query)
            assert receipt.status == 'succeeded'
            assert receipt.receipt.recovered and receipt.receipt.boot_id == first.boot_id
            assert receipt.executed_sequence == result.executed_sequence == 1
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await collect_write(client, action(), request_id='recorded')
            assert exc.value.code() == grpc.StatusCode.ALREADY_EXISTS
            assert backend.executions == 0
    asyncio.run(run())


def test_killed_mock_operation_returns_unknown_after_restart(tmp_path):
    import re
    import sys
    from rap.client import Client

    async def run():
        journal = tmp_path / 'receipts.sqlite'
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'rap.tests.support.mock', '--runtime-id', 'rap',
            '--bind', '127.0.0.1:0', '--operation-journal', str(journal),
            stdout=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(12):
                line = (await child.stdout.readline()).decode()
                port = re.search(r'port (\d+)', line)[1]
                async with Client('127.0.0.1:' + port) as client:
                    original = await client.describe()
                    call = client.write()
                    await call.write(request(action(duration=5), request_id='interrupted'))
                    event = await call.read()
                    assert event.type == 'accepted'
                    child.kill()  # Only the subprocess running the synthetic Mock.
                    await child.wait()
                    call.cancel()
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        async with running(operation_journal=journal) as (_, backend, client):
            query = pb.OperationQuery(request_id='interrupted')
            receipt = await get_status(client, operation=query)
            assert receipt.status == 'unknown'
            assert receipt.receipt.recovered and receipt.receipt.outcome_unknown
            assert receipt.receipt.cleanup_unconfirmed and not receipt.receipt.terminal_recorded
            assert receipt.receipt.boot_id == original.boot_id
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await collect_write(client, action(), request_id='interrupted')
            assert exc.value.code() == grpc.StatusCode.ALREADY_EXISTS
            assert backend.executions == 0
    asyncio.run(run())


def test_health_domains_keep_control_separate_from_preview_and_ignore_filter():
    class PreviewUnavailable(Mock):
        def __init__(self):
            super().__init__()
            preview = self.capabilities[-1]
            preview.channels.add(transport='whep', endpoint='/camera/whep', port=8889)

        def describe_channels(self):
            return {}

    async def run():
        backend = PreviewUnavailable()
        async with running(backend) as (runtime, _, client):
            runtime.describe_channels = backend.describe_channels
            runtime.describe_channels_managed = {'camera.rgb'}
            full = await client.describe()
            subset = await client.describe(pb.DescribeRequest(targets=[
                pb.TargetRef(instance_id='axis1', capability='state')]))
            assert full.status.health == subset.status.health
            assert subset.status.health.control.available >= 2
            assert subset.status.health.state.available == 2
            assert subset.status.health.observation.available == 1
            assert subset.status.health.media.unavailable == 1
            assert len(subset.status.capabilities) == 1
    asyncio.run(run())
