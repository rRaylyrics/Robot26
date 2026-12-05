"""**层纯度**：切换 System0 只许换桥接配置，L2–L5 一行都不许改。

目标里那句"不需要为了不同硬件额外改我们 xr-harness 的内部实现，而是通过针对每个
system0 写好桥接配置就行"——如果内部实现里存在"按机器 id 分支"的代码，
那句话就是假的：换机器时它必然会走进另一条分支。

本模块用 AST（不是 grep）把这类耦合抓出来，逐条只认**真的会改变行为**的写法：

1. **按机器 id 比较/分支**：`if machine_id == "desktop"` / `if pid in ("mock", …)`；
   只有比较式（Compare）里出现档案 id、且式子里另有名字带
   `profile / machine / system0` 的操作数时才算命中——避免把
   `if choice == "mock"`（录制后端 native/ros2/mock）这种**同名不同义**误判。
2. **按机器 id 查表**：`PROFILES = {"desktop": …}`、`TABLE[machine_id]["desktop"]`。
3. **在 L2–L5 读机器选择环境变量**：`XR_HARNESS_MACHINE` 只许 `bindings/` 读
   （这正是历史上四个"档案声明被架空"bug 的根因：旧启动脚本、
   `Dockerfile` ENV、`vendor_*` 兜底表各自偷偷决定了用哪台机器）。

弹层纪律：本模块是 L1.5 叶子包的一部分，只依赖标准库 + `bindings.registry`，
**不 import** motion / platform / robot / plugins。
"""

from __future__ import annotations

import ast
from pathlib import Path

from . import registry as registry_mod

__all__ = [
    "LAYER_DIRS",
    "LAYER_SKIP_DIRS",
    "SOURCE_SUFFIXES",
    "iter_layer_sources",
    "scan_layer_purity",
    "describe_problems",
]

#: L2 及以上（"我们 xr-harness 的内部实现"）——换机器时这些目录应当零改动。
LAYER_DIRS = ("motion", "platform", "plugins", "robot")
#: 测试与 `__pycache__` 不参与（测试本来就该逐台机器各写一份），
#: `bindings` 是配置接缝本身（它当然知道机器档案是什么）。
LAYER_SKIP_DIRS = frozenset({"tests", "__pycache__", "bindings"})
#: 只扫 Python：TS/Web 属于 L5 展示层，不参与通道绑定。
SOURCE_SUFFIXES = (".py",)

#: 名字里带这些词的操作数，才认为"这个比较是在比机器/档案"。
_PROFILE_NAME_HINTS = ("profile", "machine", "system0")
#: 机器选择环境变量——只许 bindings/ 读。
_MACHINE_ENV_LITERAL = registry_mod.MACHINE_ENV


def _is_docstring(node: ast.AST) -> bool:
    """表达式语句位置上的裸字符串 = docstring / 说明性字符串，不算代码。"""
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
        and isinstance(node.value.value, str)


def _mentions_profile_name(node: ast.AST | None) -> bool:
    """子树里是否有名字（变量/属性/关键字参数）带 profile|machine|system0。"""
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and _has_hint(child.id):
            return True
        if isinstance(child, ast.Attribute) and _has_hint(child.attr):
            return True
        if isinstance(child, ast.keyword) and child.arg and _has_hint(child.arg):
            return True
        if isinstance(child, ast.Constant) and isinstance(child.value, str) \
                and _has_hint(child.value):
            return True
    return False


def _has_hint(text: str) -> bool:
    lowered = text.lower()
    return any(hint in lowered for hint in _PROFILE_NAME_HINTS)


def _profile_id_constants(node: ast.AST, profile_ids: frozenset[str]) -> list[ast.Constant]:
    """子树里出现的"等于某个档案 id 的字符串字面量"（含元组/集合里的）。"""
    found = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str) \
                and child.value in profile_ids:
            found.append(child)
    return found


def iter_layer_sources(root: Path | str | None = None) -> list[tuple[Path, Path]]:
    """产出 `(相对路径, 绝对路径)`，覆盖 L2–L5 里所有参与运行时的 Python 文件。"""
    base_root = Path(root) if root is not None else registry_mod.cerebellum_root()
    sources: list[tuple[Path, Path]] = []
    for layer in LAYER_DIRS:
        layer_dir = base_root / layer
        if not layer_dir.is_dir():
            continue
        for path in sorted(layer_dir.rglob("*")):
            if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
                continue
            rel = path.relative_to(base_root)
            if any(part in LAYER_SKIP_DIRS for part in rel.parts[:-1]):
                continue
            sources.append((rel, path))
    return sources


def _scan_module(rel: Path, source: str, profile_ids: frozenset[str]) -> list[str]:
    try:
        tree = ast.parse(source, filename=str(rel))
    except SyntaxError as exc:  # pragma: no cover - 语法错会先被别处抓住
        return [f"{rel}:{exc.lineno} 语法错误，无法做层纯度检查：{exc.msg}"]

    docstrings = {id(node.value) for node in ast.walk(tree) if _is_docstring(node)}
    problems: list[str] = []

    def report(node: ast.AST, why: str) -> None:
        line = getattr(node, "lineno", 0)
        segment = ast.get_source_segment(source, node) or ""
        problems.append(f"{rel}:{line} {why}：{segment.strip()[:120]}")

    for node in ast.walk(tree):
        # 1) 环境变量只许 bindings/ 读
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and node.value == _MACHINE_ENV_LITERAL and id(node) not in docstrings:
            report(node, f"L2–L5 直接引用机器选择环境变量 {_MACHINE_ENV_LITERAL}"
                         "（只许 bindings/registry.py 读）")

        # 2) 按机器 id 比较 / 分支
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if _mentions_profile_name(node) and any(
                    _profile_id_constants(operand, profile_ids) for operand in operands):
                report(node, "按机器档案 id 分支——换机器就会走另一条路")

        # 3) 按机器 id 查表：PROFILES = {"desktop": …} / TABLE[machine_id]["desktop"]
        if isinstance(node, ast.Assign) and _mentions_profile_name(node) \
                and _profile_id_constants(node.value, profile_ids):
            report(node, "用机器档案 id 做字典字面量键/取值")
        if isinstance(node, ast.Subscript) and _mentions_profile_name(node.value) \
                and _profile_id_constants(node.slice, profile_ids):
            report(node, "用机器档案 id 做查表键")
    return problems


def scan_layer_purity(root: Path | str | None = None,
                       profile_ids: list[str] | None = None) -> list[str]:
    """扫 L2–L5，返回问题列表（空 = 内部实现与机器无关）。"""
    base_root = Path(root) if root is not None else registry_mod.cerebellum_root()
    ids = frozenset(profile_ids if profile_ids is not None
                    else registry_mod.list_machine_profiles())
    problems: list[str] = []
    for rel, path in iter_layer_sources(base_root):
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:  # pragma: no cover - 读不了就如实报
            problems.append(f"{rel}: 读不动（{exc}）")
            continue
        problems.extend(_scan_module(rel, source, ids))
    return problems


def describe_problems(problems: list[str]) -> str:
    return "\n".join(f"   - {problem}" for problem in problems)
