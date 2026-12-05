"""MCP 直驱闭环的调用效率契约（2026-10-26 现场评估后的修复回归）。

评估中发现的三处「让 Agent 多花调用/上下文」的问题，这里一一钉住：

1. `frames_after` 要能 inline：否则每轮执行后都得再读一次 sections="frames"
   （25 轮里多 15 次调用）；
2. action 模式默认不回收 8KB chunks（闭环驱动用不上）；
3. `budget_bytes` 只管配置 JSON，不能因为 inline 图片体积把帧降级成 refs；
4. 直驱动作要落「动作台账」，否则没有 run 生命周期的直驱事后无法对账；
5. `stop` 支持 wait_s 拿软停终态（默认路径只回 pending）。
"""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402,F401  (must precede server)
import server  # noqa: E402
from domains import action_ops, agent_surface, rap  # noqa: E402
import platform_mcp  # noqa: E402

PIXEL = "A" * 4000  # 单帧 base64 体积（足够触发误降级）


def _obs_payload(include_images: bool):
    return {
        "observation_id": "obs-1",
        "captured_at_unix_ms": 1793000000000,
        "cache": {"sequence": 3, "age_ms": 12},
        "images": [
            {"stream_id": "camera_front", "frame_id": "f1",
             "timestamp_unix_ms": 1793000000000, "media_type": "image/jpeg",
             "byte_length": 3000,
             **({"base64": PIXEL} if include_images else {})},
        ],
    }


# ---------------------------------------------------------------- 1. frames_after

def test_frames_after_inline_carries_pixels():
    with mock.patch.object(action_ops, "_srv", return_value=SimpleNamespace(
            _obs_payload=lambda **kwargs: _obs_payload(
                bool(kwargs.get("include_images"))))):
        refs_only = action_ops._after_frames()
        inline = action_ops._after_frames(inline=True)
    assert "images" not in refs_only
    assert refs_only["frames"][0]["ref"].startswith("attachment://frame/")
    assert inline["images"][0]["base64"] == PIXEL
    assert inline["images"][0]["media_type"] == "image/jpeg"
    # 引用仍保留（像素 + 定位锚都能用）
    assert inline["frames"][0]["stream_id"] == "camera_front"


# ------------------------------------------------- 2. action 模式默认 collect

def test_action_mode_default_collect_skips_chunks():
    captured = {}

    class FakeClient:
        def motion_run(self, body, **kwargs):
            captured.update(body)
            return {"ok": True, "rounds": []}

    with mock.patch.object(platform_mcp, "_client", return_value=FakeClient()):
        platform_mcp.motion_run(mode="action", instruction="x", confirm=True, rounds=1)
    collect = captured.get("collect")
    assert collect is not None and "chunks" not in collect
    assert "frames_after" in collect and "timing" in collect

    # 显式要 chunks 时不被覆盖
    captured.clear()
    with mock.patch.object(platform_mcp, "_client", return_value=FakeClient()):
        platform_mcp.motion_run(mode="action", instruction="x", confirm=True,
                                collect=["chunks", "timing"])
    assert captured["collect"] == ["chunks", "timing"]


# ------------------------------------------------- 3. budget 与 inline 图片分离

def test_budget_bytes_ignores_inline_pixels(monkeypatch):
    monkeypatch.setattr(server, "_obs_payload", _obs_payload)
    payload, code = agent_surface.platform_read_payload({
        "sections": "frames", "include_frames": "inline", "budget_bytes": 4000})
    assert code == 200
    frames = (payload.get("sections") or {}).get("frames") or {}
    assert (frames.get("frames") or {}).get("images"), "inline 图片不应被 budget 降级"
    assert not any("降级为 refs" in str(w) for w in payload.get("warnings") or [])


# ------------------------------------------------- 4. 直驱动作台账

def test_direct_action_journal_and_read_section():
    action_ops._journal("execute", action_id="act-1", instruction="拿杯子",
                        ok=True, executed_steps=321,
                        first_command_unix_ms=1793000000000,
                        last_command_unix_ms=1793000002000)
    action_ops._journal("infer", action_id="act-2", instruction="拿杯子", ok=True)
    journal = action_ops.read_action_journal(limit=10)
    assert journal["ok"] and journal["total"] >= 2
    assert journal["rows"][0]["action_id"] == "act-2"  # 新→旧
    assert journal["rows"][1]["executed_steps"] == 321

    payload, code = agent_surface.platform_read_payload(
        {"sections": "actions", "limit": 5})
    assert code == 200
    section = (payload.get("sections") or {}).get("actions") or {}
    assert section["total"] >= 2
    assert section["rows"][0]["mode"] == "infer"


# ------------------------------------------------- 5. stop 的 wait_s 终态

def test_stop_wait_s_requests_bounded_confirmation():
    captured = {}

    def stop_payload(reason, wait_safe_stop=False, wait_s=None):
        captured["reason"] = reason
        captured["wait_safe_stop"] = wait_safe_stop
        captured["wait_s"] = wait_s
        return {"ok": True, "task_id": None, "engine_stopped": False,
                "pending": False, "terminal": True}

    def fake_srv():
        return SimpleNamespace(_stop_payload=stop_payload)

    with mock.patch.object(rap, "_srv", fake_srv):
        body, code = rap.control_rap_operation(
            "action", {"action": "stop", "params": {"wait_s": 2}})
        assert code == 200 and body["terminal"] is True
        assert captured["wait_s"] == 2.0
        assert captured["wait_safe_stop"] is False, (
            "explicit wait_s uses the scoped gateway path, not shutdown safe-stop")

        rap.control_rap_operation("action", {"action": "stop"})
        assert captured["wait_s"] is None
        assert captured["wait_safe_stop"] is False


# ------------------------------------------------- 6. rounds 图片 → 图片块

def test_round_images_turn_into_native_image_blocks():
    payload = {"ok": True, "rounds": [{"frames_after": {
        "images": [{"stream_id": "camera_front", "media_type": "image/jpeg",
                    "base64": PIXEL}]}}]}
    result = platform_mcp._with_round_images(payload)
    assert isinstance(result, list)
    # 装了 mcp 时是 FastMCP Image（.data 为 bytes），否则回 dict —— 两种都认。
    images = [item for item in result if not isinstance(item, dict)]
    assert len(images) == 1
    raw = getattr(images[0], "data", None)
    if raw is None:
        assert images[0]["data"] == PIXEL
    else:
        import base64
        assert base64.b64encode(bytes(raw)).decode("ascii") == PIXEL
    json_part = result[-1]
    assert "base64" not in json_part["rounds"][0]["frames_after"]["images"][0]
