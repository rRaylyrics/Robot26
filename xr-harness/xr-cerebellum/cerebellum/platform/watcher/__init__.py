#!/usr/bin/env python3
"""常驻 VLM 判定者（Link / 规则判定头）—— watcher 包门面。

原 platform/watcher.py 单文件（3515 行）在 2026-09 按关注点拆分：共享内核、
任务库、判定派发/收集、纠偏、人工辅助、归位判断、终局收尾各自成模块。拆分由
AST 逐函数比对验证：函数体与模块常量逐字节一致。

本文件是唯一对外契约面：

* 外部（server 发射链、human_watcher、各测试）只认 ``import watcher``；
* 入口是 ``python3 -m watcher``（见 __main__.py），与旧的 ``python3 watcher.py``
  逐参数等价；
* 读实现按模块名直达：verdict_mixin = 判定收集与终局，judge_one_mixin = 单次判定
  调用，judge_rules_mixin = 规则判定头，correction_mixin = 纠偏车道，
  judge_home_mixin = 归位判断，assist_mixin = 人工辅助注入，capture_mixin = 画面
  采集，dispatch_mixin = 判定派发，step_mixin = 子步推进，runtime_mixin = 热配置，
  plan_mixin = 指令清单读口，finalize_mixin = 终局邮件，loop_mixin = 线程编排。

历史下划线名（_labeled_img / _direct_memory_evidence …）与判定标准构造函数
（load_task，原 _load_task_def）在这里原样导出：拆分不改变调用点，只改变定义位置。
"""
import sys
import time  # noqa: F401  测试以 watcher.time 形式 patch 本进程时钟
from types import ModuleType

from .core import (  # noqa: F401
    DEFAULT_STATE_ACTIONS,
    JUDGE_STATES,
    MAX_JUDGE_CONCURRENCY,
    _direct_memory_evidence,
    _env_float,
    _fetch_robot_state,
    _judge_concurrency,
    _labeled_img,
    _monitor_inbox_mids,
    _read_human_assist,
    grab_snapshot,
    img,
    k3_call,
    log,
    parse_json,
)
from .correction_mixin import CORRECTION_PROMPT  # noqa: F401
from .judge_pool import _DaemonJudgePool  # noqa: F401
from .judge_rules_mixin import (  # noqa: F401
    RULES_JUDGE_INTERVAL_S,
    RULES_VOTE_REASON,
)
from .link_task import LINK_JUDGE_PROMPT, _TaskDef, load_task  # noqa: F401
from .watcher import Watcher  # noqa: F401

__all__ = [
    "CORRECTION_PROMPT",
    "DEFAULT_STATE_ACTIONS",
    "JUDGE_STATES",
    "MAX_JUDGE_CONCURRENCY",
    "RULES_JUDGE_INTERVAL_S",
    "LINK_JUDGE_PROMPT",
    "RULES_VOTE_REASON",
    "Watcher",
    "load_task",
    "log",
    "main",
    "parse_json",
]


def __getattr__(name):
    """Resolve the names that live in :mod:`watcher.core`.

    这些名字（k3_call / grab_snapshot / _fetch_robot_state / _read_human_assist /
    img / os / time …）在拆分前都是单文件模块自己的属性，所以
    ``mock.patch.object(watcher, "k3_call")`` 能拦下每一处调用。拆分后它们绑定在
    ``watcher.core``，各车道统一经 ``core.<name>`` 调用。本模块的 ``log`` / ``os`` /
    ``k3_call`` 等直接取自 core（同一对象），未列出的名字由本函数转给 core。

    解析不到的名字照旧 AttributeError——这不是通配魔法，只是单文件契约的垫片。
    """
    from . import core
    try:
        return getattr(core, name)
    except AttributeError:
        pass
    if name == "main":  # 延迟导入：避免 import 期回环（main → watcher.watcher）
        from .main import main as _main
        return _main
    raise AttributeError(
        f"module {__name__!r} has no attribute {name!r}")


class _WatcherModule(ModuleType):
    """Package module whose合作伙伴属性写在 core 上（单文件 patch 语义）。

    ``mock.patch.object(watcher, "k3_call", fake)`` 的语义在单文件时代是「改掉这个
    模块的属性」，因为定义与调用都在同一命名空间里。拆分后定义在 ``watcher.core``、
    调用经 ``core.k3_call``，若 patch 只落在包门就会变成一处无声的空补丁——测试看起来
    通过、判定却仍调用真函数。本类把包门收到的属性写入转发给 ``core``，于是同一句
    patch 依旧覆盖全部调用点。
    """

    def __setattr__(self, name, value):
        core = sys.modules.get(__name__ + ".core")
        if (core is not None and name != "core"
                and not name.startswith("__") and hasattr(core, name)):
            setattr(core, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _WatcherModule
