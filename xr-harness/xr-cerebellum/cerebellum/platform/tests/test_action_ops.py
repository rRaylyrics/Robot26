"""HTTP contract tests for the atomic action primitives.

``POST /api/v1/action/infer`` 只推理、绝不执行；``POST /api/v1/action/execute``
执行外部给定的 chunks 且 ``confirm=true`` 是硬门槛。这两条语义是本域存在的
理由，因此测试直接钉在真实 Handler 上（不 spawn motion_loop、不连机械臂）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

try:  # grpc is only present in the full robot image
    import server  # noqa: E402
    from client.http_api import create_server
except ImportError:  # pragma: no cover - minimal CI images
    server = None

import action_chunks  # noqa: E402
import domains.action_ops as action_ops  # noqa: E402

BACKEND = {
    "id": "fake",
    "uri": "ws://127.0.0.1:9",
    "transport": "harrix-msgpack",
    "image_passing_mode": "base64",
    "model_control_hz": 16,
    "interpolation": 10,
}

OBS = {
    "observation_id": "obs-1",
    "captured_at_unix_ms": 1_000,
    "images": [
        {"stream_id": "camera_front", "media_type": "image/jpeg",
         "base64": "AAECAw==", "byte_length": 4, "frame_id": "f-front",
         "timestamp_unix_ms": 1_000},
        {"stream_id": "camera_left", "media_type": "image/jpeg",
         "base64": "BAUGBw==", "byte_length": 4, "frame_id": "f-left",
         "timestamp_unix_ms": 1_001},
        {"stream_id": "camera_right", "media_type": "image/jpeg",
         "base64": "CAkKCw==", "byte_length": 4, "frame_id": "f-right",
         "timestamp_unix_ms": 1_002},
    ],
    "error": None,
    "cache": {"source": "stream_cache", "sequence": 3, "age_ms": 12.5,
              "stale": False},
}

ROBOT_STATE = {
    "timestamp_unix_ms": 2_000,
    "backend": "rap",
    "busy": False,
    "left": {"end_pose": [0.1, 0.2, 0.3, 1, 0, 0, 0], "gripper": 0.5},
    "right": {"end_pose": [0.4, 0.5, 0.6, 1, 0, 0, 0], "gripper": 0.5},
    "last_stop_reason": "",
    "error": "",
}


def _row(value=0.0):
    return [value] * action_chunks.ACTION_DIMENSIONS


class _FakeRpc:
    """Records what the platform asked of the robot side."""

    instances = []

    def __init__(self, address=None, **kwargs):
        self.address = address
        self.kwargs = kwargs
        self.infer_calls = []
        self.execute_calls = []
        self.closed = False
        self.infer_result = {
            "ok": True,
            "request_id": "req-1",
            "task": None,
            "instruction": "pick",
            "prompt_variant": "instruction_only",
            "use_rtc": False,
            "transport": "harrix-msgpack",
            "uri": BACKEND["uri"],
            "roundtrip_ms": 40.0,
            "action_count": 2,
            "actions": [_row(0.1), _row(0.2)],
            "state": {"follow1_pos": [0, 0, 0, 0, 0, 0, 0],
                      "follow2_pos": [0, 0, 0, 0, 0, 0, 0]},
            "views": {
                "camera_front": {"source": "camera_front",
                                 "encoded_bytes": 4, "sha256": "a" * 64},
                "camera_left": {"source": "camera_left",
                                "encoded_bytes": 4, "sha256": "b" * 64},
                "camera_right": {"source": "camera_right",
                                 "encoded_bytes": 4, "sha256": "c" * 64},
            },
            "metadata": {},
            "server_timing": {"infer_ms": 30.0},
        }
        self.execute_result = {
            "ok": True, "request_id": "req-2", "action_id": "a-1",
            "requested_steps": 2, "executed_steps": 2, "stop_reason": "",
            "error": "", "preempted": False,
        }
        _FakeRpc.instances.append(self)

    def send_vla_request(self, instruction, **kwargs):
        self.infer_calls.append({"instruction": instruction, **kwargs})
        return self.infer_result

    def execute_action_chunk(self, actions, **kwargs):
        self.execute_calls.append({"actions": actions, **kwargs})
        return self.execute_result

    def close(self):
        self.closed = True


class VLAInferenceError(Exception):
    """Stand-in for robot_rpc.VLAInferenceError."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result or {}


class MotionFailed(Exception):
    """Stand-in for robot_rpc.MotionFailed."""

    def __init__(self, result):
        super().__init__(result.get("error") or "motion failed")
        self.result = result


