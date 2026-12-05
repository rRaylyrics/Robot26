"""Shared offline server fixtures; no hardware or implicit native launch."""
from contextlib import asynccontextmanager
from rap.runtime import Runtime
from rap.server import start_server


@asynccontextmanager
async def serving(adapter, providers=()):
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                      env=adapter, io_providers=providers)
    server, port = await start_server(runtime)
    try:
        yield runtime, f'127.0.0.1:{port}'
    finally:
        await server.stop(0)
        await runtime.close()
