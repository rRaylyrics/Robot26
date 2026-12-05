"""Common dynamic Channel snapshot hook; no native/WHEP acceptance is claimed."""
import asyncio

import pytest

from rap.tests.support.mock import MockAdapter
from rap.io import CapabilityIO
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime


def _capability(capabilities, key):
    instance_id, capability = key.rsplit(".", 1)
    return next(c for c in capabilities
                if c.instance_id == instance_id and c.capability == capability)


def _add_channel(capabilities, key, channel):
    _capability(capabilities, key).channels.add().CopyFrom(channel)


def _runtime(*, provider=None, managed=(), static=()):
    adapter = MockAdapter()
    for key, channel in static:
        _add_channel(adapter.capabilities, key, channel)
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                      describe_channels=provider, describe_channels_managed=managed)
    runtime.io = CapabilityIO(runtime)
    return adapter, runtime


async def _describe(runtime, targets=()):
    return await runtime.io.describe(pb.DescribeRequest(targets=list(targets)))


def _by_key(description):
    return {f"{c.instance_id}.{c.capability}": c for c in description.capabilities}


def _channels(capability):
    return tuple((c.transport, c.endpoint, c.encoding, c.port) for c in capability.channels)


def test_without_hook_static_channels_are_unchanged():
    _, runtime = _runtime(static=[
        ("camera.rgb", pb.Channel(transport="http", endpoint="/static", encoding="png")),
    ])

    async def scenario():
        for _ in range(2):
            cap = _by_key(await _describe(runtime))["camera.rgb"]
            assert _channels(cap) == (("http", "/static", "png", 0),)
        # Describe only copies; stored declarations retain their static channels.
        assert _channels(runtime.capabilities["camera.rgb"]) == (("http", "/static", "png", 0),)
        assert _channels(runtime.io.capabilities["camera.rgb"]) == (("http", "/static", "png", 0),)

    asyncio.run(scenario())


def test_none_snapshot_preserves_static_channels_and_calls_once_per_describe():
    calls = []
    state = {"value": None}

    def provider():
        calls.append(1)
        return state["value"]

    _, runtime = _runtime(provider=provider, managed=("camera.rgb",), static=[
        ("camera.rgb", pb.Channel(transport="http", endpoint="/static")),
    ])

    async def scenario():
        for _ in range(2):
            cap = _by_key(await _describe(runtime))["camera.rgb"]
            assert _channels(cap) == (("http", "/static", "", 0),)
        assert len(calls) == 2

        state["value"] = {"camera.rgb": [pb.Channel(transport="whep", endpoint="/ready")]}
        assert _channels(_by_key(await _describe(runtime))["camera.rgb"]) == (
            ("whep", "/ready", "", 0),)
        # None explicitly selects the old/static snapshot again.
        state["value"] = None
        assert _channels(_by_key(await _describe(runtime))["camera.rgb"]) == (
            ("http", "/static", "", 0),)

    asyncio.run(scenario())


def test_ready_to_unready_changes_each_describe_without_response_mutation_leaks():
    channel = pb.Channel(transport="whep", endpoint="/camera/front/whep", encoding="h264")
    state = {"ready": True}

    def provider():
        return {"camera.rgb": [channel] if state["ready"] else []}

    _, runtime = _runtime(provider=provider, managed=("camera.rgb",), static=[
        ("camera.rgb", pb.Channel(transport="http", endpoint="/stale-static")),
        ("axis1.state", pb.Channel(transport="grpc", endpoint="/control")),
    ])

    async def scenario():
        first = _by_key(await _describe(runtime))
        assert _channels(first["camera.rgb"]) == (("whep", "/camera/front/whep", "h264", 0),)
        assert _channels(first["axis1.state"]) == (("grpc", "/control", "", 0),)

        # Mutating the response must not poison the next Describe.
        first["camera.rgb"].channels[0].endpoint = "/poisoned"

        state["ready"] = False
        unready = _by_key(await _describe(runtime))
        assert not unready["camera.rgb"].channels
        assert _channels(unready["axis1.state"]) == (("grpc", "/control", "", 0),)

        state["ready"] = True
        channel.endpoint = "/camera/front/v2/whep"
        ready = _by_key(await _describe(runtime))
        assert _channels(ready["camera.rgb"]) == (("whep", "/camera/front/v2/whep", "h264", 0),)
        # The adapter's static stale channel and the resolved store stay untouched.
        assert _channels(runtime.capabilities["camera.rgb"]) == (
            ("http", "/stale-static", "", 0),)
        assert _channels(runtime.io.capabilities["camera.rgb"]) == (
            ("http", "/stale-static", "", 0),)

    asyncio.run(scenario())


def test_empty_mapping_withdraws_managed_keys_without_error():
    _, runtime = _runtime(provider=lambda: {}, managed=("camera.rgb",), static=[
        ("camera.rgb", pb.Channel(transport="whep", endpoint="/stale-ready")),
        ("axis1.state", pb.Channel(transport="grpc", endpoint="/control")),
    ])

    async def scenario():
        description = await _describe(runtime)
        caps = _by_key(description)
        assert not caps["camera.rgb"].channels
        assert _channels(caps["axis1.state"]) == (("grpc", "/control", "", 0),)
        assert runtime.channel_snapshot_error == ""
        assert description.status.healthy and not description.status.control_error

    asyncio.run(scenario())


