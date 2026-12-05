"""A delayed busy probe must not suspend a child after supervisor shutdown."""
import threading
from types import SimpleNamespace

import recordings


def test_delayed_probe_cannot_pause_after_stop_returns():
    entered, release = threading.Event(), threading.Event()
    signals = []
    def probe():
        entered.set()
        assert release.wait(3)
        return 0
    yielder = recordings._FinalizeYielder(SimpleNamespace(poll=lambda: None), probe, enabled=True)
    yielder._signal = lambda sig: signals.append(sig) or True
    yielder.start()
    try:
        assert entered.wait(1)
        yielder.stop()
        release.set()
        yielder._thread.join(1)
        assert not yielder._thread.is_alive()
        assert not yielder.paused
        assert not signals
    finally:
        release.set()
        yielder.stop()
