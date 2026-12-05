"""Direct/standalone VLA inference must re-anchor on a strict B7 handshake.

Regression: ``action_ops._run_inference`` asks for ``use_rtc`` from the registry
flag but has no previous plan.  The legacy default mode is ``inference_time``,
so a strict B7 server received ``use_rtc: true`` without ``inference_delay`` and
the client validator failed with::

    cb_rtc_response_invalid: inference_delay must be an integer >= 1

The server speaks first, so the fix negotiates at the actual send boundary:
one-shot and persistent handshakes both send the plain anchor (no RTC fields)
when the handshake declares only strict training_time/dense_rtc_v1.  Legacy
``rtc: true`` inference_time servers keep the historical two-field request, and
guided training_time requests keep their prefix and delay.

The transport here is a real local WebSocket server (fake model), not a mocked
RPC result, so the wire shape and response validator are exercised together.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:  # msgpack/websockets are present in the robot image and its test venv
    import msgpack
    import msgpack_numpy
    import websockets

    msgpack_numpy.patch()
    MISSING_DEPS = None
except ImportError as exc:  # pragma: no cover - minimal CI images
    MISSING_DEPS = str(exc)

from cerebellum_robot import vla as vla_mod  # noqa: E402
from cerebellum_robot.vla import infer_action_chunk  # noqa: E402

VIEWS = {
    "camera_front": b"front-jpeg",
    "camera_left": b"left-jpeg",
    "camera_right": b"right-jpeg",
}
STATE = {
    "follow1_pos": [0, 0, 0, 0, 0, 0, 3.9],
    "follow2_pos": [0, 0, 0, 0, 0, 0, 3.9],
}

B7_METADATA = {
    "action_horizon": 32,
    "cb_rtc": {
        "version": 1, "enabled": True, "mode": "training_time",
        "r_repr": "master", "pin": "row",
        "training_d_includes_row_zero": True,
        "execution_requires": "dense_rtc_v1", "source_phase_ns": True,
        "valid_rows": 31, "action_dt_s": 0.0337,
        "future_delay_max": 4, "extended_future_delay_max": 30,
        "delay_overflow_policy": "full_row_pin_warn",
    },
}


def _b7_response(observation: dict) -> dict:
    rows = 32
    guided = observation.get("use_rtc") is True
    delay = int(observation.get("inference_delay") or 0) if guided else 0
    left = np.zeros((rows, 7), dtype=np.float32)
    right = np.zeros((rows, 7), dtype=np.float32)
    left[:, 0] = np.arange(rows, dtype=np.float32)
    prediction = np.concatenate([left, right], axis=1)
    if guided:
        prefix = np.asarray(observation["prev_action_chunk"], dtype=np.float32)
        prediction[:delay + 1] = prefix[:delay + 1]
        left = prediction[:, :7].copy()
        right = prediction[:, 7:].copy()
    return {
        "follow1_pos": left,
        "follow2_pos": right,
        "action_pred": prediction,
        "cb_rtc": {
            "version": 1,
            "valid_rows": 31,
            "enabled": guided,
            "effective_delay": delay,
            "cb_d": delay + 1 if guided else 0,
            "source_phase_ns": 0,
        },
        "server_timing": {"infer_ms": 1.0},
    }


def _legacy_response(observation: dict) -> dict:
    rows = 4
    left = np.zeros((rows, 7), dtype=np.float32)
    right = np.zeros((rows, 7), dtype=np.float32)
    return {
        "follow1_pos": left,
        "follow2_pos": right,
        "action_pred": np.concatenate([left, right], axis=1),
        "server_timing": {"infer_ms": 1.0},
    }


class _FakeVlaServer:
    """Sends the handshake metadata first, then records each inference request."""

    def __init__(self, metadata: dict, response_builder):
        self.metadata = metadata
        self.response_builder = response_builder
        self.requests: list[dict] = []
        self.uri = ""
        self._ready = threading.Event()
        self._stop = None
        self._loop = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._stop = asyncio.Event()

        async def handler(websocket):
            await websocket.send(
                msgpack.packb(self.metadata, use_bin_type=True))
            observation = msgpack.unpackb(await websocket.recv(), raw=False)
            self.requests.append(observation)
            await websocket.send(
                msgpack.packb(
                    self.response_builder(observation), use_bin_type=True))
            await asyncio.sleep(0.05)

        async def main():
            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                self.uri = (
                    f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
                self._ready.set()
                await self._stop.wait()

        self._loop.run_until_complete(main())
        self._loop.close()

    def start(self) -> str:
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise RuntimeError("fake VLA server did not start")
        return self.uri

    def close(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=2.0)


class _ReconnectFakeVlaServer(_FakeVlaServer):
    """Declare B7 on the first connection, legacy RTC on the replacement.

    The first connection accepts the request but never replies, forcing the
    client's first-reply probe to reconnect and renegotiate metadata.
    """

    def __init__(self):
        super().__init__(B7_METADATA, _legacy_response)
        self.connections = 0

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._stop = asyncio.Event()

        async def handler(websocket):
            index = self.connections
            self.connections += 1
            metadata = (
                B7_METADATA if index == 0
                else {"model": "legacy", "rtc": True}
            )
            await websocket.send(msgpack.packb(metadata, use_bin_type=True))
            observation = msgpack.unpackb(await websocket.recv(), raw=False)
            self.requests.append(observation)
            if index == 0:
                # Accept but never reply: the probe must reconnect.
                try:
                    await websocket.recv()
                except Exception:
                    pass
                return
            await websocket.send(msgpack.packb(
                _legacy_response(observation), use_bin_type=True))
            await asyncio.sleep(0.05)

        async def main():
            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                self.uri = (
                    f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
                self._ready.set()
                await self._stop.wait()

        self._loop.run_until_complete(main())
        self._loop.close()


@unittest.skipIf(MISSING_DEPS is not None,
                 f"VLA test dependencies missing: {MISSING_DEPS}")
class DirectInferenceRtcNegotiationTest(unittest.TestCase):
    def tearDown(self):
        vla_mod._close_persistent_websockets()

    def _infer(self, server: _FakeVlaServer, **overrides):
        kwargs = {
            "instruction": "Lift the right arm.",
            "views": VIEWS,
            "state": STATE,
            "uri": server.start(),
            "timeout_s": 5.0,
            "use_rtc": True,
        }
        kwargs.update(overrides)
        return infer_action_chunk(**kwargs)

    def test_oneshot_standalone_request_reanchors_on_strict_b7(self):
        server = _FakeVlaServer(B7_METADATA, _b7_response)
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"VLA_PERSISTENT_WS": "0"}):
            result = self._infer(server)

        request = server.requests[0]
        self.assertNotIn("use_rtc", request)
        self.assertNotIn("rtc_mode", request)
        self.assertNotIn("inference_delay", request)
        self.assertNotIn("prev_action_chunk", request)
        self.assertFalse(result["rtc_sent"])
        self.assertTrue(result["rtc_anchor"])
        self.assertEqual(result["rtc_mode"], "training_time")
        self.assertTrue(result["rtc_validation"]["checked"])
        self.assertTrue(result["rtc_validation"]["ok"])
        self.assertEqual(result["rtc_validation"]["effective_delay"], 0)
        self.assertEqual(len(result["action_pred"]), 32)
        self.assertGreaterEqual(result["action_count"], 1)

    def test_persistent_standalone_request_reanchors_on_strict_b7(self):
        server = _FakeVlaServer(B7_METADATA, _b7_response)
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"VLA_PERSISTENT_WS": "1"}):
            result = self._infer(server)

        request = server.requests[0]
        self.assertNotIn("use_rtc", request)
        self.assertNotIn("rtc_mode", request)
        self.assertNotIn("inference_delay", request)
        self.assertFalse(result["rtc_sent"])
        self.assertTrue(result["rtc_anchor"])
        self.assertEqual(result["rtc_mode"], "training_time")
        self.assertTrue(result["rtc_validation"]["ok"])

    def test_legacy_inference_time_request_is_unchanged(self):
        server = _FakeVlaServer({"model": "legacy", "rtc": True}, _legacy_response)
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"VLA_PERSISTENT_WS": "0"}):
            result = self._infer(server)

        request = server.requests[0]
        self.assertIs(request["use_rtc"], True)
        self.assertEqual(request["rtc_mode"], "inference_time")
        self.assertNotIn("inference_delay", request)
        self.assertTrue(result["rtc_sent"])
        self.assertFalse(result["rtc_anchor"])
        self.assertEqual(result["rtc_mode"], "inference_time")

    def test_guided_training_time_request_keeps_prefix_and_delay(self):
        server = _FakeVlaServer(B7_METADATA, _b7_response)
        self.addCleanup(server.close)
        previous = np.arange(8 * 14, dtype=np.float32).reshape(8, 14)
        with mock.patch.dict(os.environ, {"VLA_PERSISTENT_WS": "0"}):
            result = self._infer(
                server,
                rtc_mode="training_time",
                prev_action_chunk=previous,
                inference_delay=2,
                s_model=2,
                max_inference_delay=30,
            )

        request = server.requests[0]
        self.assertIs(request["use_rtc"], True)
        self.assertEqual(request["rtc_mode"], "training_time")
        self.assertEqual(request["inference_delay"], 2)
        self.assertEqual(request["s_model"], 2)
        self.assertEqual(len(request["prev_action_chunk"]), 6)
        self.assertTrue(result["rtc_sent"])
        self.assertFalse(result["rtc_anchor"])
        self.assertTrue(result["rtc_validation"]["ok"])
        self.assertEqual(result["rtc_validation"]["effective_delay"], 2)

    def test_b7_to_legacy_reconnect_rebuilds_legacy_request(self):
        server = _ReconnectFakeVlaServer()
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {
            "VLA_PERSISTENT_WS": "1",
            "CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S": "1",
        }):
            result = self._infer(server)

        self.assertEqual(len(server.requests), 2, server.requests)
        # Attempt one derives a B7 anchor from the same immutable baseline.
        self.assertNotIn("use_rtc", server.requests[0])
        self.assertNotIn("rtc_mode", server.requests[0])
        # The replacement handshake is legacy: the second attempt restores the
        # historical two-field request instead of keeping the sticky anchor.
        self.assertIs(server.requests[1]["use_rtc"], True)
        self.assertEqual(server.requests[1]["rtc_mode"], "inference_time")
        self.assertNotIn("inference_delay", server.requests[1])
        self.assertTrue(result["rtc_sent"])
        self.assertFalse(result["rtc_anchor"])
        self.assertEqual(result["rtc_mode"], "inference_time")
        self.assertEqual(result["rtc_validation"], {})

    def test_only_legacy_no_prefix_rtc_defers_negotiation(self):
        seen: list = []
        previous = np.arange(8 * 14, dtype=np.float32).reshape(8, 14)

        def fake_sync(uri, observation, timeout_s, cancel_check=None,
                      transport_name="harrix-msgpack", api_key=None,
                      prepare_observation=None, *, timing=None):
            seen.append(prepare_observation)
            if observation.get("rtc_mode") == "training_time":
                return B7_METADATA, _b7_response(observation)
            return {"model": "legacy", "rtc": True}, _legacy_response(observation)

        def infer(**rtc):
            return infer_action_chunk(
                instruction="Lift the right arm.",
                views=VIEWS,
                state=STATE,
                uri="ws://127.0.0.1:9",
                timeout_s=5.0,
                **rtc,
            )

        with mock.patch.object(vla_mod, "_websocket_request_sync", fake_sync):
            infer(use_rtc=True)
            infer(
                use_rtc=True, rtc_mode="training_time",
                prev_action_chunk=previous, inference_delay=2, s_model=2,
            )
            infer(use_rtc=False)

        # Legacy standalone/no-prefix RTC renegotiates after the handshake;
        # guided training_time and non-RTC keep the pre-packed hot path.
        self.assertIsNotNone(seen[0])
        self.assertIsNone(seen[1])
        self.assertIsNone(seen[2])


if __name__ == "__main__":
    unittest.main()
