"""Measure synthetic loopback RAP fanout; never connects to a hardware runtime.

Run as: python -m tools.benchmark_read_fanout --clients 128 --seconds 5
Use --unshared for the same bounded service with independent backend reads.
The client and server share this Python process; results are not a fleet SLA.
"""
import argparse
import asyncio
from collections import deque
from dataclasses import asdict
import json
import time

from rap.tests.support.mock import MockAdapter
from rap.client import Client
from rap.model import struct
from rap.protocol import rap_pb2 as pb
from rap.read_capacity import HostCapacity, ReadCapacity, auto_or_positive
from rap.runtime import Runtime
from rap.server import start_server


class SyntheticSource(MockAdapter):
    def __init__(self, size, work_ms, rate):
        super().__init__()
        self.payload, self.work_ms, self.reads = b'x' * size, work_ms, 0
        cap = next(c for c in self.capabilities if c.instance_id == 'camera')
        cap.definition.profile = 'rap://benchmark/observation/synthetic-bytes/v1'
        cap.definition.summary = 'Synthetic bytes for loopback transport measurement'
        cap.definition.output.CopyFrom(struct({'type': 'string', 'contentEncoding': 'binary',
                                               'contentMediaType': 'application/octet-stream'}))
        cap.definition.semantics.CopyFrom(struct({'max_rate_hz': rate, 'synthetic': True}))

    def read(self, targets):
        if len(targets) != 1 or targets[0].instance_id != 'camera':
            return super().read(targets)
        self.reads += 1
        if self.work_ms:
            time.sleep(self.work_ms / 1000)
        return [pb.Sample(target=targets[0], data=self.payload, encoding='application/octet-stream',
                          timestamp_unix_ns=time.time_ns(), clock_id='benchmark:unix',
                          timestamp_source='simulated')]


def percentile(values, fraction):
    values = sorted(values)
    return round(values[min(len(values) - 1, int((len(values) - 1) * fraction))], 3) if values else None


async def benchmark(args):
    profile = ReadCapacity.resolve(max_subscribers=args.max_subscribers, buffer_mib=args.buffer_mib)
    if args.clients > profile.max_subscribers:
        raise ValueError('clients exceed profile; explicitly set --max-subscribers to test a larger budget')
    backend = SyntheticSource(args.payload_bytes, args.work_ms, args.rate)
    runtime = Runtime(backend.capabilities, backend, backend, devices=backend.devices,
                      runtime_id='loopback-read-benchmark', read_only=True, read_capacity=profile)
    server, port = await start_server(runtime)
    if args.unshared:
        for binding in runtime.io.bindings.values():
            binding.shared_snapshot = False
    calls, tasks = [], []
    ages, describe_times = deque(maxlen=10000), deque(maxlen=10000)
    ready, measuring = asyncio.Event(), False
    first_count = delivered = 0
    async with Client(f'127.0.0.1:{port}') as client:
        async def consume():
            nonlocal first_count, delivered
            call = client.read(pb.ReadRequest(mode=pb.CONTINUOUS, rate_hz=args.rate,
                targets=[pb.TargetRef(instance_id='camera', capability='rgb')]))
            calls.append(call)
            first = True
            try:
                async for frame in call:
                    if first:
                        first = False
                        first_count += 1
                        if first_count == args.clients:
                            ready.set()
                    if measuring:
                        delivered += 1
                        ages.append((time.time_ns() - frame.samples[0].timestamp_unix_ns) / 1e6)
            finally:
                call.cancel()
        async def describe():
            while True:
                started = time.monotonic()
                assert (await client.describe(timeout=3)).runtime_id == 'loopback-read-benchmark'
                if measuring:
                    describe_times.append((time.monotonic() - started) * 1000)
                await asyncio.sleep(.05)
        try:
            tasks = [asyncio.create_task(consume()) for _ in range(args.clients)]
            async with asyncio.timeout(20):
                while not ready.is_set():
                    for task in tasks:
                        if task.done():
                            task.result()
                    await asyncio.sleep(.01)
            tasks.append(asyncio.create_task(describe()))
            initial_reads, initial_cpu = backend.reads, time.process_time()
            started = time.monotonic()
            measuring = True
            await asyncio.sleep(args.seconds)
            elapsed, cpu = time.monotonic() - started, time.process_time() - initial_cpu
            measuring = False
            for task in tasks:
                if task.done():
                    task.result()
            reads = backend.reads - initial_reads
            stats = runtime.io.snapshots.statistics()
            result = {'scope': 'synthetic loopback, client and server in one process; not native capacity acceptance',
                'fanout': not args.unshared, 'host': asdict(HostCapacity.detect()), 'capacity': asdict(profile),
                'clients': args.clients, 'rate_hz': args.rate, 'payload_bytes': args.payload_bytes,
                'simulated_backend_work_ms': args.work_ms, 'seconds': round(elapsed, 3),
                'backend_reads': reads, 'delivered_frames': delivered,
                'deliveries_per_backend_read': round(delivered / max(1, reads), 2),
                'payload_mbps': round(delivered * args.payload_bytes * 8 / elapsed / 1e6, 3),
                'process_cpu_seconds': round(cpu, 3), 'cpu_core_equivalents': round(cpu / elapsed, 3),
                'source_age_p50_ms': percentile(ages, .5), 'source_age_p95_ms': percentile(ages, .95),
                'describe_p95_ms': percentile(describe_times, .95), 'fanout_statistics': stats}
        finally:
            for call in calls:
                call.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await server.stop(0)
            await runtime.close()
    result['retained_bytes_after_close'] = (runtime.io.snapshots.cache.used + runtime.io.snapshots.delivery.used
                                           + runtime.io.snapshots.operation_delivery.used)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--clients', type=int, default=64)
    parser.add_argument('--rate', type=float, default=20)
    parser.add_argument('--seconds', type=float, default=3)
    parser.add_argument('--payload-bytes', type=int, default=65536)
    parser.add_argument('--work-ms', type=float, default=2)
    parser.add_argument('--max-subscribers', type=auto_or_positive, default=None)
    parser.add_argument('--buffer-mib', type=auto_or_positive, default=None)
    parser.add_argument('--unshared', action='store_true')
    args = parser.parse_args()
    if not (1 <= args.clients <= 4096 and 0 < args.rate <= 200 and 0 < args.seconds <= 300
            and 1 <= args.payload_bytes <= 8 * 1024 * 1024 and 0 <= args.work_ms <= 1000):
        parser.error('clients 1..4096, rate (0,200], seconds (0,300], payload 1..8MiB, work 0..1000ms required')
    print(json.dumps(asyncio.run(benchmark(args)), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
