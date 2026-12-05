"""Inference transport cleanup must not hold a completed motion run open."""
import asyncio
import threading
import time
from unittest.mock import Mock

import pytest
from cerebellum_robot.vla import _PersistentWebSocket


class HungClose:
    def __init__(self):
        self.transport = Mock()
        self.cancelled = threading.Event()

    async def close(self):
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()


def test_unresponsive_close_peer_is_aborted_and_loop_reaped():
    client = _PersistentWebSocket('ws://localhost:1')
    peer = HungClose()
    client._websocket = peer
    started = time.monotonic()
    client.close()
    assert time.monotonic() - started < 0.6
    peer.transport.abort.assert_called_once()
    assert peer.cancelled.is_set()
    assert not client._thread.is_alive()
    assert client._loop.is_closed()
    client.close()
    with pytest.raises(RuntimeError, match='closed'):
        client.warmup(1)
    with pytest.raises(RuntimeError, match='closed'):
        client.request(b'', 1)


def test_close_cancels_pending_inference_without_leaking_loop_task():
    client = _PersistentWebSocket('ws://localhost:1')
    started = threading.Event()
    cancelled = threading.Event()

    async def inflight():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    future = asyncio.run_coroutine_threadsafe(inflight(), client._loop)
    assert started.wait(1)
    client.close()
    assert cancelled.is_set()
    assert future.cancelled()
    assert not client._thread.is_alive()
