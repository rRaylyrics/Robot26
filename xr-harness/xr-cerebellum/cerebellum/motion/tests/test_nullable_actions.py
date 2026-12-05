"""Offline hold-target and wire compatibility regressions; no robot access."""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motion_pb2 as pb
from backend import MockBackend
from controller import ActionController, ControllerBusy, InvalidArgument, SafetyConfig
from server import _action_steps


class NullableActionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = dict(log_path=str(Path(self.tmp.name) / "commands.jsonl"),
                        replay_root=str(Path(self.tmp.name) / "replay"),
                        replay_autostart=False, control_dt_default_s=0.001,
                        control_dt_min_s=0.001, interpolation_default=1,
                        hold_duration_s=0.001, workspace_min=(-1.0, -1.0, -1.0),
                        workspace_max=(1.0, 1.0, 1.0))
        settings = {k: v for k, v in settings.items()
                    if k in SafetyConfig.__dataclass_fields__}
        self.backend = MockBackend(left_pose=(0.05, -0.04, 0.25, 0, 0, 0, 1),
                                   right_pose=(0.08, 0.03, 0.25, 0, 0, 0, 1),
                                   left_gripper=0.6, right_gripper=0.7)
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}):
            self.controller = ActionController(self.backend, SafetyConfig(**settings))
        self.addCleanup(self.controller.close)
        self.serial = 0

    def execute(self, rows, **options):
        self.serial += 1
        kwargs = dict(request_id=f"nullable-{self.serial}", instruction="hold test",
                      actions=rows, control_dt_s=0.001, interpolation=1,
                      interpolation_mode="linear", **options)
        return self.controller.execute_action_chunk(**kwargs)

    def input_steps(self):
        logs = [json.loads(line) for line in Path(self.controller.config.log_path).read_text().splitlines()]
        return [row for row in logs if row["event"] == "action_start"][-1]["input_steps"]

    def test_only_gripper_changes_and_other_targets_hold(self):
        row = [None] * 14
        row[6] = 0.3
        self.assertTrue(self.execute([row])["ok"])
        left, right = self.backend.arm_commands[-1]
        self.assertEqual(left, [0.05, -0.04, 0.25, 0, 0, 0, 1])
        self.assertEqual(right, [0.08, 0.03, 0.25, 0, 0, 0, 1])
        self.assertEqual(self.backend.gripper_commands[-1], (0.3, 0.7))

    def test_none_inherits_previous_row_not_chunk_initial_or_new_feedback(self):
        rows = [[None] * 14 for _ in range(4)]
        rows[0][0], rows[2][0] = 0.07, 0.08
        self.assertTrue(self.execute(rows)["ok"])
        self.assertEqual([row[0] for row in self.input_steps()], [0.07, 0.07, 0.08, 0.08])
        self.assertEqual(self.backend.arm_commands[-1][0][0], 0.08)

    def test_explicit_zero_is_a_target(self):
        row = [None] * 14
        row[0] = row[13] = 0.0
        self.assertTrue(self.execute([row])["ok"])
        self.assertEqual(self.backend.arm_commands[-1][0][0], 0.0)
        self.assertEqual(self.backend.gripper_commands[-1], (0.6, 0.0))

    def test_all_none_holds_the_execution_start_state(self):
        self.assertTrue(self.execute([[None] * 14])["ok"])
        self.assertEqual(self.backend.arm_commands[-1][0][:3], [0.05, -0.04, 0.25])
        self.assertEqual(self.backend.gripper_commands[-1], (0.6, 0.7))

    def test_new_chunk_uses_its_own_initial_state(self):
        self.assertTrue(self.execute([[None] * 14])["ok"])
        self.backend._left_pose[0] = 0.09
        self.assertTrue(self.execute([[None] * 14])["ok"])
        self.assertEqual(self.backend.arm_commands[-1][0][0], 0.09)

    def test_held_roll_is_not_canonicalized_to_another_gripper_orientation(self):
        quat = [math.sin(1.4), 0.0, 0.0, math.cos(1.4)]
        self.backend._left_pose[3:] = quat
        self.assertTrue(self.execute([[None] * 14])["ok"])
        actual = self.backend.arm_commands[-1][0][3:]
        self.assertAlmostEqual(abs(sum(a*b for a, b in zip(actual, quat))), 1.0)

    def test_invalid_partial_inputs_are_rejected_before_activation(self):
        for rows in ([], [[None] * 13], [[None] * 15],
                     [[float("nan")] + [None] * 13],
                     [[float("inf")] + [None] * 13],
                     [["bad"] + [None] * 13],
                     [[99.0] + [None] * 13]):
            with self.subTest(rows=rows):
                with self.assertRaises(InvalidArgument):
                    self.execute(rows)
                self.assertEqual(self.backend.arm_command_count, 0)
                self.assertFalse(self.backend.control_active)

    def test_busy_partial_request_does_not_read_state(self):
        with self.controller._action_lock, mock.patch.object(self.backend, "get_state") as state:
            with self.assertRaises(ControllerBusy):
                self.execute([[None] * 14])
            state.assert_not_called()

    def test_cancel_does_not_apply_requested_target(self):
        row = [None] * 14
        row[0] = 0.09
        result = self.execute([row], is_active=lambda: False)
        self.assertFalse(result["ok"])
        self.assertNotIn(0.09, [left[0] for left, _ in self.backend.arm_commands])

    def test_duplicate_request_does_not_execute_twice(self):
        self.assertTrue(self.execute([[None] * 14])["ok"])
        count = self.backend.command_count
        self.serial -= 1
        result = self.execute([[None] * 14])
        self.assertTrue(result["deduplicated"])
        self.assertEqual(self.backend.command_count, count)


