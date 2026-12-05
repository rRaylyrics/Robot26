from rap.tests.support.client_helpers import collect_write, read_frame, read_stream, write_batches
from rap.tests.support.client_helpers import control, get_status
import asyncio
from contextlib import asynccontextmanager
import threading

import grpc
import pytest

from rap.tests.support.mock import MockAdapter
from rap.client import Client
from rap.model import RapError, dictionary, struct
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server


@asynccontextmanager
async def running(adapter=None, env=None, *, read_capacity=None, operation_journal=None):
    adapter = adapter or MockAdapter()
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=env,
                      read_capacity=read_capacity, operation_journal=operation_journal)
    server, port = await start_server(runtime)
    async with Client(f"127.0.0.1:{port}") as client:
        try:
            yield runtime, adapter, client
        finally:
            await server.stop(0)
            await runtime.close()


def action(duration=0.01, position=0.01):
    return [dict(instance_id=axis, capability="set_position", values={
        "position": position, "duration_s": duration}) for axis in ("axis1", "axis2")]


def request(payload=None, *, request_id="r1", sequence=1, timeout=2000):
    return pb.WriteInput(request_id=request_id, sequence=sequence, input_timeout_ms=timeout,
        targets=[pb.WriteTarget(instance_id=t["instance_id"], capability=t["capability"],
                                 values=struct(t["values"])) for t in (payload or action())])


async def wait_until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("targets,code", [
    ([{}], grpc.StatusCode.INVALID_ARGUMENT),
    ([{"instance_id": "axis1"}], grpc.StatusCode.INVALID_ARGUMENT),
    ([{"instance_id": "axis1", "capability": "state"}] * 2, grpc.StatusCode.INVALID_ARGUMENT),
    ([{"instance_id": "missing_axis", "capability": "state"}], grpc.StatusCode.NOT_FOUND),
    ([{"instance_id": "axis1", "capability": "set_position"}], grpc.StatusCode.INVALID_ARGUMENT),
])
def test_invalid_read_targets_are_rejected_before_adapter(targets, code):
    class Unreadable(MockAdapter):
        def read(self, targets):
            raise AssertionError("invalid targets reached adapter")
    async def scenario():
        async with running(Unreadable()) as (_, _, client):
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await read_frame(client, targets=targets)
            assert error.value.code() == code
    asyncio.run(scenario())


def test_state_wire_has_no_legacy_selection_fields():
    for message, field in ((pb.ReadRequest, "sources"), (pb.Sample, "source_id"),
                           (pb.DescribeRequest, "instance_ids")):
        assert field not in message.DESCRIPTOR.fields_by_name


def test_state_batch_rejects_skew_and_wrong_target_identity():
    class Broken(MockAdapter):
        def read(self, targets):
            samples = super().read(targets)
            if fault == "identity":
                samples[1].target.CopyFrom(samples[0].target)
            else:
                samples[1].timestamp_unix_ns -= 200_000_000
            return samples
    async def scenario():
        async with running(Broken()) as (_, _, client):
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await read_frame(client)
            assert error.value.code() == grpc.StatusCode.UNAVAILABLE
    for fault in ("identity", "skew"):
        asyncio.run(scenario())


def test_single_chunk_and_idempotency():
    async def scenario():
        async with running() as (_, backend, client):
            result = await collect_write(client, action(), request_id="single")
            assert result.status == "succeeded" and result.executed_sequence == 1
            assert [t.instance_id for t in result.targets] == ["axis1", "axis2"]
            repeated = await collect_write(client, action(), request_id="single")
            assert repeated.operation_id == result.operation_id and backend.executions == 1
            status = await get_status(client, operation=pb.OperationQuery(request_id="single"))
            assert status == result
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, action(position=0.2), request_id="single")
            assert error.value.code() == grpc.StatusCode.ALREADY_EXISTS
            state = await read_frame(client)
            assert dictionary(state.samples[0].values)["position"] == 0.01
    asyncio.run(scenario())


def test_ordered_chunks_half_close_and_progress():
    async def scenario():
        async with running() as (_, backend, client):
            async def inputs():
                for i in range(3):
                    yield action(position=i / 100)
            events = [e async for e in write_batches(client, inputs())]
            assert [e.type for e in events] == ["accepted", "progress", "progress", "progress", "completed"]
            assert events[-1].operation.executed_sequence == 3
            assert backend.executions == 3 and backend.stops == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("payload", [
    {"position": 2},
    {"position": 0, "duration_s": -1},
    {"position": 0, "unknown_option": True},
])
def test_invalid_action_never_reaches_backend(payload):
    async def scenario():
        async with running() as (_, backend, client):
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, [dict(instance_id="axis1", capability="set_position", values=payload)])
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert backend.executions == 0
    asyncio.run(scenario())


