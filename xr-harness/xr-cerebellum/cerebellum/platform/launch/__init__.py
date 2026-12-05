#!/usr/bin/env python3
"""启动链支撑包（launch/）：把 server.py 里「与启动/子进程有关」的部分按域下沉。

拆分口径与边界：

* `runtime_support.py` —— 哨兵路径、终局归因纯判决、子进程 env、失败抽取、启动等待；
  纯工具，不读共享可变状态（要读时经 `_runtime()` 延迟取 server）。
* 后续步骤（见 docs/refactor/server-split-plan.md）：argv 组装下沉为纯函数，再把
  `_active` / `_takeover` / `_state_lock` 等共享状态收敛到单一绑定。

依赖方向：server → launch，单向。launch 的任何模块都不许在模块层 import server。
"""
def _server():
    """Resolve the server module lazily (the host that imported this package)."""
    import sys

    return sys.modules["server"]


__all__ = ["_server"]
