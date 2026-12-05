import asyncio
from contextlib import aclosing
import threading
import time

import grpc
import pytest

from rap.tests.support.mock import MockAdapter
from rap.io import Binding, joined
from rap.model import RapError, struct
from rap.protocol import rap_pb2 as pb
from rap.read_capacity import MIB, ReadCapacity
from rap.read_fanout import ReadFanout
from rap.service import RAPService
from rap.tests.support.client_helpers import collect_write, read_frame, read_stream, get_status
from rap.tests.test_runtime import action, running, wait_until


def capacity(**options):
    return ReadCapacity(**(dict(max_subscribers=64, max_sources=8, buffer_bytes=32 * MIB) | options))


class Counting(MockAdapter):
    def __init__(self, delay=.01):
        super().__init__()
        self.reads, self.delay = 0, delay

    def read(self, targets):
        self.reads += 1
        time.sleep(self.delay)
        return super().read(targets)


def test_more_than_sixteen_readers_share_sampling_and_leave_control_headroom():
    async def run():
        async with running(Counting(), read_capacity=capacity(max_subscribers=32)) as (runtime, backend, client):
            streams = [read_stream(client) for _ in range(32)]
            try:
                frames = await asyncio.gather(*(s.read() for s in streams))
                assert all(f.sequence == 1 for f in frames)
                assert runtime.io.data_read_count == 32
                assert len(runtime.io.snapshots.sources) == 1
                assert backend.reads < 8  # Not one independent poll loop per reader.
                extra = read_stream(client)
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    await extra.read()
                assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
                assert dict(exc.value.trailing_metadata())["rap-error-reason"] == "data_read_limit"
                assert (await client.describe()).status.healthy
                result = await collect_write(client, action())
                assert result.status == 'succeeded'
                with runtime.io.snapshots.delivery.hold(runtime.io.snapshots.delivery.limit):
                    assert (await get_status(client, operation=pb.OperationQuery(
                        operation_id=result.operation_id))).status == 'succeeded'
            finally:
                for s in streams:
                    s.cancel()
                await wait_until(lambda: not runtime.io.read_count)
                await wait_until(lambda: not runtime.io.snapshots.sources)
            assert runtime.io.snapshots.cache.used == runtime.io.snapshots.delivery.used == 0
    asyncio.run(run())


def test_identical_once_reads_coalesce_without_reusing_an_old_result():
    async def run():
        gate = asyncio.Event()
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            await gate.wait()
            yield pb.DataFrame(samples=[pb.Sample(target=request.targets[0],
                values=struct({'capture': calls}), timestamp_unix_ns=time.time_ns())])
        pool = ReadFanout(capacity(), drain=joined)
        request = pb.ReadRequest(targets=[pb.TargetRef(instance_id='a', capability='state')])
        async def once():
            async with aclosing(pool.read(handler, request)) as frames:
                return await anext(frames)
        tasks = [asyncio.create_task(once()) for _ in range(32)]
        await wait_until(lambda: len(next(iter(pool.sources.values())).rates) == 32 if pool.sources else False)
        gate.set()
        frames = await asyncio.gather(*tasks)
        assert calls == 1
        assert len({f.samples[0].timestamp_unix_ns for f in frames}) == 1
        await once()
        assert calls == 2
        assert not pool.sources and not pool.cache.used
    asyncio.run(run())


def test_slow_subscriber_keeps_only_latest_snapshot_and_independent_sequence():
    async def run():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            yield pb.DataFrame(samples=[pb.Sample(target=request.targets[0],
                timestamp_unix_ns=calls, frame_id=str(calls))])
        pool = ReadFanout(capacity(), drain=joined)
        request = pb.ReadRequest(mode=pb.CONTINUOUS, rate_hz=20,
            targets=[pb.TargetRef(instance_id='a', capability='state')])
        async with aclosing(pool.read(handler, request)) as fast, aclosing(pool.read(handler, request)) as slow:
            first_fast, first_slow = await asyncio.gather(anext(fast), anext(slow))
            assert first_fast.sequence == first_slow.sequence == 1
            for _ in range(4):
                latest = await anext(fast)
            resumed = await anext(slow)
            assert resumed.sequence == 2
            assert resumed.samples[0].frame_id == latest.samples[0].frame_id
            assert calls == 5
            assert len(pool.sources) == 1
        assert not pool.sources and not pool.cache.used
    asyncio.run(run())


