#!/usr/bin/env python3
'''判定专用线程池：worker daemon 化，退出不被在飞 VLM 调用拖住。

从 watcher.py（2026-09 拆分）平移。默认池 worker 非 daemon 且被 _python_exit join，判定确认后一次在飞 HTTPS 调用会把进程退出拖长数秒；本池去掉全局注册表登记。
'''

import concurrent.futures
import concurrent.futures.thread as _cf_thread
import threading
import weakref

class _DaemonJudgePool(concurrent.futures.ThreadPoolExecutor):
    """Judge 专用池:worker 线程 daemon + 不注册全局 _threads_queues。

    默认 ThreadPoolExecutor 的 worker 非 daemon,且会被 _python_exit 在解释器退出时
    join —— watcher 判定确认后,在飞的那次 VLM HTTPS 调用(thinking 下 1.5~4s)会把
    进程退出拖到调用自然结束,把 slot 释放窗口拖长数秒。daemon 化后:
    shutdown(wait=False, cancel_futures=True) 已是最长等待;退出时在飞调用随进程
    消亡,socket 由 OS 回收。仅 judge 冗余调用进此池,内存 lane 与采集不经过。
    """

    def _adjust_thread_count(self):  # replicates stdlib, minus _threads_queues registry
        if self._idle_semaphore.acquire(timeout=0):
            return
        # 3.14 起 initializer/initargs 并进实例属性 _create_worker_context() 产的
        # worker context,_worker 签名也换成 (executor_ref, ctx, work_queue);≤3.13
        # 仍逐参传。两边都对齐各自 stdlib 原样,只做 daemon 化 + 不登记 _threads_queues。
        if hasattr(self, "_create_worker_context"):
            def weakref_cb(_, q=self._work_queue):
                q.put(None)
            args = (weakref.ref(self, weakref_cb),
                    self._create_worker_context(), self._work_queue)
        else:
            args = (weakref.ref(self), self._work_queue,
                    self._initializer, self._initargs)
        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = "%s_%d" % (self._thread_name_prefix or self, num_threads)
            t = threading.Thread(
                name=thread_name,
                target=_cf_thread._worker,
                args=args,
            )
            t.daemon = True
            t.start()
            self._threads.add(t)