def test_busy_rejection_does_not_stop_owner_and_stop_remains_responsive():
    async def scenario():
        async with running() as (runtime, backend, client):
            call = client.write()
            await call.write(request(action(duration=2)))
            accepted = await call.read()
            streams = [read_stream(client, rate_hz=20) for _ in range(8)]
            await asyncio.gather(*(stream.read() for stream in streams))
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, action())
            assert error.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            assert backend.stops == 0
            async with asyncio.timeout(1):
                stopped = (await control(client, cancel=pb.OperationQuery(operation_id=accepted.operation.operation_id))).operation
            assert stopped.status == "cancelled" and runtime.active is None
            for stream in streams:
                stream.cancel()
            call.cancel()
    asyncio.run(scenario())


def test_cancel_while_waiting_for_more_input():
    async def scenario():
        async with running() as (_, _, client):
            call = client.write()
            await call.write(request())
            accepted = await call.read()
            assert (await call.read()).type == "progress"
            async with asyncio.timeout(0.5):
                result = (await control(client, cancel=pb.OperationQuery(operation_id=accepted.operation.operation_id))).operation
            assert result.status == "cancelled"
            assert (await call.read()).type == "cancelled"
    asyncio.run(scenario())


def test_disconnect_cancels_owned_motion():
    async def scenario():
        async with running() as (runtime, backend, client):
            call = client.write()
            await call.write(request(action(duration=2)))
            accepted = await call.read()
            call.cancel()
            await wait_until(lambda: runtime.active is None)
            result = await get_status(client, operation=pb.OperationQuery(operation_id=accepted.operation.operation_id))
            assert result.status == "cancelled" and backend.stops >= 1
    asyncio.run(scenario())


def test_input_watchdog_stops_even_during_chunk():
    async def scenario():
        async with running() as (_, backend, client):
            call = client.write()
            await call.write(request(action(duration=2), timeout=100))
            events = []
            async with asyncio.timeout(1):
                async for event in call:
                    events.append(event)
            assert events[-1].type == "failed"
            assert "timed out" in events[-1].operation.error and backend.stops >= 1
    asyncio.run(scenario())


def test_half_closed_long_chunk_is_not_input_timeout():
    async def scenario():
        async with running() as (_, _, client):
            result = await collect_write(client, action(duration=.2), input_timeout_ms=100)
            assert result.status == "succeeded"
    asyncio.run(scenario())


def test_pause_resume_and_cancel_paused():
    async def scenario():
        async with running() as (_, backend, client):
            call = client.write()
            await call.write(request(action(duration=2)))
            await call.done_writing()
            accepted = await call.read()
            action_id = accepted.operation.operation_id
            paused = (await control(client, pause=pb.OperationQuery(operation_id=action_id))).operation
            assert paused.pause_requested
            await asyncio.sleep(0.04)
            assert backend.executions <= 1
            resumed = (await control(client, resume=pb.OperationQuery(operation_id=action_id))).operation
            assert not resumed.pause_requested
            (await control(client, pause=pb.OperationQuery(operation_id=action_id))).operation
            result = (await control(client, cancel=pb.OperationQuery(operation_id=action_id))).operation
            assert result.status == "cancelled" and not result.pause_requested
            call.cancel()
    asyncio.run(scenario())


def test_out_of_sequence_terminates_stream():
    async def scenario():
        async with running() as (_, _, client):
            async def requests():
                yield request()
                yield request(sequence=3)
            events = [e async for e in client.write(requests())]
            assert events[-1].type == "failed" and "expected sequence 2" in events[-1].operation.error
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["stale", "skew", "missing", "clock"])
def test_observations_reject_bad_samples(fault):
    class Broken(MockAdapter):
        def read(self, targets):
            samples = super().read(targets)
            if fault == "stale":
                samples[0].timestamp_unix_ns -= 2_000_000_000
            elif fault == "skew":
                samples[0].timestamp_unix_ns -= 200_000_000
            elif fault == "missing":
                samples.pop()
            else:
                samples[0].clock_id = "another-clock"
            return samples
    async def scenario():
        async with running(Broken()) as (_, _, client):
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await read_frame(client, targets=[pb.TargetRef(instance_id="axis1", capability="state"),
                                              pb.TargetRef(instance_id="camera", capability="rgb")])
            assert error.value.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.FAILED_PRECONDITION)
    asyncio.run(scenario())


