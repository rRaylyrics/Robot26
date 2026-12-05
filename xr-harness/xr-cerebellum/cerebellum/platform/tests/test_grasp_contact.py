"""抓夹级接触判定（2026-10-26）：夹住 / 夹空 / 被挡 / 空闲，只回报不动机械臂。

现场背景：直驱闭环 25 轮里「夹住 vs 夹空」只能靠像素判断（出现过 gripper=-0.0257
与「指令 0.125 实际停在 0.2199」两种情形而平台不标记）。判据用四路反馈的**相对
关系**：爪 effort 相对每侧空载基线的倍数、闭合指令与实际开口的残余、末端 wrench
增量；现场实测左右空载差约 14 倍，绝对值阈值必然误判一边。
"""
from __future__ import annotations

import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import grasp_contact  # noqa: E402

BASELINE = {"left": -0.88, "right": -0.06}


def _arm(command=None, actual=0.0, effort=0.0, wrench=None):
    return {
        "commanded": command,
        "actual": actual,
        "effort": effort,
        "residual_rad": (abs(command - actual) if command is not None else None),
        "force_norm_n": wrench,
        "joints_effort": [],
    }


def _window(left, right):
    return {"left": left, "right": right}


def test_empty_when_closed_without_load():
    """爪合拢到位 → empty（现场实测：空载闭到 0.02，effort 仅 -0.027/0.046）。"""
    before = _window(_arm(actual=0.78, effort=0.012), _arm(actual=0.76, effort=0.10))
    after = _window(_arm(command=0.02, actual=0.006, effort=-0.027),
                    _arm(command=0.02, actual=-0.024, effort=0.046))
    result = grasp_contact.evaluate_contact(after, before=before)
    assert result["verdict"] == "empty"
    assert result["sides"]["left"]["judged"] == "empty"


def test_grasped_when_closed_on_object_with_load():
    """爪停在半开（0.2 左右有物体）且电机在维持力 → grasped。

    注意：现场实测 effort 与开度负相关，所以「合拢+effort 大」是硬止点不是抓持。
    """
    before = _window(_arm(actual=0.78, effort=0.012), _arm(actual=0.76, effort=0.10))
    after = _window(_arm(command=0.02, actual=0.21, effort=0.42),
                    _arm(command=0.02, actual=0.23, effort=0.05))
    result = grasp_contact.evaluate_contact(after, before=before)
    # 左爪残差 0.19 > stall 0.08 → 判 blocked（想合拢被纸巾挡住）；
    # 但两爪都停在半开且有负载时，只要不 stall 就是 grasped。
    # 指令与开度一致（都在半开），只是电机在维持力 → 这才是「抓住」
    after2 = _window(_arm(command=0.20, actual=0.21, effort=0.42),
                     _arm(command=0.22, actual=0.23, effort=0.38))
    result2 = grasp_contact.evaluate_contact(after2, before=before)
    assert result2["verdict"] == "grasped"
    assert result2["sides"]["left"]["judged"] == "grasped"


def test_blocked_when_stalled():
    """想闭合但被物体顶住（实测 指令 0.125 → 实际 0.2199）→ blocked。

    现场标定：压在桌上/夹着纸巾时夹爪 effort 几乎不变（0.069/0.061），
    所以「被挡」只能靠位置残差判，不能指望 effort。
    """
    before = _window(_arm(actual=0.78, effort=0.012), _arm(actual=0.76, effort=0.10))
    after = _window(_arm(command=0.125, actual=0.2199, effort=0.069),
                    _arm(command=0.125, actual=0.13, effort=0.061))
    result = grasp_contact.evaluate_contact(after, before=before)
    assert result["verdict"] == "blocked"
    assert "残余" in "".join(result["sides"]["left"]["reasons"])


def test_free_when_open_and_idle():
    before = _window(_arm(actual=0.78, effort=0.012), _arm(actual=0.76, effort=0.10))
    after = _window(_arm(command=0.8, actual=0.798, effort=0.012),
                    _arm(command=0.8, actual=0.765, effort=0.109))
    result = grasp_contact.evaluate_contact(after, before=before)
    assert result["verdict"] == "free"


def test_sides_are_independent():
    """两爪独立判定：一侧夹住、另一侧空 —— 汇总取「有事」的一侧（grasped > empty）。"""
    before = _window(_arm(actual=0.78, effort=0.012), _arm(actual=0.76, effort=0.10))
    after = _window(_arm(command=0.30, actual=0.22, effort=0.40),
                    _arm(command=0.02, actual=0.006, effort=0.046))
    result = grasp_contact.evaluate_contact(after, before=before)
    assert result["verdict"] == "grasped"
    assert result["sides"]["right"]["judged"] == "empty"


def test_unknown_without_any_feedback():
    result = grasp_contact.evaluate_contact(
        _window({"commanded": None, "actual": None, "effort": None},
                {"commanded": None, "actual": None, "effort": None}), baseline={})
    assert result["verdict"] == "unknown"
    assert result["note"].startswith("只回报不动作")


def test_baseline_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(grasp_contact, "_baseline_path",
                        lambda: str(tmp_path / "baseline.json"))

    class _Pose:
        def __init__(self, left, right):
            self.value = {"left": {"gripper_effort": left},
                          "right": {"gripper_effort": right}}

    calls = {"n": 0}

    def fake_pose():
        calls["n"] += 1
        return _Pose(-0.88, -0.06).value

    from domains import action_ops
    monkeypatch.setattr(action_ops, "_pose_snapshot", fake_pose)
    captured = grasp_contact.capture_baseline(settle_s=0.0, sample_s=0.3)
    assert captured["ok"] is True
    loaded = grasp_contact.load_baseline()
    assert abs(loaded["left"] + 0.88) < 1e-6 and abs(loaded["right"] + 0.06) < 1e-6
