"""Read Describe and write a NON-executable calibration template; no Write calls."""
import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from rap.adapters.common.arm_group import PLATFORMS, config_template
from rap.client import Client


async def main(args):
    async with Client(args.address) as client:
        description = await client.describe()
    value = config_template(SimpleNamespace(capabilities=description.capabilities), args.platform)
    with Path(args.output).open('x') as file:
        json.dump(value, file, indent=2)
        file.write('\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', required=True)
    parser.add_argument('--platform', required=True, choices=PLATFORMS)
    parser.add_argument('--output', required=True)
    asyncio.run(main(parser.parse_args()))
