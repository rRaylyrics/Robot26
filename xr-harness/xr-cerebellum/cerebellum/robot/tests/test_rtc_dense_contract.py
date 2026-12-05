"""SDK-side dense RTC load evidence must match the emitted future window."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cerebellum_robot.rap_transport import RapTransport  # noqa: E402


def _evidence(**overrides):
    payload = {
        "admitted": True, "loaded": True, "sequence": 7,
        "origin_published_steps": 0, "prefix_steps": 36,
        "interpolation": 3, "load_published_steps": 34, "skip_steps": 34,
        "accepted_start": 35, "accepted_end": 73, "remaining_steps": 38,
    }
    payload.update(overrides)
    return payload


def test_dense_evidence_ends_at_one_plus_n_times_i_without_anchor_tick():
    evidence, error = RapTransport._dense_load_evidence(
        _evidence(), sequence=7, rows_total=24, interpolation=3,
        origin=0, prefix=36, first_chunk=False)
    assert error == ""
    assert evidence is not None
    assert (evidence["accepted_start"], evidence["accepted_end"],
            evidence["remaining_steps"]) == (35, 73, 38)


def test_old_extra_anchor_tick_end_is_rejected():
    evidence, error = RapTransport._dense_load_evidence(
        _evidence(accepted_end=74, remaining_steps=39),
        sequence=7, rows_total=24, interpolation=3,
        origin=0, prefix=36, first_chunk=False)
    assert evidence is None
    assert "control window" in error


def test_first_dense_chunk_must_load_at_origin_zero():
    evidence, error = RapTransport._dense_load_evidence(
        _evidence(load_published_steps=1, skip_steps=1, accepted_start=2,
                  accepted_end=73, remaining_steps=71),
        sequence=7, rows_total=24, interpolation=3,
        origin=0, prefix=36, first_chunk=True)
    assert evidence is None
    assert "origin zero" in error


def test_dense_negotiation_requires_both_execution_arms_only():
    from types import SimpleNamespace
    from cerebellum_robot.robot_rpc import RobotRpc
    from cerebellum_robot.rap_transport import struct
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    contract = {"dense_rtc": {"version": 1, "prefix_unit": "control_ticks"}}
    caps = [pb.CapabilityInstance(
        instance_id=name, capability="follow_trajectory",
        definition=pb.CapabilityDefinition(semantics=struct(
            contract if name.startswith("slave_") else {})))
        for name in ("master_left", "master_right", "slave_left", "slave_right")]
    robot = object.__new__(RobotRpc)
    robot.timeout_s = 1
    robot._stub = SimpleNamespace(describe=lambda timeout: pb.Description(capabilities=caps))
    assert robot.supports_continuous_rtc()
    caps[-1].definition.semantics.Clear()
    assert not robot.supports_continuous_rtc()


def test_canonical_execution_mapping_negotiates_dense_and_native_command_interval():
    from types import SimpleNamespace
    from cerebellum_robot.robot_rpc import RobotRpc
    from cerebellum_robot.rap_transport import struct
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    caps = [pb.CapabilityInstance(instance_id=name, capability='follow_trajectory',
        definition=pb.CapabilityDefinition(semantics=struct({'rtc_minimum_control_dt_s': dt, 'dense_rtc': {'version': 1,
            'prefix_unit': 'control_ticks'}}))) for name, dt in [('arm1', 1/30), ('arm2', 1/40)]]
    robot = object.__new__(RobotRpc); robot.timeout_s = 1
    robot._stub = SimpleNamespace(describe=lambda timeout: pb.Description(capabilities=caps),
        arm_targets=lambda: [pb.TargetRef(instance_id=name) for name in ('left', 'right')],
        _tx_target=lambda ref: pb.TargetRef(instance_id={'left': 'arm1', 'right': 'arm2'}[ref.instance_id]))
    assert robot.supports_continuous_rtc()
    assert robot.rtc_minimum_control_dt_s() == 1/30
    caps[-1].definition.semantics.Clear()
    assert not robot.supports_continuous_rtc()
