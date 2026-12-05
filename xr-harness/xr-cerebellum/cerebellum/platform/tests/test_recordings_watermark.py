#!/usr/bin/env python3
"""磁盘水位回收（2026-09-15 生产站点 磁盘 94% / 14434 89%）单测。

钉死的行为（策略三层保守，见 recordings.enforce_recordings_watermark 注释）：
1. 可用空间足够 → 不触发、零删除；
2. 触发后按「下载 zip → 已上云 tar」的顺序再生空间，删够即停；
3. 资格门：只有终态 ready 且超过保留期的包可动；recording / finalizing /
   error / 无 manifest / 太年轻的包一律跳过；
4. tar 没有 ok=true 上传审计就绝不删（没上云的数采主档宁可告警不删）；
5. 整包删除只在实际开了 delete_packages 时发生（默认关）；
6. 资源型子进程死亡不回退内联（_child_death_is_resource_exhaustion）。
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import recordings  # noqa: E402


def _make_package(root, task_id, status="ready", age_h=48.0,
                  with_zip=True, with_tar=True, uploaded=False):
    """造一个最小包：manifest + 可选 zip/tar + 可选上传审计。返回包目录。"""
    package_dir = Path(root) / task_id
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = package_dir / "manifest.json"
    manifest_path.write_text(json.dumps({"status": status}), encoding="utf-8")
    stamp = time.time() - age_h * 3600.0
    os.utime(manifest_path, (stamp, stamp))
    if with_zip:
        (package_dir / f"{task_id}.zip").write_bytes(b"z" * 100)
    if with_tar:
        (package_dir / "standard_bag.tar").write_bytes(b"t" * 500)
    if uploaded:
        (package_dir / "standard_bag_upload.jsonl").write_text(
            json.dumps({"ok": True, "bag_name": "standard_bag.tar"}) + "\n",
            encoding="utf-8")
    return package_dir


class WatermarkTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        # 固定「现在」：不依赖真实时钟；manifest 老化在 _make_package 里盖章。
        self.now = time.time()

    def test_above_watermark_noop(self):
        _make_package(self.root, "run-aaaaaaaaaaaa1")
        # free=1TB、水位 0.5GiB：空间充裕 → 不触发（10**12 bytes ≈ 0.91TiB，
        # 别拿它当「远超 1024GiB」用）。
        summary = recordings.enforce_recordings_watermark(
            root=self.root, watermark_gb=0.5, _free_bytes=lambda p: 10**12,
            _now=self.now)
        self.assertFalse(summary["triggered"])
        self.assertEqual(summary["actions"], [])
        self.assertTrue(os.path.exists(
            os.path.join(self.root, "run-aaaaaaaaaaaa1", "manifest.json")))

    def test_deletes_zip_before_uploaded_tar(self):
        _make_package(self.root, "run-bbbbbbbbbbbb2", uploaded=True)
        summary = recordings.enforce_recordings_watermark(
            root=self.root, watermark_gb=1.0, _free_bytes=lambda p: 0,
            _now=self.now)
        self.assertTrue(summary["triggered"])
        # 两个都删了（free 恒 0 永不满足，删光为止），顺序 zip 在前。
        artifacts = [a["artifact"] for a in summary["actions"]]
        self.assertIn("run-bbbbbbbbbbbb2.zip", artifacts)
        self.assertIn("standard_bag.tar", artifacts)
        self.assertLess(artifacts.index("run-bbbbbbbbbbbb2.zip"),
                        artifacts.index("standard_bag.tar"))

    def test_tar_without_upload_audit_is_kept(self):
        _make_package(self.root, "run-cccccccccccc3", uploaded=False)
        summary = recordings.enforce_recordings_watermark(
            root=self.root, watermark_gb=1.0, _free_bytes=lambda p: 0,
            _now=self.now)
        artifacts = [a["artifact"] for a in summary["actions"]]
        self.assertIn("run-cccccccccccc3.zip", artifacts)
        self.assertNotIn("standard_bag.tar", artifacts)
        self.assertTrue(os.path.exists(
            os.path.join(self.root, "run-cccccccccccc3",
                         "standard_bag.tar")))
        # 仍低于水位 → 告警审计留痕。
        self.assertTrue(any(
            line for line in self._audit_lines()
            if "still_below_watermark" in line))

    def _audit_lines(self):
        path = os.path.join(self.root, "watermark.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return handle.readlines()

    def test_ineligibility_gates(self):
        _make_package(self.root, "run-dddddddddddd4", status="recording")
        _make_package(self.root, "run-eeeeeeeeeeee5", status="finalizing")
        _make_package(self.root, "run-ffffffffffff6", status="error")
        _make_package(self.root, "run-1111111111117", age_h=1.0)  # 太年轻
        empty = Path(self.root) / "run-2222222222228"  # 无 manifest
        empty.mkdir()
        summary = recordings.enforce_recordings_watermark(
            root=self.root, watermark_gb=1.0, _free_bytes=lambda p: 0,
            _now=self.now)
        self.assertEqual(summary["actions"], [])
        skipped = " ".join(summary["skipped"])
        self.assertIn("status=recording", skipped)
        self.assertIn("status=finalizing", skipped)
        self.assertIn("status=error", skipped)
        self.assertIn("too_young", skipped)
        self.assertTrue(os.path.exists(empty))

    def test_package_deletion_only_when_enabled(self):
        _make_package(self.root, "run-3333333333339", uploaded=True)
        recordings.enforce_recordings_watermark(
            root=self.root, watermark_gb=1.0, delete_packages=False,
            _free_bytes=lambda p: 0, _now=self.now)
        self.assertTrue(os.path.exists(
            os.path.join(self.root, "run-3333333333339", "manifest.json")))
        recordings.enforce_recordings_watermark(
            root=self.root, watermark_gb=1.0, delete_packages=True,
            _free_bytes=lambda p: 0, _now=self.now)
        self.assertFalse(os.path.exists(
            os.path.join(self.root, "run-3333333333339")))

    def test_oldest_first(self):
        _make_package(self.root, "run-4444444444441", age_h=72.0, with_tar=False)
        _make_package(self.root, "run-5555555555552", age_h=48.0, with_tar=False)
        # free 从 0 → 100GB：删最老的一个 zip 就达标停手。
        state = {"free": 0}

        def fake_free(path):
            return state["free"]
        original_remove = os.remove
        with mock.patch.object(
                os, "remove",
                side_effect=lambda p: (state.update(free=10**11),
                                       original_remove(p))):
            summary = recordings.enforce_recordings_watermark(
                root=self.root, watermark_gb=1.0, _free_bytes=fake_free,
                _now=self.now)
        artifacts = [a["task_id"] for a in summary["actions"]]
        self.assertEqual(artifacts, ["run-4444444444441"])


class ChildDeathGuardTest(unittest.TestCase):
    def test_memory_signals_detected(self):
        for error in ("finalize: MemoryError: ",
                      "finalize: OSError: Cannot allocate memory",
                      "worker died: Out of Memory"):
            self.assertTrue(
                recordings._child_death_is_resource_exhaustion(error),
                error)

    def test_ordinary_errors_pass_through(self):
        for error in ("worker rc=1", "finalize: OSError: No such file",
                      "", None):
            self.assertFalse(
                recordings._child_death_is_resource_exhaustion(error))


class FinalizeMemCapTest(unittest.TestCase):
    """record_finalize._apply_memory_cap：档位解析 + 真实的内核硬闸效果。

    内核闸效果在**子进程**里验证——测试进程自己已映射 numpy/cv2 数百 MB 地址
    空间，在进程内钉小限值会让测试框架自身的分配先炸。"""

    def test_env_parsing(self):
        import resource
        with mock.patch.object(resource, "getrlimit", return_value=(-1, -1)), \
             mock.patch.object(resource, "setrlimit"):
            for raw, expected in (("4096", "4096mb"), ("2048.5", "2048mb"),
                                  ("0", None), ("off", None), ("abc", None), ("", None)):
                with mock.patch.dict(os.environ, {"CEREBELLUM_FINALIZE_MEM_LIMIT_MB": raw}):
                    self.assertEqual(_mem_cap(), expected, raw)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux RLIMIT_AS semantics")
    def test_rlimit_actually_bounds_allocation(self):
        import subprocess
        code = (
            "import resource\n"
            "resource.setrlimit(resource.RLIMIT_AS, (64*1024*1024,)*2)\n"
            "try:\n"
            "    bytearray(256*1024*1024)\n"
            "except MemoryError:\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(1)\n"
        )
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0,
                         f"subprocess should die of MemoryError: "
                         f"rc={proc.returncode} err={proc.stderr[-200:]!r}")


def _mem_cap():
    import record_finalize
    return record_finalize._apply_memory_cap()


if __name__ == "__main__":
    unittest.main()
