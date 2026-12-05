"""平台数据根目录的统一解析（所有可写持久化数据的唯一缺省出发点）。

历史缺省全部硬编码 ``/data/cerebellum/...``：旧容器将其作为数据卷；
直接运行（macOS /
Windows 直接 ``python server.py``）根目录只读，任何一次落盘都会炸出
``[Errno 30] Read-only file system: '/data'``。本模块把「数据放哪」收敛成
一处决策，各路径常量只声明自己在数据根下的相对位置：

1. ``CEREBELLUM_DATA_ROOT`` 显式指定（自定义部署/测试隔离）；
2. 已存在的 ``/data/cerebellum`` —— 容器数据卷或管理员手工建好的目录，
   既有部署的路径逐字节不变；
3. 仓库内 ``var/`` —— 裸机运行的兜底，跟着代码走、跨 Linux/macOS/Windows
   行为一致，不再依赖操作系统根目录可写。

只读的部署产物不走这里：TLS 证书 / web-dist / brain-token 文件保持各自的查找顺序（缺失时优雅降级，本来就不写）。
``motion/``、``plugins/`` 与 adapter 容器内进程只跑在 Linux 容器里，维持
/data 字面量。
"""

import os
from pathlib import Path

# 兜底根：仓库顶层 var/（data_root.py 在 cerebellum/platform/data_sources/ 下，往上四级
# 是仓库根）。用 __file__ 而不是 cwd，多进程/任意工作目录下解析一致。
_FALLBACK_ROOT = Path(__file__).resolve().parent.parent.parent.parent / "var"


# Existing installations may still have per-task logs here.
LEGACY_TASK_LOG_ROOT = "/tmp"


def data_root():
    """解析数据根（每次调用现查 env 与文件系统，不缓存导入期快照）。"""
    override = os.environ.get("CEREBELLUM_DATA_ROOT", "").strip()
    if override:
        return override
    if os.path.isdir("/data/cerebellum"):
        return "/data/cerebellum"
    return str(_FALLBACK_ROOT)


def data_path(suffix):
    """数据根下的相对路径（``data_path("system0.json")`` → ``<root>/system0.json``）。"""
    return os.path.join(data_root(), suffix)
