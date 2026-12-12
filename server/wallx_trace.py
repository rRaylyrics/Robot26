"""Record the Wall-X public WebSocket protocol while forwarding messages unchanged."""
import argparse
import asyncio
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
import uuid

import msgpack
import msgpack_numpy
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from .run_log import RUNS
from .vla import DEFAULT_URL, wallx_api_key


MAX_MESSAGE = 32 * 1024 * 1024
SESSION_PATH = re.compile(r"/runs/([0-9a-f]{32})")


def readable(value):
    if isinstance(value, bytes):
        return {"binary_bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, dict):
        return {str(key): readable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [readable(item) for item in value]
    if hasattr(value, "tolist"):
        return readable(value.tolist())
    return value


class Trace:
    def __init__(self, root, session):
        self.session = session
        self.directory = root / session / uuid.uuid4().hex
        self.directory.mkdir(parents=True, exist_ok=False)

    def record(self, event, **fields):
        row = {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
               "event": event, "session_id": self.session, **fields}
        with (self.directory / "rounds.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")

    def message(self, event, index, message, **fields):
        name = f"{event}-{index:06d}"
        wire = self.directory / (name + (".msgpack" if isinstance(message, bytes) else ".txt"))
        wire.write_bytes(message if isinstance(message, bytes) else message.encode("utf-8"))
        fields["wire"] = wire.name
        if isinstance(message, bytes):
            try:
                value = msgpack.unpackb(message, raw=False, strict_map_key=False,
                                        object_hook=msgpack_numpy.decode)
                preview = self.directory / (name + ".json")
                preview.write_text(json.dumps(readable(value), ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
                fields["preview"] = preview.name
            except (ValueError, TypeError, KeyError, OverflowError) as error:
                fields["decode_error"] = type(error).__name__
        self.record(event, **fields)


async def forward(client, endpoint, key, root):
    session = SESSION_PATH.fullmatch(client.request.path)
    if session is None:
        await client.close(code=1008, reason="Expected /runs/<session id>")
        return

    trace = None
    try:
        trace = Trace(root, session[1])
        async with connect(endpoint, additional_headers={"Authorization": f"Bearer {key}"},
                           max_size=MAX_MESSAGE, compression=None, proxy=None) as wallx:
            # Wall-X sends connection metadata before receiving observations.
            metadata = await wallx.recv()
            await asyncio.to_thread(trace.message, "metadata", 0, metadata)
            await client.send(metadata)
            pending = deque()

            async def requests():
                request_index = 0
                async for request in client:
                    request_index += 1
                    await asyncio.to_thread(trace.message, "request", request_index, request,
                                            round=request_index)
                    pending.append((request_index, time.monotonic()))
                    await wallx.send(request)

            async def responses():
                response_index = 0
                async for response in wallx:
                    response_index += 1
                    number, sent_at = pending.popleft() if pending else (None, None)
                    duration = None if sent_at is None else round((time.monotonic() - sent_at) * 1000, 2)
                    await asyncio.to_thread(trace.message, "response", response_index, response,
                                            round=number, elapsed_ms=duration)
                    await client.send(response)

            tasks = [asyncio.create_task(requests()), asyncio.create_task(responses())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.to_thread(trace.record, "connection_end",
                                        pending_rounds=[number for number, _ in pending])
    except ConnectionClosed:
        return
    except Exception as error:
        if trace is not None:
            try:
                await asyncio.to_thread(trace.record, "relay_error", error_type=type(error).__name__)
            except OSError:
                pass
        await client.close(code=1011, reason=f"Trace relay failed: {type(error).__name__}")


async def run(port, endpoint, key, root):
    async def handle(client):
        await forward(client, endpoint, key, root)

    async with serve(handle, "127.0.0.1", port, max_size=MAX_MESSAGE,
                     compression=None, server_header=None) as server:
        print(f"Wall-X trace relay listening on 127.0.0.1:{port}", flush=True)
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8710)
    parser.add_argument("--output", type=Path, default=RUNS / "wallx")
    args = parser.parse_args()
    endpoint = os.getenv("WALLX_ENDPOINT", DEFAULT_URL)
    url = urlsplit(endpoint)
    if url.scheme != "wss" or not url.hostname or url.username or url.password:
        parser.error("WALLX_ENDPOINT must be a wss URL without embedded credentials")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be a TCP port")
    asyncio.run(run(args.port, endpoint, wallx_api_key(), args.output))


if __name__ == "__main__":
    main()
