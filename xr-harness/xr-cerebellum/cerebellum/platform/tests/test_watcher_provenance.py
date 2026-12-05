"""数采溯源字段（card_id / operator_id）的 wire 契约测试。

两件事钉死：
1. task_result envelope 的 additive 语义：空值整键省略（旧消费方看到的形状
   逐字节不变），给了才写——大脑侧把 card_id×operator_id 当「任务卡片 × 执行人」
   的归因对读；
2. 两个判定头（Link VLM / 人工）必须同批声明 --card-id/--operator-id
   argv 并把值传进 send_task_result——漏一个头 = 该判定路径的数采 run 在大脑
   侧失去归因。源码扫描与 param_registry 防漏测试同一手法：读真实代码断言，
   谁漂谁红。server 侧 argv 下发（_launch_run → 判定头/ run.json / manifest /
   /tasks）由 ServerLaunchProvenanceTests 钉（批次 3b 已挂载）。
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from watcher_contract import build_task_result_envelope, send_task_result  # noqa: E402

_PLATFORM = Path(__file__).resolve().parent.parent
# 每个判定头的 (argv 声明文件, 终局邮件传参文件)。2026-09 拆分后 watcher 包的
# argv 表在 main.py、task_result 传参在 verdict_mixin.py——两处都必须带上溯源对，
# 否则该判定路径的数采 run 在大脑侧失去归因（原单文件锚点 = 一份文件里两件事）。
_JUDGE_HEADS = (
    ("watcher/main.py", "watcher/finalize_mixin.py"),
    ("human_watcher.py", "human_watcher.py"),
)


def _envelope_kwargs(**overrides):
    """最小合法 envelope 参数（溯源字段按用例覆盖）。"""
    kwargs = dict(
        task_id="run-abc", instance_id="cerebellum", brain_id="brain",
        instruction="叠毛巾", verdict="complete", reason="done",
        report="ok", started_at=0.0, stopped_by="watcher",
    )
    kwargs.update(overrides)
    return kwargs


class EnvelopeProvenanceTests(unittest.TestCase):
    def test_omitted_when_empty(self):
        # 空 = 非数采 run：整键不写，旧 wire 形状不变（additive 契约）。
        envelope = build_task_result_envelope(**_envelope_kwargs())
        self.assertNotIn("card_id", envelope)
        self.assertNotIn("operator_id", envelope)

    def test_present_when_given(self):
        envelope = build_task_result_envelope(
            **_envelope_kwargs(card_id="tc-0123456789abcdef", operator_id="op-01"))
        self.assertEqual(envelope["card_id"], "tc-0123456789abcdef")
        self.assertEqual(envelope["operator_id"], "op-01")

    def test_extra_still_wins(self):
        # extra 合入在溯源键之后：头内确需覆盖时仍走得通（与既有语义一致）。
        envelope = build_task_result_envelope(
            **_envelope_kwargs(card_id="tc-a", operator_id="op-a",
                               extra={"card_id": "tc-b"}))
        self.assertEqual(envelope["card_id"], "tc-b")

    def test_send_task_result_passes_through(self):
        sent = []

        class FakeMailer:
            def send(self, envelope):
                sent.append(envelope)
                return {"status": "sent"}

        sent_back = send_task_result(
            FakeMailer(), lambda *_: None,
            result_marker="",
            **_envelope_kwargs(card_id="tc-0123456789abcdef", operator_id="op-01"))
        self.assertEqual(sent_back["status"], "sent")
        self.assertEqual(sent[0]["card_id"], "tc-0123456789abcdef")
        self.assertEqual(sent[0]["operator_id"], "op-01")


class JudgeHeadArgvTests(unittest.TestCase):
    """两判定头同批声明 + 传参（源码扫描防漏：漏一个头当场红）。"""

    def test_all_heads_declare_and_pass_provenance(self):
        arg_decl = re.compile(r'add_argument\(\s*"--(card-id|operator-id)"')
        call_site = re.compile(
            r'(card_id|operator_id)\s*=\s*(?:getattr\(\s*self\.args|args\.|self\.args\.)')
        for argv_file, call_file in _JUDGE_HEADS:
            text = (_PLATFORM / argv_file).read_text(encoding="utf-8")
            with self.subTest(head=argv_file):
                declared = set(arg_decl.findall(text))
                self.assertEqual(
                    {"card-id", "operator-id"}, declared,
                    f"{argv_file} 未声明溯源 argv（--card-id/--operator-id）")
                passed = set(call_site.findall(
                    (_PLATFORM / call_file).read_text(encoding="utf-8")))
                self.assertEqual(
                    {"card_id", "operator_id"}, passed,
                    f"{call_file} 的 send_task_result 未传溯源字段")


class ServerLaunchProvenanceTests(unittest.TestCase):
    """批次 3b 的 server 侧挂载（源码扫描，同款手法）：

    _launch_run 把溯源对下发到**判定头** argv（human 块 + vlm(watcher.py) 块各一次
    = 恰两处），run.json/录制包 manifest/`_tasks` 透出；memory/loop 两个非判定
    子进程**不得**携带（它们不产终局邮件，带去只是噪音）。
    """

    def test_launch_forwards_argv_to_judge_heads_only(self):
        # 2026-11 拆分：argv 打包下沉 launch/providers/watcher/，host 只传上下文。
        head_dir = _PLATFORM / "launch" / "providers" / "watcher"
        text = "".join((head_dir / name).read_text(encoding="utf-8")
                       for name in ("automatic.py", "human.py"))
        launch_text = (_PLATFORM / "domains" / "run_launch.py").read_text(
            encoding="utf-8")
        # 恰两处转发：human 块 + automatic(vlm/rules) 块。
        self.assertEqual(
            text.count('watcher_cmd += ["--card-id", ctx.card_id]'), 2,
            "--card-id 应恰在 human 与 vlm 两个判定头块各一次")
        self.assertEqual(
            text.count('watcher_cmd += ["--operator-id", ctx.operator_id]'), 2,
            "--operator-id 应恰在 human 与 vlm 两个判定头块各一次")
        # 判定头以外的子进程命令（memory_cmd/loop_cmd）不含溯源 argv：出现第三处
        # 即说明有人把它塞进了非判定进程。
        self.assertNotIn('loop_cmd += ["--card-id"', launch_text)
        self.assertNotIn('memory_cmd += ["--card-id"', launch_text)
        # 发射签名收参（/run handler 以 kwargs 传入）。
        self.assertIn("card_id=None, operator_id=None", launch_text)

    def test_launch_records_pair_in_run_meta_and_recording(self):
        # 拆分后锚点随实现走（2026-09）：启动块的元数据落盘在 domains/run_launch.py，
        # /tasks 列表透出在 domains/tasks_cards.py（_task_entry）。
        launch_text = (_PLATFORM / "domains" / "run_launch.py").read_text(
            encoding="utf-8")
        tasks_text = (_PLATFORM / "domains" / "tasks_cards.py").read_text(
            encoding="utf-8")
        # run.json 初始元数据（_run_meta_patch 启动块）。
        self.assertIn('"card_id": card_id,\n        "operator_id": operator_id,',
                      launch_text)
        # /tasks 列表透出（detail = run.json）。
        self.assertIn('"card_id": detail.get("card_id")', tasks_text)
        recordings_text = (_PLATFORM / "recordings.py").read_text(encoding="utf-8")
        # 回放包 manifest：空则整个键省略（包离开本机后唯一的自证）。
        self.assertIn('**({"card_id": card_id} if card_id else {})', recordings_text)
        self.assertIn('**({"operator_id": operator_id} if operator_id else {})',
                      recordings_text)


if __name__ == "__main__":
    unittest.main()
