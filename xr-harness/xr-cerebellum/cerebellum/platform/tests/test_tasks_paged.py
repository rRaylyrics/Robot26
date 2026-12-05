"""GET /tasks?offset=&limit= 行级分页护航（WebUI「任务历史」翻页自动加载）。

钉的行为：
- 带 offset/limit → {rows, total_rows, total_tasks}，非旧契约 {tasks, total}；
- 顶层行切片：组行算 1 行、组员不占页额、组永不被拆到两页；
- 行按 updated_at 倒序、组内成员按 started_at 正序（故事线）；
- 组名/闭合态取注册表 canonical 值；成员尽数随行返回（接续回放 playlist 完整）；
- offset 越过末尾 → 空 rows，total_rows 仍如实；limit 超上限被钳住不报错；
- 无查询参数仍是旧契约（截断 50 + total），老客户端零感知；
- do_GET 确实把 query 串递给了 _tasks_payload（路由层一行护航）。

域函数直测 + 独一份临时根：server.py 的全局 RUNS_ROOT / RECORDINGS_ROOT /
GROUPS_ROOT 用 mock.patch 指向本类的 TemporaryDirectory——测试套件全体共享
同一个已 import 的 server 模块（env 重定向只有首个 import 者生效），既读
磁盘又断言全量计数/排序的用例必须自成一册。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import recordings  # noqa: E402
import server  # noqa: E402


class TasksPagedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._root = tempfile.TemporaryDirectory()
        base = Path(cls._root.name)
        cls._patches = [
            mock.patch.object(server, "RUNS_ROOT", str(base / "runs")),
            mock.patch.object(server, "RECORDINGS_ROOT", str(base / "packages")),
            # recordings._recording_dir 读本模块自己的 RECORDINGS_ROOT（server 的
            # 同名键只是 import 别名）——包路径两侧都要重定向。
            mock.patch.object(recordings, "RECORDINGS_ROOT",
                              str(base / "packages")),
            mock.patch.object(server, "GROUPS_ROOT", str(base / "runs" / "_groups")),
        ]
        for patch in cls._patches:
            patch.start()
        # 30 条零散（mtime 1..30，最新 = 最大 mtime）+ 一个 3 段组（mtime 13.5/14.5/15.5，
        # 组行 updated_at = 15.5 → 落在零散 16 与 15 之间的故事线位置）。
        for i in range(1, 31):
            cls._mk_run(f"run-paged-solo-{i:02d}", mtime=float(i), started_at=float(i))
        for j, mtime in enumerate((13.5, 14.5, 15.5), start=1):
            cls._mk_run(f"run-paged-grp-{j:02d}", mtime=mtime, started_at=float(j),
                        group_id="grp-paged-a", stale_name="旧快照名")
        cls._mk_group("grp-paged-a",
                      [f"run-paged-grp-{j:02d}" for j in range(1, 4)],
                      name="注册表权威名", closed=True, updated_at=15.5)
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._log.stop()
        for patch in cls._patches:
            patch.stop()
        cls._root.cleanup()

    @staticmethod
    def _mk_run(task_id: str, *, mtime: float, started_at: float,
                group_id: str | None = None, stale_name: str | None = None) -> None:
        """造一份完成态任务工件；文件 mtime 与 started_at 钉死，排序才确定。"""
        run_dir = Path(server._run_dir(task_id))
        run_dir.mkdir(parents=True, exist_ok=True)
        run_meta = {"task_id": task_id, "verdict": "complete", "started_at": started_at}
        if group_id:
            run_meta["group_id"] = group_id
            if stale_name:
                run_meta["group_name"] = stale_name
        (run_dir / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
        for name in ("vla.log", "watcher.log"):
            path = run_dir / name
            path.write_text('{"phase":"done"}\n', encoding="utf-8")
            os.utime(path, (mtime, mtime))

    @staticmethod
    def _mk_group(group_id: str, members: list[str], *, name: str,
                  closed: bool, updated_at: float) -> None:
        Path(server.GROUPS_ROOT).mkdir(parents=True, exist_ok=True)
        entry = {
            "group_id": group_id,
            "name": name,
            "created_at": updated_at,
            "updated_at": updated_at,
            "closed_at": updated_at if closed else None,
            "members": members,
        }
        (Path(server.GROUPS_ROOT) / f"{group_id}.json").write_text(
            json.dumps(entry), encoding="utf-8")

    def test_paged_shape_and_counts(self):
        payload = server._tasks_payload("offset=0&limit=10")
        self.assertNotIn("tasks", payload)
        self.assertEqual(payload["total_tasks"], 33)
        # 行数 = 30 零散行 + 1 组行 = 31（3 个组员不占页额）。
        self.assertEqual(payload["total_rows"], 31)
        self.assertEqual(len(payload["rows"]), 10)

    def test_group_row_is_never_split_and_members_ordered(self):
        payload = server._tasks_payload("offset=0&limit=31")
        group_rows = [r for r in payload["rows"] if r["kind"] == "group"]
        self.assertEqual(len(group_rows), 1)
        row = group_rows[0]
        self.assertEqual(row["group_id"], "grp-paged-a")
        # 注册表名字是 canonical（run.json 的 group_name 只是快照兜底）。
        self.assertEqual(row["name"], "注册表权威名")
        self.assertTrue(row["closed"])
        # 接续回放 playlist：成员尽数随行，内部时间正序。
        self.assertEqual([t["task_id"] for t in row["tasks"]],
                         [f"run-paged-grp-{j:02d}" for j in range(1, 4)])
        self.assertEqual(row["tasks"][0]["verdict"], "complete")

    def test_rows_sorted_newest_first_and_group_positioned_by_newest_member(self):
        full = server._tasks_payload("offset=0&limit=31")
        ids = [r["task"]["task_id"] if r["kind"] == "task" else r["group_id"]
               for r in full["rows"]]
        self.assertEqual(ids[:3], ["run-paged-solo-30", "run-paged-solo-29",
                                   "run-paged-solo-28"])
        grp_at = ids.index("grp-paged-a")
        self.assertEqual(ids[grp_at - 1], "run-paged-solo-16")
        self.assertEqual(ids[grp_at + 1], "run-paged-solo-15")

    def test_offset_beyond_end_returns_empty_page(self):
        payload = server._tasks_payload("offset=31&limit=10")
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["total_rows"], 31)

    def test_limit_is_clamped_not_rejected(self):
        payload = server._tasks_payload(
            f"offset=0&limit={server.TASKS_PAGE_LIMIT_MAX + 500}")
        self.assertLessEqual(len(payload["rows"]), server.TASKS_PAGE_LIMIT_MAX)

    def test_no_params_is_legacy_contract(self):
        payload = server._tasks_payload("")
        self.assertIn("tasks", payload)
        self.assertEqual(payload["total"], 33)
        self.assertLessEqual(len(payload["tasks"]), server.TASKS_LIST_CAP)

    def _mk_sized_package(self, task_id, *, mtime, manifest_extra):
        """造一份带已知体量文件的录制包；manifest mtime 钉最老——本类按
        updated_at 倒序的排序断言（在字母序更靠后的用例里）不受新增任务
        扰动。"""
        pkg = Path(server.RECORDINGS_ROOT) / task_id
        (pkg / "frames" / "s1").mkdir(parents=True, exist_ok=True)
        (pkg / "front.mp4").write_bytes(b"\0" * 1500)
        (pkg / "frames" / "s1" / "camera_front.jpg").write_bytes(b"\0" * 700)
        (pkg / f"{task_id}.zip").write_bytes(b"\0" * 900)
        manifest_path = pkg / "manifest.json"
        manifest_path.write_text(
            json.dumps({"status": "ready", **manifest_extra}), encoding="utf-8")
        os.utime(manifest_path, (mtime, mtime))
        return pkg

    def test_recording_package_bytes_fallback_walk_old_package(self):
        # 旧包 manifest 无 package_bytes 键 → 走目录补算（帧/视频/zip 全量），
        # 任务历史「包大小」列不依赖新 finalize。
        task_id = "run-paged-solo-size-old"
        self._mk_run(task_id, mtime=0.5, started_at=0.5)
        pkg = self._mk_sized_package(task_id, mtime=0.5, manifest_extra={})
        expected = sum(p.stat().st_size for p in pkg.rglob("*") if p.is_file())
        payload = server._tasks_payload("offset=0&limit=60")
        entries = {row["task"]["task_id"]: row["task"]
                   for row in payload["rows"] if row["kind"] == "task"}
        rec = entries[task_id]["recording"]
        self.assertEqual(rec["package_bytes"], expected)

    def test_recording_package_bytes_from_manifest_new_package(self):
        # 新包 manifest 已随 finalize 落 package_bytes → 列表直读（不补算：
        # 盘面对不上号也照 manifest 值出契约）。
        task_id = "run-paged-solo-size-new"
        self._mk_run(task_id, mtime=0.6, started_at=0.6)
        pkg = Path(server.RECORDINGS_ROOT) / task_id
        pkg.mkdir(parents=True, exist_ok=True)
        manifest_path = pkg / "manifest.json"
        manifest_path.write_text(
            json.dumps({"status": "ready", "package_bytes": 424242}),
            encoding="utf-8")
        os.utime(manifest_path, (0.6, 0.6))
        payload = server._tasks_payload("offset=0&limit=60")
        entries = {row["task"]["task_id"]: row["task"]
                   for row in payload["rows"] if row["kind"] == "task"}
        rec = entries[task_id]["recording"]
        self.assertEqual(rec["package_bytes"], 424242)

    def test_route_forwards_query_string(self):
        with urllib.request.urlopen(f"{self.base}/tasks?offset=0&limit=2", timeout=10) as resp:
            payload = json.loads(resp.read().decode())
        self.assertIn("rows", payload)
        self.assertEqual(len(payload["rows"]), 2)

    # ── 全库排序 + 元数据缓存（2026-09-16）────────────────────────────────

    @staticmethod
    def _top_ids(payload):
        return [r.get("name") or (r.get("task") or {}).get("task_id")
                for r in payload["rows"]]

    def test_sort_by_task_id_is_global_across_pages(self):
        payload = server._tasks_payload("offset=0&limit=5&sort=task_id&order=asc")
        ids = self._top_ids(payload)
        self.assertEqual(ids, sorted(ids)[:5])
        # 全库升序的头部不是 mtime 头部（默认序按 mtime 倒序）。
        self.assertNotEqual(ids, self._top_ids(
            server._tasks_payload("offset=0&limit=5")))
        # 翻页连续性：第二页紧接第一页。
        page2 = server._tasks_payload("offset=5&limit=5&sort=task_id&order=asc")
        ids2 = self._top_ids(page2)
        self.assertEqual(ids + ids2,
                         sorted(self._top_ids(
                             server._tasks_payload(
                                 "offset=0&limit=31&sort=task_id&order=asc")))[:10])

    def test_sort_by_package_bytes_desc(self):
        # 造两份大小差一个量级的包：大包任务应排最前（组行无包=0 靠后）。
        for task_id, size in (("run-paged-solo-05", 4096),
                              ("run-paged-solo-06", 1048576)):
            pkg = Path(recordings._recording_dir(task_id))
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / "manifest.json").write_text(json.dumps({
                "status": "ready", "record_video": True,
                "package_bytes": size}), encoding="utf-8")
        payload = server._tasks_payload("offset=0&limit=3&sort=package&order=desc")
        self.assertEqual(self._top_ids(payload)[0], "run-paged-solo-06")

    def test_sort_unknown_key_falls_back_to_updated(self):
        payload = server._tasks_payload("offset=0&limit=5&sort=hack")
        default = server._tasks_payload("offset=0&limit=5")
        self.assertEqual(self._top_ids(payload), self._top_ids(default))

    def test_task_entry_cache_invalidates_on_run_json_mtime(self):
        from domains import tasks_cards
        entry_artifacts = server._collect_task_artifacts()[
            "run-paged-solo-01"]
        first = tasks_cards._cached_task_entry(
            "run-paged-solo-01", entry_artifacts, None)
        # 命中缓存：同签名直接回同一对象。
        again = tasks_cards._cached_task_entry(
            "run-paged-solo-01", entry_artifacts, None)
        self.assertIs(first, again)
        # run.json 落盘（verdict 变化）→ 签名变 → 重新读盘。
        run_path = Path(server._run_file("run-paged-solo-01", "run.json"))
        meta = json.loads(run_path.read_text(encoding="utf-8"))
        meta["verdict"] = "error"
        run_path.write_text(json.dumps(meta), encoding="utf-8")
        refreshed = tasks_cards._cached_task_entry(
            "run-paged-solo-01", entry_artifacts, None)
        self.assertIsNot(first, refreshed)
        self.assertEqual(refreshed["verdict"], "error")
        tasks_cards._TASK_ENTRY_CACHE.pop("run-paged-solo-01", None)


class TasksFilterTests(unittest.TestCase):
    """历史筛选护航（2026-09-16 用户定调：筛出「所有已上传的」一键删）：

    - upload=done/none/pending/uploading/failed/held 与上传队列按 task_id join；
      无记录 = none；held 是独立扣住位（pending+held ≠ pending）。
    - watcher/card_id/operator 经缓存条目判断；值 none = 该字段为空的任务。
    - 组行：成员只剩命中者显示，未命中组员不外溢成独立行。
    - all_ids=1：回全部命中 id（供全选），rows 为空、matched 如实。
    - filter_options 只在筛选激活时出现（不筛选不暖全库缓存）。
    """

    @classmethod
    def setUpClass(cls):
        cls._root = tempfile.TemporaryDirectory()
        base = Path(cls._root.name)
        cls._patches = [
            mock.patch.object(server, "RUNS_ROOT", str(base / "runs")),
            mock.patch.object(server, "RECORDINGS_ROOT", str(base / "packages")),
            mock.patch.object(recordings, "RECORDINGS_ROOT",
                              str(base / "packages")),
            mock.patch.object(server, "GROUPS_ROOT", str(base / "runs" / "_groups")),
        ]
        for patch in cls._patches:
            patch.start()
        # mtime 钉死；元数据即筛选维度（a=vlm+卡+alice / b=human+bob /
        # c=裸 / g1=vlm+卡+alice∈组 / g2=human+carol∈组）。
        cls._mk("run-f-a", 10.0, watcher="vlm", card="tc-aaa", operator="alice",
                instructions=["观察桌面", "Pick up the apple"])
        cls._mk("run-f-b", 9.0, watcher="human", operator="bob")
        cls._mk("run-f-c", 8.0)
        cls._mk("run-f-g1", 7.0, watcher="vlm", card="tc-aaa", operator="alice",
                group="grp-f")
        cls._mk("run-f-g2", 6.0, watcher="human", operator="carol", group="grp-f")
        Path(server.GROUPS_ROOT).mkdir(parents=True, exist_ok=True)
        (Path(server.GROUPS_ROOT) / "grp-f.json").write_text(json.dumps({
            "group_id": "grp-f", "name": "筛选组", "created_at": 6.0,
            "updated_at": 7.0, "closed_at": 7.0,
            "members": ["run-f-g1", "run-f-g2"]}), encoding="utf-8")
        # 上传队列桩：a=done / b=failed / c=pending+held（已取消）/ g1=uploading /
        # g2=无记录（=none）。
        cls._queue = mock.Mock()
        cls._queue.default_queue.return_value.status.return_value = {
            "items": [
                {"task_id": "run-f-a", "state": "done", "held": False},
                {"task_id": "run-f-b", "state": "failed", "held": False},
                {"task_id": "run-f-c", "state": "pending", "held": True},
                {"task_id": "run-f-g1", "state": "uploading", "held": False},
            ]}
        cls._queue_patch = mock.patch.dict(
            sys.modules, {"upload_queue": cls._queue})
        cls._queue_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._queue_patch.stop()
        for patch in cls._patches:
            patch.stop()
        cls._root.cleanup()

    @staticmethod
    def _mk(task_id, mtime, watcher=None, card=None, operator=None, group=None, instructions=None):
        run_dir = Path(server._run_dir(task_id))
        run_dir.mkdir(parents=True, exist_ok=True)
        meta = {"task_id": task_id, "started_at": mtime}
        if watcher:
            meta["watcher_type"] = watcher
        if card:
            meta["card_id"] = card
        if operator:
            meta["operator_id"] = operator
        if instructions:
            meta["instructions"] = instructions
        if group:
            meta["group_id"] = group
        (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        log = run_dir / "vla.log"
        log.write_text('{"phase":"done"}\n', encoding="utf-8")
        os.utime(log, (mtime, mtime))

    def _ids(self, payload):
        out = []
        for row in payload["rows"]:
            if row["kind"] == "task":
                out.append(row["task"]["task_id"])
            else:
                out.append({t["task_id"] for t in row["tasks"]})
        return out

    def test_upload_done_matches_only_done(self):
        payload = server._tasks_payload("offset=0&limit=50&upload=done")
        self.assertEqual(self._ids(payload), ["run-f-a"])
        self.assertEqual(payload["total_rows"], 1)
        self.assertIn("filter_options", payload)
        self.assertEqual(payload["filter_options"]["operators"],
                         ["alice", "bob", "carol"])

    def test_upload_none_requires_no_record(self):
        payload = server._tasks_payload("offset=0&limit=50&upload=none")
        # 只有 g2 无记录 → 组行命中且成员只剩 g2。
        self.assertEqual(self._ids(payload), [{"run-f-g2"}])

    def test_upload_held_is_distinct_from_pending(self):
        held = server._tasks_payload("offset=0&limit=50&upload=held")
        self.assertEqual(self._ids(held), ["run-f-c"])
        pending = server._tasks_payload("offset=0&limit=50&upload=pending")
        self.assertEqual(self._ids(pending), [],
                         "pending+held 是「已取消」，不该出现在排队中")

    def test_upload_uploading_and_failed(self):
        self.assertEqual(self._ids(server._tasks_payload(
            "offset=0&limit=50&upload=uploading")), [{"run-f-g1"}])
        self.assertEqual(self._ids(server._tasks_payload(
            "offset=0&limit=50&upload=failed")), ["run-f-b"])

    def test_watcher_and_card_filters(self):
        vlm = server._tasks_payload("offset=0&limit=50&watcher=vlm")
        self.assertEqual(self._ids(vlm), ["run-f-a", {"run-f-g1"}])
        card = server._tasks_payload("offset=0&limit=50&card_id=tc-aaa")
        self.assertEqual(self._ids(card), ["run-f-a", {"run-f-g1"}])
        no_card = server._tasks_payload("offset=0&limit=50&card_id=none")
        self.assertEqual(self._ids(no_card),
                         ["run-f-b", "run-f-c", {"run-f-g2"}])

    def test_operator_filter_and_none(self):
        alice = server._tasks_payload("offset=0&limit=50&operator=alice")
        self.assertEqual(self._ids(alice), ["run-f-a", {"run-f-g1"}])
        unsigned = server._tasks_payload("offset=0&limit=50&operator=none")
        self.assertEqual(self._ids(unsigned), ["run-f-c"])

    def test_combined_filters_intersect(self):
        payload = server._tasks_payload(
            "offset=0&limit=50&watcher=vlm&card_id=none")
        self.assertEqual(self._ids(payload), [])

    def test_all_ids_returns_every_match_no_rows(self):
        payload = server._tasks_payload("all_ids=1&watcher=vlm")
        self.assertEqual(payload["rows"], [])
        self.assertEqual(sorted(payload["ids"]), ["run-f-a", "run-f-g1"])
        self.assertEqual(payload["matched"], 2)
        self.assertFalse(payload["truncated"])

    def test_search_by_id_and_step_combines_with_filters_and_all_ids(self):
        payload = server._tasks_payload("q=RUN-F-A+APPLE&watcher=vlm&limit=1")
        self.assertEqual(self._ids(payload), ["run-f-a"])
        self.assertEqual(payload["total_rows"], 1)
        self.assertEqual(server._tasks_payload("q=apple&watcher=human")["rows"], [])
        ids = server._tasks_payload("all_ids=1&q=APPLE")
        self.assertEqual(ids["ids"], ["run-f-a"])

    def test_search_matches_canonical_group_name(self):
        payload = server._tasks_payload("q=%E7%AD%9B%E9%80%89%E7%BB%84")
        self.assertEqual(self._ids(payload), [{"run-f-g1", "run-f-g2"}])
        self.assertEqual(payload["total_rows"], 1)

    def test_no_filter_means_no_filter_options(self):
        payload = server._tasks_payload("offset=0&limit=5")
        self.assertNotIn("filter_options", payload)


class TasksSweepCacheTests(unittest.TestCase):
    """目录扫描 + 排名 的短 TTL 缓存（2026-09-17「任务历史卡顿」修复）。

    现场：`/tasks` 稳态 6–43 ms，但尾部有 4 / 12 / 16 s 的单条——同一秒里
    `/state` 也 14 s，说明是**整机停顿**（宿主 load 12–16、swap 用满、收尾在写盘），
    而 `_collect_task_artifacts()` 每次都 glob+stat 全库，正好把停顿直接暴露给
    操作员。这里钉四条：轮询不再扫盘 / TTL=0 时退回旧行为 / 新任务在失效后可见 /
    删除立即生效（不等 TTL）。
    """

    def setUp(self):
        from domains import tasks_cards  # noqa: PLC0415

        self.tasks_cards = tasks_cards
        self._root = tempfile.TemporaryDirectory()
        base = Path(self._root.name)
        self._patches = [
            mock.patch.object(server, "RUNS_ROOT", str(base / "runs")),
            mock.patch.object(server, "RECORDINGS_ROOT", str(base / "packages")),
            mock.patch.object(recordings, "RECORDINGS_ROOT", str(base / "packages")),
            mock.patch.object(server, "GROUPS_ROOT", str(base / "runs" / "_groups")),
        ]
        for patch in self._patches:
            patch.start()
        tasks_cards._invalidate_tasks_sweep()
        self._sweep_calls = 0
        self._real_sweep = tasks_cards._collect_task_artifacts

        def counting_sweep():
            self._sweep_calls += 1
            return self._real_sweep()

        self._counting = mock.patch.object(tasks_cards, "_collect_task_artifacts",
                                           counting_sweep)
        self._counting.start()

    def tearDown(self):
        self._counting.stop()
        self.tasks_cards._invalidate_tasks_sweep()
        for patch in self._patches:
            patch.stop()
        self._root.cleanup()

    @staticmethod
    def _mk_run(task_id: str, *, mtime: float) -> None:
        run_dir = Path(server._run_dir(task_id))
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(
            json.dumps({"task_id": task_id, "verdict": "complete",
                        "started_at": mtime}), encoding="utf-8")
        for name in ("vla.log", "watcher.log"):
            path = run_dir / name
            path.write_text('{"phase":"done"}\n', encoding="utf-8")
            os.utime(path, (mtime, mtime))

    def _ids(self, query: str) -> list:
        payload = server._tasks_payload(query)
        rows = payload["rows"] if "rows" in payload else payload["tasks"]
        return [r["task"]["task_id"] if r.get("kind") == "task" else r["group_id"]
                for r in rows]

    def test_repeated_polls_reuse_the_cached_sweep(self):
        self._mk_run("run-cache-a", mtime=1.0)
        with mock.patch.object(self.tasks_cards, "_TASKS_SWEEP_TTL_S", 60.0):
            self.assertEqual(self._ids("offset=0&limit=10"), ["run-cache-a"])
            self.assertEqual(self._ids("offset=0&limit=10"), ["run-cache-a"])
        self.assertEqual(self._sweep_calls, 1, "4 s 轮询不该每次都扫盘")

    def test_zero_ttl_falls_back_to_rescanning(self):
        self._mk_run("run-cache-b", mtime=1.0)
        with mock.patch.object(self.tasks_cards, "_TASKS_SWEEP_TTL_S", 0.0):
            self._ids("offset=0&limit=10")
            self._ids("offset=0&limit=10")
        self.assertEqual(self._sweep_calls, 2)

    def test_new_task_appears_without_waiting_for_the_ttl(self):
        """新建任务**立刻**可见：根目录 mtime 变了 ⇒ 缓存当场失效。

        这正是现场要的语义——"刚跑完的任务必须出现在历史里"，不该等 TTL。
        缓存省的是"没人动过时"的扫盘，不是"有变化时"的可见性。
        """
        self._mk_run("run-cache-c", mtime=1.0)
        with mock.patch.object(self.tasks_cards, "_TASKS_SWEEP_TTL_S", 60.0):
            self.assertEqual(self._ids("offset=0&limit=10"), ["run-cache-c"])
            self._mk_run("run-cache-d", mtime=2.0)
            self.assertEqual(self._ids("offset=0&limit=10"),
                             ["run-cache-d", "run-cache-c"])

    def test_file_growth_inside_a_task_dir_reuses_the_sweep(self):
        """任务**内部**文件长大（跑到一半）不动根 mtime ⇒ 轮询继续吃缓存。

        这类变化只影响该任务的 mtime/大小列，页面 4 s 才轮询一次，TTL≤1 s
        的滞后不可见；换来的是稳态请求零扫盘。
        """
        self._mk_run("run-cache-f", mtime=1.0)
        with mock.patch.object(self.tasks_cards, "_TASKS_SWEEP_TTL_S", 60.0):
            self._ids("offset=0&limit=10")
            path = Path(server._run_dir("run-cache-f")) / "vla.log"
            path.write_text('{"phase":"running"}\n' * 50, encoding="utf-8")
            self._ids("offset=0&limit=10")
        self.assertEqual(self._sweep_calls, 1)

    def test_delete_invalidates_the_sweep_immediately(self):
        self._mk_run("run-cache-e", mtime=1.0)
        with mock.patch.object(self.tasks_cards, "_TASKS_SWEEP_TTL_S", 60.0):
            self.assertEqual(self._ids("offset=0&limit=10"), ["run-cache-e"])
            payload, code = server._delete_tasks_payload(["run-cache-e"])
            self.assertEqual(code, 200)
            self.assertEqual(payload["deleted"], ["run-cache-e"])
            self.assertEqual(self._ids("offset=0&limit=10"), [])


if __name__ == "__main__":
    unittest.main()
