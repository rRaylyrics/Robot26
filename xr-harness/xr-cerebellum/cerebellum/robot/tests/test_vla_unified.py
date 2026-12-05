"""统一模型服务（wallx-unified）契约回归：入参编码 / 出参解码 / 端到端推理。

服务端行为（真实契约）：连上先发一帧 metadata；之后每轮客户端发一帧观测、
服务端回一帧动作；推理失败**不返回错误包**，直接以内部错误关闭连接。
这里用一个假服务端把这些行为逐条钉住。
"""
from __future__ import annotations

import asyncio
import io
import socket
import sys
import threading
import unittest
from pathlib import Path

import msgpack
import websockets
from PIL import Image

CLIENT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT_ROOT / "src"))

from cerebellum_robot import vla  # noqa: E402
from cerebellum_robot.vla_unified import (  # noqa: E402
    UNIFIED_TRANSPORT,
    UnifiedProtocolError,
    decode_response,
    encode_observation,
    to_action_chunk,
)


def _jpeg(color=(200, 30, 30), size=(32, 24)) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    import base64
    return base64.b64encode(buffer.getvalue()).decode("ascii")


VIEWS = {
    "camera_front": _jpeg(),
    "camera_left": _jpeg((30, 200, 30)),
    "camera_right": _jpeg((30, 30, 200)),
}

#: 平台内部 state 形状（robot RPC GetState）：end_pose 是 7 维 xyz+xyzw、gripper 单独。
STATE = {
    "left": {"end_pose": [0.1, 0.2, 0.3, 0.0, 0.0, 0.0, 1.0], "gripper": 0.0},
    "right": {"end_pose": [0.4, 0.5, 0.6, 0.0, 0.0, 0.0, 1.0], "gripper": 0.0},
}

#: 已经是 euler 的扁平形状（内部 14 维风格）也应被接受。
STATE_EULER = {
    "left": {"pose": [0.1, 0.2, 0.3, 0.0, 0.0, 0.0], "gripper": 1.5},
    "right": {"pose": [0.4, 0.5, 0.6, 0.0, 0.0, 0.0], "gripper": 1.5},
}


class ObservationEncodingTests(unittest.TestCase):
    def test_encodes_the_documented_state_keys(self):
        wire = encode_observation(state=STATE, views=VIEWS, instruction="pick up the block")
        self.assertEqual(set(wire["views"]), {"camera_front", "camera_left", "camera_right"})
        self.assertEqual(wire["state"]["follow_left_position"], [0.1, 0.2, 0.3])
        self.assertEqual(wire["state"]["follow_left_rotation"], [0.0, 0.0, 0.0])
        self.assertEqual(wire["state"]["follow_left_gripper"], 0.0)
        self.assertEqual(wire["instruction"], "pick up the block")
        # 本平台不发底盘/升降/头部：服务端补 0，我们不伪造。
        for key in ("velocity_decomposed", "height", "head_actions"):
            self.assertNotIn(key, wire["state"])
        self.assertFalse(wire["use_rtc"])

    def test_missing_view_is_an_explicit_error(self):
        broken = {k: v for k, v in VIEWS.items() if k != "camera_left"}
        with self.assertRaises(UnifiedProtocolError) as ctx:
            encode_observation(state=STATE, views=broken, instruction="x")
        self.assertIn("camera_left", str(ctx.exception))

    def test_empty_instruction_is_rejected(self):
        with self.assertRaises(UnifiedProtocolError):
            encode_observation(state=STATE, views=VIEWS, instruction="   ")

    def test_rtc_requires_both_companions(self):
        with self.assertRaises(UnifiedProtocolError) as ctx:
            encode_observation(state=STATE, views=VIEWS, instruction="x", use_rtc=True)
        self.assertIn("prev_action_chunk", str(ctx.exception))

    def test_rtc_fields_are_forwarded_when_complete(self):
        chunk = [[0.0] * 14 for _ in range(16)]
        wire = encode_observation(state=STATE, views=VIEWS, instruction="x",
                                  use_rtc=True, prev_action_chunk=chunk,
                                  inference_delay=4, rtc_mode="inference_time")
        self.assertTrue(wire["use_rtc"])
        self.assertEqual(len(wire["prev_action_chunk"]), 16)
        self.assertEqual(wire["inference_delay"], 4)
        self.assertEqual(wire["rtc_mode"], "inference_time")

    def test_rtc_fields_without_flag_are_a_contradiction(self):
        with self.assertRaises(UnifiedProtocolError):
            encode_observation(state=STATE, views=VIEWS, instruction="x",
                              prev_action_chunk=[[0.0] * 14])


