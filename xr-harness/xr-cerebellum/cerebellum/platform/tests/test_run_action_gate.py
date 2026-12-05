"""Shared ActionWindowBuffer observer lifecycle."""
import sys
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import recordings  # noqa: E402


class _Gateway:
    def __init__(self):
        self.observers = []

    def add_action_observer(self, observer):
        self.observers.append(observer)
        return observer

    def remove_action_observer(self, observer):
        if observer in self.observers:
            self.observers.remove(observer)


class _Recorder:
    def __init__(self):
        self.freeze_calls = 0

    def freeze(self):
        self.freeze_calls += 1
        return {"freeze_ms": 1234000}


def test_shared_observer_detach_and_freeze_are_idempotent():
    gateway = _Gateway()
    ctx = {}
    buf = recordings._recording_action_buffer("127.0.0.1:9000")
    assert recordings._recording_attach_action_observer(ctx, buf, gateway) is gateway
    assert gateway.observers == [buf.observe]
    assert recordings._recording_detach_action_observer(ctx) is True
    assert gateway.observers == []
    assert recordings._recording_detach_action_observer(ctx) is False

    recorder = _Recorder()
    ctx = {"platform_recorder": recorder,
           "action_gateway": gateway, "action_observer": buf.observe}
    gateway.add_action_observer(buf.observe)
    recordings._recording_freeze(ctx)
    assert recorder.freeze_calls == 1
    assert gateway.observers == []
    assert "action_observer" not in ctx and "action_gateway" not in ctx
