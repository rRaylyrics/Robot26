"""Actual loopback gRPC failures retain a terminal before non-OK trailers."""
import asyncio

import grpc
import pytest

from rap.model import dictionary
from rap.tests.test_io import running, audio_input


async def events_before_failure(client, item):
    async def inputs():
        yield item
    events = []
    with pytest.raises(grpc.aio.AioRpcError):
        async for event in client.write(inputs()):
            events.append(event)
    return events


def test_schema_rejection_has_explicit_admission_terminal():
    async def scenario():
        async with running() as (_, _, audio, client):
            events = await events_before_failure(client, audio_input(encoding='bad'))
            assert [e.type for e in events] == ['failed']
            status = events[-1].operation
            assert status.status == 'failed' and status.request_id == 'audio'
            assert status.error and dictionary(status.result)['failure_stage'] == 'admission'
            assert dictionary(status.result)['may_have_executed'] is False
            assert audio.accepted_bytes == 0
    asyncio.run(scenario())


def test_provider_failure_emits_terminal_after_cleanup():
    async def scenario():
        async with running() as (runtime, _, _, client):
            cleaned = []
            binding = runtime.io.bindings['speaker.audio']
            async def fail(targets, status):
                raise RuntimeError('injected provider failure')
            async def finish(status, cancellation):
                cleaned.append(status.request_id)
            binding.write, binding.finish = fail, finish
            events = await events_before_failure(client, audio_input())
            assert [e.type for e in events] == ['accepted', 'failed']
            assert events[-1].operation.status == 'failed'
            assert 'injected provider failure' in events[-1].operation.error
            assert cleaned == ['audio']
            assert not runtime.io.active_tasks and not runtime.io.claims
    asyncio.run(scenario())
