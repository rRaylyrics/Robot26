"""``_action_run_direct`` —— 预算式动作执行（MCP ``motion_run`` 的服务端内核）。

验收点：

* ``execute=False`` 只推理、不动，且 rounds 必须为 1（不自动执行就没有第二次推理
  的时机，应让 Agent 自己循环）；
* ``execute=True`` 按预算多轮「观测→推理→执行」，每轮都带自己的输入输出；
  ``collect=["chunks","timing"]`` 裁成「只回结束提示」；
* 无 confirm 时只回预览，**一条 RPC 都不发**；
* 每轮之间检查 stop/pause/hold 哨兵，提前终止并如实回 stopped_reason；
* 整段预算只开关一次 gRPC 通道（_ReusableRpc）。
"""
from __future__ import annotations

import pathlib
import sys
from unittest import mock

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402
import domains.action_ops as action_ops  # noqa: E402


BACKEND = {
    "id": "fake",
    "uri": "ws://127.0.0.1:9",
    "transport": "harrix-msgpack",
    "image_passing_mode": "base64",
    "model_control_hz": 16,
    "interpolation": 10,
}

ROW = [0.1] * 14


class _FakeRpc:
    """Records channel open/close and answers inference + execution."""

    instances: list["_FakeRpc"] = []

    def __init__(self, *args, **kwargs):
        self.opened = True
        self.closed = False
        self.inferences = 0
        self.executions = 0
        _FakeRpc.instances.append(self)

    def send_vla_request(self, *args, **kwargs):
        self.inferences += 1
        return {"actions": [ROW, ROW], "request_id": f"req-{self.inferences}",
                "views": {}, "state": {}, "metadata": {}, "server_timing": {}}

    def execute_action_chunk(self, chunks, **kwargs):
        self.executions += 1
        return {"ok": True, "requested_steps": len(chunks), "executed_steps": len(chunks)}

    def get_state(self):
        raise RuntimeError("no hardware")

    def close(self):
        self.closed = True
        self.opened = False


@pytest.fixture()
def fake_run(monkeypatch):
    _FakeRpc.instances = []
    monkeypatch.setattr(action_ops, "_action_backend_payload",
                        lambda backend=None, **kwargs: ("fake", BACKEND))
    monkeypatch.setattr(action_ops, "_resolved_profile", lambda option: {
        "views": [{"source": "camera_front"}, {"source": "camera_left"},
                  {"source": "camera_right"}],
    })
    monkeypatch.setattr(action_ops, "_required_sources",
                        lambda profile: ("camera_front", "camera_left", "camera_right"))
    monkeypatch.setattr(action_ops, "_view_frames", lambda: (
        {"camera_front": "AAAA", "camera_left": "BBBB", "camera_right": "CCCC"},
        {name: {"frame_id": f"{name}-1", "t_frame_unix_ms": 1000}
         for name in ("camera_front", "camera_left", "camera_right")},
        {"observation_id": "obs-1"},
    ))
    monkeypatch.setattr(action_ops, "_srv", lambda: _Server())
    def open_rpc(option):
        leased = action_ops._active_budget_rpc()
        return leased if leased is not None else _FakeRpc()

    monkeypatch.setattr(action_ops, "_open_rpc", open_rpc)
    monkeypatch.setattr(action_ops, "_stale_warnings", lambda provenance, required: [])
    # 执行侧（run 闸、哨兵清理、RAP 写入）由 test_action_ops.py 单独覆盖；
    # 这里只验证预算循环本身，所以把它换成记录式假执行器。
    monkeypatch.setattr(
        action_ops, "_action_execute_direct",
        lambda req, actor="": ({"ok": True, "executed": True,
                                 "rows": 2, "latency_ms": 1.0,
                                 "result": {"executed_steps": 2}}, 200))
    return _FakeRpc


