"""跨组织**契约话题**的分类纪律（M3 2026-09-17）。

`platform/standard_bag.py` 与 `platform/recordings.py` 里那 17 条话题字面量**不是**
厂商运行期接口泄漏，而是"我们导出的产物必须长这样"：

- 标准包自造的话题（`/left_arm/state/end_pose`、`/instruction_data`…）由云端
  rosbag-parse 解析器规定；
- 标准包 / 原生 episode 里的相机与 wrench 话题必须与解析器注册表**同名**——按机器
  改写反而会让别的机器导出的包解析失败。

扫描器因此把它们单列为 `hits_in_contract`（不计债务），但**只允许出现在点名的
产物模块里**。本文件钉三件事，防止这个例外被滥用：

1. 契约字面量全仓只出现在那 2 个文件里（换到别处仍是违规）；
2. 契约文件恰好是那 2 个（加文件要改本测试并说明理由）；
3. 契约清单里的每一条都**确实**出现在契约文件里（清单不许虚挂），且契约文件里
   被计为契约的命中数 == 清单去重数。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


# 以 tests.test_* 形式点名跑时 tests/ 不在 sys.path，先放本目录再引共享装载样板。
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from _scanner import REPO_ROOT, load_scanner  # noqa: E402

SCANNER_MODULE = load_scanner("_xr_scan_overlap_contract")


class ContractTopicClassificationTests(unittest.TestCase):
    def test_contract_files_are_exactly_the_two_artifact_modules(self):
        self.assertEqual(
            SCANNER_MODULE.CONTRACT_TOPIC_FILES,
            frozenset({
                "xr-cerebellum/cerebellum/platform/standard_bag.py",
                "xr-cerebellum/cerebellum/platform/recordings.py",
            }),
            "契约产物模块只许这两个；加文件要改本测试并说明理由")

    def test_contract_literals_all_appear_in_contract_files(self):
        """清单不许虚挂：每条契约字面量都得真的在那两个文件里出现。"""
        sources = "\n".join(
            (REPO_ROOT / relative).read_text(encoding="utf-8")
            for relative in SCANNER_MODULE.CONTRACT_TOPIC_FILES)
        for literal in SCANNER_MODULE.CONTRACT_TOPIC_LITERALS:
            self.assertIn(literal, sources, literal)

    def test_contract_literals_do_not_escape_the_contract_files(self):
        """全仓扫描：契约字面量出现在别的文件里 ⇒ 仍然算违规（纪律没放松）。"""
        report = SCANNER_MODULE.run()
        escaped = [
            hit for hit in report["violations"]
            if hit["literal"] in SCANNER_MODULE.CONTRACT_TOPIC_LITERALS
        ]
        self.assertEqual(escaped, [], f"契约字面量逃到了别处：{escaped}")

    def test_contract_hits_are_counted_separately(self):
        report = SCANNER_MODULE.run()
        self.assertGreater(report["hits_in_contract"], 0)
        self.assertEqual(report["violation_count"], 0,
                         f"厂商接口字面量应为 0：{report['violations'][:5]}")

    def test_strict_mode_is_green(self):
        """终态门：违规与别名都为 0（契约已单列，不再挡住 --strict）。"""
        self.assertTrue(SCANNER_MODULE.run(strict=True))

    def test_contract_set_matches_the_ledger(self):
        """清单条数与命中数与台账 §2 第七片登记的一致（改了要同步台账）。"""
        self.assertEqual(len(SCANNER_MODULE.CONTRACT_TOPIC_LITERALS), 15)
        report = SCANNER_MODULE.run()
        self.assertEqual(report["hits_in_contract"], 20)


if __name__ == "__main__":
    unittest.main()
