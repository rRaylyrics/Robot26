"""The advertised startup budget must bound actual asynchronous setup."""
import asyncio
from types import SimpleNamespace
import pytest
from observations.whep import _WhepStreams


@pytest.mark.asyncio
async def test_hung_local_description_is_bounded_by_setup_budget():
    receiver = _WhepStreams({'front': 'http://unused'}, retain_frames=False)
    receiver.ICE_GATHER_TIMEOUT_S = .02
    receiver.CLEANUP_TIMEOUT_S = .02
    closed = asyncio.Event()
    class Peer:
        def __init__(self):
            self.iceGatheringState = 'new'
        def addTransceiver(self, *a, **kw): pass
        def on(self, *a): return lambda fn: fn
        async def createOffer(self): return object()
        async def setLocalDescription(self, offer): await asyncio.Event().wait()
        async def close(self): closed.set()
    task = asyncio.create_task(receiver._probe_once('front', 'http://unused', Peer, None))
    done, _ = await asyncio.wait([task], timeout=.3)
    try:
        assert task in done, 'SDP/ICE setup exceeded its advertised budget'
        with pytest.raises(TimeoutError):
            await task
        assert closed.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_attempt_budget_covers_both_serial_cleanup_waits():
    c = _WhepStreams
    assert c.attempt_budget_s() >= (c.ICE_GATHER_TIMEOUT_S + c.HTTP_TIMEOUT_S +
                                   c.CONNECT_TIMEOUT_S + c.PC_CLOSE_TIMEOUT_S + c.WHEP_DELETE_TIMEOUT_S)