def test_options_targets_and_generation_are_distinct_sources():
    async def run():
        gate = asyncio.Event()
        generation = 0
        async def handler(request):
            await gate.wait()
            yield pb.DataFrame(samples=[pb.Sample(target=request.targets[0], timestamp_unix_ns=time.time_ns())])
        pool = ReadFanout(capacity(), drain=joined, generation=lambda: generation)
        def reader(name, quality):
            return pool.read(handler, pb.ReadRequest(mode=pb.CONTINUOUS, options=struct({'quality': quality}),
                targets=[pb.TargetRef(instance_id=name, capability='rgb')]))
        readers = [reader('a', 1), reader('a', 2), reader('b', 1)]
        tasks = [asyncio.create_task(anext(r)) for r in readers]
        await wait_until(lambda: len(pool.sources) == 3)
        gate.set()
        await asyncio.gather(*tasks)
        generation += 1
        new = reader('a', 1)
        await anext(new)
        assert len(pool.sources) == 4
        for reader_ in readers + [new]:
            await reader_.aclose()
        assert not pool.sources
    asyncio.run(run())


def test_source_and_snapshot_bytes_are_bounded():
    async def run():
        async def handler(request):
            yield pb.DataFrame(samples=[pb.Sample(target=request.targets[0], data=b'x' * 1024)])
        pool = ReadFanout(capacity(max_sources=1, buffer_bytes=8192), drain=joined)
        query = pb.ReadRequest(mode=pb.CONTINUOUS, targets=[pb.TargetRef(instance_id='a', capability='rgb')])
        async with aclosing(pool.read(handler, query)) as first:
            await anext(first)
            other = pb.ReadRequest(mode=pb.CONTINUOUS, targets=[pb.TargetRef(instance_id='b', capability='rgb')])
            with pytest.raises(RapError) as exc:
                await anext(pool.read(handler, other))
            assert exc.value.code == grpc.StatusCode.RESOURCE_EXHAUSTED
            assert pool.cache.used < pool.cache.limit
        tiny = ReadFanout(capacity(buffer_bytes=1024), drain=joined)
        with pytest.raises(RapError) as exc:
            await anext(tiny.read(handler, query))
        assert exc.value.code == grpc.StatusCode.RESOURCE_EXHAUSTED
        assert not tiny.sources and not tiny.cache.used
    asyncio.run(run())


def test_individual_freshness_checks_are_not_part_of_shared_capture_identity():
    class Old(Counting):
        def read(self, targets):
            samples = super().read(targets)
            for sample in samples:
                sample.timestamp_unix_ns -= 500_000_000
            return samples
    async def run():
        async with running(Old(.03), read_capacity=capacity()) as (runtime, _, client):
            bad, good = await asyncio.gather(read_frame(client, max_age_ms=100),
                                            read_frame(client, max_age_ms=1000), return_exceptions=True)
            assert isinstance(bad, grpc.aio.AioRpcError) and bad.code() == grpc.StatusCode.UNAVAILABLE
            assert isinstance(good, pb.DataFrame)
            assert runtime.io.snapshots.samples == 1
    asyncio.run(run())


def test_native_drain_retains_source_slot_and_reset_waits_before_mutation():
    entered, release = threading.Event(), threading.Event()
    class Blocked(MockAdapter):
        def read(self, targets):
            entered.set()
            assert release.wait(4)
            return super().read(targets)
    async def run():
        backend = Blocked()
        async with running(backend, env=backend, read_capacity=capacity()) as (runtime, _, client):
            call = read_stream(client)
            first = asyncio.create_task(call.read())
            try:
                await wait_until(entered.is_set)
                previous = backend.episode_id
                reset = asyncio.create_task(runtime.reset_env(pb.EnvResetRequest()))
                await wait_until(lambda: runtime.env_busy)
                await asyncio.sleep(.02)
                assert backend.episode_id == previous and not reset.done()
                assert len(runtime.io.snapshots.sources) == 1
                release.set()
                await reset
                assert backend.episode_id != previous
                with pytest.raises(grpc.aio.AioRpcError):
                    await first
                await wait_until(lambda: not runtime.io.snapshots.sources)
                assert (await read_frame(client)).samples
            finally:
                release.set()
                call.cancel()
    asyncio.run(run())


def test_blocked_transport_times_out_without_stopping_other_readers():
    class Aborted(Exception):
        pass
    class BlockedContext:
        async def write(self, value):
            await asyncio.Event().wait()
        async def abort(self, code, detail, *, trailing_metadata):
            assert dict(trailing_metadata)["rap-error-reason"] == "read_send_timeout"
            assert code == grpc.StatusCode.RESOURCE_EXHAUSTED
            assert 'send timeout' in detail
            raise Aborted()
    async def run():
        async with running(Counting(), read_capacity=capacity(send_timeout_s=.02)) as (runtime, _, client):
            query = pb.ReadRequest(mode=pb.CONTINUOUS)
            with pytest.raises(Aborted):
                await RAPService(runtime.io).Read(query, BlockedContext())
            await wait_until(lambda: not runtime.io.data_read_count)
            assert runtime.io.snapshots.delivery.used == 0
            assert (await read_frame(client)).samples
    asyncio.run(run())


