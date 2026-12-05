# -*- coding: utf-8 -*-
"""判定专用线程池单测——3.14 兼容回归。

口径：
- judge_pool._DaemonJudgePool：submit 起线程并执行（3.14 重构后 _worker 签名
  换成 (executor_ref, ctx, work_queue)、initializer 并进 worker context，旧版
  手抄的 _adjust_thread_count 取 self._initializer 直接 AttributeError，
  judge-dispatch 线程整条死掉、模型判定一拍不发——2026-10-25 实锤）；
- worker 仍 daemon 化且不登记 stdlib 的 _threads_queues（本池存在的全部理由）。
"""

import concurrent.futures.thread as _cf_thread
import time

from watcher.judge_pool import _DaemonJudgePool


def test_daemon_pool_executes_submitted_calls_on_current_python():
    pool = _DaemonJudgePool(max_workers=2, thread_name_prefix="judge-test")
    done = []
    futures = [pool.submit(lambda i=i: (time.sleep(0.02), done.append(i))[0] or i)
               for i in range(6)]
    assert [future.result(timeout=5) for future in futures] == list(range(6))
    assert sorted(done) == list(range(6))


def test_daemon_pool_workers_are_daemon_and_unregistered():
    pool = _DaemonJudgePool(max_workers=2)
    assert pool.submit(lambda: 42).result(timeout=5) == 42
    workers = list(pool._threads)
    assert workers and all(worker.daemon for worker in workers)
    # 不进全局 _threads_queues：解释器退出不 join、shutdown(wait=False) 即最短等待。
    assert all(worker not in _cf_thread._threads_queues for worker in workers)
    pool.shutdown(wait=False, cancel_futures=True)
