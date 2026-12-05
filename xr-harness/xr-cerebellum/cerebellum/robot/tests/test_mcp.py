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

from cerebellum_robot import motion_pb2 as pb
from cerebellum_robot.audit import ToolAuditLogger
from cerebellum_robot.bridge import ArtifactStore, ToolsetBridge
from cerebellum_robot.config import McpConfig, load_config
from cerebellum_robot.robot_rpc import RobotRpc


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
  artifact_dir: /tmp/test-artifacts
  policy_dir: policies
services:
  sam3: gpu:60051
  object_pose: gpu:60052
  grasp: gpu:60053
  robocontrol: robot:60054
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
        self.assertEqual(config.transport, "streamable-http")
        self.assertEqual(config.http_host, "0.0.0.0")
        self.assertEqual(config.http_port, 8123)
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
                {"CEREBELLUM_ROBOT_SERVER_LOG_PATH": "/tmp/env-mcp.jsonl"},
                clear=True,
            ):
                config = load_config(path)
        self.assertEqual(config.log_path, Path("/tmp/env-mcp.jsonl"))


class ToolAuditLoggerTest(unittest.TestCase):
    def test_logs_start_and_vla_execution_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.jsonl"
            audit = ToolAuditLogger(path)

            @audit.tool("vla_infer_and_execute")
            def invoke(instruction: str, confirm_motion: bool = False):
                return {
                    "ok": True,
                    "executed": True,
                    "vla": {
                        "action_count": 12,
                        "request_id": "vla-1",
                        "roundtrip_ms": 42.0,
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
        # chunk 裁剪已整链移除：审计摘要不再有 alignment 段。
        self.assertNotIn("alignment", summary)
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

    def test_observation_tolerates_missing_depth(self):
        """深度是可选通道（2026-09-17）：载荷缺失/损坏不再抛异常打断观测链。

        上游 obs 的空深度以 protobuf bytes 缺省形式到达（b""）；旧实现在这里
        直接 raise，把 VLA 环每拍取图一起打断。现在如实标记 depth_missing。"""
        rgb_buffer = io.BytesIO()
        Image.new("RGB", (3, 2), (10, 20, 30)).save(rgb_buffer, "JPEG")
        cases = {
            "absent": {},
            "empty": {"depth": b""},
            "not-png": {"depth": b"compressed-depth-header"},
        }
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory))
            for label, extra in cases.items():
                observation = {
                    "timestamp_unix_ms": 123,
                    "rgb": {"camera_front": rgb_buffer.getvalue()},
                    "metadata": {},
                }
                observation.update(extra)
                with self.subTest(case=label):
                    result = store.save_observation(observation)
                    self.assertEqual(result["depth_path"], "")
                    self.assertTrue(result["depth_missing"])
                    self.assertTrue(result["depth_error"])
                    self.assertNotIn("depth", result["shapes"])
                    self.assertEqual(result["depth_dtype"], "")
                    self.assertTrue(
                        all(
                            Path(path).is_file()
                            for path in result["rgb_paths"].values()
                        )
                    )

    @staticmethod
    def _replay_sample(timestamp: int) -> dict:
        return {
            "timestamp_unix_ms": timestamp,
            "requested_timestamp_unix_ms": timestamp - 5,
            "requested_delta_ms": 5,
            "images": {
                camera: {
                    "data": b"\xff\xd8" + camera.encode() + b"\xff\xd9",
                    "format": "jpeg",
                    "frame_id": camera,
                    "timestamp_unix_ms": timestamp,
                }
                for camera in (
                    "camera_front",
                    "camera_left",
                    "camera_right",
                )
            },
            "state": {"timestamp_unix_ms": timestamp, "backend": "mock"},
        }

    def test_replay_frame_and_clip_are_materialized_as_mcp_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory))
            frame = store.save_replay_frame(self._replay_sample(1000))
            self.assertEqual(frame["requested_delta_ms"], 5)
            self.assertTrue(Path(frame["state_path"]).is_file())
            self.assertTrue(
                all(Path(path).is_file() for path in frame["image_paths"].values())
            )

            clip = store.save_replay_clip(
                iter(
                    [
                        self._replay_sample(1000),
                        self._replay_sample(1200),
                    ]
                ),
                transcode_mp4=False,
            )
            self.assertEqual(clip["sample_count"], 2)
            self.assertEqual(clip["actual_duration_s"], 0.2)
            self.assertTrue(Path(clip["manifest_path"]).is_file())
            self.assertTrue(
                all(
                    Path(detail["mjpeg_path"]).is_file()
                    for detail in clip["videos"].values()
                )
            )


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
        self.assertNotIn("mask", result)
        self.assertTrue(Path(result["mask_path"]).is_file())
        self.assertEqual(result["mask_shape"], [3, 4])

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
        result = self.bridge.robot_obs(with_depth=True)
        self.fake_client.robot.get_obs.assert_called_once_with(
            decode=False, rgb_only=False)
        self.assertTrue(Path(result["depth_path"]).is_file())

    def test_robot_obs_defaults_to_rgb_only(self):
        """默认口径（2026-09-17）：VLA 环不取深度——rgb_only=True 直达 motion。

        深度工具面改用 `with_depth=True` 显式取（见上一条），不依赖全局环境
        变量开关。"""
        rgb_buffer = io.BytesIO()
        Image.new("RGB", (2, 2), (10, 20, 30)).save(rgb_buffer, "JPEG")
        self.fake_client.robot.get_obs.return_value = {
            "timestamp_unix_ms": 123,
            "rgb": {"camera_front": rgb_buffer.getvalue()},
            "depth": b"",
            "metadata": {},
        }
        result = self.bridge.robot_obs()
        self.fake_client.robot.get_obs.assert_called_once_with(
            decode=False, rgb_only=True)
        self.assertEqual(result["depth_path"], "")
        self.assertTrue(result["depth_missing"])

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

    def test_camera_point_to_action_is_read_only(self):
        self.fake_client.robot.camera_point_to_action.return_value = {
            "ok": True,
            "arm": "right",
            "action_14d": [0.0] * 14,
        }
        result = self.bridge.camera_point_to_action(
            [0.1, 0.2, 0.3],
            "head",
            "right",
            "keep_current",
            [],
            [0.0, 0.0, 0.1],
            None,
        )
        self.assertFalse(result["executed"])
        self.fake_client.robot.camera_point_to_action.assert_called_once_with(
            [0.1, 0.2, 0.3],
            camera_frame="head",
            arm="right",
            orientation_mode="keep_current",
            orientation_rpy=[],
            approach_offset_xyz=[0.0, 0.0, 0.1],
            gripper_command=None,
        )
        self.fake_client.robot.lease.assert_not_called()

    def test_camera_grasp_planner_auto_selects_and_never_moves(self):
        state = {
            "left": {
                "end_pose": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
                "gripper": 3.9,
            },
            "right": {
                "end_pose": [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
                "gripper": 3.9,
            },
        }
        self.fake_client.robot.get_state.return_value = state

        def camera_plan(
            point,
            *,
            camera_frame,
            arm,
            orientation_mode,
            orientation_rpy=(),
            approach_offset_xyz=(),
            gripper_command=None,
        ):
            action = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.9,
                      0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 3.9]
            offset = 0 if arm == "left" else 7
            action[offset : offset + 3] = list(point)
            if orientation_mode == "explicit_rpy":
                action[offset + 3 : offset + 6] = list(orientation_rpy)
            if gripper_command is not None:
                action[offset + 6] = gripper_command
            return {
                "ok": True,
                "arm": arm,
                "action_14d": action,
                "target_tcp_pose": [*point, 0.0, 0.0, 0.0, 1.0],
                "target_flange_pose": [*point, 0.0, 0.0, 0.0, 1.0],
                "transform_neutral_from_camera": np.eye(4).reshape(-1).tolist(),
                "calibration_date": "2026-08-04",
                "robot_sn": "MOCK",
            }

        self.fake_client.robot.camera_point_to_action.side_effect = camera_plan
        result = self.bridge.camera_grasp_to_action_chunk(
            {
                "position": [0.2, 0.0, 0.3],
                "orientation": np.eye(3).tolist(),
                "width": 0.06,
                "score": 0.8,
            },
            "head",
            "auto",
            0.10,
            0.05,
            0,
            1,
            [],
            3.9,
            0.2,
            0.05,
            0.25,
        )
        self.assertFalse(result["executed"])
        self.assertTrue(result["planned"])
        self.assertEqual(result["selected_arm"], "left")
        self.assertEqual(
            [item["phase"] for item in result["target_actions"]],
            ["pregrasp", "grasp", "close", "retreat"],
        )
        self.assertGreaterEqual(result["action_count"], 4)
        self.assertAlmostEqual(result["actions"][-1][6], 0.2)
        self.assertTrue(result["feasibility"]["left"]["feasible"])
        self.assertTrue(result["feasibility"]["right"]["feasible"])
        self.fake_client.robot.lease.assert_not_called()
        self.fake_client.robot.execute_action_chunk.assert_not_called()

    def test_camera_grasp_planner_reports_unreachable_without_raising(self):
        self.fake_client.robot.get_state.return_value = {
            "left": {
                "end_pose": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
                "gripper": 3.9,
            },
            "right": {
                "end_pose": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
                "gripper": 3.9,
            },
        }
        self.fake_client.robot.camera_point_to_action.side_effect = ValueError(
            "outside workspace"
        )
        result = self.bridge.camera_grasp_to_action_chunk(
            {"position": [0.2, 0.0, 0.3], "orientation": np.eye(3).tolist()},
            "head",
            "auto",
            0.10,
            0.10,
            0,
            1,
            [],
            None,
            None,
            0.05,
            0.25,
        )
        self.assertFalse(result["planned"])
        self.assertIsNone(result["selected_arm"])
        self.assertEqual(result["action_count"], 0)
        self.assertFalse(result["feasibility"]["left"]["feasible"])
        self.assertFalse(result["feasibility"]["right"]["feasible"])
        self.fake_client.robot.lease.assert_not_called()

    def test_motion_defaults_to_preview_without_touching_robot(self):
        action = [0.0] * 14
        result = self.bridge.execute_action_chunk(
            [action], "test", 0.0, 0, "", False
        )
        self.assertFalse(result["executed"])
        self.assertTrue(result["requires_confirmation"])

    def test_confirmed_motion_calls_robot_rpc_directly(self):
        action = [0.0] * 14
        self.fake_client.robot.execute_action_chunk.return_value = {
            "ok": True,
            "executed_steps": 1,
        }
        result = self.bridge.execute_action_chunk(
            [action], "test", 0.1, 2, "", True
        )
        self.assertTrue(result["executed"])
        self.fake_client.robot.execute_action_chunk.assert_called_once()

    def test_vlm_query_is_synchronous_and_uses_config(self):
        with mock.patch(
            "cerebellum_robot.bridge.query_vlm",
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
        result = self.bridge.vla_infer_and_execute(
            "pick up cup",
            views,
            {"follow1_pos": [0.0] * 7, "follow2_pos": [0.0] * 7},
            30.0,
            90,
            True,
            64,
            0.0,
            0,
            "",
            False,
        )
        self.assertFalse(result["executed"])
        self.assertEqual(result["vla"]["action_count"], 1)
        self.fake_client.robot.infer_and_execute.assert_not_called()


class RobotRpcObsRequestTest(unittest.TestCase):
    """`RobotRpc.get_obs` 的深度口径（2026-09-17：默认 rgb_only）。

    VLA 线包只有 state/views/指令，`build_observation` 里 depth 出现 0 次，
    `motion_loop` 只取 rgb_paths——所以默认不再让 motion 走四路对齐（depth
    100ms 容差、缺失时回落 SDK 取图）并每拍落 depth PNG。
    `CEREBELLUM_ROBOT_OBS_DEPTH=1` 是一键回退。"""

    class _Stub:
        def __init__(self):
            self.requests = []

        def GetObs(self, request, timeout=None, metadata=None):
            self.requests.append(request)
            return pb.RobotObservation(timestamp_unix_ms=7, error="")

    def _client(self):
        client = RobotRpc("127.0.0.1:1", timeout_s=0.1)
        stub = self._Stub()
        client._stub = stub
        self.addCleanup(client.close)
        return client, stub

    def test_default_requests_rgb_only(self):
        client, stub = self._client()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_ROBOT_OBS_DEPTH", None)
            client.get_obs(decode=False)
        self.assertEqual(len(stub.requests), 1)
        self.assertTrue(stub.requests[0].rgb_only)

    def test_env_switch_and_explicit_override(self):
        client, stub = self._client()
        with mock.patch.dict(os.environ, {"CEREBELLUM_ROBOT_OBS_DEPTH": "1"}):
            client.get_obs()
        self.assertFalse(stub.requests[-1].rgb_only)
        client.get_obs(rgb_only=False)
        self.assertFalse(stub.requests[-1].rgb_only)
        client.get_obs(rgb_only=True)
        self.assertTrue(stub.requests[-1].rgb_only)


if __name__ == "__main__":
    unittest.main()
