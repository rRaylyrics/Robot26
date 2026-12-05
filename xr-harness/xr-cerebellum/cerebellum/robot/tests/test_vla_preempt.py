"""在飞 VLA 推理的平台抢占 + 首回包探测重连（v1 修复回归网）。

运行（cerebellum/robot/ 目录下）:  python3 -m unittest tests.test_vla_preempt -v

背景（线上事故现场还原）：新 run 的第一帧推理在阻塞 websocket recv 上挂满
120s timeout——/terminate 落的停止哨兵只能在 cycle 边界被看见，用户体感
「点了终止也结束不了」。修好后：
  - 哨兵（stop/takeover/hold/指令热切换）经 cancel_check 轮询即刻抢占在飞
    推理（VLARequestPreempted）；
  - 新会话首回包超过探测窗（默认 10s）判半死：断线重连重发一次。
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import msgpack
import msgpack_numpy
import numpy as np
import websockets

CLIENT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT_ROOT / "src"))
# motion_pb2_grpc 里按顶层模块 import motion_pb2——robot_rpc 路径需要包目录在
# sys.path（test_robocontrol_rpc_integration 同样约定）。
sys.path.insert(0, str(CLIENT_ROOT / "src" / "cerebellum_robot"))

from cerebellum_robot import vla as vla_mod  # noqa: E402
from cerebellum_robot.vla import (  # noqa: E402
    VLARequestPreempted,
    infer_action_chunk,
)

msgpack_numpy.patch()


PROBE_ENV = "CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S"


def _valid_observation_kwargs(uri, **over):
    kwargs = {
        "instruction": "Move both mock arms.",
        "views": {
            "camera_front": b"front-jpeg",
            "camera_left": b"left-jpeg",
            "camera_right": b"right-jpeg",
        },
        "state": {
            "follow1_pos": [0, 0, 0, 0, 0, 0, 3.9],
            "follow2_pos": [0, 0, 0, 0, 0, 0, 3.9],
        },
        "uri": uri,
        "timeout_s": 5.0,
    }
    kwargs.update(over)
    return kwargs


def _actions_reply(observation):
    left = np.asarray(
        [
            observation["state"]["follow1_pos"],
            [0.01, 0, 0, 0, 0, 0, 3.9],
            [0.02, 0, 0, 0, 0, 0, 3.8],
        ],
        dtype=np.float32,
    )
    right = np.asarray(
        [
            observation["state"]["follow2_pos"],
            [0, -0.01, 0, 0, 0, 0, 3.9],
            [0, -0.02, 0, 0, 0, 0, 3.8],
        ],
        dtype=np.float32,
    )
    return msgpack.packb(
        {
            "follow1_pos": left,
            "follow2_pos": right,
            "server_timing": {"infer_ms": 1.0},
        },
        use_bin_type=True,
    )


class _FakeVlaServer:
    """可控假 VLA ws 服务：前 silent_first 条连接只收不回（模拟半死会话）。"""

    def __init__(self, silent_first: int = 0, meta_delay_s: float = 0.0):
        self.silent_first = silent_first
        self.meta_delay_s = meta_delay_s
        self.connections = 0
        self.replies = 0
        self.loop = None
        self.port = None
        self._thread = None

    async def _handler(self, websocket):
        self.connections += 1
        silent = self.connections <= self.silent_first
        if self.meta_delay_s:
            # 拉大 metadata 交付窗：竞态回归测试里用它把 warmup/推理两条
            # _ensure_connected 协程叠进同时建链的窗口。
            await asyncio.sleep(self.meta_delay_s)
        await websocket.send(
            msgpack.packb({"model": "wall-x-mock", "env": "x2robot"},
                          use_bin_type=True)
        )
        try:
            payload = await websocket.recv()
            observation = msgpack.unpackb(payload, raw=False)
            if silent:
                # 半死会话：请求收下但永恒不回帧（线上 120s 挂死的形态）。
                while True:
                    await asyncio.sleep(1.0)
            self.replies += 1
            await websocket.send(_actions_reply(observation))
            await asyncio.sleep(0.05)  # 给客户端收帧时间
        except websockets.ConnectionClosed:
            pass

    def start(self):
        started = threading.Event()

        def runner():
            async def main():
                self.loop = asyncio.get_running_loop()
                async with websockets.serve(self._handler, "127.0.0.1", 0) as srv:
                    self.port = srv.sockets[0].getsockname()[1]
                    started.set()
                    await asyncio.Future()  # serve forever
            asyncio.run(main())

        self._thread = threading.Thread(target=runner, daemon=True,
                                        name="fake-vla-server")
        self._thread.start()
        assert started.wait(timeout=5.0)
        return f"ws://127.0.0.1:{self.port}"


class FirstReplyProbeTest(unittest.TestCase):
    """新会话首帧不回：探测窗内判半死 → 断线重连 → 重发成功（不等满 timeout_s）。"""

    def test_server_reply_immediately_needs_no_reconnect(self):
        server = _FakeVlaServer(silent_first=0)
        uri = server.start()
        result = infer_action_chunk(**_valid_observation_kwargs(uri))
        self.assertEqual(len(result["actions"]), 2)
        self.assertEqual(server.connections, 1)

    def test_silent_session_reconnects_once_and_succeeds(self):
        server = _FakeVlaServer(silent_first=1)
        uri = server.start()
        with mock.patch.dict(os.environ, {PROBE_ENV: "0.3"}):
            started = time.monotonic()
            result = infer_action_chunk(**_valid_observation_kwargs(uri))
        elapsed = time.monotonic() - started
        self.assertEqual(len(result["actions"]), 2)
        # 探测窗下限钳到 1s：总耗时必须远小于完整 timeout_s（5s）。
        self.assertLess(elapsed, 4.0, f"重连恢复不应拖到 timeout：{elapsed:.1f}s")
        self.assertGreaterEqual(server.connections, 2, "必须换连接重发")
        self.assertEqual(server.replies, 1, "旧会话的回包不能与新请求串包")
        first, second = result["transport_timing"]["attempts"]
        self.assertEqual(first["outcome"], "timeout")
        self.assertGreater(first["reply_wait_ms"], 0)
        self.assertFalse(second["connection_reused"])
        self.assertGreater(second["response_bytes"], 0)

    def test_permanently_dead_server_still_fails_within_total_timeout(self):
        server = _FakeVlaServer(silent_first=10)
        uri = server.start()
        with mock.patch.dict(os.environ, {PROBE_ENV: "0.3"}):
            started = time.monotonic()
            with self.assertRaises(Exception):
                infer_action_chunk(**_valid_observation_kwargs(uri))
        elapsed = time.monotonic() - started
        # 探测(1s) + 总预算(5s) 内必须失败，绝不无限重试。
        self.assertLess(elapsed, 8.0, f"总预算必须兜底：{elapsed:.1f}s")


class InflightPreemptTest(unittest.TestCase):
    """cancel_check 抢占在飞推理：哨兵一落即刻返回，不等 timeout_s。"""

    def test_persistent_path_preempts_during_reply_wait(self):
        server = _FakeVlaServer(silent_first=10)
        uri = server.start()
        calls = {"n": 0}

        def cancel_check():
            calls["n"] += 1
            return "stop_sentinel" if calls["n"] >= 2 else None

        started = time.monotonic()
        with self.assertRaises(VLARequestPreempted) as ctx:
            infer_action_chunk(**_valid_observation_kwargs(
                uri, timeout_s=30.0, cancel_check=cancel_check))
        elapsed = time.monotonic() - started
        self.assertIn("stop_sentinel", ctx.exception.preempt_reason)
        self.assertLess(elapsed, 5.0, f"抢占必须即时生效：{elapsed:.1f}s")

    def test_preempt_then_new_request_reconnects_cleanly(self):
        server = _FakeVlaServer(silent_first=1)
        uri = server.start()

        def cancel_check():
            return "stop_sentinel"

        with self.assertRaises(VLARequestPreempted):
            infer_action_chunk(**_valid_observation_kwargs(
                uri, timeout_s=30.0, cancel_check=cancel_check))
        # 抢占断线后，同一 URI 的下一个请求必须重连到健康会话（server 第 2
        # 条连接开始正常回包）。
        result = infer_action_chunk(**_valid_observation_kwargs(uri))
        self.assertEqual(len(result["actions"]), 2)
        self.assertGreaterEqual(server.connections, 2)

    def test_oneshot_path_preempts_when_persistent_disabled(self):
        server = _FakeVlaServer(silent_first=10)
        uri = server.start()

        def cancel_check():
            return "human_hold"

        with mock.patch.dict(os.environ, {"VLA_PERSISTENT_WS": "0"}):
            started = time.monotonic()
            with self.assertRaises(VLARequestPreempted) as ctx:
                infer_action_chunk(**_valid_observation_kwargs(
                    uri, timeout_s=30.0, cancel_check=cancel_check))
        elapsed = time.monotonic() - started
        self.assertIn("human_hold", str(ctx.exception))
        self.assertLess(elapsed, 5.0, f"一次性路径抢占也要即时：{elapsed:.1f}s")


class WarmupInferenceConnectRaceTest(unittest.TestCase):
    """warmup 与首拍推理并发建链（线上「新 run 首帧挂死 120s」根因）：
    两条 _ensure_connected 协程叠进建链窗口也不准各开一条 TCP——
    断言服务端只见 1 条连接、请求完成、metadata 归属同一连接。"""

    def test_concurrent_warmup_and_first_request_single_connection(self):
        for _ in range(4):  # 竞态用例多跑几轮压时序
            server = _FakeVlaServer(meta_delay_s=0.15)
            uri = server.start()
            client = vla_mod._PersistentWebSocket(uri)
            self.addCleanup(lambda c=client: c.close())
            import msgpack as _mp

            payload = _mp.packb({
                "state": {
                    "follow1_pos": [0, 0, 0, 0, 0, 0, 3.9],
                    "follow2_pos": [0, 0, 0, 0, 0, 0, 3.9],
                },
                "views": {},
                "instruction": "race",
            }, use_bin_type=True)
            results = {}
            def prepare(metadata):
                self.assertIsNotNone(metadata, "首拍必须等握手元数据就绪")
                return payload

            threads = [
                threading.Thread(
                    target=lambda: results.__setitem__(
                        "warmup", client.warmup(5.0)),
                    daemon=True),
                threading.Thread(
                    target=lambda: results.__setitem__(
                        "request", client.request(prepare, 5.0)),
                    daemon=True),
            ]
            started = time.monotonic()
            threads[0].start()
            while server.connections == 0 and time.monotonic() - started < 2.0:
                time.sleep(0.005)
            self.assertEqual(server.connections, 1)
            threads[1].start()
            for t in threads:
                t.join(timeout=10.0)
            self.assertLess(time.monotonic() - started, 8.0, "竞态下不许挂死")
            self.assertIn("request", results)
            self.assertEqual(
                server.connections, 1,
                f"并发 warmup+首拍推理只许建一条 TCP：{server.connections}")
            self.assertEqual(server.replies, 1)
            self.assertIsNotNone(results["request"][0],
                                 "metadata 必须随连接归属本客户端")


class InferAndExecutePreemptTranslationTest(unittest.TestCase):
    """robot_rpc 层翻译：推理期 VLARequestPreempted → 与执行期抢占同形的结果
    （motion.preempted=True / execution_started=False），不给上层抛异常。"""

    def _rh(self):
        from cerebellum_robot.robot_rpc import RobotRpc

        rh = RobotRpc(address="127.0.0.1:1")
        rh._write_vla_log = lambda event, **fields: None
        rh.get_state = lambda: {
            "left": {"end_pose": [0] * 7, "gripper": 0.0,
                     "joints_pos": [], "joints_vel": [], "wrench_local": []},
            "right": {"end_pose": [0] * 7, "gripper": 0.0,
                      "joints_pos": [], "joints_vel": [], "wrench_local": []},
        }
        return rh

    def test_preempted_inference_becomes_motion_preempted_result(self):
        rh = self._rh()

        def boom(*args, **kwargs):
            raise VLARequestPreempted("stop_sentinel")

        rh.send_vla_request = boom
        result = rh.infer_and_execute(
            "把香蕉放到盘子上",
            views={"camera_front": b"a"},
            vla_uri="ws://127.0.0.1:1",
        )
        motion = result["motion"]
        self.assertTrue(motion["preempted"])
        self.assertEqual(motion["preempt_reason"], "stop_sentinel")
        self.assertFalse(motion["execution_started"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["vla"]["preempted"])
        self.assertEqual(result["vla"]["preempt_reason"], "stop_sentinel")


if __name__ == "__main__":
    unittest.main()