def test_target_filtered_describe_still_invokes_hook_once():
    calls = []

    def provider():
        calls.append(1)
        return {"camera.rgb": []}

    _, runtime = _runtime(provider=provider, managed=("camera.rgb",))

    async def scenario():
        await _describe(runtime)
        await _describe(runtime, targets=[pb.TargetRef(instance_id="axis1", capability="state")])
        assert len(calls) == 2

    asyncio.run(scenario())


def test_callback_failure_withdraws_managed_only_and_recovers():
    state = {"fail": False}

    def provider():
        if state["fail"]:
            raise RuntimeError("bridge health unavailable")
        return {"camera.rgb": [pb.Channel(transport="whep", endpoint="/ready")]}

    _, runtime = _runtime(provider=provider, managed=("camera.rgb",), static=[
        ("camera.rgb", pb.Channel(transport="whep", endpoint="/stale-ready")),
        ("axis1.state", pb.Channel(transport="grpc", endpoint="/control")),
    ])

    async def scenario():
        clean = await _describe(runtime)
        assert clean.status.healthy and not clean.status.control_error
        assert runtime.channel_snapshot_error == ""
        assert _channels(_by_key(clean)["camera.rgb"]) == (("whep", "/ready", "", 0),)

        state["fail"] = True
        failed = await _describe(runtime)
        caps = _by_key(failed)
        assert not caps["camera.rgb"].channels
        assert _channels(caps["axis1.state"]) == (("grpc", "/control", "", 0),)
        assert "dynamic channel snapshot failed" in runtime.channel_snapshot_error
        # A media cache failure changes neither whole-runtime health nor the
        # motion/control error channel.
        assert failed.status.healthy == clean.status.healthy
        assert failed.status.control_error == clean.status.control_error
        assert all(s.availability == "available" for s in failed.status.capabilities)
        assert {"camera.rgb", "axis1.state"} <= set(caps)

        state["fail"] = False
        ready = await _describe(runtime)
        assert runtime.channel_snapshot_error == ""
        assert _channels(_by_key(ready)["camera.rgb"]) == (("whep", "/ready", "", 0),)
        assert ready.status.healthy

        state["fail"] = True
        failed_again = await _describe(runtime)
        caps = _by_key(failed_again)
        assert not caps["camera.rgb"].channels
        assert _channels(caps["axis1.state"]) == (("grpc", "/control", "", 0),)

    asyncio.run(scenario())


def test_media_failure_preserves_an_existing_control_error():
    state = {"fail": False}

    def provider():
        if state["fail"]:
            raise RuntimeError("bridge health unavailable")
        return {"camera.rgb": []}

    _, runtime = _runtime(provider=provider, managed=("camera.rgb",), static=[
        ("camera.rgb", pb.Channel(transport="whep", endpoint="/stale-ready")),
        ("axis1.state", pb.Channel(transport="grpc", endpoint="/control")),
    ])
    runtime.control_error = "simulated controller offline"

    async def scenario():
        baseline = await _describe(runtime)
        assert not baseline.status.healthy
        assert baseline.status.control_error == "simulated controller offline"

        state["fail"] = True
        failed = await _describe(runtime)
        assert failed.status.healthy == baseline.status.healthy
        assert failed.status.control_error == baseline.status.control_error
        assert "dynamic channel snapshot failed" in runtime.channel_snapshot_error
        caps = _by_key(failed)
        assert not caps["camera.rgb"].channels
        assert _channels(caps["axis1.state"]) == (("grpc", "/control", "", 0),)

    asyncio.run(scenario())


@pytest.mark.parametrize("bad, reason", [
    ({"camera.rgb": [], "axis1.state": []}, "unmanaged key"),
    ({"camera.rgb": [], "missing.rgb_stream": []}, "unmanaged key"),
    ([], "mapping or None"),
    ({"camera.rgb": pb.Channel(transport="whep")}, "list of rap.v3.Channel"),
    ({"camera.rgb": [{"transport": "whep"}]}, "rap.v3.Channel"),
    ({"camera.rgb": [pb.Channel()]}, "transport is required"),
])
def test_invalid_snapshot_withdraws_managed_atomically(bad, reason):
    _, runtime = _runtime(provider=lambda: bad, managed=("camera.rgb",), static=[
        ("camera.rgb", pb.Channel(transport="whep", endpoint="/stale-ready")),
        ("axis1.state", pb.Channel(transport="grpc", endpoint="/control")),
    ])

    async def scenario():
        description = await _describe(runtime)
        caps = _by_key(description)
        assert not caps["camera.rgb"].channels
        assert _channels(caps["axis1.state"]) == (("grpc", "/control", "", 0),)
        assert reason in runtime.channel_snapshot_error
        # Invalid media data does not make the whole runtime unhealthy.
        assert description.status.healthy and not description.status.control_error

    asyncio.run(scenario())


def test_provider_and_managed_keys_are_validated_together():
    adapter = MockAdapter()

    def runtime(**options):
        return Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, **options)

    with pytest.raises(ValueError, match="describe_channels_managed"):
        runtime(describe_channels=lambda: None)
    with pytest.raises(ValueError, match="requires describe_channels"):
        runtime(describe_channels_managed=("camera.rgb",))
    with pytest.raises(TypeError, match="callable"):
        runtime(describe_channels=object(), describe_channels_managed=("camera.rgb",))
    unknown = runtime(describe_channels=lambda: None,
                      describe_channels_managed=("missing.rgb_stream",))
    with pytest.raises(ValueError, match="unknown dynamic channel capability"):
        CapabilityIO(unknown)
