"""**层纯度门**：切换 System0 只许换桥接配置，L2–L5 一行都不许改。

对应目标原话——"不需要为了不同硬件额外改我们 xr-harness 的内部实现，而是通过针对每个
system0 写好桥接配置就行"。这里把"不许改"变成可执行的断言：

* **真树必须干净**：`motion/ platform/ plugins/ robot/` 里没有"按机器 id 分支/查表"，
  也没有人抢读 `XR_HARNESS_MACHINE`（只许 `bindings/registry.py` 读）；
* **检测器本身要能抓到**：用合成源码验证四类坏写法都会命中，且**同名不同义**
  的写法（`if choice == "mock"` 指录制后端）不会误报。

判定用 AST 而不是 grep：注释和文档字符串里提机器 id 是说明，不是耦合。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import profile_purity  # noqa: E402
from bindings import registry as registry_mod  # noqa: E402

PROFILE_IDS = ["desktop", "gateway-http", "mock"]


def _scan_source(tmp_path: Path, name: str, source: str) -> list[str]:
    """把一段源码放进合成树的 motion/ 里扫一遍。"""
    target = tmp_path / "motion" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    return profile_purity.scan_layer_purity(tmp_path, PROFILE_IDS)


# --------------------------------------------------------------------------
# 真树：内部实现与机器无关
# --------------------------------------------------------------------------

def test_real_tree_has_no_machine_specific_branching():
    problems = profile_purity.scan_layer_purity()
    assert problems == [], "L2–L5 出现按机器 id 分支：\n" + "\n".join(problems)


def test_env_mentions_outside_bindings_stay_documentary():
    """`XR_HARNESS_MACHINE` 只许 `bindings/` 读；L2–L5 里只允许"说明性提到"。

    "读"由上面的 AST 门判定（docstring/注释不算代码）；这里再钉一份**清单**：
    提到它的 L2–L5 文件必须恰好是下面列出的 docstring，多一个就说明有人新写了
    一处"自己决定用哪台机器"的代码，必须走 review 而不是悄悄生效。
    历史上四个"档案声明被架空"的 bug（旧启动脚本顶掉 `--backend`、
    `Dockerfile` ENV、`vendor_*` 兜底表、`vendor_*` 把档案映射当 id）全在这一类。
    """
    allowlist = {
        "motion/backend/adapters/mock.py": "docstring 解释 XR_HARNESS_MACHINE=mock 演练档案",
    }
    mentioned = {
        str(rel) for rel, path in profile_purity.iter_layer_sources()
        if registry_mod.MACHINE_ENV in path.read_text(encoding="utf-8")
    }
    assert mentioned == set(allowlist), (
        f"提到 {registry_mod.MACHINE_ENV} 的 L2–L5 文件变了："
        f"新增 {sorted(mentioned - set(allowlist))}，"
        f"消失 {sorted(set(allowlist) - mentioned)}")


def test_scanned_layers_are_the_ones_the_drill_announces():
    assert profile_purity.LAYER_DIRS == ("motion", "platform", "plugins", "robot")
    rels = [str(rel) for rel, _ in profile_purity.iter_layer_sources()]
    assert rels, "层纯度扫描一个文件都没扫到——路径错了"
    assert any(rel.startswith("motion/") for rel in rels)
    assert any(rel.startswith("platform/") for rel in rels)
    assert any(rel.startswith("plugins/") for rel in rels)
    # 测试与 bindings/（配置接缝本身）不在扫描范围
    assert not any("/tests/" in rel or rel.startswith("bindings/") for rel in rels)


# --------------------------------------------------------------------------
# 检测器：坏写法必须命中
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name,source,keyword", [
    ("branch_eq.py", 'def f(machine_id):\n    if machine_id == "desktop":\n        return 1\n', "分支"),
    ("branch_in.py", 'def f(profile_id):\n    if profile_id in ("desktop", "mock"):\n        return 1\n', "分支"),
    ("table.py", 'PROFILES = {"desktop": {"a": 1}}\n', "字典"),
    ("lookup.py", 'def f(machine_id, table):\n    return table[machine_id]["desktop"]\n', "查表"),
    ("env.py", 'import os\n\n\ndef f():\n    return os.environ.get("XR_HARNESS_MACHINE")\n', "环境变量"),
])
def test_detector_catches_machine_coupling(tmp_path, name, source, keyword):
    problems = _scan_source(tmp_path, name, source)
    assert problems, f"{name} 没被抓到"
    assert any(keyword in problem for problem in problems), problems


# --------------------------------------------------------------------------
# 检测器：同名不同义 / 说明性文字不许误报
# --------------------------------------------------------------------------

def test_same_word_different_meaning_is_not_a_violation(tmp_path):
    """录制后端选择就叫 mock（native/ros2/mock），跟机器档案 id 同名不同义。"""
    source = (
        "def pick(choice):\n"
        '    if choice == "mock":\n'
        "        return None\n"
        "    return choice\n"
    )
    assert _scan_source(tmp_path, "record_backend.py", source) == []


def test_docstring_and_comment_mentions_are_fine(tmp_path):
    source = (
        '"""本模块在 XR_HARNESS_MACHINE=desktop 下工作（说明性文字，不是耦合）。"""\n'
        "# 换机器时档案里写 desktop / gateway-http / mock 都行\n"
        "VALUE = 1\n"
    )
    assert _scan_source(tmp_path, "notes.py", source) == []


def test_unrelated_comparison_with_same_string_is_fine(tmp_path):
    source = (
        "def f(kind):\n"
        '    if kind == "mock":\n'
        "        return 0\n"
        "    return 1\n"
    )
    assert _scan_source(tmp_path, "unrelated.py", source) == []


def test_syntax_error_is_reported_not_swallowed(tmp_path):
    problems = _scan_source(tmp_path, "broken.py", "def f(:\n")
    assert problems and "语法错误" in problems[0]


def test_profile_ids_come_from_the_profiles_directory():
    ids = registry_mod.list_machine_profiles()
    assert "desktop" in ids and "mock" in ids
    assert registry_mod.cerebellum_root().name == "cerebellum"
