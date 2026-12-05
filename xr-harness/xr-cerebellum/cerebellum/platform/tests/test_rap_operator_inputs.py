"""RAP State.Read operator handle input: target selection and edge extraction."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

import grpc
import pytest
from google.protobuf.struct_pb2 import Struct

from cerebellum_robot.rap_protocol import rap_pb2 as pb
from rap_operator_inputs import (JOYSTICK_PROFILE, RapOperatorInputClient,
                                  choose_operator_input, operator_joystick_targets)


def _descriptor(*caps):
    return {"rap_capabilities": list(caps)}


def _cap(instance, source, profile=JOYSTICK_PROFILE):
    return {
        "instance_id": instance,
        "capability": "input",
        "definition": {
            "profile": profile,
            "kind": "state",
            "semantics": {"source": source},
        },
    }


def test_operator_joystick_targets_uses_semantics_source():
    descriptor = _descriptor(_cap("master_left_joystick", "left_joystick"),
                             _cap("master_right_joystick", "right_joystick"),
                             _cap("master_left", "state", profile="rap://state/arm/v1"))
    assert operator_joystick_targets(descriptor) == [
        {"instance_id": "master_left_joystick", "capability": "input", "source": "left_joystick"},
        {"instance_id": "master_right_joystick", "capability": "input", "source": "right_joystick"},
    ]


def test_choose_operator_input_prefers_master_and_rap_capability():
    master_desc = _descriptor(_cap("master_left_joystick", "left_joystick"),
                             _cap("master_right_joystick", "right_joystick"))
    state = {"system0": "executor", "master": {"system0": "master"}, "updated_at": 7}
    profiles = {"master": {"descriptor": master_desc},
                "executor": {"descriptor": {}}}
    key, mode, address, targets = choose_operator_input(
        state, profiles,
        lambda item: {"master": "master:50055", "executor": "executor:50055"}[item],
        lambda: ("executor", "executor:50055", 7))
    assert key[0] == "master"
    assert mode == "rap_state"
    assert address == "master:50055"
    assert {item["source"] for item in targets} == {"left_joystick", "right_joystick"}


def test_choose_operator_input_legacy_adapter_when_no_rap_input_advertised():
    state = {"system0": "master", "master": {"system0": "master"}, "updated_at": 8}
    profiles = {"master": {"descriptor": {"inputs": {"available": True}}}}
    key, mode, address, targets = choose_operator_input(
        state, profiles, lambda item: "master:50055",
        lambda: ("master", "master:50055", 8))
    assert mode == "adapter"
    assert address == "master:50055"
    assert targets == []


def test_mixed_descriptor_uses_shared_rap_input_instead_of_legacy_stream():
    descriptor = _descriptor(_cap("master_right_joystick", "right_joystick"))
    descriptor['inputs'] = {'available': True}
    key, mode, address, targets = choose_operator_input(
        {'system0': 'master', 'updated_at': 9}, {'master': {'descriptor': descriptor}},
        lambda _: 'master:50055', lambda: ('master', 'master:50055', 9))
    assert mode == 'rap_state'
    assert address == 'master:50055'
    assert targets == [{'instance_id': 'master_right_joystick', 'capability': 'input',
                        'source': 'right_joystick'}]


def _sample(instance, source, buttons, axes=None, stamp_ns=1_000_000_000):
    values = Struct()
    values.update({"buttons": buttons, "axes": axes or {"x": 0.0, "y": 0.0, "trigger": 0.0}})
    return pb.Sample(target=pb.TargetRef(instance_id=instance, capability="input"),
                     timestamp_unix_ns=stamp_ns, clock_id="test:unix",
                     frame_id=f"input-epoch:{stamp_ns}", timestamp_source="header",
                     values=values)


def test_rap_client_turns_state_frames_into_rising_edges():
    frames = [
        pb.DataFrame(sequence=1, samples=[
            _sample("master_right_joystick", "right_joystick",
                    {"joy_button": False, "sw1": False, "sw2": False, "sw3": False, "sw4": False}),
        ]),
        pb.DataFrame(sequence=2, samples=[
            _sample("master_right_joystick", "right_joystick",
                    {"joy_button": False, "sw1": False, "sw2": True, "sw3": False, "sw4": False},
                    stamp_ns=2_000_000_000),
        ]),
    ]

    def read(request, context):
        del request
        for frame in frames:
            yield frame
        context.set_code(grpc.StatusCode.CANCELLED)

    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("rap.v2.State", {
        "Read": grpc.unary_stream_rpc_method_handler(
            read, request_deserializer=pb.ReadRequest.FromString,
            response_serializer=pb.DataFrame.SerializeToString),
    }),))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    events, statuses, neutrals = [], [], []
    targets = [{"instance_id": "master_right_joystick", "capability": "input",
                "source": "right_joystick"}]
    client = RapOperatorInputClient(
        lambda: (("key", "127.0.0.1", 1), f"127.0.0.1:{port}", targets),
        lambda key, event: events.append((key, event)),
        lambda ready, error: statuses.append((ready, error)),
        lambda: neutrals.append(True),
        rate_hz=100, debounce_s=0.0)
    try:
        deadline = time.monotonic() + 3
        while not events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert events, "expected one edge from two frames"
        event = events[0][1]
        assert event["source"] == "right_joystick"
        assert event["rising"] == {"sw2"}
        assert event["timestamp_unix_ms"] == 2000
        assert event["timestamp_source"] == "header"
        assert event["observation_ref"] == {
            'connection': f'127.0.0.1:{port}', 'instance': 'master_right_joystick',
            'capability': 'input', 'frame_id': 'input-epoch:2000000000',
            'clock_id': 'test:unix', 'timestamp_unix_ns': 2000000000,
            'timestamp_source': 'header'}
        assert any(ready for ready, _ in statuses)
    finally:
        client.close()
        server.stop(0).wait()
