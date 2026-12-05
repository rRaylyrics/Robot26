#!/usr/bin/env python3
"""下载 zip 的体积裁剪：包根的标准 bag tar 与 frames/*/sample.json 只留盘上一份。

两轮盘点：
- 2026-09-11：实测一次 120s run 落盘 1593 MB，其中 751 MB 是 tar 在「包目录 +
  zip 内」各存了一份——tar 里的像素是逐帧独立 JPEG（帧内压缩），同样三路
  画面 mp4 只有 64 MB，重复代价最高。
- 2026-10-26（run-d04a183fa0c3 包体积）：frames/sample-*/sample.json 是
  state.json samples[] / native_episode.json 之外的第三份逐帧元数据，2 分钟
  run 多出 8 MB、三千多个条目；JPEG 去重后剩下的空壳文件也不该进 zip。

本文件钉死：包根 *.tar 与样本目录 sample.json 不进 zip、子目录 tar 照旧进、
空文件跳过、盘上文件本身不被删，以及下载包包含最终清单。
"""

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import server  # noqa: E402  (先于 recordings：否则 import server 会命中 motion/server.py)
import recordings  # noqa: E402


class PackageZipTrimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pkg = Path(self.tmp.name) / "run-ziptrim"
        (self.pkg / "frames" / "sample-1000-000000").mkdir(parents=True)
        (self.pkg / "sub").mkdir()
        (self.pkg / "manifest.json").write_text("{}", encoding="utf-8")
        # 样本目录里的 sample.json（逐帧元数据第三份拷贝）与一个空壳文件
        # （JPEG 去重后的残留形态）都不进 zip，但盘上原样保留。
        (self.pkg / "frames" / "sample-1000-000000" / "sample.json").write_text(
            '{"state": {}}', encoding="utf-8")
        (self.pkg / "frames" / "sample-1000-000000" / "camera_front.jpg").write_bytes(
            b"")
        (self.pkg / "front.mp4").write_bytes(b"mp4-bytes")
        (self.pkg / "cerebellum_run-ziptrim.tar").write_bytes(b"x" * 4096)
        (self.pkg / "sub" / "inner.tar").write_bytes(b"y" * 64)
        self.zip_path = str(self.pkg / "run-ziptrim.zip")

    def test_root_tar_is_excluded_and_nothing_else_is(self):
        excluded = recordings._build_package_zip(str(self.pkg), self.zip_path)
        self.assertEqual(
            excluded,
            ["cerebellum_run-ziptrim.tar",
             "frames/sample-1000-000000/sample.json"])
        with zipfile.ZipFile(self.zip_path) as archive:
            names = set(archive.namelist())
        self.assertNotIn("cerebellum_run-ziptrim.tar", names)
        # 子目录里的 tar 不受影响：规则只针对包根那份标准 bag。
        self.assertIn("sub/inner.tar", names)
        self.assertIn("front.mp4", names)
        self.assertIn("manifest.json", names)
        # 逐帧元数据以 state.json 为权威拷贝：sample.json 不重复进 zip。
        self.assertNotIn("frames/sample-1000-000000/sample.json", names)
        # JPEG 去重后的空壳文件不产生条目。
        self.assertNotIn("frames/sample-1000-000000/camera_front.jpg", names)

    def test_archive_never_contains_itself(self):
        recordings._build_package_zip(str(self.pkg), self.zip_path)
        with zipfile.ZipFile(self.zip_path) as archive:
            self.assertNotIn("run-ziptrim.zip", archive.namelist())

    def test_excluded_tar_is_not_deleted(self):
        """tar 仍在盘上：它要单独上传/取用，只是不重复进 zip。"""
        recordings._build_package_zip(str(self.pkg), self.zip_path)
        self.assertTrue((self.pkg / "cerebellum_run-ziptrim.tar").is_file())
        # sample.json 同理：回看帧面菜单按包内路径读它，盘上必须还在。
        self.assertTrue(
            (self.pkg / "frames" / "sample-1000-000000"
             / "sample.json").is_file())

    def test_zip_uses_terminal_manifest_and_stores_compressed_media(self):
        Path(self.zip_path).write_bytes(b"previous download")
        (self.pkg / recordings._FINALIZE_PROGRESS_NAME).write_text("{}")
        (self.pkg / "cerebellum_run-ziptrim.tar.part").write_bytes(b"incomplete")
        (self.pkg / "manifest.json").write_text('{"status": "ready"}')
        temp_zip = str(self.pkg.parent / "download.tmp")
        recordings._build_package_zip(str(self.pkg), temp_zip)
        with zipfile.ZipFile(temp_zip) as archive:
            names = set(archive.namelist())
            self.assertNotIn("cerebellum_run-ziptrim.tar", names)
            self.assertNotIn("cerebellum_run-ziptrim.tar.part", names)
            self.assertNotIn("run-ziptrim.zip", names)
            self.assertNotIn(recordings._FINALIZE_PROGRESS_NAME, names)
            self.assertEqual(json.loads(archive.read("manifest.json")), {"status": "ready"})
            self.assertEqual(archive.getinfo("front.mp4").compress_type, zipfile.ZIP_STORED)
            self.assertEqual(archive.read("front.mp4"), b"mp4-bytes")

    def test_is_zip_excluded_only_matches_root_tar(self):
        self.assertTrue(recordings._is_zip_excluded(
            str(self.pkg), str(self.pkg / "cerebellum_run-ziptrim.tar")))
        self.assertFalse(recordings._is_zip_excluded(
            str(self.pkg), str(self.pkg / "sub" / "inner.tar")))
        self.assertFalse(recordings._is_zip_excluded(
            str(self.pkg), str(self.pkg / "front.mp4")))

    def test_is_zip_excluded_matches_sample_dirs_only(self):
        self.assertTrue(recordings._is_zip_excluded(
            str(self.pkg),
            str(self.pkg / "frames" / "sample-1000-000000" / "sample.json")))
        # 包根/普通目录下同名文件不受影响：规则只认样本目录那一层。
        self.assertFalse(recordings._is_zip_excluded(
            str(self.pkg), str(self.pkg / "sample.json")))
        self.assertFalse(recordings._is_zip_excluded(
            str(self.pkg), str(self.pkg / "sub" / "sample.json")))
        # 样本目录里的其他文件（残留 JPEG）不在此规则内，由空文件规则兜底。
        self.assertFalse(recordings._is_zip_excluded(
            str(self.pkg),
            str(self.pkg / "frames" / "sample-1000-000000" / "camera_left.jpg")))


if __name__ == "__main__":
    unittest.main()
