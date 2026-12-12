"""Verify byte-for-byte forwarding and trace correlation with a local fake Wall-X."""
import functools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

try:
    import msgpack
    import msgpack_numpy
    import numpy
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
except ImportError as error:
    raise unittest.SkipTest("Install requirements-trace.txt") from error

from server.wallx_trace import forward


class TraceTest(unittest.IsolatedAsyncioTestCase):
    async def test_rounds(self):
        secret = "test-key-only-on-upstream"
        session = "a" * 32
        metadata = msgpack.packb({"model": "wall-x"})
        request = msgpack.packb({"instruction": "fold the blue towel",
                                 "observation": {"images": {"front": b"test-frame"}}})
        response = msgpack.packb({"actions": {"left_ee": {"position": numpy.array([[1., 2., 3.]])}}},
                                 default=msgpack_numpy.encode)

        async def fake_wallx(ws):
            self.assertEqual(ws.request.headers["Authorization"], "Bearer " + secret)
            await ws.send(metadata)
            for _ in range(2):
                self.assertEqual(await ws.recv(), request)
                await ws.send(response)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            async with serve(fake_wallx, "127.0.0.1", 0) as upstream:
                port = upstream.sockets[0].getsockname()[1]
                handler = functools.partial(forward, endpoint=f"ws://127.0.0.1:{port}",
                                            key=secret, root=root)
                async with serve(handler, "127.0.0.1", 0) as relay:
                    port = relay.sockets[0].getsockname()[1]
                    async with connect(f"ws://127.0.0.1:{port}/runs/{session}") as client:
                        self.assertEqual(await client.recv(), metadata)
                        await client.send(request)
                        await client.send(request)
                        self.assertEqual(await client.recv(), response)
                        self.assertEqual(await client.recv(), response)

            index, = root.glob("**/rounds.jsonl")
            rows = [json.loads(line) for line in index.read_text().splitlines()]
            self.assertTrue(all(row["session_id"] == session for row in rows))
            for number in (1, 2):
                sent, received = [row for row in rows if row.get("round") == number]
                self.assertEqual((sent["event"], received["event"]), ("request", "response"))
                self.assertEqual((index.parent / sent["wire"]).read_bytes(), request)
                self.assertEqual((index.parent / received["wire"]).read_bytes(), response)
                preview = json.loads((index.parent / received["preview"]).read_text())
                self.assertEqual(preview["actions"]["left_ee"]["position"], [[1., 2., 3.]])
            self.assertEqual(rows[-1]["pending_rounds"], [])
            for log in root.glob("**/*.*"):
                self.assertNotIn(secret.encode(), log.read_bytes())
