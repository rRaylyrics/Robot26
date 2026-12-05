"""Read-only exposure groups; idle worlds send no repeated image payloads."""
import asyncio
import time

from rap.io import Binding, error, joined
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb


class RecordingRead:
    devices = ()

    def __init__(self, adapter, capabilities):
        self.adapter = adapter
        self.bindings = [Binding(cap, read=self.read, provider=self) for cap in capabilities]

    async def read(self, request):
        if len(request.targets) != 1:
            raise error('INVALID_ARGUMENT', 'recording frames require their one atomic target')
        previous = None
        sequence = 0
        while True:
            # One owner handoff checks the cursor and freezes the group. A
            # separate clock RPC would let physics advance between handoffs,
            # unnecessarily skipping a control step on every sampled frame.
            samples = await joined(asyncio.to_thread(self.adapter.read_native,
                list(request.targets), recording_after=previous))
            if samples is not None:
                actual = dictionary(samples[0].values)['clock']
                previous = actual['episode_id'], actual['physics_step']
                sequence += 1
                yield pb.DataFrame(sequence=sequence, emitted_at_unix_ns=time.time_ns(), samples=samples)
            if request.mode == pb.ONCE:
                return
            await asyncio.sleep(1/(request.rate_hz or 5))

    async def close(self):
        # IO closes active Read iterators before provider teardown. Their
        # joined native calls have already drained; the adapter owns the worker.
        pass