class NullableWireTest(unittest.TestCase):
    def test_zero_and_hold_survive_binary_round_trip(self):
        request = pb.ExecuteActionChunkRequest(nullable_steps=[pb.NullableActionStep(values=[
            pb.ActionValue(value=0), pb.ActionValue(hold=True), pb.ActionValue(value=0.5)])])
        decoded = pb.ExecuteActionChunkRequest.FromString(request.SerializeToString())
        self.assertEqual(_action_steps(decoded), [[0.0, None, 0.5]])
        self.assertEqual(list(decoded.steps), [])

    def test_empty_or_false_hold_is_invalid(self):
        for cell in (pb.ActionValue(), pb.ActionValue(hold=False)):
            with self.subTest(cell=cell), self.assertRaises(InvalidArgument):
                _action_steps(pb.ExecuteActionChunkRequest(
                    nullable_steps=[pb.NullableActionStep(values=[cell])]))

    def test_mixed_legacy_and_nullable_payload_is_invalid(self):
        with self.assertRaises(InvalidArgument):
            _action_steps(pb.ExecuteActionChunkRequest(
                steps=[pb.ActionStep(values=[0] * 14)],
                nullable_steps=[pb.NullableActionStep(values=[pb.ActionValue(hold=True)] * 14)]))

    def test_old_reader_sees_empty_chunk_never_numeric_placeholders(self):
        descriptor = descriptor_pb2.FileDescriptorProto.FromString(pb.DESCRIPTOR.serialized_pb)
        request_type = next(m for m in descriptor.message_type if m.name == "ExecuteActionChunkRequest")
        index = next(i for i, f in enumerate(request_type.field) if f.name == "nullable_steps")
        self.assertEqual(request_type.field[index].number, 10)
        del request_type.field[index]
        pool = descriptor_pool.DescriptorPool()
        pool.Add(descriptor)
        old_type = message_factory.GetMessageClass(pool.FindMessageTypeByName(
            "cerebellum.motion.v1.ExecuteActionChunkRequest"))
        request = pb.ExecuteActionChunkRequest(nullable_steps=[pb.NullableActionStep(
            values=[pb.ActionValue(hold=True)] * 14)])
        old = old_type.FromString(request.SerializeToString())
        self.assertEqual(list(old.steps), [])
        # This is the same validation an old controller applies before control
        # activation. The request cannot degrade into a zero-valued action.
        controller = ActionController.__new__(ActionController)
        with self.assertRaisesRegex(InvalidArgument, "empty"):
            controller._normalize_actions([list(step.values) for step in old.steps])


if __name__ == "__main__":
    unittest.main()
