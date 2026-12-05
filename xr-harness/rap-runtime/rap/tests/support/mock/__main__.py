"""Start a synthetic RAP service for source-only integration tests."""
import argparse
import asyncio
from pathlib import Path

from rap.runtime import Runtime
from rap.server import start_server

from . import MockAdapter
from .audio import MockAudio


async def serve(args):
    adapter = MockAdapter()
    providers = [MockAudio()] if args.audio else []
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                      env=adapter, runtime_id=args.runtime_id,
                      io_providers=providers, operation_journal=args.operation_journal)
    server, port = await start_server(runtime, args.bind)
    try:
        print(f'Synthetic RAP listening on port {port}', flush=True)
        await server.wait_for_termination()
    finally:
        await server.stop(0)
        await runtime.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1:0')
    parser.add_argument('--runtime-id', default='rap-test-mock')
    parser.add_argument('--operation-journal', type=Path)
    parser.add_argument('--audio', action='store_true')
    asyncio.run(serve(parser.parse_args()))


if __name__ == '__main__':
    main()
