#!/usr/bin/env python3
"""``python3 -m watcher <instruction> …`` —— 与旧 ``python3 watcher.py`` 完全等价。

保留模块入口是拆分的一部分：server 发射链、compose、provision 只需把
``watcher.py`` 换成 ``-m watcher``，参数表与语义一字不改。
"""
import sys

from .main import main

if __name__ == "__main__":
    sys.exit(main())