class ResponseDecodingTests(unittest.TestCase):

    @staticmethod
    def _response(steps=4):
        return {
            "follow1_pos": [[0.1 * i, 0, 0, 0, 0, 0, 1.0] for i in range(steps)],
            "follow2_pos": [[0.2 * i, 0, 0, 0, 0, 0, 1.0] for i in range(steps)],
            "predict_action_norm": [[[0.0] * 26] * steps],
            "usage": {"input_tokens": 128, "output_tokens": steps, "total_tokens": 132},
            "metainfo_echo": {"policy_version": "wallx_2609", "model_hash": "abc"},
            "server_timing": {"infer_ms": 52.1, "t_recv": 1.0, "t_send": 2.0},
        }

    def test_decodes_arms_usage_and_metainfo(self):
        decoded = decode_response(self._response())
        self.assertEqual(len(decoded["left"]), 4)
        self.assertEqual(decoded["usage"]["total_tokens"], 132)
        self.assertEqual(decoded["metainfo"]["policy_version"], "wallx_2609")
        self.assertEqual(decoded["timing"]["infer_ms"], 52.1)

    def test_action_chunk_concatenates_to_14d(self):
        chunk = to_action_chunk(decode_response(self._response(8)), skip_first_step=True)
        self.assertEqual(len(chunk), 7)  # 8 步，跳过首步
        self.assertEqual(len(chunk[0]), 14)
        self.assertAlmostEqual(chunk[0][0], 0.1)   # 左臂第 2 步
        self.assertAlmostEqual(chunk[0][7], 0.2)   # 右臂第 2 步

    def test_missing_arm_key_fails_explicitly(self):
        response = self._response()
        del response["follow2_pos"]
        with self.assertRaises(UnifiedProtocolError) as ctx:
            decode_response(response)
        self.assertIn("follow2_pos", str(ctx.exception))

    def test_predict_action_norm_is_not_treated_as_actions(self):
        response = self._response()
        del response["follow1_pos"]
        with self.assertRaises(UnifiedProtocolError):
            decode_response(response)  # 只有 26 维归一化输出不算动作

    def test_unequal_arm_lengths_are_rejected(self):
        response = self._response()
        response["follow2_pos"] = response["follow2_pos"][:2]
        with self.assertRaises(UnifiedProtocolError):
            decode_response(response)


class _FakeUnifiedServer:
    """一帧 metadata + 每轮一帧回包；__fail__ 打开时以内部错误关闭连接。"""

    def __init__(self, *, fail_after=None, metadata=None):
        self.fail_after = fail_after
        self.metadata = metadata or {"protocol_version": "3", "policy_version": "wallx_2609"}
        self.received: list[dict] = []
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()   # 只要一个空闲端口；真正监听交给 websockets.serve
        self._server_ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def uri(self):
        return f"ws://127.0.0.1:{self.port}"

    def _serve(self):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._handle())
        except RuntimeError:
            # 测试结束由 close() 停环——这是预期的收尾，不是失败。
            pass

    async def _handle(self):
        async def handler(ws):
            self._server_ready.set()
            await ws.send(msgpack.packb(self.metadata, use_bin_type=True))
            count = 0
            try:
                async for raw in ws:
                    self.received.append(msgpack.unpackb(raw, raw=False))
                    count += 1
                    if self.fail_after is not None and count > self.fail_after:
                        # 契约：推理失败**不返回错误包**，直接内部错误关闭连接
                        await ws.close(code=1011, reason="inference failed")
                        return
                    steps = 4
                    reply = {
                        "follow1_pos": [[0.01 * i, 0, 0, 0, 0, 0, 1.0] for i in range(steps)],
                        "follow2_pos": [[0.02 * i, 0, 0, 0, 0, 0, 1.0] for i in range(steps)],
                        "server_timing": {"infer_ms": 12.0},
                    }
                    await ws.send(msgpack.packb(reply, use_bin_type=True))
            except Exception:  # noqa: BLE001
                return

        await websockets.serve(handler, "127.0.0.1", self.port)
        await self._loop.create_future()

    def close(self):
        with __import__("contextlib").suppress(Exception):
            self._loop.call_soon_threadsafe(self._loop.stop)
        return


class EndToEndTests(unittest.TestCase):
    def test_infer_round_trip_over_the_unified_transport(self):
        server = _FakeUnifiedServer()
        # 假服务端在独立线程里起 loop，稍微等一下端口就绪
        try:
            result = vla.infer_action_chunk(
                instruction="pick up the block",
                views=VIEWS,
                state=STATE,
                uri=server.uri,
                transport_name=UNIFIED_TRANSPORT,
                unified_options={"policy_mode": "pi05", "num_flow_steps": 10},
            )
        finally:
            server.close()
        self.assertTrue(result["ok"])
        self.assertEqual(result["transport"], UNIFIED_TRANSPORT)
        self.assertEqual(result["action_count"], 3)     # 4 步跳过首步
        self.assertEqual(len(result["actions"][0]), 14)
        sent = server.received[0]
        self.assertEqual(sent["policy_mode"], "pi05")
        self.assertEqual(sent["num_flow_steps"], 10)
        self.assertEqual(sent["instruction"], "pick up the block")
        self.assertEqual(set(sent["state"]), {
            "follow_left_position", "follow_left_rotation", "follow_left_gripper",
            "follow_right_position", "follow_right_rotation", "follow_right_gripper"})
        self.assertEqual(list(sent["views"]), ["camera_front", "camera_left", "camera_right"])

    def test_server_side_inference_failure_surfaces_as_an_error(self):
        """服务端以内部错误关连接时，客户端必须报错而不是返回空动作块。"""
        server = _FakeUnifiedServer(fail_after=0)
        try:
            with self.assertRaises(Exception) as ctx:
                vla.infer_action_chunk(
                    instruction="pick up the block", views=VIEWS, state=STATE,
                    uri=server.uri, transport_name=UNIFIED_TRANSPORT)
        finally:
            server.close()
        self.assertFalse(isinstance(ctx.exception, AssertionError))


class RegistryCompatibilityTests(unittest.TestCase):
    def test_both_transports_remain_accepted(self):
        """兼容：旧 harrix 直连与统一服务并存，不是二选一地删掉旧的。"""
        sys.path.insert(0, str(CLIENT_ROOT.parent / "platform"))
        import data_sources.vla_registry as vla_registry
        self.assertIn("harrix-msgpack", vla_registry.VLA_KNOWN_TRANSPORTS)
        self.assertIn(UNIFIED_TRANSPORT, vla_registry.VLA_KNOWN_TRANSPORTS)


if __name__ == "__main__":
    unittest.main()