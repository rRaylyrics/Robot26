from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import yaml
from PIL import Image

from robot_toolset_mcp.audit import ToolAuditLogger
from robot_toolset_mcp.bridge import ArtifactStore, ToolsetBridge
from robot_toolset_mcp.config import McpConfig, load_config
from robot_toolset_mcp.server import VlaTaskInstruction


class McpConfigTest(unittest.TestCase):
    def test_loads_service_addresses_and_mcp_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.yaml"
            path.write_text(
                """
mcp:
  transport: streamable-http
  host: 0.0.0.0
  port: 8123
  observation_timeout_s: 21
  artifact_dir: /tmp/test-artifacts
  policy_dir: policies
services:
  sam3: gpu:60051
  object_pose: gpu:60052
  grasp: gpu:60053
  robocontrol: robot:60054
  collision: gpu:60055
  vlm:
    base_url: http://vlm.test/v1
    api_key_env: TEST_VLM_KEY
    model: vision-model
    chat_template_kwargs:
      enable_thinking: false
  plan:
    base_url: http://plan.test:1144
    api_key_env: TEST_PLAN_KEY
    model: wallx-plan
    timeout_s: 77
    allowed_image_roots:
      - /tmp/plan-images
    max_concurrency: 1
    max_pending: 3
    log_input_images: true
    log_image_dir: /tmp/plan-query-inputs
  vla:
    websocket_uri: ws://vla.test:1146
""".strip()
            )
            with mock.patch.dict(
                os.environ,
                {
                    "TEST_VLM_KEY": "vlm-secret",
                    "TEST_PLAN_KEY": "plan-secret",
                },
                clear=True,
            ):
                config = load_config(path)

        self.assertEqual(config.sam3_address, "gpu:60051")
        self.assertEqual(config.pose_address, "gpu:60052")
        self.assertEqual(config.grasp_address, "gpu:60053")
        self.assertEqual(config.robot_address, "robot:60054")
        self.assertEqual(config.collision_address, "gpu:60055")
        self.assertEqual(config.transport, "streamable-http")
        self.assertEqual(config.http_host, "0.0.0.0")
        self.assertEqual(config.http_port, 8123)
        self.assertEqual(config.observation_timeout_s, 21.0)
        self.assertEqual(config.vlm_base_url, "http://vlm.test/v1")
        self.assertEqual(config.vlm_api_key, "vlm-secret")
        self.assertEqual(config.vlm_model, "vision-model")
        self.assertEqual(
            config.vlm_chat_template_kwargs,
            {"enable_thinking": False},
        )
        self.assertEqual(config.plan_base_url, "http://plan.test:1144")
        self.assertEqual(config.plan_api_key, "plan-secret")
        self.assertEqual(config.plan_model, "wallx-plan")
        self.assertEqual(config.plan_timeout_s, 77.0)
        self.assertEqual(
            config.plan_allowed_image_roots,
            (Path("/tmp/plan-images").resolve(),),
        )
        self.assertEqual(config.plan_max_pending, 3)
        self.assertTrue(config.plan_log_input_images)
        self.assertEqual(
            config.plan_log_image_dir,
            Path("/tmp/plan-query-inputs"),
        )
        self.assertEqual(config.vla_uri, "ws://vla.test:1146")
        self.assertEqual(
            config.log_path,
            Path("/tmp/test-artifacts/mcp_calls.jsonl"),
        )
        self.assertEqual(config.policy_dir, (path.parent / "policies").resolve())

    def test_environment_overrides_yaml_address(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.yaml"
            path.write_text("services:\n  grasp: yaml-host:50053\n")
            with mock.patch.dict(
                os.environ,
                {"GRASP_GRPC_ADDR": "env-host:15053"},
                clear=True,
            ):
                config = load_config(path)
        self.assertEqual(config.grasp_address, "env-host:15053")

    def test_log_path_environment_overrides_yaml(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.yaml"
            path.write_text(
                "mcp:\n  log_path: /tmp/yaml-mcp.jsonl\n",
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"ROBOT_TOOLSET_MCP_LOG_PATH": "/tmp/env-mcp.jsonl"},
                clear=True,
            ):
                config = load_config(path)
        self.assertEqual(config.log_path, Path("/tmp/env-mcp.jsonl"))


class ToolAuditLoggerTest(unittest.TestCase):
    def test_logs_structured_vla_instruction_as_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.jsonl"
            audit = ToolAuditLogger(path)

            @audit.tool("vla_infer")
            def invoke(instruction):
                return {"ok": True}

            invoke(
                VlaTaskInstruction(
                    task="Put the cup away.", subtask="Pick up the cup."
                )
            )
            record = json.loads(path.read_text().splitlines()[0])

        self.assertEqual(
            record["arguments"]["instruction"],
            {"task": "Put the cup away.", "subtask": "Pick up the cup."},
        )

    def test_logs_start_and_vla_execution_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.jsonl"
            audit = ToolAuditLogger(path)

            @audit.tool("run_vla")
            def invoke(instruction: str, confirm_motion: bool = False):
                return {
                    "ok": True,
                    "executed": True,
                    "vla": {
                        "action_count": 12,
                        "request_id": "vla-1",
                        "roundtrip_ms": 42.0,
                        "execution_alignment": {
                            "enabled": True,
                            "original_action_count": 12,
                            "start_index": 5,
                            "discarded_action_count": 5,
                            "remaining_action_count": 7,
                        },
                    },
                    "motion": {
                        "ok": True,
                        "requested_steps": 7,
                        "interpolated_steps": 21,
                        "executed_steps": 21,
                    },
                }

            invoke("pick up cup", confirm_motion=True)
            records = [
                json.loads(line) for line in path.read_text().splitlines()
            ]

        self.assertEqual(
            [record["event"] for record in records],
            ["tool_start", "tool_end"],
        )
        self.assertEqual(
            records[0]["arguments"]["instruction"], "pick up cup"
        )
        summary = records[1]["result"]
        self.assertEqual(summary["inferred_action_count"], 12)
        self.assertEqual(summary["alignment"]["discarded_action_count"], 5)
        self.assertEqual(summary["alignment"]["remaining_action_count"], 7)
        self.assertEqual(summary["motion"]["executed_steps"], 21)

    def test_logs_tool_error_and_redacts_sensitive_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.jsonl"
            audit = ToolAuditLogger(path)

            @audit.tool("failure")
            def fail(api_token: str):
                raise RuntimeError("expected")

            with self.assertRaisesRegex(RuntimeError, "expected"):
                fail("do-not-log")
            records = [
                json.loads(line) for line in path.read_text().splitlines()
            ]

        self.assertEqual(
            records[0]["arguments"]["api_token"], "<redacted>"
        )
        self.assertEqual(records[1]["event"], "tool_error")
        self.assertEqual(records[1]["error_type"], "RuntimeError")

    def test_plan_audit_omits_task_prediction_and_image_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.jsonl"
            audit = ToolAuditLogger(path)

            @audit.tool("plan")
            def invoke(task: str, observations: list[dict], previous_subtask: str = ""):
                return {
                    "ok": True,
                    "prediction": "private prediction",
                    "time_nodes": 1,
                    "frame_indices": [100],
                }

            invoke(
                "private robot task",
                [{"frame_index": 100, "face_image": "/private/frame.jpg"}],
            )
            records = [json.loads(line) for line in path.read_text().splitlines()]

        serialized = json.dumps(records)
        self.assertNotIn("private robot task", serialized)
        self.assertNotIn("/private/frame.jpg", serialized)
        self.assertNotIn("private prediction", serialized)
        self.assertEqual(records[0]["arguments"]["task_length"], 18)

    def test_plan_audit_attaches_input_images_when_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "mcp.jsonl"
            image = root / "input.jpg"
            image.write_bytes(b"jpeg-input")
            audit = ToolAuditLogger(
                path,
                plan_image_dir=root / "plan_query_inputs",
                plan_allowed_image_roots=(root,),
            )

            @audit.tool("plan")
            def invoke(task: str, observations: list[dict]):
                return {"ok": True, "prediction": "private prediction"}

            class Observation:
                def model_dump(self):
                    return {"frame_index": 8, "face_image": str(image)}

            invoke(
                "private robot task",
                [Observation()],
            )
            records = [json.loads(line) for line in path.read_text().splitlines()]

            attachments = records[0]["arguments"]["input_images"]
            self.assertEqual(len(attachments), 1)
            self.assertEqual(records[0]["arguments"]["frame_indices"], [8])
            self.assertEqual(records[0]["arguments"]["view_counts"]["face"], 1)
            self.assertEqual(attachments[0]["source_path"], str(image))
            copied = Path(attachments[0]["attachment_path"])
            self.assertEqual(copied.read_bytes(), b"jpeg-input")
            self.assertEqual(attachments[0]["size_bytes"], 10)
            self.assertEqual(len(attachments[0]["sha256"]), 64)
            serialized = json.dumps(records)
            self.assertNotIn("private robot task", serialized)
            self.assertNotIn("private prediction", serialized)

    def test_plan_image_backfill_appends_correlated_event(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "input.jpg"
            image.write_bytes(b"historical-image")
            path = root / "mcp.jsonl"
            audit = ToolAuditLogger(
                path,
                plan_image_dir=root / "plan_query_inputs",
                plan_allowed_image_roots=(root,),
            )
            attachments = audit.log_plan_image_backfill(
                "existing-call-id",
                [{"frame_index": 0, "face_image": str(image)}],
            )
            record = json.loads(path.read_text().strip())

            self.assertEqual(len(attachments), 1)
            self.assertEqual(record["event"], "plan_input_images_backfill")
            self.assertEqual(record["call_id"], "existing-call-id")
            self.assertEqual(
                Path(record["input_images"][0]["attachment_path"]).read_bytes(),
                b"historical-image",
            )


class ArtifactStoreTest(unittest.TestCase):
    def test_mask_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory))
            original = np.array([[False, True], [True, False]])
            metadata = store.save_mask(original, "mask")
            restored = store.read_mask(metadata["mask_path"])
        np.testing.assert_array_equal(restored, original)
        self.assertEqual(metadata["mask_shape"], [2, 2])
        self.assertEqual(metadata["mask_pixels"], 2)

    def test_observation_writes_rgb_and_depth_artifacts(self):
        rgb_buffer = io.BytesIO()
        Image.new("RGB", (3, 2), (10, 20, 30)).save(rgb_buffer, "JPEG")
        depth_buffer = io.BytesIO()
        Image.fromarray(np.full((2, 3), 1000, dtype=np.uint16)).save(
            depth_buffer, "PNG"
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory))
            result = store.save_observation(
                {
                    "timestamp_unix_ms": 123,
                    "rgb": {
                        "camera_front": rgb_buffer.getvalue(),
                        "camera_left": rgb_buffer.getvalue(),
                        "camera_right": rgb_buffer.getvalue(),
                    },
                    "depth": b"compressed-depth-header" + depth_buffer.getvalue(),
                    "metadata": {},
                }
            )
            self.assertTrue(Path(result["depth_path"]).is_file())
            self.assertTrue(
                all(Path(path).is_file() for path in result["rgb_paths"].values())
            )
            self.assertEqual(result["shapes"]["depth"], [2, 3])
            self.assertEqual(result["depth_dtype"], "uint16")




class ToolsetBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.bridge = ToolsetBridge(
            McpConfig(
                "sam:1",
                "pose:2",
                "grasp:3",
                "robot:4",
                vlm_base_url="http://vlm.test/v1",
                vlm_api_key="secret",
                vlm_model="vision-model",
                vla_uri="ws://vla.test:1146",
                artifact_dir=Path(self.tempdir.name),
            )
        )
        self.addCleanup(self.bridge.close)
        self.fake_client = mock.MagicMock()
        self.bridge._client = self.fake_client

    def test_segment_replaces_numpy_mask_with_artifact(self):
        image = Path(self.tempdir.name) / "rgb.jpg"
        image.write_bytes(b"image")
        self.fake_client.sam3.segment_object.return_value = {
            "found": True,
            "score": 0.9,
            "box": [1, 2, 3, 4],
            "mask": np.ones((3, 4), dtype=bool),
        }
        result = self.bridge.sam3_segment(str(image), "cup", 0.5)
        self.assertTrue(result["found"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(result["instances"]), 1)
        instance = result["instances"][0]
        self.assertNotIn("mask", instance)
        self.assertTrue(Path(instance["mask_path"]).is_file())
        self.assertEqual(instance["mask_shape"], [3, 4])

    def test_segment_all_returns_uniform_instances(self):
        image = Path(self.tempdir.name) / "rgb.jpg"
        image.write_bytes(b"image")
        self.fake_client.sam3.detect_object_all.return_value = [
            {
                "score": 0.9,
                "box": [1, 2, 3, 4],
                "mask": np.ones((3, 4), dtype=bool),
            },
            {
                "score": 0.8,
                "box": [5, 6, 7, 8],
                "mask": np.ones((2, 2), dtype=bool),
            },
        ]

        result = self.bridge.sam3_segment(str(image), "cup", 0.5, True)

        self.assertTrue(result["found"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(result["instances"]), 2)
        self.fake_client.sam3.detect_object_all.assert_called_once()

    def test_collision_check_without_states_uses_live_dual_arm_state(self):
        self.fake_client.robot.get_state.return_value = {
            "left": {"joints_pos": [0.1] * 6},
            "right": {"joints_pos": [0.2] * 6},
        }
        self.fake_client.collision.check_state.return_value = {
            "valid": True,
            "contacts": [],
        }

        result = self.bridge.collision_check()

        self.fake_client.collision.check_state.assert_called_once_with(
            [0.1] * 6,
            [0.2] * 6,
            left_gripper=None,
            right_gripper=None,
            group_name="both_arms",
            visualize=False,
        )
        self.assertEqual(result["source"], "current_robot_state")

    def test_collision_check_one_state_infers_arm_group(self):
        self.fake_client.collision.check_state.return_value = {"valid": True}

        result = self.bridge.collision_check([{"left_arm": [0.0] * 6}])

        self.fake_client.collision.check_state.assert_called_once_with(
            [0.0] * 6,
            None,
            left_gripper=None,
            right_gripper=None,
            group_name="left_arm",
            visualize=False,
        )
        self.assertEqual(result["source"], "explicit_state")

    def test_collision_check_multiple_states_routes_to_trajectory(self):
        states = [
            {"left_arm": [0.0] * 6, "right_arm": [0.0] * 6},
            {"left_arm": [0.1] * 6, "right_arm": [-0.1] * 6},
        ]
        self.fake_client.collision.check_trajectory.return_value = {
            "valid": True,
            "points_checked": 2,
        }

        result = self.bridge.collision_check(states, visualize=True)

        self.fake_client.collision.check_trajectory.assert_called_once_with(
            states,
            group_name="both_arms",
            check_all=False,
            visualize=True,
        )
        self.assertEqual(result["source"], "trajectory")
        self.assertTrue(result["visualization_requested"])

    def test_object_pose_dispatches_prompt_mask_and_mesh(self):
        defaults = (
            "depth.png",
            {"fx": 1.0},
            "image.jpg",
            "cup",
            "",
            "",
            "",
            "head",
            "foundationpose",
            0.5,
            0.05,
            10.0,
            20,
        )
        with mock.patch.object(
            self.bridge, "locate_object", return_value={"found": True}
        ) as locate:
            result = self.bridge.object_pose(*defaults)
        self.assertEqual(result["pose_kind"], "position_3d")
        self.assertEqual(result["source"], "sam3_prompt")
        locate.assert_called_once()

        mask_values = list(defaults)
        mask_values[4] = "mask.png"
        with mock.patch.object(
            self.bridge, "locate_from_mask", return_value={"found": True}
        ) as locate_mask:
            result = self.bridge.object_pose(*mask_values)
        self.assertEqual(result["pose_kind"], "position_3d")
        self.assertEqual(result["source"], "mask")
        locate_mask.assert_called_once()

        mesh_values = list(defaults)
        mesh_values[5] = "mesh.obj"
        with mock.patch.object(
            self.bridge, "estimate_object_pose", return_value={"score": 0.9}
        ) as estimate:
            result = self.bridge.object_pose(*mesh_values)
        self.assertEqual(result["pose_kind"], "6d")
        estimate.assert_called_once()

        mesh_values[4] = "mask.png"
        with self.assertRaisesRegex(ValueError, "mask_path"):
            self.bridge.object_pose(*mesh_values)

    def test_robot_obs_is_read_only_and_saves_artifacts(self):
        rgb_buffer = io.BytesIO()
        Image.new("RGB", (2, 2), (10, 20, 30)).save(rgb_buffer, "JPEG")
        depth_buffer = io.BytesIO()
        Image.fromarray(np.full((2, 2), 800, dtype=np.uint16)).save(
            depth_buffer, "PNG"
        )
        self.fake_client.robot.get_obs.return_value = {
            "timestamp_unix_ms": 123,
            "rgb": {
                "camera_front": rgb_buffer.getvalue(),
                "camera_left": rgb_buffer.getvalue(),
                "camera_right": rgb_buffer.getvalue(),
            },
            "depth": b"header" + depth_buffer.getvalue(),
            "metadata": {},
        }
        result = self.bridge.robot_obs()
        self.fake_client.robot.get_obs.assert_called_once_with(decode=False, rgb_only=False)
        self.assertTrue(Path(result["depth_path"]).is_file())

    def test_record_tools_forward_to_robot_rpc(self):
        self.fake_client.robot.get_record_status.return_value = {
            "status": 1,
            "status_name": "IDLE",
        }
        self.assertEqual(
            self.bridge.record_status()["status_name"],
            "IDLE",
        )

        self.fake_client.robot.start_record.return_value = {
            "ok": True,
            "recording_token": "record-token",
            "status": {"status_name": "RECORDING"},
        }
        started = self.bridge.record_start(
            "mcp_bag",
            "mcp_topic",
            "pick up cup",
            "correlation",
            "collection",
            "task",
            "data",
            12.0,
            5.0,
        )
        self.assertEqual(started["recording_token"], "record-token")
        self.fake_client.robot.start_record.assert_called_once_with(
            "mcp_bag",
            "mcp_topic",
            instruction="pick up cup",
            correlation_id="correlation",
            collection_id="collection",
            task_id="task",
            data_id="data",
            wait_for_idle_timeout_s=12.0,
            wait_for_recording_timeout_s=5.0,
        )

        self.fake_client.robot.stop_record.return_value = {
            "ok": True,
            "recording_token": "record-token",
            "status": {"status_name": "IDLE"},
        }
        stopped = self.bridge.record_stop("record-token", 30.0)
        self.assertTrue(stopped["ok"])
        self.fake_client.robot.stop_record.assert_called_once_with(
            "record-token",
            wait_for_idle_timeout_s=30.0,
        )





    def test_motion_defaults_to_preview_without_touching_robot(self):
        action = [0.0] * 14
        result = self.bridge.execute_action(action, "test", False)
        self.assertFalse(result["executed"])
        self.assertTrue(result["requires_confirmation"])
        self.assertEqual(result["input_type"], "single")
        self.assertEqual(result["interpolation_start"], "current_robot_state")

    def test_confirmed_motion_calls_robot_rpc_directly(self):
        action = [0.0] * 14
        self.fake_client.robot.execute_action_chunk.return_value = {
            "ok": True,
            "executed_steps": 1,
        }
        result = self.bridge.execute_action([action, action], "test", True)
        self.assertTrue(result["executed"])
        self.assertEqual(result["input_type"], "chunk")
        self.fake_client.robot.execute_action_chunk.assert_called_once_with(
            [action, action],
            instruction="test",
            control_dt_s=0.0,
            interpolation=0,
            interpolation_mode="pchip",
        )

    def test_vlm_query_is_synchronous_and_uses_config(self):
        with mock.patch(
            "robot_toolset_mcp.bridge.query_vlm",
            return_value="the cup is red",
        ) as query:
            result = self.bridge.vlm_query(
                "describe",
                [],
                "",
                256,
                0.0,
                30.0,
            )
        self.assertEqual(result["response"], "the cup is red")
        query.assert_called_once_with(
            model="vision-model",
            prompt="describe",
            images=[],
            base_url="http://vlm.test/v1",
            api_key="secret",
            max_tokens=256,
            temperature=0.0,
            timeout_s=30.0,
            chat_template_kwargs={},
        )

    def test_vla_infer_and_execute_defaults_to_inference_only(self):
        views = {}
        for name in ("camera_front", "camera_left", "camera_right"):
            path = Path(self.tempdir.name) / f"{name}.jpg"
            path.write_bytes(b"jpeg")
            views[name] = str(path)
        self.fake_client.robot.send_vla_request.return_value = {
            "ok": True,
            "action_count": 1,
            "actions": [[0.0] * 14],
        }
        resolved_views = {
            name: str(Path(path).resolve()) for name, path in views.items()
        }
        result = self.bridge.vla_infer_and_execute(
            "pick up cup",
            views,
            False,
        )
        self.assertFalse(result["executed"])
        self.assertEqual(result["vla"]["action_count"], 1)
        self.fake_client.robot.send_vla_request.assert_called_once_with(
            "pick up cup",
            views=resolved_views,
            state=None,
            vla_uri="ws://vla.test:1146",
            timeout_s=180.0,
            image_quality=90,
            skip_first_step=False,
            max_action_steps=None,
        )
        self.fake_client.robot.infer_and_execute.assert_not_called()

    def test_vla_infer_and_execute_uses_fixed_execution_settings(self):
        views = {}
        for name in ("camera_front", "camera_left", "camera_right"):
            path = Path(self.tempdir.name) / f"{name}.jpg"
            path.write_bytes(b"jpeg")
            views[name] = str(path)
        self.fake_client.robot.infer_and_execute.return_value = {"ok": True}
        resolved_views = {
            name: str(Path(path).resolve()) for name, path in views.items()
        }

        result = self.bridge.vla_infer_and_execute(
            "pick up cup",
            views,
            True,
        )

        self.assertTrue(result["executed"])
        self.fake_client.robot.infer_and_execute.assert_called_once_with(
            "pick up cup",
            views=resolved_views,
            state=None,
            vla_uri="ws://vla.test:1146",
            vla_timeout_s=180.0,
            image_quality=90,
            skip_first_step=False,
            max_action_steps=None,
            align_to_current_pose=False,
            alignment_arms=("left", "right"),
            control_dt_s=0.0,
            interpolation=0,
            interpolation_mode="pchip",
            desktop_compat=False,
            record=False,
        )

    def test_run_vla_refreshes_observation_between_rounds(self):
        first_views = {"camera_front": "front-1.jpg"}
        second_views = {"camera_front": "front-2.jpg"}
        with mock.patch.object(
            self.bridge,
            "vla_infer_and_execute",
            side_effect=[
                {"executed": True, "vla": {"action_count": 2}},
                {"executed": True, "vla": {"action_count": 3}},
            ],
        ) as execute, mock.patch.object(
            self.bridge,
            "robot_obs",
            side_effect=[
                {"timestamp_unix_ms": 1233, "rgb_paths": first_views},
                {"timestamp_unix_ms": 1234, "rgb_paths": second_views},
            ],
        ) as observe:
            result = self.bridge.run_vla(
                "put objects away", "pick up cup", True, 2
            )

        self.assertEqual(result["requested_rounds"], 2)
        self.assertEqual(result["completed_rounds"], 2)
        self.assertEqual(len(result["round_summaries"]), 2)
        self.assertEqual(
            execute.call_args_list,
            [
                mock.call(
                    {"task": "put objects away", "subtask": "pick up cup"},
                    first_views,
                    True,
                ),
                mock.call(
                    {"task": "put objects away", "subtask": "pick up cup"},
                    second_views,
                    True,
                ),
            ],
        )
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(result["infer_mode"], "flow")

    def test_run_vla_rejects_non_positive_rounds(self):
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.bridge.run_vla("pick up cup", "", False, 0)


if __name__ == "__main__":
    unittest.main()
