"""POST /tasks/delete 护航：任务历史 GC 的路由层 + 域逻辑契约。

钉的行为（对应 WebUI「任务历史 → 删除所选」已解析的形状）：
- 200 {ok, deleted, skipped}——整批永不被单条失败拖成 5xx；
- run 目录 / 回放包目录 / 旧版 /tmp 日志三类工件真的被抹掉；
- 运行中的任务拒删（进 skipped，工件原样）——删活任务=机器人现场失控；
- 未知 / 非法 task_id 进 skipped 不报错；
- 组注册表同步摘名，成员清空的组整档移除（RunForm 下拉不留幽灵）；
- body 缺/坏 task_ids → 400。

通过平台 HTTP 工厂绑定回环随机端口。每个用例独立使用临时任务、录制和日志目录。
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402
from client.http_api import create_server
from data_sources import data_root
import recordings
import run_request


def _mk_run(task_id: str, *, recording: bool = False, legacy: bool = False,
            group: bool = False) -> None:
    """造一份完成态任务的最小工件集。"""
    run_dir = Path(server._run_dir(task_id))
    run_dir.mkdir(parents=True, exist_ok=True)
    run_meta = {"task_id": task_id, "verdict": "complete"}
    if group:
        run_meta.update({"group_id": f"grp-{task_id}", "group_name": "护航组"})
    (run_dir / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
    (run_dir / "vla.log").write_text('{"phase":"done"}\n', encoding="utf-8")
    (run_dir / "watcher.log").write_text('{"phase":"watcher_stop","state":"complete"}\n',
                                         encoding="utf-8")
    (run_dir / "exit.json").write_text('{"rc":0}', encoding="utf-8")
    if recording:
        rec_dir = Path(server._recording_dir(task_id))
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "manifest.json").write_text('{"status":"done"}', encoding="utf-8")
        (rec_dir / "front.mp4").write_bytes(b"video")
    if legacy:
        legacy_dir = Path(data_root.LEGACY_TASK_LOG_ROOT)
        (legacy_dir / f"vla_run_{task_id}.log").write_text("legacy vla", encoding="utf-8")
        (legacy_dir / f"vla_watch_{task_id}.log").write_text("legacy watch", encoding="utf-8")


def _tid(name: str) -> str:
    return f"run-tdel-{name}"


class TasksDeleteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        cls.httpd = create_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._log.stop()

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        legacy_dir = root / "legacy"
        legacy_dir.mkdir()
        groups_dir = root / "runs" / "_groups"
        groups_dir.mkdir(parents=True)
        self.enterContext(mock.patch.object(server, "RUNS_ROOT", str(root / "runs")))
        self.enterContext(mock.patch.object(server, "RECORDINGS_ROOT", str(root / "packages")))
        self.enterContext(mock.patch.object(recordings, "RECORDINGS_ROOT", str(root / "packages")))
        self.enterContext(mock.patch.object(run_request, "GROUPS_ROOT", str(groups_dir)))
        self.enterContext(mock.patch.object(server, "GROUPS_ROOT", str(groups_dir)))
        self.enterContext(mock.patch.object(data_root, "LEGACY_TASK_LOG_ROOT", str(legacy_dir)))

    def _post(self, path, body):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data,
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode())

    def test_delete_removes_all_artifacts(self):
        task_id = _tid("full")
        _mk_run(task_id, recording=True, legacy=True)
        code, payload = self._post("/tasks/delete", {"task_ids": [task_id]})
        self.assertEqual(code, 200)
        self.assertEqual(payload, {"ok": True, "deleted": [task_id], "skipped": []})
        self.assertFalse(Path(server._run_dir(task_id)).exists())
        self.assertFalse(Path(server._recording_dir(task_id)).exists())
        self.assertFalse((Path(data_root.LEGACY_TASK_LOG_ROOT) / f"vla_run_{task_id}.log").exists())
        self.assertFalse((Path(data_root.LEGACY_TASK_LOG_ROOT) / f"vla_watch_{task_id}.log").exists())
        # /tasks 列表也不再应出现已删任务。
        status, tasks_payload = self._get("/tasks")
        self.assertEqual(status, 200)
        self.assertNotIn(task_id, [t["task_id"] for t in tasks_payload["tasks"]])

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())

    def test_running_task_is_refused(self):
        task_id = _tid("active")
        _mk_run(task_id)
        with mock.patch.object(server, "_snapshot",
                               lambda: {"active_task_id": task_id}):
            code, payload = self._post("/tasks/delete", {"task_ids": [task_id]})
        self.assertEqual(code, 200)
        self.assertEqual(payload["deleted"], [])
        self.assertEqual(payload["skipped"],
                         [{"task_id": task_id, "reason": "任务正在运行中"}])
        self.assertTrue(Path(server._run_dir(task_id)).exists())

    def test_unknown_and_invalid_ids_are_skipped(self):
        code, payload = self._post(
            "/tasks/delete", {"task_ids": [_tid("ghost"), "..bad.."]})
        self.assertEqual(code, 200)
        self.assertEqual(payload["deleted"], [])
        reasons = {item["task_id"]: item["reason"] for item in payload["skipped"]}
        self.assertIn("没有可删除的记录", reasons[_tid("ghost")])
        self.assertEqual(reasons["..bad.."], "task_id 不合法")

    def test_mix_deleted_and_skipped_one_failure_does_not_break_batch(self):
        ok_id, ghost_id = _tid("mixok"), _tid("mixghost")
        _mk_run(ok_id)
        code, payload = self._post("/tasks/delete", {"task_ids": [ok_id, ghost_id]})
        self.assertEqual(code, 200)
        self.assertEqual(payload["deleted"], [ok_id])
        self.assertEqual([item["task_id"] for item in payload["skipped"]], [ghost_id])

    def test_group_membership_pruned_and_empty_group_removed(self):
        solo, member_a, member_b = _tid("solo"), _tid("ga"), _tid("gb")
        _mk_run(solo, group=True)
        _mk_run(member_a), _mk_run(member_b)
        solo_group = server._group_attach(f"grp-{solo}", "护航组", solo)
        other_group = server._group_attach("grp-keep", "保留组", member_a)
        server._group_attach("grp-keep", "保留组", member_b)
        # 独占组：唯一成员删除 → 组整档移除。
        self._post("/tasks/delete", {"task_ids": [solo]})
        self.assertFalse(Path(server._group_path(solo_group["group_id"])).exists())
        # 多成员组：删一名成员 → 组保留但成员表摘名。
        self._post("/tasks/delete", {"task_ids": [member_a]})
        entry = server._load_group(other_group["group_id"])
        self.assertEqual(entry["members"], [member_b])

    def test_tasks_total_reports_full_count_through_cap_backfill(self):
        """量测机常态（磁盘几百条）：/tasks 截断 50 但 total 如实；删除后列表
        被更老条目回填、长度不变，total 递减——页面据此区分「没删成」与「补位」。"""
        _, before = self._get("/tasks")
        baseline = before["total"]
        ids = [_tid(f"bulk{i:02d}") for i in range(55)]
        for tid in ids:
            _mk_run(tid)
        _, payload = self._get("/tasks")
        self.assertEqual(len(payload["tasks"]), server.TASKS_LIST_CAP)
        self.assertEqual(payload["total"], baseline + 55)
        visible = {t["task_id"] for t in payload["tasks"]}
        invisible = next(tid for tid in reversed(ids) if tid not in visible)
        code, result = self._post("/tasks/delete", {"task_ids": [invisible]})
        self.assertEqual(code, 200)
        self.assertEqual(result["deleted"], [invisible])
        _, payload2 = self._get("/tasks")
        self.assertEqual(len(payload2["tasks"]), server.TASKS_LIST_CAP)  # 回填补位
        self.assertEqual(payload2["total"], baseline + 54)  # 但真实总数真的掉了
        for tid in ids:
            if tid != invisible:
                self._post("/tasks/delete", {"task_ids": [tid]})

    def test_bad_bodies_are_400(self):
        for body in (None, {}, {"task_ids": []}, {"task_ids": [1, 2]},
                     {"task_ids": "run-x"}):
            code, payload = self._post("/tasks/delete", body)
            self.assertEqual(code, 400, f"body={body!r}")
            self.assertFalse(payload.get("ok", False))


if __name__ == "__main__":
    unittest.main()
