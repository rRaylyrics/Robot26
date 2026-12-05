"""A cancelled execution keeps the provider's measured partial result.

Exercised through the real Runtime write path: the adapter's ``execute``
raises ``ActionCancelled(result=...)`` and the terminal Operation must carry
that dict, without changing how a plain ``ActionCancelled()`` ends.
"""
import asyncio

from rap.tests.support.client_helpers import collect_write
from rap.tests.support.mock import MockAdapter
from rap.client import Client
from rap.model import ActionCancelled, dictionary
from rap.runtime import Runtime
from rap.server import start_server

PARTIAL = dict(completion="cancelled_partial", confirmed_executed_steps=3,
               physics_steps=75, command_clock_id="host:5006:unix",
               stop_confirmed=True)


def action():
    return [dict(instance_id=axis, capability="set_position",
                 values=dict(position=0.01, duration_s=0.2))
            for axis in ("axis1", "axis2")]


class PartialCancel(MockAdapter):
    def execute(self, targets, context=None):
        raise ActionCancelled("provider cancelled after 3 steps", result=dict(PARTIAL))


class PartialCancelWithFinish(PartialCancel):
    def finish_action(self, context):
        return {"cleanup": "done"}


class LegacyCancel(MockAdapter):
    def execute(self, targets, context=None):
        raise ActionCancelled()


async def collect(adapter):
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices)
    server, port = await start_server(runtime)
    try:
        async with Client(f"127.0.0.1:{port}") as client:
            return await collect_write(client, action(), request_id="cancel-partial")
    finally:
        await server.stop(0)
        await runtime.close()


def test_cancelled_partial_result_is_published():
    result = asyncio.run(collect(PartialCancel()))
    assert result.status == "cancelled"
    assert dictionary(result.result) == PARTIAL


def test_finish_metadata_does_not_erase_partial_result():
    merged = dictionary(asyncio.run(collect(PartialCancelWithFinish())).result)
    assert merged["completion"] == "cancelled_partial"
    assert merged["confirmed_executed_steps"] == 3
    assert merged["physics_steps"] == 75
    assert merged["command_clock_id"] == "host:5006:unix"
    assert merged["stop_confirmed"] is True
    assert merged["cleanup"] == "done"


def test_legacy_cancel_without_result_still_cancels():
    result = asyncio.run(collect(LegacyCancel()))
    assert result.status == "cancelled"
    assert "completion" not in dictionary(result.result)
