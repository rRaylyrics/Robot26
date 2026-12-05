"""Read-only hardware and capability view."""
import argparse
import asyncio
import json

from rap.client import Client
from rap.declarations import device_view


async def inspect(args):
    async with Client(args.address) as client:
        return device_view(await client.describe())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default="127.0.0.1:50055")
    print(json.dumps(asyncio.run(inspect(parser.parse_args())), indent=2, ensure_ascii=False))
