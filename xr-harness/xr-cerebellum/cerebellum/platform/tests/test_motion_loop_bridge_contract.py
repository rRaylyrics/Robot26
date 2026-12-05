"""Keep the platform motion loop aligned with ToolsetBridge's public calls."""
import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MOTION_LOOP = ROOT / "motion_loop.py"
BRIDGE = ROOT.parent / "robot" / "src" / "cerebellum_robot" / "bridge.py"


def _bridge_keywords(method_name):
    tree = ast.parse(BRIDGE.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ToolsetBridge":
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name == method_name:
                    return {
                        arg.arg
                        for arg in (*member.args.args[1:], *member.args.kwonlyargs)
                    }
    raise AssertionError(f"ToolsetBridge.{method_name} not found")


class MotionLoopBridgeContractTests(unittest.TestCase):
    def test_vla_execute_call_keywords_match_bridge(self):
        tree = ast.parse(MOTION_LOOP.read_text())
        methods = {"vla_infer_and_execute", "vla_execute_prepared"}
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in methods
        ]
        self.assertTrue(calls)
        for call in calls:
            supplied = {keyword.arg for keyword in call.keywords if keyword.arg}
            unsupported = supplied - _bridge_keywords(call.func.attr)
            self.assertFalse(
                unsupported,
                f"motion_loop:{call.lineno} passes unsupported {call.func.attr} "
                f"keywords: {sorted(unsupported)}",
            )

    def test_removed_chunk_alignment_is_not_reintroduced(self):
        source = MOTION_LOOP.read_text()
        for legacy in (
            "align_to_current_pose",
            "alignment_arms",
            "alignment_max_discarded_steps",
            "execution_alignment",
        ):
            self.assertNotIn(legacy, source)


if __name__ == "__main__":
    unittest.main()