def test_zero_age_limit_returns_old_snapshot_without_retimestamping():
    class Old(MockAdapter):
        def read(self, targets):
            samples = super().read(targets)
            for sample in samples:
                sample.timestamp_unix_ns -= 90 * 24 * 3600 * 1_000_000_000
            self.timestamps = [s.timestamp_unix_ns for s in samples]
            return samples
    async def scenario():
        adapter = Old()
        async with running(adapter) as (_, _, client):
            targets = [pb.TargetRef(instance_id="camera", capability="rgb")]
            frame = await read_frame(client, targets=targets, max_age_ms=0)
            assert [s.timestamp_unix_ns for s in frame.samples] == adapter.timestamps
            assert frame.samples[0].data
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await read_frame(client, targets=targets, max_age_ms=500)
            assert error.value.code() == grpc.StatusCode.UNAVAILABLE
    asyncio.run(scenario())


def test_state_stream_latest_reads_and_invalid_selection():
    async def scenario():
        async with running() as (_, _, client):
            call = read_stream(client, rate_hz=20)
            one, two = await call.read(), await call.read()
            assert (one.sequence, two.sequence) == (1, 2)
            assert two.emitted_at_unix_ns > one.emitted_at_unix_ns
            call.cancel()
            frame = await read_frame(client, targets=[pb.TargetRef(instance_id="camera", capability="rgb")])
            assert frame.samples[0].data
            invalid = read_stream(client, rate_hz=10000)
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await invalid.read()
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    asyncio.run(scenario())


def test_cancel_reports_terminal_only_after_stop_cleanup():
    class SlowStop(MockAdapter):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def stop(self, reason):
            self.entered.set()
            self.release.wait(1)
            super().stop(reason)

    async def scenario():
        backend = SlowStop()
        async with running(backend) as (_, _, client):
            call = client.write()
            await call.write(request(action(duration=2)))
            accepted = await call.read()
            query = pb.OperationQuery(operation_id=accepted.operation.operation_id)
            cancel = asyncio.ensure_future(control(client, cancel=query))
            await wait_until(backend.entered.is_set)
            assert (await get_status(client, operation=query)).status == "running"
            backend.release.set()
            assert (await cancel).operation.status == "cancelled"
            call.cancel()
    asyncio.run(scenario())


class CleanupBarrier(MockAdapter):
    """Hold finish_action/stop in worker threads; release is explicit per test."""
    def __init__(self, *, finish_error=None, stop_error=None, release_on_completion=False):
        super().__init__()
        if release_on_completion:
            for capability in self.capabilities:
                if capability.capability == "set_position":
                    semantics = dictionary(capability.definition.semantics)
                    semantics["release_on_completion"] = True
                    capability.definition.semantics.CopyFrom(struct(semantics))
        self.finish_error = finish_error
        self.stop_error = stop_error
        self.stop_calls = 0
        self.stop_failures = 1 if stop_error else 0
        self.finish_entered = threading.Event()
        self.finish_release = threading.Event()
        self.stop_entered = threading.Event()
        self.stop_release = threading.Event()
        self.finish_release.set()
        self.stop_release.set()

    def finish_action(self, context):
        self.finish_entered.set()
        self.finish_release.wait(1)
        if self.finish_error:
            raise RuntimeError(self.finish_error)
        return {}

    def stop(self, reason):
        self.stop_calls += 1
        self.stop_entered.set()
        self.stop_release.wait(1)
        if self.stop_failures:
            self.stop_failures -= 1
            raise RuntimeError(self.stop_error)
        super().stop(reason)


