"""Same-origin websocket control stream.

It runs on a loopback port and is byte-relayed by the existing HTTPS handler,
so port 5006 remains the only externally exposed platform port.  The websocket
is intentionally for state and commands only; camera bytes stay on WHEP and
gRPC observation streams.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

from state_events import StateEventHub, unix_ms


def _low_latency_socket(sock) -> None:
    """Apply safe TCP hints for the tiny control/event messages.

    TCP_NODELAY matters for button edges and command acknowledgements on the
    loopback relay.  The options are best-effort because some test doubles and
    non-TCP transports do not expose them.
    """
    import socket
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except (AttributeError, OSError):
        pass
    # Linux can acknowledge small packets immediately.  Keep this optional so
    # macOS and Windows use the same code path without platform branches.
    quickack = getattr(socket, "TCP_QUICKACK", None)
    if quickack is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, quickack, 1)
        except (AttributeError, OSError):
            pass


def relay(handler, path, query, port: int | None) -> bool:
    """Relay the browser upgrade to the loopback websockets listener."""
    if path != "/ws/control" or not port:
        return False
    upgrade = handler.headers.get("Upgrade", "")
    key = handler.headers.get("Sec-WebSocket-Key", "")
    if "websocket" not in upgrade.lower() or not key:
        handler._send(426, {"ok": False, "error": "WebSocket upgrade required"})
        return True
    from urllib.parse import urlsplit
    origin = handler.headers.get("Origin")
    if origin and urlsplit(origin).netloc.lower() != handler.headers.get("Host", "").lower():
        handler._send(403, {"ok": False, "error": "same-origin WebSocket required"})
        return True
    import socket
    upstream = None
    upgraded = False
    try:
        upstream = socket.create_connection(("127.0.0.1", int(port)), timeout=5)
        _low_latency_socket(upstream)
        upstream.settimeout(10)
        target = path + (("?" + query) if query else "")
        lines = [f"GET {target} HTTP/1.1", "Host: 127.0.0.1"]
        for name in ("Connection", "Upgrade", "Sec-WebSocket-Key",
                     "Sec-WebSocket-Version", "Sec-WebSocket-Extensions",
                     "Sec-WebSocket-Protocol", "Origin", "Cookie"):
            value = handler.headers.get(name)
            if value:
                lines.append(f"{name}: {value}")
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 65536:
            block = upstream.recv(4096)
            if not block:
                break
            head += block
        raw, sep, _ = head.partition(b"\r\n\r\n")
        if not sep or not raw.startswith((b"HTTP/1.1 101", b"HTTP/1.0 101")):
            handler._send(502, {"ok": False, "error": "control WebSocket upgrade failed"})
            return True
        upgraded = True
        handler.wfile.write(head)
        handler.wfile.flush()
        handler.close_connection = True
        upstream.settimeout(None)
        closed = threading.Event()
        def up():
            try:
                while not closed.is_set():
                    block = handler.rfile.read1(65536)
                    if not block:
                        break
                    upstream.sendall(block)
            except (OSError, ValueError):
                pass
            finally:
                closed.set()
                try: upstream.shutdown(socket.SHUT_RDWR)
                except OSError: pass
        threading.Thread(target=up, name="control-ws-up", daemon=True).start()
        try:
            while not closed.is_set():
                block = upstream.recv(65536)
                if not block:
                    break
                handler.wfile.write(block)
                handler.wfile.flush()
        except (OSError, ValueError):
            pass
        closed.set()
        return True
    except OSError as exc:
        if upgraded:
            return True
        handler._send(502, {"ok": False, "error": f"control WebSocket unavailable: {exc}"})
        return True
    finally:
        if upstream is not None:
            try: upstream.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            try: upstream.close()
            except OSError: pass
        if upgraded:
            try: handler.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass


class ControlStream:
    def __init__(self, hub: StateEventHub, arbiter, *, mode="shadow"):
        self.hub, self.arbiter, self.mode = hub, arbiter, mode
        self.port = None
        self._loop = self._thread = self._server = None
        self._clients = 0

    def start(self):
        if self._thread:
            return self.port
        ready = threading.Event()
        def runner():
            import websockets.legacy.server as ws_server
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            async def boot():
                self._server = await ws_server.serve(
                    self._handle, "127.0.0.1", 0, max_size=65536, max_queue=16,
                    compression=None, ping_interval=10, ping_timeout=10, close_timeout=1)
                self.port = self._server.sockets[0].getsockname()[1]
            try:
                loop.run_until_complete(boot())
                ready.set()
                loop.run_forever()
            except Exception:
                import logging
                logging.getLogger(__name__).exception("control stream failed")
            finally:
                ready.set()
                if self._server:
                    self._server.close()
                    loop.run_until_complete(self._server.wait_closed())
                loop.close()
                self.port = None
        self._thread = threading.Thread(target=runner, name="control-stream", daemon=True)
        self._thread.start()
        ready.wait(5)
        return self.port

    async def _handle(self, websocket, path):
        from websockets.exceptions import ConnectionClosed
        if path != "/ws/control" or self._clients >= 64:
            await websocket.close(code=1008, reason="unsupported path or client limit")
            return
        self._clients += 1
        token = None
        sender = None
        replies = set()
        try:
            transport_socket = websocket.transport.get_extra_info("socket")
            if transport_socket is not None:
                _low_latency_socket(transport_socket)
            hello = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
            if not isinstance(hello, dict) or hello.get("type") != "hello":
                await websocket.close(code=1008, reason="hello required")
                return
            client_id = hello.get("client_id")
            if not isinstance(client_id, str) or not 1 <= len(client_id) <= 128:
                await websocket.close(code=1008, reason="client_id required")
                return
            loop = asyncio.get_running_loop()
            wake = asyncio.Event()
            # Subscribe before reading cursor/snapshot; updates during sync wake
            # the journal reader and are never lost in a handshake gap.
            token = self.hub.subscribe(lambda: loop.call_soon_threadsafe(wake.set))
            cursor = hello.get("last_revision")
            messages = self.hub.replay(cursor, hello.get("boot_id") or None)
            for event in messages:
                await websocket.send(json.dumps(event, ensure_ascii=False))
                cursor = event["revision"]
            if not isinstance(cursor, int):
                cursor = self.hub.revision
            await websocket.send(json.dumps(dict(type="ready", revision=cursor,
                boot_id=self.hub.boot_id, mode=self.mode)))

            async def pump():
                nonlocal cursor
                while True:
                    wake.clear()
                    for event in self.hub.replay(cursor, self.hub.boot_id):
                        await asyncio.wait_for(websocket.send(json.dumps(event, ensure_ascii=False)), 5)
                        cursor = event["revision"]
                    await wake.wait()
            sender = asyncio.create_task(pump())
            async def result_reply(future):
                result = await asyncio.wrap_future(future)
                try:
                    await websocket.send(json.dumps(dict(type="command.result", **result), ensure_ascii=False))
                except ConnectionClosed:
                    pass
            async for raw in websocket:
                try:
                    message = json.loads(raw)
                    if not isinstance(message, dict):
                        raise ValueError("message must be an object")
                    if message.get("type") == "ping":
                        await websocket.send(json.dumps({"type": "pong", "nonce": message.get("nonce"),
                            "server_timestamp_ms": unix_ms(),
                            "client_timestamp_ms": message.get("client_timestamp_ms"),
                            **self.arbiter.status()}))
                    elif message.get("type") == "command":
                        if len(replies) >= 128:
                            await websocket.close(code=1013, reason="too many pending commands")
                            break
                        message["client_id"] = client_id
                        future = self.arbiter.submit(message)
                        reply = asyncio.create_task(result_reply(future))
                        replies.add(reply)
                        reply.add_done_callback(replies.discard)
                except (ValueError, TypeError) as exc:
                    await websocket.send(json.dumps({"type": "protocol.error", "error": str(exc)}))
        except (ValueError, TypeError, asyncio.TimeoutError, ConnectionClosed):
            pass
        finally:
            if token:
                self.hub.unsubscribe(token)
            if sender:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            # Don't cancel an accepted command when its browser disconnects.
            # Replies finish independently; idempotency retains their results.
            self._clients -= 1

    def stop(self):
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(3)
        self.arbiter.stop()
