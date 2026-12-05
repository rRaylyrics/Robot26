"""相机流名纪律（M2 2026-09-17）：零别名 + 白名单只有一条。

`upstream/scan_overlap.py` 的相机别名棘轮是"命名一套"的执行者：`camera_front` /
`camera_left` / `camera_right` 之外的键名一律不许出现在生产代码里。本文件钉四件事：

1. 别名已归零——除适配层的登记表与**唯一一个**兼容测试文件，全仓无历史键名；
2. 那个白名单**只有一条**（加条目必须改本测试并说明理由），防止它悄悄长成
   "测试都豁免"；
3. 通道层的别名登记表覆盖扫描器认识的全部别名（两边不许漂移）；
4. 几个关键源文件里连注释外的字面量都不许有。

> **本文件刻意不写别名拼写**：需要哪些别名一律从扫描器的 `CAMERA_ALIASES` 取。
> 这样"新加一个别名"会自动被覆盖到，而不是等谁想起来再来加一行。
"""

import sys
import unittest
from pathlib import Path


# 以 tests.test_* 形式点名跑时 tests/ 不在 sys.path，先放本目录再引共享装载样板。
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from _scanner import CEREBELLUM_DIR, REPO_ROOT, load_scanner  # noqa: E402

for path in (str(CEREBELLUM_DIR), str(CEREBELLUM_DIR / "platform")):
    if path not in sys.path:
        sys.path.insert(0, path)

SCANNER_MODULE = load_scanner("_xr_scan_overlap")
ALL_ALIASES = sorted({alias for aliases in SCANNER_MODULE.CAMERA_ALIASES.values()
                      for alias in aliases})


class CameraAliasDisciplineTests(unittest.TestCase):
    def test_scanner_knows_the_three_legacy_names(self):
        """扫描器认识的历史别名集合必须非空（否则下面的"零命中"是空转）。"""
        self.assertEqual(len(ALL_ALIASES), 3)

    def test_repo_has_zero_camera_alias_hits(self):
        hits = SCANNER_MODULE._camera_alias_hits(SCANNER_MODULE.SOURCE_DIRS,
                                                 SCANNER_MODULE.ADAPTER_DIRS)
        self.assertEqual(hits, [], f"仍有历史相机别名：{hits}")

    def test_adapter_layer_alias_registry_covers_scanner_table(self):
        """通道层的登记表必须覆盖扫描器认识的全部别名（两边不许漂移）。"""
        from bindings import vendor_camera

        for alias in ALL_ALIASES:
            self.assertIn(alias, vendor_camera.LEGACY_STREAM_ALIASES, alias)
        for alias, canonical in vendor_camera.LEGACY_STREAM_ALIASES.items():
            self.assertIn(canonical, vendor_camera.CANONICAL_STREAMS, alias)

    def test_alias_fixture_allowlist_has_exactly_one_entry(self):
        allow = SCANNER_MODULE.CAMERA_ALIAS_FIXTURE_FILES
        self.assertEqual(len(allow), 1,
                         f"兼容测试白名单只许一条，当前 {sorted(allow)}")
        only = next(iter(allow))
        self.assertTrue((REPO_ROOT / only).is_file(), only)
        self.assertIn("/tests/", only, "白名单只允许指向测试文件")

    def test_affected_source_files_carry_no_alias_literals(self):
        """逐文件点名（回归时最该看的几处）：源码里不许有旧键名**字面量**。

        判据与扫描器一致——引号包起来的才算字面量；注释/文档字符串里写历史是可以的
        （说明"旧清单存的是旧名"正是这里该有的信息）。
        """
        import re

        patterns = [(alias, re.compile(r"['\"]%s['\"]" % re.escape(alias)))
                    for alias in ALL_ALIASES]
        for relative in (
            "platform/server.py",
            "platform/server_obs.py",
            "platform/grounding.py",
            "motion/camera_hub.py",
            "robot/src/cerebellum_robot/ros2_views.py",
        ):
            text = (CEREBELLUM_DIR / relative).read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                for alias, pattern in patterns:
                    self.assertIsNone(
                        pattern.search(line),
                        f"{relative}:{lineno} 出现别名字面量 {alias}：{line.strip()}")


if __name__ == "__main__":
    unittest.main()
