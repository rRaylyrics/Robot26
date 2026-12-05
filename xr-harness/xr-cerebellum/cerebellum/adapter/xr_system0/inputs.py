"""Bounded input fan-out. Slow consumers reconnect and establish a new baseline."""
import copy
import math
import queue
import threading
import time

import grpc


class InputHub:
    def __init__(self, capacity=32):
        self.lock = threading.Lock()
        self.capacity = capacity
        self.subscribers = set()
        self.latest = {}
        self.sequence = 0
        self.closed = False
        self.ready = False
        self.error = None

    def publish(self, source, buttons, axes=None, timestamp_unix_ms=None):
        with self.lock:
            if self.closed:
                return
            self.sequence += 1
            event = dict(schema_version=2, sequence=self.sequence, source=source,
                         buttons=dict(buttons), axes=dict(axes or {}),
                         timestamp_unix_ms=timestamp_unix_ms or int(time.time() * 1000))
            self.latest[source] = event
            for subscriber in list(self.subscribers):
                try:
                    subscriber.put_nowait(event)
                except queue.Full:
                    # An unknown number of edges was missed; never continue as
                    # if this were a complete history of the operator's intent.
                    while not subscriber.empty():
                        subscriber.get_nowait()
                    subscriber.put_nowait(None)
                    self.subscribers.remove(subscriber)

    def stream(self, context):
        subscriber = queue.Queue(self.capacity)
        with self.lock:
            if self.closed:
                return
            baseline = [dict(copy.deepcopy(v), initial=True) for v in self.latest.values()]
            self.subscribers.add(subscriber)
        try:
            for event in baseline:
                yield event
            while context.is_active() and not self.closed:
                try:
                    event = subscriber.get(timeout=0.2)
                except queue.Empty:
                    yield {"schema_version": 2, "heartbeat": True, "ready": self.ready, "error": self.error}
                    continue
                if event is None:
                    context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "input history lost; reconnect")
                yield event
        finally:
            with self.lock:
                self.subscribers.discard(subscriber)

    def close(self):
        with self.lock:
            self.closed = True


class RosJoystickInput:
    """The EX001 vendor mapping lives here, never in System1 or the browser."""
    def __init__(self, hub, config):
        self.hub, self.config = hub, config
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="adapter-inputs", daemon=True)
        self.thread.start()

    def _run(self):
        node = context = None
        try:
            import rclpy
            from rclpy.context import Context
            from rclpy.signals import SignalHandlerOptions
            from x2robot_msgs.msg import Joystick
            context = Context()
            rclpy.init(context=context, signal_handler_options=SignalHandlerOptions.NO)
            node = rclpy.create_node("system0_operator_inputs", context=context)
            for binding in self.config["bindings"]:
                def receive(msg, binding=binding):
                    mapping = binding["buttons"]
                    if any(not hasattr(msg, field) for field in mapping.values()):
                        self.hub.error = "configured joystick field is missing"
                        self.hub.ready = False
                        return
                    axes = {}
                    for name, field in binding.get("axes", {}).items():
                        axis = float(getattr(msg, field, 0.0))
                        axes[name] = max(-1.0, min(1.0, axis)) if math.isfinite(axis) else 0.0
                    stamp = getattr(getattr(msg, "header", None), "stamp", None)
                    ts = (int(stamp.sec) * 1000 + int(stamp.nanosec) // 1000000) if stamp else None
                    self.hub.publish(binding["device_id"],
                                     {name: bool(getattr(msg, field)) for name, field in mapping.items()},
                                     axes, ts)
                    self.hub.ready, self.hub.error = True, None
                node.create_subscription(Joystick, binding["topic"], receive, 10)
            while not self.stop.is_set():
                rclpy.spin_once(node, timeout_sec=0.1)
        except Exception as exc:
            self.hub.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.hub.ready = False
            if node is not None:
                node.destroy_node()
            if context is not None and context.ok():
                context.shutdown()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