class _Server:
    SYSTEM0_REGISTRY = type("R", (), {"connections": {}})()
    ACTION_INFER_TIMEOUT_S = 120.0
    PLAN_REVIEW_MAX_AGE_S = 30.0

    @staticmethod
    def _system0_motion_addr(*args, **kwargs):
        return "127.0.0.1:50055"

    @staticmethod
    def _system0_selected_id():
        return "fake"

    @staticmethod
    def _system0_action_interpolation(selected, value):
        return value

    @staticmethod
    def _vla_execution_timing(option, system0_id):
        return 16.0, 10, 10

    @staticmethod
    def _vla_backends():
        return {"by_id": {"fake": BACKEND}, "default": "fake"}

    @staticmethod
    def _state_payload():
        return {"robot": {"left": {"end_pose": [0.0] * 7},
                          "right": {"end_pose": [0.0] * 7},
                          "timestamp_unix_ms": 1000}}

    @staticmethod
    def _control_public(value):
        return value

    @staticmethod
    def _control_guarded(domains, actor=""):
        import contextlib
        return contextlib.nullcontext()

    @staticmethod
    def _active():
        return {"task_id": None}


def test_preview_never_infers_or_moves(fake_run):
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "rounds": 3, "execute": True})
    assert code == 200
    assert payload["preview"] is True and payload["executed"] is False
    assert payload["rounds"] == 3
    assert fake_run.instances == [], "a preview must not open a robot channel"


def test_infer_only_packages_chunks_for_the_agent(fake_run):
    """不自动执行 = 只推理：返回 chunks + 模型看到的图/prompt/状态，绝不执行。

    2026-10-26 定调：Agent 要改 chunks 就不要自动执行。`rounds` 现在表示
    「并行预演次数」（默认 1）——同一份当前信息让 VLA 推理 N 次。
    """
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "execute": False, "return_images": "refs"})
    assert code == 200 and payload["executed"] is False
    assert payload["mode"] == "preview"
    assert payload["preview_runs"] == 1 and payload["preview_completed"] == 1
    run = payload["runs"][0]
    assert run["outputs"]["actions"] == [ROW, ROW]
    assert run["outputs"]["layout"] == "left_xyz_rpy_gripper,right_xyz_rpy_gripper"
    # 模型入参一起回：图（含 frame_id）+ prompt + 状态
    assert run["inputs"]["views"]["camera_front"]["frame_id"] == "camera_front-1"
    assert payload["prompt"]["instruction"] == "pick"
    assert run["inputs"]["state"]["source"] == "rap.GetState"
    assert payload["observation_id"] == run["inputs"]["observation_id"]
    # 只有 1 次时不该有跨样本对比
    assert payload["variants"][0]["is_baseline"] is True
    hint = payload["next"]
    assert "motion_run" not in hint
    assert 'mode="execute"' in hint and "action_id" in hint and "confirm=true" in hint
    assert "preview_runs" in hint and "用户确认" in hint
    assert len(fake_run.instances) == 1 and fake_run.instances[0].closed


def test_preview_runs_sample_same_observation_multiple_times(fake_run):
    """并行预演 3 次：共用同一份观测/状态/prompt，3 份 chunks 打包返回并给出差异。"""
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "execute": False, "preview_runs": 3,
         "return_images": "refs"})
    assert code == 200
    assert payload["preview_runs"] == 3 and payload["preview_completed"] == 3
    assert len(payload["runs"]) == 3
    # 同一批图 + 同一份状态：observation_id 一致，每份 action_id 不同
    ids = {run["inputs"]["observation_id"] for run in payload["runs"]}
    assert ids == {payload["observation_id"]}
    assert len({run["action_id"] for run in payload["runs"]}) == 3
    # 共用入参只回一次，不重复三遍
    assert "inputs" in payload
    variants = payload["variants"]
    assert variants[0]["is_baseline"] is True
    assert all("rows_delta" in v for v in variants[1:])
    assert variants[0]["summary"]["runs"] == 3
    assert len(fake_run.instances) == 1, "预演必须复用同一条通道"
    assert fake_run.instances[0].inferences == 3


def test_preview_runs_default_is_one(fake_run):
    payload, _ = action_ops._action_run_direct(
        {"instruction": "pick", "execute": False, "return_images": "refs"})
    assert payload["preview_runs"] == 1 and payload["preview_completed"] == 1


