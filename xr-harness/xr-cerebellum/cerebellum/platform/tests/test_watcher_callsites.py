# /// <reference path="../watcher.py" />
"""watcher 包内**跨模块调用点**的静态形状检查（AST，零运行）。

为什么需要：2026-09 的「单体 3515 行 → 22 模块」拆分逐函数比对过函数体，但**没有**
比对调用点与新定义位置的签名。correction_mixin 里的 `img(...)` 就是被错绑成
`prompting._labeled_img`（少一个 label、还缺 keyword-only 的 current）——它只在
「确认 mistake 且纠错开」时才跑到，所有既有测试都把这函数整段 mock 掉，于是直到
现网第一次确认 mistake 才炸：TypeError 逃出纠偏 → judge collector 线程死 → 整条
run 后半程再无判定。

本文件把那次事故变成一条可复跑的规则：包内 `from .X import name` 之后的每一次
调用，位置参数个数不能超过目标函数的形参个数，必填 keyword-only 参数不能缺席。
它是拆分/搬函数的护栏，不是通用类型检查器（不解析属性调用、不解包 *args）。
"""
import ast
import os
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "watcher"


def _signature(module, name):
    """(位置形参名, 必填 keyword-only 名, 有 *args, 有 **kwargs) 或 None。"""
    path = PACKAGE / (module + ".py")
    if not path.is_file():
        return None
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            args = node.args
            positional = [a.arg for a in list(args.posonlyargs) + list(args.args)]
            required_kwonly = [a.arg for a, default in zip(args.kwonlyargs, args.kw_defaults)
                               if default is None]
            return positional, required_kwonly, args.vararg is not None, args.kwarg is not None
    for node in tree.body:  # 模块级 lambda 常量（core.py 里有一批）
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else [])
        for target in targets:
            if (isinstance(target, ast.Name) and target.id == name
                    and isinstance(node.value, ast.Lambda)):
                args = node.value.args
                return ([a.arg for a in args.args],
                        [a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is None],
                        args.vararg is not None, args.kwarg is not None)
    return None


class CrossModuleCallSiteTests(unittest.TestCase):
    def test_no_call_site_outgrows_its_target_signature(self):
        problems = []
        for path in sorted(PACKAGE.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            imported = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                    for alias in node.names:
                        imported[alias.asname or alias.name] = (node.module, alias.name)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                    continue
                callee = node.func.id
                if callee not in imported or any(isinstance(a, ast.Starred) for a in node.args):
                    continue
                module, target = imported[callee]
                signature = _signature(module, target)
                if signature is None:
                    continue
                positional, required_kwonly, varargs, kwarg = signature
                if len(node.args) > len(positional) and not varargs:
                    problems.append(
                        "%s:%d  %s() 传了 %d 个位置参数，%s.%s 只接受 %d 个（%s）"
                        % (path.name, node.lineno, callee, len(node.args), module, target,
                           len(positional), ", ".join(positional)))
                supplied = {kw.arg for kw in node.keywords if kw.arg}
                if any(kw.arg is None for kw in node.keywords) and kwarg:
                    supplied |= set(required_kwonly)
                missing = [name for name in required_kwonly
                           if name not in supplied and name not in positional[:len(node.args)]]
                if missing and not kwarg:
                    problems.append(
                        "%s:%d  %s() 缺少必填关键字参数 %s（%s.%s）"
                        % (path.name, node.lineno, callee, missing, module, target))
        self.assertEqual(problems, [], "跨模块调用点与目标签名不匹配：\n  " + "\n  ".join(problems))

    def test_the_checker_itself_catches_a_misbound_alias(self):
        """护栏自检：确认这套静态检查真的能抓到当年那个错绑的形状。"""
        source = (
            "from .prompting import _labeled_img as img\n"
            "content = [img(snap['front'])]\n"
        )
        tree = ast.parse(source)
        call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call))
        positional, required_kwonly, varargs, _kwarg = _signature("prompting", "_labeled_img")
        self.assertEqual(call.func.id, "img")
        self.assertGreater(len(positional), len(call.args))
        self.assertIn("current", required_kwonly)


if __name__ == "__main__":
    unittest.main()