@unittest.skipIf(server is None, "platform runtime dependencies are not installed")
class ActionApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="action-ops-")
        cls._patch = mock.patch.object(
            action_chunks, "CHUNKS_ROOT", f"{cls._tmp.name}/chunks")
        cls._patch.start()
        cls.httpd = create_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls._patch.stop()
        cls._tmp.cleanup()

    def setUp(self):
        _FakeRpc.instances.clear()
        journal_path = f"{self._tmp.name}/action_journal-{id(self)}.jsonl"
        ledger_path = f"{self._tmp.name}/action_idempotency-{id(self)}.sqlite3"
        self._patches = [
            mock.patch.object(action_ops, "_journal_path",
                              lambda: journal_path),
            mock.patch.object(action_ops, "_execution_db_path",
                              lambda: ledger_path),
            mock.patch.object(action_ops, "_open_rpc", _FakeRpc),
            mock.patch.object(action_ops, "_robot_symbols",
                              lambda: (sys.modules[__name__], None)),
            mock.patch.object(server, "_obs_payload",
                              lambda **kwargs: dict(OBS)),
            mock.patch.object(server, "_state_payload",
                              lambda: {"ok": True, "robot": dict(ROBOT_STATE)}),
            mock.patch.object(action_ops, "_action_backend_payload",
                              lambda requested=None, **kwargs: ("fake", dict(BACKEND))),
            mock.patch.object(action_ops, "_resolved_profile", lambda option: {
                "views": [{"key": "camera_front", "source": "camera_front"},
                          {"key": "camera_left", "source": "camera_left"},
                          {"key": "camera_right", "source": "camera_right"}],
                "task_first_frame": {"enabled": False},
            }),
            mock.patch.object(server, "_vla_execution_timing",
                              lambda option, system0_id: (16.0, 10, 10)),
            mock.patch.object(server, "_control_guarded",
                              lambda domains, **kwargs: _nullcontext()),
            mock.patch.object(server, "_sentinel_file",
                              lambda kind, task_id: ""),
            mock.patch.object(server, "_snapshot",
                              lambda: {"active_task_id": None}),
            mock.patch.object(server, "SYSTEM0_REGISTRY",
                              type("R", (), {"connections": {}})()),
            mock.patch.object(server, "_system0_action_interpolation",
                              lambda system0_id, requested: requested),
            mock.patch.object(server.Handler, "log_message",
                              lambda self, fmt, *args: None),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    # -- helpers -------------------------------------------------------
    def _post(self, path, body):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def _get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def _execute_calls(self):
        return [call for rpc in _FakeRpc.instances
                for call in rpc.execute_calls]

    # -- infer ---------------------------------------------------------
    def test_infer_returns_full_inputs_and_outputs_without_executing(self):
        code, body = self._post("/api/v1/action/infer",
                                {"instruction": "pick the banana",
                                 "return_images": "inline"})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["action_id"].startswith("act-"))
        self.assertEqual(body["outputs"]["action_count"], 2)
        self.assertEqual(body["outputs"]["layout"], action_chunks.ACTION_LAYOUT)
        self.assertEqual(body["outputs"]["actions_sha256"],
                         action_chunks.chunks_sha256(body["outputs"]["actions"]))
        self.assertTrue(body["execution"]["requires_confirm"])

        front = body["inputs"]["views"]["camera_front"]
        self.assertEqual(front["frame_id"], "f-front")
        # t_frame 必须来自帧本身，不能用读取时刻冒充。
        self.assertEqual(front["t_frame_unix_ms"], 1_000)
        self.assertNotEqual(front["read_unix_ms"], 1_000)
        self.assertEqual(front["inline_base64"], "AAECAw==")
        self.assertEqual(body["inputs"]["state"]["source"], "rap.GetState")
        self.assertEqual(body["inputs"]["state"]["t_state_unix_ms"], 2_000)

        rpc = _FakeRpc.instances[-1]
        self.assertEqual(rpc.execute_calls, [])
        self.assertEqual(set(rpc.infer_calls[0]["views"]),
                         {"camera_front", "camera_left", "camera_right"})
        self.assertTrue(rpc.closed)

        # 记录可回读
        code, record = self._get(f"/api/v1/action/{body['action_id']}")
        self.assertEqual(code, 200, record)
        self.assertEqual(record["outputs"]["actions"], body["outputs"]["actions"])

    def test_direct_request_stays_synchronous_for_rtc_capable_connection(self):
        with mock.patch.dict(BACKEND, {"rtc": True}):
            code, body = self._post("/api/v1/action/infer", {"instruction": "pick"})
        self.assertEqual(code, 200, body)
        self.assertFalse(_FakeRpc.instances[-1].infer_calls[0]["use_rtc"])

    def test_serial_round_keeps_full_prediction_and_executes_sync_window(self):
        rows = [_row(i) for i in range(32)]
        record = {"action_id": "from-inference", "backend": {"transport": "wallx-public-v2"},
                  "outputs": {"actions": rows, "prediction": {"execution_binding": {"serial_track": True}}}}
        with mock.patch.object(action_ops, "_action_infer_direct", return_value=(record, 200)), \
                mock.patch.object(action_ops, "_action_execute_direct", return_value=({"ok": True}, 200)) as execute:
            results, _ = action_ops._run_rounds_loop({}, rounds=1, execute=True, collect={"chunks"},
                                                     backend_id="wall-x", option={})
        self.assertEqual(results[0]["outputs"]["actions"], rows)
        self.assertEqual(execute.call_args.args[0]["chunks"], rows[:6])

    def test_infer_requires_instruction_or_task(self):
        code, body = self._post("/api/v1/action/infer", {})
        self.assertEqual(code, 400)
        self.assertIn("instruction", body["error"])

    def test_infer_refs_mode_omits_blobs(self):
        code, body = self._post("/api/v1/action/infer",
                                {"task": "pick", "return_images": "refs"})
        self.assertEqual(code, 200, body)
        self.assertNotIn("inline_base64",
                         body["inputs"]["views"]["camera_front"])

    def test_infer_reports_missing_cameras(self):
        partial = dict(OBS, images=OBS["images"][:1])
        with mock.patch.object(server, "_obs_payload", lambda **kw: dict(partial)):
            code, body = self._post("/api/v1/action/infer",
                                    {"instruction": "pick"})
        self.assertEqual(code, 503, body)
        self.assertIn("camera_left", body["error"])

    def test_infer_maps_protocol_errors_to_502(self):
        def explode(*args, **kwargs):
            raise VLAInferenceError("VLA request failed")
        with mock.patch.object(_FakeRpc, "send_vla_request", explode):
            code, body = self._post("/api/v1/action/infer",
                                    {"instruction": "pick"})
        self.assertEqual(code, 502, body)
        self.assertIn("未执行任何动作", body["error"])

    def test_infer_refuses_without_robot_state(self):
        with mock.patch.object(server, "_state_payload",
                               lambda: {"ok": False, "robot": None,
                                        "robot_error": "unreachable"}):
            code, body = self._post("/api/v1/action/infer",
                                    {"instruction": "pick"})
        self.assertEqual(code, 503, body)
        self.assertIn("位姿", body["error"])

    # -- execute -------------------------------------------------------
    def _stored_record(self):
        code, body = self._post("/api/v1/action/infer", {"instruction": "pick"})
        self.assertEqual(code, 200, body)
        return body

    def test_native_joint14_infer_and_execute_keep_native_defaults(self):
        option = {**BACKEND, "transport": "openpi-joint14", "action_horizon": 50,
                  "skip_first_step": False, "model_control_hz": 25, "interpolation": 0}
        with mock.patch.object(action_ops, "_action_backend_payload", return_value=("fake", option)):
            code, inferred = self._post("/api/v1/action/infer", {"instruction": "pick"})
            self.assertEqual(code, 200, inferred)
            sent = _FakeRpc.instances[-1].infer_calls[0]
            self.assertFalse(sent["skip_first_step"])
            self.assertEqual(sent["max_action_steps"], 50)
            self.assertEqual(set(sent["views"]), {"camera_front", "camera_left", "camera_right"})
            self.assertEqual(inferred["outputs"]["layout"], "left_joint6_gripper,right_joint6_gripper")
            code, preview = self._post("/api/v1/action/execute", {"action_id": inferred["action_id"]})
            self.assertEqual(code, 200, preview)
            self.assertEqual(preview["control_dt_s"], .04)
            self.assertFalse(preview["executed"])

    def test_saved_public_prediction_restores_model_units_timing_and_completion(self):
        stored = self._stored_record()
        prediction = {"execution_binding": {"arms": ["left", "right"]},
                      "source_embodiment": "quanta_x1_pro/gripper-g",
                      "gripper_range": [0, 1.526], "row_dt_s": .0337}
        stored["backend"]["transport"] = "wallx-public-v2"
        stored["outputs"]["prediction"] = prediction
        with (mock.patch.object(action_chunks, "load", return_value=stored),
              mock.patch.object(_FakeRpc, "action_model_binding", create=True,
                                return_value=prediction["execution_binding"]),
              mock.patch.object(_FakeRpc, "bind_model_prediction", create=True) as bind):
            code, body = self._post("/api/v1/action/execute", {
                "action_id": stored["action_id"], "interpolation": 3, "confirm": True})
        self.assertEqual(code, 200, body)
        bind.assert_called_once_with(prediction)
        sent = _FakeRpc.instances[-1].execute_calls[-1]
        self.assertAlmostEqual(sent["control_dt_s"] * sent["interpolation"], .0337)
        self.assertIsNone(sent["skip_endpoint_convergence"])

    def test_execute_preview_does_not_move_anything(self):
        inferred = self._stored_record()
        code, body = self._post("/api/v1/action/execute",
                                {"action_id": inferred["action_id"]})
        self.assertEqual(code, 200, body)
        self.assertFalse(body["executed"])
        self.assertTrue(body["requires_confirmation"])
        self.assertEqual(body["rows"], 2)
        self.assertEqual(body["target"]["motion_addr"],
                         server._system0_motion_addr())
        self.assertEqual(body["chunks_sha256"],
                         inferred["outputs"]["actions_sha256"])
        self.assertEqual(_FakeRpc.instances[-1].execute_calls, [])

    def test_execute_with_confirm_sends_edited_chunks(self):
        inferred = self._stored_record()
        edited = [row[:] for row in inferred["outputs"]["actions"]]
        edited[1][0] = 9.5
        code, body = self._post("/api/v1/action/execute", {
            "action_id": inferred["action_id"], "chunks": edited,
            "confirm": True, "reason": "抓取点抬高 2cm",
        })
        self.assertEqual(code, 200, body)
        self.assertTrue(body["executed"])
        self.assertEqual(body["diff"]["changed_indices"], [1])
        self.assertGreater(body["diff"]["max_abs_delta"], 9.0)
        rpc = _FakeRpc.instances[-1]
        self.assertEqual(rpc.execute_calls[0]["actions"], edited)
        # 执行路径绝不能顺手触发一次推理
        self.assertEqual(rpc.infer_calls, [])

    def test_duplicate_action_id_replays_success_without_second_move(self):
        inferred = self._stored_record()
        request = {"action_id": inferred["action_id"], "confirm": True}
        code, first = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, first)
        self.assertEqual(first["status"], "succeeded")
        self.assertFalse(first["idempotent_replay"])

        code, second = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, second)
        self.assertTrue(second["executed"])
        self.assertTrue(second["idempotent_replay"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(second["receipt"]["request_id"],
                         first["request_id"])
        self.assertTrue(second["receipt"]["replayed"])
        self.assertEqual(len(self._execute_calls()), 1,
                         "same action_id must dispatch exactly once")

        looked = action_ops.lookup_action_execution(
            action_id=inferred["action_id"])
        self.assertTrue(looked["found"])
        self.assertEqual(looked["status"], "succeeded")
        self.assertTrue(looked["terminal"])
        self.assertEqual(looked["receipt"]["request_id"],
                         first["request_id"])

    def test_duplicate_after_uncertain_failure_is_not_retried(self):
        inferred = self._stored_record()
        calls = {"n": 0}

        def fail(self, *args, **kwargs):
            calls["n"] += 1
            raise RuntimeError("link dropped after dispatch")

        request = {"action_id": inferred["action_id"], "confirm": True}
        with mock.patch.object(_FakeRpc, "execute_action_chunk", fail):
            code, first = self._post("/api/v1/action/execute", request)
            code_replay, second = self._post("/api/v1/action/execute", request)
        self.assertEqual((code, code_replay), (502, 502))
        self.assertEqual(calls["n"], 1)
        self.assertFalse(first["ok"])
        self.assertIsNone(first["executed"])
        self.assertEqual(first["status"], "uncertain")
        self.assertEqual(first["receipt"]["status"], "uncertain")
        self.assertTrue(second["idempotent_replay"])
        self.assertFalse(second["ok"])
        self.assertEqual(second["status"], "uncertain")
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(second["code"], "execute_failed")

        looked = action_ops.lookup_action_execution(
            action_id=inferred["action_id"])
        self.assertTrue(looked["found"])
        self.assertEqual(looked["status"], "uncertain")
        self.assertTrue(looked["terminal"])

    def test_lookup_action_execution_reports_dispatched_as_ambiguous(self):
        action_id = "act-" + "a" * 32
        key = "action:" + action_id
        action_ops._execution_claim(
            key, source="action_id", request_id="req-ambiguous",
            fingerprint="fingerprint-ambiguous", action_id=action_id,
            instruction="", chunks_sha256="chunks-ambiguous",
            target={"mode": "direct", "max_steps": 512})
        looked = action_ops.lookup_action_execution(action_id=action_id)
        self.assertTrue(looked["found"])
        self.assertEqual(looked["status"], "dispatched")
        self.assertFalse(looked["terminal"])
        self.assertTrue(looked["receipt"]["dispatched"])
        self.assertIsNone(looked["receipt"]["executed"])

    def test_open_rpc_failure_does_not_consume_key(self):
        inferred = self._stored_record()
        request = {"action_id": inferred["action_id"], "confirm": True}
        with mock.patch.object(action_ops, "_open_rpc",
                               side_effect=RuntimeError("no channel")):
            code, failed = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 502, failed)
        self.assertEqual(failed["code"], "execute_failed")
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["dispatched"])
        self.assertEqual(self._execute_calls(), [])
        self.assertFalse(action_ops.lookup_action_execution(
            action_id=inferred["action_id"])["found"])

        code, executed = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, executed)
        self.assertTrue(executed["executed"])
        self.assertEqual(len(self._execute_calls()), 1)

    def test_conflicting_payload_same_action_id_is_rejected(self):
        inferred = self._stored_record()
        code, first = self._post("/api/v1/action/execute", {
            "action_id": inferred["action_id"], "confirm": True})
        self.assertEqual(code, 200, first)
        edited = [row[:] for row in inferred["outputs"]["actions"]]
        edited[1][0] = 9.5
        code, conflict = self._post("/api/v1/action/execute", {
            "action_id": inferred["action_id"], "chunks": edited,
            "confirm": True})
        self.assertEqual(code, 409, conflict)
        self.assertEqual(conflict["code"], "idempotency_conflict")
        self.assertIn("新的 request_id", conflict["error"])
        self.assertEqual(len(self._execute_calls()), 1)

    def test_fresh_explicit_request_id_allows_intentional_reexecution(self):
        inferred = self._stored_record()
        action_id = inferred["action_id"]
        code, first = self._post("/api/v1/action/execute", {
            "action_id": action_id, "confirm": True})
        self.assertEqual(code, 200, first)
        fresh = f"fresh-{self._testMethodName}"
        code, second = self._post("/api/v1/action/execute", {
            "action_id": action_id, "request_id": fresh, "confirm": True})
        self.assertEqual(code, 200, second)
        self.assertEqual(second["request_id"], fresh)
        self.assertFalse(second["idempotent_replay"])
        code, replay = self._post("/api/v1/action/execute", {
            "action_id": action_id, "request_id": fresh, "confirm": True})
        self.assertEqual(code, 200, replay)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["request_id"], fresh)
        self.assertEqual(len(self._execute_calls()), 2)

        looked = action_ops.lookup_action_execution(request_id=fresh)
        self.assertTrue(looked["found"])
        self.assertEqual(looked["request_id"], fresh)
        self.assertEqual(looked["idempotency_source"], "request_id")

    def test_chunks_only_explicit_request_id_is_idempotent(self):
        request = {
            "chunks": [_row()],
            "request_id": f"chunks-only-{self._testMethodName}",
            "confirm": True,
        }
        code, first = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, first)
        code, second = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, second)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(len(self._execute_calls()), 1)

    def test_preview_and_predispatch_rejection_do_not_consume_key(self):
        inferred = self._stored_record()
        request = {"action_id": inferred["action_id"], "confirm": True}
        code, preview = self._post("/api/v1/action/execute",
                                   {**request, "confirm": False})
        self.assertEqual(code, 200, preview)
        self.assertFalse(preview["executed"])
        self.assertEqual(self._execute_calls(), [])

        import control_plane

        def blocked(domains, **kwargs):
            raise control_plane.LockBusy({"owner": "operator"})

        with mock.patch.object(server, "_control_guarded", blocked):
            code, rejected = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 423, rejected)
        self.assertEqual(rejected["code"], "config_locked")
        self.assertEqual(self._execute_calls(), [])
        self.assertFalse(action_ops.lookup_action_execution(
            action_id=inferred["action_id"])["found"])

        code, executed = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, executed)
        self.assertTrue(executed["executed"])
        self.assertEqual(len(self._execute_calls()), 1)

    def test_concurrent_replay_does_not_double_dispatch(self):
        inferred = self._stored_record()
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow(self, actions, **kwargs):
            calls.append(kwargs.get("request_id"))
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return self.execute_result

        results = []
        request = {"action_id": inferred["action_id"], "confirm": True}

        def invoke():
            results.append(self._post("/api/v1/action/execute", request))

        with mock.patch.object(_FakeRpc, "execute_action_chunk", slow):
            first = threading.Thread(target=invoke)
            first.start()
            self.assertTrue(entered.wait(5), "first execution never started")
            second = threading.Thread(target=invoke)
            second.start()
            second.join(5)
            release.set()
            first.join(5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(code for code, _ in results), [200, 409])
        busy = [body for code, body in results if code == 409][0]
        self.assertEqual(busy["code"], "run_busy")

    def test_echoed_generated_request_id_replays_same_action(self):
        inferred = self._stored_record()
        action_id = inferred["action_id"]
        code, first = self._post("/api/v1/action/execute", {
            "action_id": action_id, "confirm": True})
        self.assertEqual(code, 200, first)
        generated = first["request_id"]
        self.assertTrue(generated)

        code, echo = self._post("/api/v1/action/execute", {
            "action_id": action_id, "request_id": generated, "confirm": True})
        self.assertEqual(code, 200, echo)
        self.assertTrue(echo["idempotent_replay"])
        self.assertEqual(echo["request_id"], generated)
        self.assertEqual(len(self._execute_calls()), 1)
        looked = action_ops.lookup_action_execution(request_id=generated)
        self.assertTrue(looked["found"])
        self.assertEqual(looked["status"], "succeeded")

        edited = [row[:] for row in inferred["outputs"]["actions"]]
        edited[1][0] = 9.5
        code, conflict = self._post("/api/v1/action/execute", {
            "action_id": action_id, "request_id": generated,
            "chunks": edited, "confirm": True})
        self.assertEqual(code, 409, conflict)
        self.assertEqual(conflict["code"], "idempotency_conflict")
        self.assertEqual(len(self._execute_calls()), 1,
                         "echoed request_id alias must never start a new run")

    def test_unwritable_ledger_fails_closed_before_actuator(self):
        inferred = self._stored_record()
        blocker = Path(self._tmp.name) / "ledger-is-a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        bad_path = str(blocker / "action_idempotency.sqlite3")
        with mock.patch.object(action_ops, "_execution_db_path",
                               lambda: bad_path):
            code, failed = self._post("/api/v1/action/execute", {
                "action_id": inferred["action_id"], "confirm": True})
        self.assertEqual(code, 503, failed)
        self.assertEqual(failed["code"], "idempotency_unavailable")
        self.assertEqual(self._execute_calls(), [])

        # Unkeyed chunks-only moves still do not need a *missing* ledger, but
        # a present/anomalous ledger path is no longer a compatibility bypass:
        # it may contain an old explicit-policy preview, so fail closed.
        with mock.patch.object(action_ops, "_execution_db_path",
                               lambda: bad_path):
            code, unkeyed = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 503, unkeyed)
        self.assertEqual(unkeyed["code"], "action_preview_unavailable")
        self.assertEqual(self._execute_calls(), [])

    def test_claim_storage_failure_fails_closed_before_actuator(self):
        inferred = self._stored_record()
        failure = action_ops.ActionError(
            "幂等台账写入失败", status=503,
            code="idempotency_unavailable")
        with mock.patch.object(action_ops, "_execution_claim",
                               side_effect=failure):
            code, failed = self._post("/api/v1/action/execute", {
                "action_id": inferred["action_id"], "confirm": True})
        self.assertEqual(code, 503, failed)
        self.assertEqual(failed["code"], "idempotency_unavailable")
        self.assertEqual(self._execute_calls(), [])

    def test_lookup_action_execution_reports_unavailable_not_absent(self):
        blocker = Path(self._tmp.name) / "lookup-ledger-is-a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        bad_path = str(blocker / "action_idempotency.sqlite3")
        with mock.patch.object(action_ops, "_execution_db_path",
                               lambda: bad_path):
            looked = action_ops.lookup_action_execution(
                action_id="act-" + "b" * 32)
        self.assertFalse(looked["ok"])
        self.assertFalse(looked["found"])
        self.assertEqual(looked["status"], "unavailable")
        self.assertFalse(looked["terminal"])
        self.assertIn("台账", looked["error"])

    def test_terminal_ledger_failure_keeps_dispatched_then_retry_is_unknown(self):
        inferred = self._stored_record()
        request = {"action_id": inferred["action_id"], "confirm": True}
        with mock.patch.object(action_ops, "_execution_record_terminal",
                               side_effect=RuntimeError("disk full")):
            code, first = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 502, first)
        self.assertFalse(first["ok"])
        self.assertEqual(first["status"], "uncertain")
        self.assertEqual(first["code"], "receipt_persist_failed")
        self.assertEqual(len(self._execute_calls()), 1)

        looked = action_ops.lookup_action_execution(
            action_id=inferred["action_id"])
        self.assertTrue(looked["found"])
        self.assertEqual(looked["status"], "dispatched")
        self.assertFalse(looked["terminal"])

        code, retry = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 409, retry)
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["status"], "dispatched")
        self.assertFalse(retry["ok"])
        self.assertEqual(len(self._execute_calls()), 1,
                         "uncertain terminal write must never re-dispatch")

    def test_replay_survives_simulated_process_restart(self):
        inferred = self._stored_record()
        request = {"action_id": inferred["action_id"], "confirm": True}
        code, first = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, first)
        # No receipt is cached in memory; a new process lock/connection must
        # still find the committed SQLite claim.
        with mock.patch.object(action_ops, "_EXECUTION_LOCK",
                               threading.Lock()):
            code, second = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, second)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(len(self._execute_calls()), 1)

    def test_audit_journal_rotation_does_not_forget_claim(self):
        inferred = self._stored_record()
        request = {"action_id": inferred["action_id"], "confirm": True}
        code, first = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, first)
        # Simulate a much older/larger audit journal, then force its normal
        # tail rotation.  The idempotency claim lives in SQLite, not this file.
        journal = Path(action_ops._journal_path())
        with journal.open("w", encoding="utf-8") as handle:
            for index in range(2100):
                handle.write(json.dumps({"mode": "infer", "index": index}) + "\n")
        with mock.patch.object(action_ops, "_ACTION_JOURNAL_MAX_BYTES", 1):
            action_ops._journal("infer", instruction="rotate")
        code, second = self._post("/api/v1/action/execute", request)
        self.assertEqual(code, 200, second)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(len(self._execute_calls()), 1)
        looked = action_ops.lookup_action_execution(
            action_id=inferred["action_id"])
        self.assertTrue(looked["found"])
        self.assertEqual(looked["status"], "succeeded")

    def test_unkeyed_success_restores_ordinary_audit_journal(self):
        code, body = self._post("/api/v1/action/execute", {
            "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["executed"])
        self.assertIsNone(body["action_id"])
        journal = action_ops.read_action_journal(limit=5)
        self.assertGreaterEqual(journal["total"], 1)
        newest = journal["rows"][0]
        self.assertEqual(newest["mode"], "execute")
        self.assertIsNone(newest["action_id"])
        self.assertTrue(newest["ok"])

    def test_execute_rejects_bad_arity(self):
        code, body = self._post("/api/v1/action/execute", {
            "chunks": [[0.0] * 13], "confirm": True})
        self.assertEqual(code, 400)
        self.assertIn("exactly 14", body["error"])

    def test_execute_requires_a_source(self):
        code, body = self._post("/api/v1/action/execute", {"confirm": True})
        self.assertEqual(code, 400)
        self.assertIn("action_id", body["error"])

    def test_execute_unknown_action_id_is_404(self):
        code, body = self._post("/api/v1/action/execute",
                                {"action_id": "act-" + "0" * 32})
        self.assertEqual(code, 404, body)

    def test_execute_rejects_unsupported_target_mode(self):
        code, body = self._post("/api/v1/action/execute", {
            "chunks": [_row()], "target": {"mode": "active_run"}})
        self.assertEqual(code, 400)
        self.assertIn("direct", body["error"])

    def test_execute_honours_step_budget(self):
        code, body = self._post("/api/v1/action/execute", {
            "chunks": [_row(), _row()], "target": {"max_steps": 1}})
        self.assertEqual(code, 400)
        self.assertIn("max_steps", body["error"])

    def test_execute_redacts_before_moving(self):
        """confirm 必须真的走进守卫；守卫抛出时不能有任何 RPC。"""
        import control_plane

        def blocked(domains, **kwargs):
            raise control_plane.LockBusy({"owner": "operator"})
        with mock.patch.object(server, "_control_guarded", blocked):
            code, body = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 423, body)
        self.assertEqual(body["code"], "config_locked")
        self.assertEqual(_FakeRpc.instances, [])

    def test_confirmed_execute_is_rejected_while_run_slot_is_busy(self):
        lock = threading.Lock()
        lock.acquire()
        try:
            with mock.patch.object(server, "_run_lock", lock):
                code, body = self._post("/api/v1/action/execute", {
                    "chunks": [_row()], "confirm": True})
        finally:
            if lock.locked():
                lock.release()
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "run_busy")
        self.assertEqual(_FakeRpc.instances, [])

    def test_homing_gate_does_not_leave_run_slot_locked(self):
        lock = threading.Lock()
        with mock.patch.object(server, "_run_lock", lock), \
                mock.patch.object(server, "_home_operation", "manual-home"):
            code, body = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "homing")
        self.assertFalse(lock.locked())
        self.assertEqual(_FakeRpc.instances, [])

    def test_active_takeover_and_replay_are_rejected(self):
        cases = [
            ("active", {"_active": {"task_id": "live-run",
                                    "instruction": None}},
             {}, "run_busy"),
            ("takeover", {"_active": {"task_id": None,
                                      "instruction": None},
                          "_takeover": {"phase": "replay"}},
             {}, "takeover_active"),
            ("replay", {"_active": {"task_id": None,
                                    "instruction": None}},
             {"is_busy": True}, "replay_busy"),
        ]
        for name, attrs, replay, expected in cases:
            with self.subTest(name=name):
                lock = threading.Lock()
                patches = [mock.patch.object(server, "_run_lock", lock),
                           mock.patch.object(server, "_active",
                                             dict(attrs["_active"]))]
                patches.append(mock.patch.object(
                    server, "_takeover", attrs.get("_takeover", {"phase": "idle"})))
                if replay:
                    import trajectory_replay
                    patches.append(mock.patch.object(
                        trajectory_replay, "is_busy", return_value=True))
                try:
                    with patches[0], patches[1]:
                        extra = patches[2:]
                        for patch in extra:
                            patch.start()
                        try:
                            code, body = self._post(
                                "/api/v1/action/execute",
                                {"chunks": [_row()], "confirm": True})
                        finally:
                            for patch in reversed(extra):
                                patch.stop()
                finally:
                    if lock.locked():
                        lock.release()
                self.assertEqual(code, 409, body)
                self.assertEqual(body["code"], expected)
                self.assertEqual(_FakeRpc.instances, [])
                self.assertFalse(lock.locked())

    def test_unconfirmed_release_is_mapped_to_fenced_409(self):
        class _StopUnconfirmed(RuntimeError):
            code = "stop_unconfirmed"

        class _CommandService:
            endpoints = ["127.0.0.1:1", "127.0.0.1:2"]

            def __init__(self):
                self.revoked = []

            def worker_environment(self, addresses, *, task_id=None):
                return {"CEREBELLUM_COMMAND_OWNER": "owner-stop",
                        "CEREBELLUM_COMMAND_TOKEN": "token-stop"}

            def reserve_worker(self, owner):
                raise _StopUnconfirmed("previous stream still owns the arm")

            def revoke_worker(self, owner):
                self.revoked.append(owner)
                return {}

        service = _CommandService()
        lock = threading.Lock()
        with mock.patch.object(server, "_run_lock", lock), \
                mock.patch.object(server, "_command_service", service), \
                mock.patch.object(server, "_active",
                                  {"task_id": None, "instruction": None}), \
                mock.patch.object(server, "_system0_motion_addr",
                                  return_value="robot:50055"):
            code, body = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "stop_unconfirmed")
        self.assertEqual(service.revoked, ["owner-stop"])
        self.assertFalse(lock.locked())

    def test_type_error_inside_legacy_reserve_is_not_retried(self):
        class _CommandService:
            endpoints = ["127.0.0.1:1", "127.0.0.1:2"]

            def __init__(self):
                self.reserved = []
                self.revoked = []

            def worker_environment(self, addresses, *, task_id=None):
                return {"CEREBELLUM_COMMAND_OWNER": "owner-type",
                        "CEREBELLUM_COMMAND_TOKEN": "token-type"}

            def reserve_worker(self, owner):
                self.reserved.append(owner)
                raise TypeError("internal reserve failure")

            def revoke_worker(self, owner):
                self.revoked.append(owner)
                return {}

        service = _CommandService()
        lock = threading.Lock()
        with mock.patch.object(server, "_run_lock", lock), \
                mock.patch.object(server, "_command_service", service), \
                mock.patch.object(server, "_active",
                                  {"task_id": None, "instruction": None}), \
                mock.patch.object(server, "_system0_motion_addr",
                                  return_value="robot:50055"):
            code, body = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "reserve_failed")
        self.assertEqual(service.reserved, ["owner-type"])
        self.assertEqual(service.revoked, ["owner-type"])
        self.assertFalse(lock.locked())

    def test_confirmed_execute_uses_scoped_gateway_owner(self):
        class _CommandService:
            endpoints = ["127.0.0.1:1", "127.0.0.1:2"]

            def __init__(self):
                self.reserved = []
                self.revoked = []

            def worker_environment(self, addresses, *, task_id=None):
                self.addresses = set(addresses)
                self.task_id = task_id
                return {"CEREBELLUM_COMMAND_OWNER": "owner-direct",
                        "CEREBELLUM_COMMAND_TOKEN": "token-direct"}

            def reserve_worker(self, owner):
                self.reserved.append(owner)

            def revoke_worker(self, owner):
                self.revoked.append(owner)
                return {}

        service = _CommandService()
        seen = {}

        def open_rpc(option):
            seen["routing"] = action_ops._direct_routing()
            return _FakeRpc()

        lock = threading.Lock()
        with mock.patch.object(server, "_run_lock", lock), \
                mock.patch.object(server, "_command_service", service), \
                mock.patch.object(server, "_active",
                                  {"task_id": None, "instruction": None}), \
                mock.patch.object(server, "_system0_motion_addr",
                                  return_value="robot:50055"), \
                mock.patch.object(action_ops, "_open_rpc", open_rpc):
            code, body = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["executed"])
        self.assertEqual(service.reserved, ["owner-direct"])
        self.assertEqual(service.revoked, ["owner-direct"])
        self.assertEqual(service.addresses, {"robot:50055"})
        self.assertEqual(seen["routing"], {
            "owner": "owner-direct",
            "token": "token-direct",
            "command_endpoint": "127.0.0.1:1",
            "control_endpoint": "127.0.0.1:2",
        })
        self.assertFalse(lock.locked())
        with server._state_lock:
            self.assertIsNone(server._active.get("task_id"))

    def test_execute_exception_releases_slot_and_gateway_owner(self):
        class _CommandService:
            endpoints = ["127.0.0.1:1", "127.0.0.1:2"]

            def __init__(self):
                self.revoked = []

            def worker_environment(self, addresses, *, task_id=None):
                return {"CEREBELLUM_COMMAND_OWNER": "owner-boom",
                        "CEREBELLUM_COMMAND_TOKEN": "token-boom"}

            def reserve_worker(self, owner):
                pass

            def revoke_worker(self, owner):
                self.revoked.append(owner)
                return {}

        service = _CommandService()
        lock = threading.Lock()
        with mock.patch.object(server, "_run_lock", lock), \
                mock.patch.object(server, "_command_service", service), \
                mock.patch.object(server, "_active",
                                  {"task_id": None, "instruction": None}), \
                mock.patch.object(server, "_system0_motion_addr",
                                  return_value="robot:50055"), \
                mock.patch.object(action_ops, "_open_rpc",
                                  side_effect=RuntimeError("rpc boom")):
            code, body = self._post("/api/v1/action/execute", {
                "chunks": [_row()], "confirm": True})
        self.assertEqual(code, 502, body)
        self.assertEqual(body["code"], "execute_failed")
        self.assertEqual(service.revoked, ["owner-boom"])
        self.assertFalse(lock.locked())
        with server._state_lock:
            self.assertIsNone(server._active.get("task_id"))

    def test_direct_stop_sentinel_is_scoped_and_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = threading.Lock()
            stopped = threading.Event()

            def sentinel(kind, task_id):
                return f"{tmp}/{kind}-{task_id}"

            def safe_stop(*args, **kwargs):
                stopped.set()
                return {"ok": True}

            with mock.patch.object(server, "_run_lock", lock), \
                    mock.patch.object(server, "_sentinel_file", sentinel), \
                    mock.patch.object(server, "_motion_safe_stop",
                                      side_effect=safe_stop), \
                    mock.patch.object(server, "_emit_system_event"), \
                    mock.patch.object(server, "_active",
                                      {"task_id": None, "instruction": None}):
                with action_ops._direct_motion_slot() as slot:
                    task_id = slot["task_id"]
                    server._stop_payload("direct stop")
                    self.assertTrue(stopped.wait(1))
                    self.assertTrue(Path(sentinel("stop", task_id)).exists())
                    self.assertEqual(action_ops._preempt_check()(), "stop")
            self.assertFalse(lock.locked())
            self.assertFalse(Path(sentinel("stop", task_id)).exists())