def test_execute_budget_reuses_one_channel_and_returns_every_round(fake_run):
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "rounds": 3, "execute": True, "confirm": True,
         "return_images": "refs"})
    assert code == 200 and payload["executed"] is True
    assert payload["rounds_completed"] == 3
    assert all(item["execution"]["ok"] for item in payload["rounds"])
    assert len(fake_run.instances) == 1, "the budget must reuse one gRPC channel"
    fake = fake_run.instances[0]
    assert fake.inferences == 3
    assert fake.closed is True
    assert payload["semantics_warning"]
    warning, hint = payload["semantics_warning"], payload["next"]
    assert "motion_run" not in warning and "motion_run" not in hint
    assert 'mode="infer"' in warning and 'mode="execute"' in warning
    assert 'mode="action"' in hint and "rounds=N" in hint and "confirm=true" in hint
    assert "用户确认" in warning and "用户确认" in hint


def test_execute_collect_chunks_timing_is_the_end_notice_shape(fake_run):
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "rounds": 2, "execute": True, "confirm": True,
         "collect": ["chunks", "timing"], "return_images": "refs"})
    assert code == 200
    item = payload["rounds"][0]
    assert "outputs" not in item and "inputs" not in item
    assert item["chunks_sha256"] and item["rows"] == 2 and item["executed"] is True


def test_budget_stops_between_rounds_when_a_stop_sentinel_appears(fake_run, monkeypatch):
    calls = {"n": 0}

    def reason():
        calls["n"] += 1
        return "stop" if calls["n"] >= 2 else None

    monkeypatch.setattr(action_ops, "_budget_reason", reason)
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "rounds": 5, "execute": True, "confirm": True,
         "return_images": "refs"})
    assert code == 200
    assert payload["stopped_reason"] == "stop"
    # 第 2 次预算检查返回 stop 时第 2 轮已经跑完：终止发生在下一轮之前。
    assert payload["rounds_completed"] == 2


def test_execute_mode_still_routes_to_the_chunk_executor(fake_run, monkeypatch):
    seen = {}

    def execute(req, actor=""):
        seen.update(req)
        return {"ok": True, "executed": True, "rows": 1}, 200

    monkeypatch.setattr(action_ops, "_action_execute_direct", execute)
    payload, code = action_ops._action_run_direct(
        {"mode": "execute", "chunks": [ROW], "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert seen["chunks"] == [ROW] and seen["confirm"] is True



def test_infer_inline_by_default_and_opt_out(fake_run):
    """推理默认**内联像素**（模型看到什么就回什么）；显式 refs/none 才不回图。"""
    payload, code = action_ops._action_run_direct(
        {"instruction": "pick", "execute": False})
    assert code == 200
    views = payload["runs"][0]["inputs"]["views"]
    assert views["camera_front"].get("inline_base64"), "默认应内联像素"

    payload_refs, code = action_ops._action_run_direct(
        {"instruction": "pick", "execute": False, "return_images": "refs"})
    assert code == 200
    views = payload_refs["runs"][0]["inputs"]["views"]
    assert not views["camera_front"].get("inline_base64")
    assert views["camera_front"].get("frame_id")


def test_preview_shared_images_appear_once_in_mcp_payload():
    """N 份预演共用同一批图：MCP 只出一份图片块，其余标 image_block=shared。"""
    import platform_mcp

    view = {"frame_id": "f1", "t_frame_unix_ms": 123,
            "media_type": "image/jpeg", "inline_base64": "AAAA"}
    payload = {"ok": True, "mode": "preview",
               "inputs": {"views": {"camera_front": dict(view)}},
               "runs": [{"preview_index": 0,
                         "inputs": {"views": {"camera_front": dict(view)}}},
                        {"preview_index": 1,
                         "inputs": {"views": {"camera_front": dict(view)}}}]}
    result = platform_mcp._with_input_images(payload)
    blocks = [item for item in result if not isinstance(item, dict)]
    assert len(blocks) == 1, "同一帧只该出一份图片块"
    body = result[-1]
    assert body["inputs"]["views"]["camera_front"]["image_block"] is True
    assert body["runs"][0]["inputs"]["views"]["camera_front"]["image_block"] == "shared"
    assert "inline_base64" not in body["runs"][0]["inputs"]["views"]["camera_front"]
