"""Brain-owned long-term memory interface tests."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import memory_lane  # noqa: E402
# 长期记忆桥已平移 long_memory.py（Step 4/4 拆分）：收件端写入口与快照读取
# 直接对域模块断言；重绑定型补丁（LONG_MEMORY_ROOT 落盘隔离）必须打在新模块上
# ——re-export 不随重绑定生效（见 server 侧 import 别名注释）。
import long_memory  # noqa: E402
import server  # noqa: E402
from memory_lane import MemoryLane, bridge_write  # noqa: E402


def _frames(count=3, ts=1787576400.0):
    """Capture snapshots in the shape grab_snapshot() produces (real JPEG)."""
    import base64
    import io
    from PIL import Image
    out = []
    for i in range(max(count, 3)):
        buffer = io.BytesIO()
        Image.new("RGB", (160, 120), (180, 60, 60)).save(buffer, format="JPEG", quality=80)
        body = base64.b64encode(buffer.getvalue()).decode("ascii")
        out.append({"ts": ts + i, "front": body, "left": body, "right": body})
    return out


class _FakeMailer:
    def __init__(self):
        self.sent = []

    def send(self, payload):
        self.sent.append(payload)
        return {"status": "sent", "payload": payload}


class ServerInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._root = long_memory.LONG_MEMORY_ROOT
        long_memory.LONG_MEMORY_ROOT = str(Path(self.tmp.name) / "long_memory")

    def tearDown(self):
        long_memory.LONG_MEMORY_ROOT = self._root
        self.tmp.cleanup()

    def _mail(self, **patch):
        payload = {
            "message_id": "<m1@brain>", "from": "brain:main",
            "to": "cerebellum:platform", "event": "long_memory_update",
            "memory_scope": "brain-super-task", "text": "阶段一：红笔已进入白筐",
            "task": "整理整个实验室", "instructions": ["整理桌面", "清理地面"],
        }
        payload.update(patch)
        return payload

    def test_mail_updates_brain_owned_replica(self):
        result, code = long_memory._memory_long_mail(self._mail())
        self.assertEqual(code, 200)
        self.assertEqual(result["protocol"], "xr-mail")
        self.assertEqual(result["protocol_version"], 1)
        self.assertEqual(result["updated_by"], "brain")
        self.assertEqual(result["seq"], 1)
        snap = long_memory._memory_long_snapshot("brain-super-task")
        self.assertEqual(snap["text"], "阶段一：红笔已进入白筐")
        self.assertEqual(snap["updated_by"], "brain")

    def test_second_mail_replaces_full_text_and_increments_seq(self):
        long_memory._memory_long_mail(self._mail())
        result, code = long_memory._memory_long_mail(
            self._mail(message_id="<m2@brain>", text="阶段二：桌面已清空"))
        self.assertEqual(code, 200)
        self.assertEqual(result["seq"], 2)
        self.assertEqual(long_memory._memory_long_snapshot("brain-super-task")["text"],
                         "阶段二：桌面已清空")

    def test_rejects_non_mail_or_invalid_scope(self):
        self.assertEqual(long_memory._memory_long_mail({"event": "long_memory_update"})[1], 400)
        self.assertEqual(long_memory._memory_long_mail(self._mail(memory_scope="../escape"))[1], 400)

    def test_protocol_metadata_is_optional_but_opted_in_future_versions_are_rejected(self):
        result, code = long_memory._memory_long_mail(self._mail(protocol="xr-mail", protocol_version=1))
        self.assertEqual(code, 200)
        self.assertEqual(result["seq"], 1)
        self.assertEqual(long_memory._memory_long_mail(
            self._mail(message_id="<future@brain>", protocol="xr-mail", protocol_version=2))[1], 400)
        self.assertEqual(long_memory._memory_long_mail(
            self._mail(message_id="<other@brain>", protocol="other-mail", protocol_version=1))[1], 400)

    def test_snapshot_unknown_scope_is_empty_and_read_only(self):
        snap = long_memory._memory_long_snapshot("brain-never")
        self.assertEqual(snap["text"], "")
        self.assertEqual(snap["seq"], 0)
        self.assertFalse(Path(long_memory.LONG_MEMORY_ROOT, "brain-never.txt").exists())


class LaneReplicaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stop_file = str(Path(self.tmp.name) / "stop")
        self.scope = "brain-super-task"
        self.txt_path = Path(self.tmp.name) / f"{self.scope}.txt"
        self.meta_path = Path(self.tmp.name) / f"{self.scope}.meta.json"
        self.events = []
        self.mailer = _FakeMailer()
        self._k3 = memory_lane.k3_call

        def fake_k3(base_url, model, key, content, **kwargs):
            image_count = sum(part.get("type") == "image_url" for part in content)
            if not image_count:
                raise AssertionError("brain-owned bridge must not run long compression")
            # 叙述 = 纯文本（不再有 JSON 台账）；监视核对才是要 JSON 的那一次。
            text = " ".join(str(part.get("text") or "") for part in content)
            if "监视规则" in text:
                return json.dumps({"alerts": []}), 0.01, "stop"
            return "过程摘要", 0.01, "stop"

        memory_lane.k3_call = fake_k3

    def tearDown(self):
        memory_lane.k3_call = self._k3
        self.tmp.cleanup()

    def _lane(self):
        return MemoryLane(
            instruction="把红笔放入白筐", mid_term_s=0.01, window_s=2.0, mid_frames=3,
            long_term_midterms=1, vlm_base_url="http://vlm", vlm_model="kimi-k3",
            vlm_api_key="k", thinking=lambda lane: False,
            robot_address="127.0.0.1:1", stop_file=self.stop_file,
            frame_provider=lambda n: _frames(n), mailer=self.mailer,
            task_id="run-1", brain_id="brain", instance_id="test",
            event_log=self.events.append, long_memory_file=self.txt_path,
            long_meta_file=self.meta_path,
        )

    def _run_until(self, lane, condition, timeout=5.0):
        thread = threading.Thread(target=lane.run, daemon=True)
        thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline and not condition():
            time.sleep(0.01)
        Path(self.stop_file).touch()
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())

    def test_lane_reads_replica_and_never_overwrites_it(self):
        bridge_write(self.txt_path, self.meta_path, "大脑权威阶段记忆", "brain")
        lane = self._lane()
        self.assertEqual(lane.long_term_snapshot(), "大脑权威阶段记忆")
        self._run_until(lane, lambda: len(self.mailer.sent) >= 2)
        self.assertEqual(self.txt_path.read_text(encoding="utf-8"), "大脑权威阶段记忆")
        self.assertFalse(any(event.get("phase") == "long_summary" for event in self.events))
        self.assertTrue(all(mail["tier"] == "mid" for mail in self.mailer.sent))

    def test_mid_mail_is_scoped_narrative_across_plan_steps(self):
        lane = self._lane()
        lane.mid_terms.append("上一子步过程")
        lane.set_instruction("把蓝笔放入白筐")
        self.assertEqual(lane.mid_term_snapshot(), ["上一子步过程"])
        self._run_until(lane, lambda: bool(self.mailer.sent))
        mail = self.mailer.sent[0]
        self.assertEqual(mail["memory_scope"], self.scope)
        self.assertEqual(mail["mid_seq"], 1)
        self.assertEqual(mail["instruction"], "把蓝笔放入白筐")


if __name__ == "__main__":
    unittest.main()