def test_consumptive_provider_binding_does_not_opt_into_snapshot_fanout():
    binding = Binding(pb.CapabilityInstance(), read=lambda request: None)
    assert not binding.shared_snapshot


def test_real_grpc_slow_receiver_is_bounded_and_releases_its_subscription():
    from tools.benchmark_read_fanout import SyntheticSource
    async def run():
        backend = SyntheticSource(1024 * 1024, 0, 100)
        async with running(backend, read_capacity=capacity(send_timeout_s=.1)) as (runtime, _, client):
            call = read_stream(client, targets=[pb.TargetRef(instance_id='camera', capability='rgb')], rate_hz=100)
            # Establish the RPC, then leave transport flow control blocked.
            await call.wait_for_connection()
            try:
                await wait_until(lambda: runtime.io.read_count > 0)
                await wait_until(lambda: runtime.io.read_count == 0, timeout=4)
                # Final status is behind already-buffered transport messages;
                # start draining only after the server has evicted this reader.
                with pytest.raises(grpc.aio.AioRpcError) as exc:
                    async with asyncio.timeout(2):
                        async for _ in call:
                            pass
                assert exc.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
                assert (await read_frame(client, targets=[pb.TargetRef(instance_id='axis1', capability='state')])).samples
                assert runtime.io.snapshots.delivery.peak <= runtime.io.snapshots.delivery.limit
            finally:
                call.cancel()
    asyncio.run(run())


def test_different_subscriber_rates_use_one_source_without_oversampling():
    async def run():
        backend = Counting(0)
        async with running(backend, read_capacity=capacity()) as (runtime, _, client):
            fast = read_stream(client, rate_hz=20)
            slow = read_stream(client, rate_hz=5)
            try:
                await asyncio.gather(fast.read(), slow.read())
                fast_frames = []
                async def take_fast():
                    for _ in range(5):
                        fast_frames.append(await fast.read())
                task = asyncio.create_task(take_fast())
                second_slow = await slow.read()
                await task
                assert second_slow.sequence == 2 and fast_frames[-1].sequence == 6
                assert len(runtime.io.snapshots.sources) == 1
                assert backend.reads <= 7
            finally:
                fast.cancel()
                slow.cancel()
    asyncio.run(run())


def test_provider_message_reuse_cannot_change_an_already_published_snapshot():
    async def run():
        frame = pb.DataFrame(samples=[pb.Sample(target=pb.TargetRef(instance_id='a', capability='state'))])
        count = 0
        async def handler(request):
            nonlocal count
            count += 1
            frame.samples[0].frame_id = str(count)
            yield frame
        pool = ReadFanout(capacity(), drain=joined)
        query = pb.ReadRequest(mode=pb.CONTINUOUS, rate_hz=20,
            targets=[pb.TargetRef(instance_id='a', capability='state')])
        async with aclosing(pool.read(handler, query)) as fast, aclosing(pool.read(handler, query)) as slow:
            await asyncio.gather(anext(fast), anext(slow))
            published = await anext(fast)
            frame.samples[0].frame_id = 'not-published'
            observed = await anext(slow)
            assert observed.samples[0].frame_id == published.samples[0].frame_id == '2'
    asyncio.run(run())


def test_unhashable_provider_can_opt_into_shared_snapshots():
    from dataclasses import dataclass
    @dataclass
    class Provider:
        captures: int = 0
        async def read(self, request):
            self.captures += 1
            await asyncio.sleep(.01)
            yield pb.DataFrame(samples=[pb.Sample(target=request.targets[0])])
    async def run():
        provider = Provider()
        pool = ReadFanout(capacity(), drain=joined)
        query = pb.ReadRequest(targets=[pb.TargetRef(instance_id='a', capability='state')])
        async with aclosing(pool.read(provider.read, query)) as a, aclosing(pool.read(provider.read, query)) as b:
            await asyncio.gather(anext(a), anext(b))
            assert provider.captures == 1
    asyncio.run(run())


def test_invalid_reset_options_do_not_retire_a_blocked_valid_snapshot():
    entered, release = threading.Event(), threading.Event()
    class Blocked(MockAdapter):
        def read(self, targets):
            entered.set()
            assert release.wait(4)
            return super().read(targets)
    async def run():
        backend = Blocked()
        async with running(backend, env=backend, read_capacity=capacity()) as (runtime, _, client):
            call = read_stream(client)
            task = asyncio.create_task(call.read())
            try:
                await wait_until(entered.is_set)
                with pytest.raises(RapError) as exc:
                    await runtime.reset_env(pb.EnvResetRequest(options=struct({'unknown': True})))
                assert exc.value.code == grpc.StatusCode.INVALID_ARGUMENT
                assert runtime.read_generation == 0 and not task.done()
                release.set()
                assert (await task).samples
            finally:
                release.set()
                call.cancel()
    asyncio.run(run())
