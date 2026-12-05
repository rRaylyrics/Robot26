"""`pipeline` 工具：一条命令编排多步（2026-10-27）。

设计目标（用户定调）：用 CLI 的思路——一次调用把「看 → 推理 → 动作 → 回看」编排好，
参数可排列组合，变量引用前一步结果，危险步骤整条一次确认。
"""
from __future__ import annotations

import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import platform_mcp  # noqa: E402


class _Fake:
    """替身：把每一步的调用记下来，返回可预测的结果。"""

    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True, "echo": dict(kwargs)}


def _patch_handlers(monkeypatch, *, fail_on=None):
    """把 pipeline 的 8 个 handler 换成假实现（只有核心 4 个够用）。"""
    made = {}

    def make(name):
        def handler(**kwargs):
            made[name] = made.get(name, 0) + 1
            if fail_on == name:
                raise RuntimeError(f"{name} boom")
            return {"ok": True, "op": name, "args": kwargs,
                    "action_id": f"act-{name}-{made[name]}"}
        return handler

    for name in ("_core_read", "_core_write", "_core_control", "_core_motion_run",
                 "_core_motion_action", "_core_rap", "_core_look", "_core_attachment"):
        monkeypatch.setattr(platform_mcp, name, make(name))
    return made


def test_pipeline_runs_steps_and_resolves_references(monkeypatch):
    made = _patch_handlers(monkeypatch)
    payload = platform_mcp.pipeline(
        steps=[
            {"op": "look", "what": "current"},
            {"op": "motion_run", "mode": "infer", "instruction": "pick",
             "execute": False, "preview_runs": 3},
            # $2 = 第 2 步（1 起编号）：引用它返回的 action_id
            {"op": "motion_action", "action": "grippers", "confirm": True,
             "params": {"left": 0.2, "right": 0.2}},
            {"op": "motion_run", "mode": "execute", "action_id": "$2.action_id",
             "confirm": True},
        ],
        confirm=True, collect_images=0)
    assert payload["ok"] is True
    assert payload["steps_completed"] == 4
    trace = payload["trace"]
    assert [row["op"] for row in trace] == ["look", "motion_run", "motion_action", "motion_run"]
    # 第 4 步拿到的 action_id 是第 2 步返回的（1 起编号）
    assert trace[3]["output"]["args"]["action_id"] == "act-_core_motion_run-1"
    assert all(row["latency_ms"] >= 0 for row in trace)


def test_pipeline_requires_confirmation_for_motion(monkeypatch):
    _patch_handlers(monkeypatch)
    payload = platform_mcp.pipeline(
        steps=[{"op": "motion_action", "action": "home"}])
    assert payload["ok"] is False and payload["needs_confirmation"] is True
    assert "confirm=true" in payload["error"]
    assert payload["steps_completed"] == 0


def test_pipeline_per_step_confirm_is_enough(monkeypatch):
    _patch_handlers(monkeypatch)
    payload = platform_mcp.pipeline(steps=[
        {"op": "motion_action", "action": "home", "confirm": True}], collect_images=0)
    assert payload["ok"] is True and payload["steps_completed"] == 1


def test_pipeline_when_condition_skips_step(monkeypatch):
    _patch_handlers(monkeypatch)
    payload = platform_mcp.pipeline(steps=[
        {"op": "look", "what": "current"},
        {"op": "look", "what": "recent", "when": "$1.ok"},
        {"op": "look", "what": "minutes", "when": False},
    ], collect_images=0)
    assert payload["ok"] is True
    assert payload["steps_completed"] == 3
    assert payload["steps_skipped"] == 1
    assert payload["trace"][2]["skipped"] is True


def test_pipeline_aborts_on_error_by_default_and_continues_when_asked(monkeypatch):
    _patch_handlers(monkeypatch, fail_on="_core_control")
    aborted = platform_mcp.pipeline(steps=[
        {"op": "look", "what": "current"},
        {"op": "platform_control", "domain": "run", "operation": "pause"},
        {"op": "look", "what": "current"},
    ], collect_images=0)
    assert aborted["ok"] is False and aborted["steps_completed"] == 2
    assert "boom" in (aborted["trace"][1]["error"] or "")

    continued = platform_mcp.pipeline(steps=[
        {"op": "platform_control", "domain": "run", "operation": "pause"},
        {"op": "look", "what": "current"},
    ], on_error="continue", collect_images=0)
    assert continued["steps_completed"] == 2 and continued["steps_failed"] == 1


def test_pipeline_rejects_bad_reference_and_unknown_op(monkeypatch):
    _patch_handlers(monkeypatch)
    bad_ref = platform_mcp.pipeline(steps=[
        {"op": "look", "what": "current"},
        {"op": "motion_run", "mode": "execute", "action_id": "$7.action_id",
         "confirm": True},
    ], confirm=True, collect_images=0)
    assert bad_ref["ok"] is False and "不可用" in bad_ref["trace"][1]["error"]

    unknown = platform_mcp.pipeline(steps=[{"op": "shell", "cmd": "rm -rf /"}],
                                    collect_images=0)
    assert unknown["ok"] is False and "不支持的 op" in unknown["trace"][0]["error"]


def test_pipeline_caps_images_and_steps(monkeypatch):
    _patch_handlers(monkeypatch)
    too_many = [{"op": "look", "what": "current"} for _ in range(21)]
    try:
        platform_mcp.pipeline(steps=too_many)
    except ValueError as exc:
        assert "20" in str(exc)
    else:
        raise AssertionError("超过 20 步应报错")


def test_pipeline_is_registered_as_core_tool():
    names = [spec["name"] for spec in platform_mcp.CORE_TOOL_SPECS]
    assert "pipeline" in names
    schema = next(s for s in platform_mcp.CORE_TOOL_SPECS if s["name"] == "pipeline")["schema"]
    assert "steps" in schema["required"]
    assert "confirm" in schema["properties"]


def test_pipeline_unwraps_image_blocks_and_respects_cap(monkeypatch):
    """核心工具会把像素转成 [image, payload]；pipeline 要统一抽图并受 collect_images 限制。"""
    class _FakeImage:
        pass

    def fake_look(**kwargs):
        return [_FakeImage(), {"ok": True, "op": "look", "sections": {}}]

    monkeypatch.setattr(platform_mcp, "_core_look", fake_look)
    for name in ("_core_read", "_core_write", "_core_control", "_core_motion_run",
                 "_core_motion_action", "_core_rap", "_core_attachment"):
        monkeypatch.setattr(platform_mcp, name, lambda **kw: {"ok": True})
    result = platform_mcp.pipeline(steps=[{"op": "look", "what": "current"}], collect_images=2)
    assert isinstance(result, list)
    images = [item for item in result if not isinstance(item, dict)]
    payload = result[-1]
    assert len(images) == 1 and payload["ok"] is True
    assert payload["images_returned"] == 1
    assert payload["trace"][0]["output"]["ok"] is True
