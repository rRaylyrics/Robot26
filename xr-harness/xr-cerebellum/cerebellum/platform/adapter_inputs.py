"""System1 input subscriber: generic device buttons/axes, no vendor imports."""
import math
import threading
import time

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.struct_pb2 import Struct
from google.protobuf.json_format import MessageToDict


class InputEdges:
    def __init__(self, debounce_s=0.1):
        self.previous = {}
        self.last = {}
        self.sequences = {}
        self.debounce_s = debounce_s

    def consume(self, sample):
        source = sample.get("source")
        if sample.get("schema_version") != 2 or not isinstance(source, str) or not 1 <= len(source) <= 128:
            return None
        buttons = sample.get("buttons")
        if not isinstance(buttons, dict) or any(not isinstance(v, bool) for v in buttons.values()):
            return None
        sequence = sample.get("sequence", 0)
        if (isinstance(sequence, bool) or not isinstance(sequence, (int, float))
                or not math.isfinite(sequence) or sequence < 0 or not float(sequence).is_integer()):
            return None
        if sequence <= self.sequences.get(source, -1):
            return None
        self.sequences[source] = sequence
        prior = self.previous.get(source)
        self.previous[source] = dict(buttons)
        if prior is None or sample.get("initial"):
            return None
        now = time.monotonic()
        rising = set()
        for button, pressed in buttons.items():
            key = (source, button)
            if pressed and not prior.get(button, True) and now - self.last.get(key, -math.inf) >= self.debounce_s:
                self.last[key] = now
                rising.add(button)
        axes = sample.get("axes", {})
        if not isinstance(axes, dict):
            axes = {}
        axes = {key: max(-1., min(1., value)) if isinstance(value, (int, float))
                and not isinstance(value, bool) and math.isfinite(value) else 0.
                for key, value in axes.items()}
        return {**sample, "rising": rising, "axes": axes}


class AdapterInputClient:
    def __init__(self, target, receive, status, neutral, debounce_s=0.1):
        self.target, self.receive, self.status, self.neutral = target, receive, status, neutral
        self.debounce_s = debounce_s
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.call = None
        self.key = None
        self.thread = threading.Thread(target=self._run, name="adapter-input-stream", daemon=True)
        self.monitor = threading.Thread(target=self._monitor, name="adapter-input-target", daemon=True)
        self.thread.start()
        self.monitor.start()

    def _monitor(self):
        while not self.stop.wait(0.1):
            key, address = self.target()
            with self.lock:
                if self.call is not None and key != self.key:
                    self.call.cancel()

    def _run(self):
        while not self.stop.is_set():
            key, address = self.target()
            if not address:
                self.status(False, None)
                self.stop.wait(0.2)
                continue
            edges = InputEdges(self.debounce_s)
            error = None
            try:
                with grpc.insecure_channel(address, options=(("grpc.max_receive_message_length", 65536),)) as channel:
                    call = channel.unary_stream("/cerebellum.system0.v1.Adapter/StreamInputs",
                        request_serializer=Empty.SerializeToString, response_deserializer=Struct.FromString)(Empty())
                    with self.lock:
                        self.key, self.call = key, call
                    for raw in call:
                        if self.stop.is_set() or self.target()[0] != key:
                            call.cancel()
                            break
                        sample = MessageToDict(raw)
                        if sample.get("heartbeat"):
                            self.status(bool(sample.get("ready")), sample.get("error"))
                            if not sample.get("ready"):
                                self.neutral()
                            continue
                        self.status(True, None)
                        event = edges.consume(sample)
                        if event is not None:
                            self.receive(key, event)
            except Exception as exc:
                error = f"{type(exc).__name__}: input stream unavailable"
            finally:
                with self.lock:
                    self.call = None
                self.status(False, error)
                self.neutral()
            self.stop.wait(0.2)

    def close(self):
        self.stop.set()
        with self.lock:
            if self.call is not None:
                self.call.cancel()
        self.thread.join(timeout=2)
        self.monitor.join(timeout=1)