def test_write_cancel_during_cleanup_stops_before_terminal():
    async def scenario():
        backend = CleanupBarrier()
        backend.finish_release.clear()
        backend.stop_release.clear()
        async with running(backend) as (runtime, _, client):
            call = client.write()
            await call.write(request(action(duration=.01)))
            await call.done_writing()
            accepted = await call.read()
            execution = runtime.actions[accepted.operation.request_id]
            await wait_until(backend.finish_entered.is_set)
            call.cancel()
            await wait_until(execution.context.cancelled.is_set)
            backend.finish_release.set()
            await wait_until(backend.stop_entered.is_set)
            query = pb.OperationQuery(operation_id=accepted.operation.operation_id)
            assert (await get_status(client, operation=query)).status == "running"
            backend.stop_release.set()
            await wait_until(execution.done.is_set)
            assert (await get_status(client, operation=query)).status == "cancelled"
            assert backend.stops == 1 and backend.stop_calls == 1
    asyncio.run(scenario())


def test_control_cancel_during_cleanup_stops_before_terminal():
    async def scenario():
        backend = CleanupBarrier()
        backend.finish_release.clear()
        backend.stop_release.clear()
        async with running(backend) as (runtime, _, client):
            call = client.write()
            await call.write(request(action(duration=.01)))
            await call.done_writing()
            accepted = await call.read()
            execution = runtime.actions[accepted.operation.request_id]
            await wait_until(backend.finish_entered.is_set)
            query = pb.OperationQuery(operation_id=accepted.operation.operation_id)
            cancel = asyncio.ensure_future(control(client, cancel=query))
            await wait_until(execution.context.cancelled.is_set)
            backend.finish_release.set()
            await wait_until(backend.stop_entered.is_set)
            assert not cancel.done()
            assert (await get_status(client, operation=query)).status == "running"
            backend.stop_release.set()
            assert (await cancel).operation.status == "cancelled"
            assert backend.stops == 1 and backend.stop_calls == 1
            call.cancel()
    asyncio.run(scenario())


def test_stop_failure_during_cleanup_is_failed_and_blocks_new_actions():
    async def scenario():
        backend = CleanupBarrier(stop_error="stop boom")
        backend.finish_release.clear()
        backend.stop_release.clear()
        async with running(backend) as (runtime, _, client):
            call = client.write()
            await call.write(request(action(duration=.01)))
            await call.done_writing()
            accepted = await call.read()
            execution = runtime.actions[accepted.operation.request_id]
            await wait_until(backend.finish_entered.is_set)
            cancel = asyncio.ensure_future(control(client, cancel=pb.OperationQuery(
                operation_id=accepted.operation.operation_id)))
            await wait_until(execution.context.cancelled.is_set)
            backend.finish_release.set()
            await wait_until(backend.stop_entered.is_set)
            backend.stop_release.set()
            result = (await cancel).operation
            assert result.status == "failed"
            assert "stop failed" in result.error and "stop boom" in result.error
            assert "stop failed" in runtime.control_error and "stop boom" in runtime.control_error
            assert backend.stops == 0 and backend.stop_calls == 1
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, action())
            assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            call.cancel()
    asyncio.run(scenario())


def test_finish_failure_without_cancel_stops_before_terminal():
    async def scenario():
        backend = CleanupBarrier(finish_error="cleanup boom")
        backend.finish_release.clear()
        backend.stop_release.clear()
        async with running(backend) as (runtime, _, client):
            call = client.write()
            await call.write(request(action(duration=.01)))
            await call.done_writing()
            accepted = await call.read()
            execution = runtime.actions[accepted.operation.request_id]
            await wait_until(backend.finish_entered.is_set)
            backend.finish_release.set()
            await wait_until(backend.stop_entered.is_set)
            query = pb.OperationQuery(operation_id=accepted.operation.operation_id)
            assert runtime.active is execution
            assert (await get_status(client, operation=query)).status == "running"
            backend.stop_release.set()
            await wait_until(execution.done.is_set)
            result = (await get_status(client, operation=query))
            assert result.status == "failed"
            assert "action cleanup failed: cleanup boom" in result.error
            assert "stop failed" not in result.error
            assert runtime.control_error == result.error
            assert backend.stops == 1 and backend.stop_calls == 1
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, action())
            assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            call.cancel()
    asyncio.run(scenario())


