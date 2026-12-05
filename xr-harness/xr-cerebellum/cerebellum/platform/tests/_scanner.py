"""装载 upstream 纪律扫描器的共享样板（tests 内只此一份，finding #36 去重）。

`upstream/scan_overlap.py` 是全仓「厂商接口字面量 / 相机别名」纪律扫描器的
**唯一事实源**——本目录两张纪律板（test_contract_topics.py、
test_camera_alias_discipline.py）都只从它取常量表与入口，谁也不再抄一份。
它不属任何包，装载不走 import，而是按文件路径 spec_from_file_location；
各板传入各自的 spec 模块名，traceback 里仍可辨识是哪张板在跑。
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

CEREBELLUM_DIR = Path(__file__).resolve().parents[2]
_roots = [root for root in CEREBELLUM_DIR.parents
          if (root / "upstream" / "scan_overlap.py").is_file()]
REPO_ROOT = _roots[0] if _roots else CEREBELLUM_DIR.parents[1]
SCANNER = REPO_ROOT / "upstream" / "scan_overlap.py"


def load_scanner(spec_name: str):
    """按文件路径装载扫描器（唯一源 upstream/scan_overlap.py）。

    spec_name 由调用方命名（如 _xr_scan_overlap_contract / _xr_scan_overlap），
    只影响模块身份显示，不改变被装载的内容。每次调用都是独立装载，
    不写入 sys.modules——与此前两个纪律板各自内联装载的行为一致。
    """
    if not SCANNER.is_file():
        raise unittest.SkipTest(
            "requires xr-harness meta-repository upstream/scan_overlap.py")
    spec = importlib.util.spec_from_file_location(spec_name, SCANNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