class BudgetChannelOwnershipTests(unittest.TestCase):
    """预算执行期共享通道不能被单次调用关闭（2026-10-26 现场 502 回归）。

    现象：``motion_run(mode="action")`` 里 ``_action_infer_direct`` 的 finally 关掉了
    ``_ReusableRpc`` 租用的那条通道，紧接着的 execute 拿到已关闭 channel →
    ``ValueError: Cannot invoke RPC: Channel closed!`` → MCP 侧 502
    ``execute_failed``（3/3 复现）；而单独的 infer / RAP 原子动作都正常。
    """

    def test_leased_channel_survives_single_call_release(self):
        fake = _FakeRpc()
        with mock.patch.object(action_ops, "_open_rpc", return_value=fake):
            with action_ops._ReusableRpc(None, {}):
                leased = action_ops._open_rpc(None)
                self.assertIs(leased, fake)
                # 模拟 infer / execute 各自的 finally
                action_ops._release_rpc(leased)
                self.assertFalse(fake.closed, "预算内单次调用不得关闭共享通道")
                # 多轮复用同一条通道
                action_ops._release_rpc(action_ops._open_rpc(None))
                self.assertFalse(fake.closed)
            # 预算退出时才真正关闭
            self.assertTrue(fake.closed)

    def test_standalone_call_release_closes_own_channel(self):
        fake = _FakeRpc()
        action_ops._release_rpc(fake)
        self.assertTrue(fake.closed)


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


if __name__ == "__main__":
    unittest.main()


class PoseSnapshotTests(unittest.TestCase):
    """pose_end 形状回归（2026-10-26 现场评估：16/16 次都报读不到位姿）。"""

    def test_pose_snapshot_reads_live_state(self):
        from types import SimpleNamespace
        fake_rpc = mock.Mock()
        fake_rpc.get_state.return_value = {
            "timestamp_unix_ms": 123, "backend": "rap",
            "left": {"end_pose": [0.1, 0.2, 0.3, 0, 0, 0, 1]},
            "right": {"end_pose": [0.4, 0.5, 0.6, 0, 0, 0, 1]},
        }
        with mock.patch.object(action_ops, "_open_rpc", return_value=fake_rpc), \
             mock.patch.object(action_ops, "_robot_symbols",
                               return_value=(object(), object())), \
             mock.patch.object(action_ops, "_srv",
                               return_value=SimpleNamespace(_control_public=lambda value: value)):
            pose = action_ops._pose_snapshot()
        self.assertNotIn("error", pose)
        self.assertEqual(pose["left"]["end_pose"][:3], [0.1, 0.2, 0.3])
        self.assertEqual(pose["right"]["end_pose"][:3], [0.4, 0.5, 0.6])
