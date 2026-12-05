"""以 origin/main 为准的原生链路守卫（VLA 执行）。

main 在 2026-09-10 明确把 chunk 对齐/裁剪整链移除：模型返回的 chunk 原样执行，
回执不再带 ``execution_alignment``。分支后来恢复过一版按实测位姿重锚的实现，
与 main 的行为相反；这里用源码守卫把「不回退到裁剪版」固化下来，避免下一次
合并 main 时又被改回去。
"""
from pathlib import Path

ROBOT_ROOT = Path(__file__).resolve().parents[1]
ROBOT_RPC = ROBOT_ROOT / "src" / "cerebellum_robot" / "robot_rpc.py"


def test_robot_rpc_executes_vla_chunks_verbatim():
    source = ROBOT_RPC.read_text()
    for forbidden in (
        "trim_action_chunk_to_current_pose",
        "execution_alignment",
        "vla_action_chunk_aligned",
    ):
        assert forbidden not in source, (
            f"robot_rpc must not reintroduce removed chunk alignment: {forbidden}"
        )


def test_chunk_alignment_module_is_gone():
    assert not (ROBOT_ROOT / "src" / "cerebellum_robot" / "action_chunk_alignment.py").exists()


def test_robodojo_eef_action_path_is_preserved():
    """RoboDojo 的 move_eef 动作是分支的必要扩展（VLA 注册表只能存 harrix）。"""
    source = ROBOT_RPC.read_text()
    assert "rap://robodojo/move-eef" in source
    assert "absolute_pose" in source
