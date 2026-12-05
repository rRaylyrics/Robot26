"""一个请求只能有一份响应：重复响应必须被丢弃，而不是粘在真响应后面。

现场（2026-09-11，操作员点「终止」）：

    终止请求失败: JSON.parse: unexpected non-whitespace character after JSON
    data at line 1 column 211 of the JSON data

成因：routes/ 拆分后多个域方法以裸 `return` 结束（返回 None），调度器
`_post_domain_routes` 据此认为「没处理」，继续往下走到
`_send(404, {"error": "not found"})` —— 同一个请求写了两份响应。浏览器在部分
路径上把 404 体（22 字节）粘在真响应（189 字节）后面，211 正好是两段之和。

本文件钉两层：
1. 行为层：`_send` / `_send_bytes` / `_send_file` 第二次调用零字节、只记账；
   `_handled` 把「已发过响应」也算已处理（裸 return 不再触发兜底 404）。
2. 结构层：routes/ 域方法里不许再有「`_send(...)` 紧跟裸 `return`」的写法；
   调度器调用域方法时必须经 `_handled` 包装。
"""

import ast
import io
import re
import sys
import unittest
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import perf_timeline  # noqa: E402
from routes.response_mixin import ResponseMixin  # noqa: E402

ROUTES_DIR = PLATFORM_DIR / "routes"
server = None


def setUpModule():
    global server
    import server as _server  # noqa: WPS433

    server = _server


class _FakeHandler(ResponseMixin):
    """只装 _send/_send_bytes 需要的骨架；socket 换成内存缓冲。"""

    def __init__(self):
        self.command = "POST"
        self.path = "/cerebellum/terminate"
        self.headers = {}
        self._response_started = False
        self._timing_started_ns = perf_timeline.now_ns()
        self._timing_request_id = "http-test0000000000"
        self.wfile = io.BytesIO()
        self.statuses: list[int] = []

    def send_response(self, code, message=None):  # noqa: D102
        self.statuses.append(int(code))

    def send_header(self, keyword, value):  # noqa: D102 - 头不重要
        pass

    def end_headers(self):  # noqa: D102
        pass

    def _request_run_id(self):  # noqa: D102
        return None


class SingleResponseTest(unittest.TestCase):
    def test_second_send_writes_nothing(self):
        h = _FakeHandler()
        h._send(200, {"ok": True, "pending": True})
        first = h.wfile.getvalue()
        self.assertTrue(first)
        self.assertEqual(h.statuses, [200])

        h._send(404, {"error": "not found"})   # 拆分后裸 return 造成的兜底 404

        self.assertEqual(h.wfile.getvalue(), first, "重复响应不许再写一个字节")
        self.assertEqual(h.statuses, [200], "也不许再发状态行")

    def test_second_send_bytes_writes_nothing(self):
        h = _FakeHandler()
        h._send(200, {"ok": True})
        first = h.wfile.getvalue()
        h._send_bytes(b"second", "application/json")
        self.assertEqual(h.wfile.getvalue(), first)
        self.assertEqual(h.statuses, [200])

    def test_handled_treats_a_sent_response_as_handled(self):
        h = _FakeHandler()
        self.assertFalse(h._handled(None), "还没发响应、域方法也返回 None → 未处理")
        self.assertFalse(h._handled(False))
        self.assertTrue(h._handled(True))
        h._send(200, {"ok": True})
        self.assertTrue(h._handled(None), "已发过响应 → 必须算已处理（裸 return 的域方法）")

    def test_json_body_is_not_concatenated_with_a_second_document(self):
        """复刻现场：真响应 + 兜底 404 —— 解析出来必须是**一个** JSON 对象。"""

        import json

        h = _FakeHandler()
        h._send(200, {"ok": True, "pending": True, "task_id": "run-x",
                      "safe_stop": {"ok": None, "pending": True}})
        h._send(404, {"error": "not found"})
        body = h.wfile.getvalue().decode()
        parsed = json.loads(body)  # 拼接与否在这里就会炸
        self.assertEqual(parsed["task_id"], "run-x")
        self.assertNotIn("not found", body)


class RouteContractTest(unittest.TestCase):
    """结构不变量：域方法自己声明「已处理」，调度器调用处也兜一层 `_handled`。"""

    # 由 _do_POST_unlocked 顺序分发的五个域（调用点都经 _handled 包装）。
    # api_v1_post_mixin 不在其列：它的调用点发完就 return，不会落到兜底 404。
    DOMAIN_FILES = [
        "run_control_mixin.py", "cards_mixin.py", "vla_mixin.py",
        "system_mixin.py", "control_plane_mixin.py",
    ]
    DISPATCHED = ("_post_cards", "_post_vla", "_post_system",
                  "_post_run_control", "_post_control_plane")

    def test_domain_methods_never_end_with_a_bare_return(self):
        offenders = []
        for name in self.DOMAIN_FILES:
            tree = ast.parse((ROUTES_DIR / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Return) and node.value is None):
                    offenders.append(f"{name}:{node.lineno}")
        self.assertEqual(
            offenders, [],
            "域方法只允许 return True（已处理）或自然落到末尾（未处理）；"
            "裸 return 会让调度器误判未处理，再发一个 404 —— 两份响应体会被"
            "客户端粘在一起（2026-09-11「终止」按钮 JSON.parse 报错现场）",
        )

    def test_dispatcher_wraps_domain_calls_in_handled(self):
        text = (ROUTES_DIR / "post_dispatch_mixin.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        guarded_args = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "_handled"):
                for arg in node.args:
                    guarded_args.add(id(arg))
        seen = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in self.DISPATCHED):
                seen.append(node.func.attr)
                self.assertIn(
                    id(node), guarded_args,
                    f"{node.func.attr} 的调用点必须写成 "
                    f"self._handled(self.{node.func.attr}(...))（第 {node.lineno} 行）")
        self.assertEqual(sorted(seen), sorted(self.DISPATCHED),
                         "五个域的调用点都要在，测试本身不许失效")


if __name__ == "__main__":
    unittest.main()
