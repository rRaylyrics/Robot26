"""Opt-in synthetic microphone and simulated speaker; never opens audio hardware."""
import asyncio
import math
import struct as binary
import time

from ....io import Binding, error, object_schema
from ....model import struct
from ....protocol import rap_pb2 as pb
from ....capability import ReadCapability, WriteCapability

PCM = "audio/pcm;format=s16le;rate=16000;channels=1"


class MockAudio:
    def __init__(self, parent="robot"):
        self.devices = [pb.Device(instance_id="microphone", type="microphone", parent_id=parent),
                        pb.Device(instance_id="speaker", type="speaker", parent_id=parent)]
        self.accepted_bytes = 0
        self.completed, self.cancelled = [], []
        self.closed = False
        self.bindings = []
        for device, access in (("microphone", "read"), ("speaker", "write")):
            payload = {"type": "string", "contentEncoding": "binary", "contentMediaType": PCM}
            cap = pb.CapabilityInstance(instance_id=device, capability="audio", verification="simulated",
                resources=[device] if access == "write" else [],
                definition=pb.CapabilityDefinition(profile=f"rap://example/{device}/pcm/v1",
                    summary=f"Synthetic {device}; no physical audio device", kind="stream", access=access,
                    input=struct(payload if access == "write" else object_schema()),
                    output=struct(object_schema({"accepted_bytes": {"type": "integer"},
                        "meaning": {"const": "simulated_consumption_not_physical_playback"}},
                        ["accepted_bytes", "meaning"]) if access == "write" else payload),
                    read_options=struct(object_schema()), semantics=struct({
                        "encodings": [PCM], "sample_rate_hz": 16000, "channels": 1,
                        "sample_format": "signed 16-bit little endian", "max_chunk_bytes": 4096,
                        "max_rate_hz": 50, "block_samples": 320, "overflow": "fail",
                        "read_continuity": "synthetic samples generated on subscription; not a live microphone clock",
                        "on_input_end": "finish simulated consumption", "on_cancel": "discard remaining input",
                        "verification": "simulated; no acoustic capture or playback"})))
            implementation = Capture(cap, self) if access == 'read' else Playback(cap, self)
            self.bindings.append(implementation.binding())

    async def write(self, targets, status):
        payload = targets[0].data
        if not payload or len(payload) % 2:
            raise error("INVALID_ARGUMENT", "PCM must contain complete nonempty int16 samples")
        # Bounded simulated consumption. Physical providers must implement drain/stop themselves.
        await asyncio.sleep(.001)
        self.accepted_bytes += len(payload)
        count = (int(status.result["accepted_bytes"]) if "accepted_bytes" in status.result else 0) + len(payload)
        return {"accepted_bytes": count, "meaning": "simulated_consumption_not_physical_playback"}

    async def finish(self, status, cancelled):
        (self.cancelled if cancelled else self.completed).append(status.request_id)

    async def read(self, request):
        index, sequence = 0, 0
        while not self.closed:
            payload = binary.pack("<320h", *(int(2000 * math.sin(2 * math.pi * 440 * (index+i) / 16000)) for i in range(320)))
            index += 320
            sequence += 1
            stamp = time.time_ns()
            yield pb.DataFrame(sequence=sequence, emitted_at_unix_ns=stamp, samples=[pb.Sample(
                target=request.targets[0], data=payload, encoding=PCM, timestamp_unix_ns=stamp,
                clock_id="audio-mock:unix", timestamp_source="simulated")])
            if request.mode == pb.ONCE:
                return
            await asyncio.sleep(1 / (request.rate_hz or 50))

    async def close(self):
        self.closed = True


class Capture(ReadCapability):
    def __init__(self, declaration, device):
        super().__init__(declaration)
        self.device = device

    def read(self, request):
        return self.device.read(request)


class Playback(WriteCapability):
    def __init__(self, declaration, device):
        super().__init__(declaration)
        self.device = device

    async def write(self, targets, status):
        return await self.device.write(targets, status)

    async def finish(self, status, cancellation):
        await self.device.finish(status, cancellation)
