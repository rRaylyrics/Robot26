"""Synthetic microphone -> simulated speaker using only RAP Read/Write.

Start with: python -m rap.tests.support.mock --audio --bind 127.0.0.1:50055
This example refuses capabilities that are not explicitly simulated.
"""
import argparse
import asyncio
import uuid

from rap.client import Client
from rap.protocol import rap_pb2 as pb


async def demo(address, blocks=3):
    async with Client(address) as client:
        description = await client.describe()
        caps = {(c.instance_id, c.capability): c for c in description.capabilities}
        for key in (("microphone", "audio"), ("speaker", "audio")):
            if key not in caps or caps[key].verification != "simulated":
                raise RuntimeError("This example requires a synthetic RAP service started with --audio")
        source = client.read(pb.ReadRequest(mode=pb.CONTINUOUS,
            targets=[pb.TargetRef(instance_id="microphone", capability="audio")], rate_hz=50))
        request_id = uuid.uuid4().hex
        async def requests():
            for sequence in range(1, blocks + 1):
                frame = await source.read()
                sample = frame.samples[0]
                yield pb.WriteInput(request_id=request_id, sequence=sequence, targets=[pb.WriteTarget(
                    instance_id="speaker", capability="audio", data=sample.data, encoding=sample.encoding,
                    expected_binding_digest=caps["speaker", "audio"].binding_digest,
                    timestamp_unix_ns=sample.timestamp_unix_ns, clock_id=sample.clock_id,
                    timestamp_source=sample.timestamp_source)])
        output = client.write(requests())
        try:
            async for event in output:
                op = event.operation
                count = int(op.result["accepted_bytes"]) if "accepted_bytes" in op.result else 0
                print(f"{event.type}: {op.status}, processed={op.executed_sequence}, bytes={count}")
        finally:
            output.cancel()
            source.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default="127.0.0.1:50055")
    parser.add_argument("--blocks", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.blocks <= 100:
        parser.error("--blocks must be between 1 and 100")
    asyncio.run(demo(args.address, args.blocks))
