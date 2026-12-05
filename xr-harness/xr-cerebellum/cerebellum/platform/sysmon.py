"""系统级性能监视 —— 兼容别名层。

实现已于 2026-09-15 迁入 **插件包** `plugins/host_monitor/collector.py`：监视器
现在是 XR Harness 自带插件（零厂商依赖，见 plugins/host_monitor/README.md），由
`plugins/host_monitor/plugin.py` 按插件生命周期起停。

本文件只保留旧导入路径（`import sysmon`：server.py / metrics_rpc / host_psi /
单测），**行为零变化**。

关键实现细节：这里不是「把名字抄一遍」，而是让 `sysmon` 这个模块名**就是**
collector 模块对象本身（模块自替换）——

    import sysmon
    sysmon._iter_procs = fake      # 单测/补丁要能改到真实全局
    sysmon.SystemMonitor(...)      # 必须与插件用到的是同一个类

拷贝式转发做不到这一点：给 `sysmon.X` 赋值不会改到 collector 的全局，
@mock.patch.object(sysmon, "_MOTION_STATS_PATH", ...)@ 这类补丁会静默失效。
"""

from __future__ import annotations

import os as _os
import sys as _sys

_CERE_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _CERE_ROOT not in _sys.path:
    _sys.path.insert(0, _CERE_ROOT)

from plugins.host_monitor import collector as _collector  # noqa: E402

# 模块自替换：import 结束后 sys.modules["sysmon"] 指向 collector 本体。
_sys.modules[__name__] = _collector