def test_finish_and_stop_failure_preserve_both_errors_once():
    async def scenario():
        backend = CleanupBarrier(finish_error="cleanup boom", stop_error="stop boom")
        backend.finish_release.clear()
        backend.stop_release.clear()
        async with running(backend) as (runtime, _, client):
            call = client.write()
            await call.write(request(action(duration=.01)))
            await call.done_writing()
            accepted = await call.read()
            execution = runtime.actions[accepted.operation.request_id]
            await wait_until(backend.finish_entered.is_set)
            backend.finish_release.set()
            await wait_until(backend.stop_entered.is_set)
            backend.stop_release.set()
            await wait_until(execution.done.is_set)
            result = (await get_status(client, operation=pb.OperationQuery(
                operation_id=accepted.operation.operation_id)))
            assert result.status == "failed"
            assert "action cleanup failed: cleanup boom" in result.error
            assert "stop failed: stop boom" in result.error
            assert runtime.control_error == result.error
            assert backend.stops == 0 and backend.stop_calls == 1
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, action())
            assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            call.cancel()
    asyncio.run(scenario())


def test_release_on_completion_stops_once_and_succeeds():
    async def scenario():
        backend = CleanupBarrier(release_on_completion=True)
        async with running(backend) as (runtime, _, client):
            result = await collect_write(client, action(), input_timeout_ms=100)
            assert result.status == "succeeded"
            assert backend.stops == 1 and backend.stop_calls == 1 and runtime.control_error == ""
    asyncio.run(scenario())


def test_stream_retry_requires_same_complete_input():
    async def scenario():
        async with running() as (_, backend, client):
            async def inputs(count):
                for i in range(count):
                    yield action(position=i / 100)
            first = [e async for e in write_batches(client, inputs(3), request_id="multi")]
            repeated = [e async for e in write_batches(client, inputs(3), request_id="multi")]
            assert repeated[0].operation.operation_id == first[0].operation.operation_id
            assert backend.executions == 3
            with pytest.raises(grpc.aio.AioRpcError) as error:
                async for _ in write_batches(client, inputs(2), request_id="multi"):
                    pass
            assert error.value.code() == grpc.StatusCode.ALREADY_EXISTS
    asyncio.run(scenario())


def test_backend_failure_and_stop_failure_block_new_motion():
    class Broken(MockAdapter):
        stop_broken = True

        def execute(self, *args):
            raise RuntimeError("driver execution failed")

        def stop(self, reason):
            if self.stop_broken:
                raise RuntimeError("driver did not release control")
            super().stop(reason)

    async def scenario():
        backend = Broken()
        async with running(backend) as (_, _, client):
            result = await collect_write(client, action())
            assert result.status == "failed" and "stop failed" in result.error
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client, action())
            assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            backend.stop_broken = False
            await control(client, stop=pb.StopRequest())
            status = await get_status(client, pb.ReadRequest())
            assert status.healthy
    asyncio.run(scenario())


def test_shutdown_closes_backend_even_when_control_worker_has_died():
    class DeadWorker(MockAdapter):
        closed = False

        def stop(self, reason):
            raise RuntimeError("control worker exited")

        def close(self):
            self.closed = True

    async def scenario():
        backend = DeadWorker()
        runtime = Runtime(backend.capabilities, backend, backend, devices=backend.devices)
        with pytest.raises(RapError, match="control worker exited"):
            await runtime.close()
        assert backend.closed
    asyncio.run(scenario())


def test_stream_cannot_change_target_devices():
    async def scenario():
        async with running() as (_, backend, client):
            async def batches():
                yield action()
                targets = action()
                targets[1]["instance_id"] = "missing_axis"
                yield targets
            events = [event async for event in write_batches(client, batches())]
            assert events[-1].type == "failed"
            assert "identity" in events[-1].operation.error
            assert backend.stops >= 1
    asyncio.run(scenario())


def test_opted_in_finite_actions_publish_measured_cursors_before_completion():
    import time
    class CursorAdapter(MockAdapter):
        finite_progress_feedback = True
        def execute(self, targets, context):
            for tick in range(1, 4):
                context.report_published(tick, int(time.time()*1000))
                time.sleep(.025)
            return {'executed_steps': 3}
    async def scenario():
        async with running(CursorAdapter()) as (_, _, client):
            description = await client.describe()
            pins = {(cap.instance_id,cap.capability):cap.binding_digest for cap in description.capabilities}
            packet = request()
            for target in packet.targets:
                target.expected_binding_digest = pins[(target.instance_id,target.capability)]
            call = client.write(iter([packet]))
            events = [event async for event in call]
            cursors = [event.operation.published_steps for event in events if event.type == 'progress']
            assert len(set(cursors) - {0}) >= 2
            assert events[-1].operation.status == 'succeeded'
    asyncio.run(scenario())
