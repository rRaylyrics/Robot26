"""Concurrent RAP State inputs. This module never creates a Motion client.

Each subscription retains its latest frame, not an unbounded replay queue.
Target identity is (system0_id, instance_id, capability); clocks remain device-owned.
"""
import copy
import json
import math
import threading
import time
import uuid

import grpc
from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_connection import Connection as RapConnection
from cerebellum_robot.platform_observations import Reader
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport, validate_read_targets

# Input devices are low-rate and may take hundreds of milliseconds per capture
# (for example a full-screen screenshot). The RAP wire default is 500 ms; that
# is a good motion-state limit but too tight for an image input subscription.
INPUT_MAX_AGE_MS = 1000


def selected_targets(connection, description, *, allow_read_services=False):
    capabilities = {(cap["instance_id"], cap["capability"]): cap["definition"]
                    for cap in description.get("rap_capabilities", [])}
    selected = connection.get("input_targets", [])
    rate = connection.get("input_rate_hz", 5)
    validate_read_targets(selected)
    groups = {}
    for target in selected:
        key = (target["instance_id"], target["capability"])
        cap = capabilities.get(key, {})
        kind = cap.get("kind")
        # Continuous subscriptions own state/observation only. An explicit
        # one-shot read may also consume a declared native read capability
        # (for example a service/state query): access is the public protocol
        # direction, so 'read' is authoritative for that narrow route.
        read_service = (allow_read_services and kind not in {"state", "observation"}
                        and cap.get("access") == "read")
        if kind not in {"state", "observation"} and not read_service:
            raise ValueError(f"unknown RAP input target: {key}")
        if not read_service:
            maximum = cap.get("semantics", {}).get("max_rate_hz", 120)
            if (isinstance(maximum, bool) or not isinstance(maximum, (int, float))
                    or not math.isfinite(maximum) or maximum <= 0 or rate > maximum):
                raise ValueError(f"{key} does not support {rate} Hz")
        groups.setdefault("service" if read_service else kind, []).append(target)
    return groups


def frame_payload(frame, include_data=False):
    result = MessageToDict(frame, preserving_proto_field_name=True)
    if not include_data:
        for raw, sample in zip(frame.samples, result.get("samples", [])):
            if raw.WhichOneof("payload") == "data":
                sample.pop("data", None)
                sample["byte_length"] = len(raw.data)
    return result


def validate_frame(frame, targets):
    expected = {(t["instance_id"], t["capability"]) for t in targets}
    actual = {(s.target.instance_id, s.target.capability) for s in frame.samples}
    if len(frame.samples) != len(targets) or actual != expected:
        raise ValueError("input frame targets do not match subscription")



def _read_native_service_once(channel, targets, address=None):
    """Declared service reads share the resident metadata cache and ingress."""
    from cerebellum_robot import platform_observations as pool
    if pool.configured():
        if not address: raise ValueError('resident metadata read requires address')
        from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
        frame=pool.native_read(address,v3.ReadRequest(
            targets=[v3.TargetRef(instance_id=t['instance_id'],capability=t['capability']) for t in targets],
            max_age_ms=INPUT_MAX_AGE_MS),timeout=5)
        validate_frame(frame,targets)
        return frame_payload(frame,include_data=True)
    # Explicit standalone library use, before a platform owner is configured.
    transport = RapTransport(channel, metrics_peer=address)
    call = transport.state.Read(
        pb.ReadRequest(targets=targets, mode=pb.ONCE, max_age_ms=INPUT_MAX_AGE_MS), timeout=5)
    try:
        frame=next(call)
        validate_frame(frame,targets)
        return frame_payload(frame,include_data=True)
    finally: call.cancel()


class Subscription:
    def __init__(self, connection, description, notify):
        self.connection, self.description = connection, description
        self.groups = selected_targets(connection, description)
        self.notify = notify
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.states = {kind: {"status": "connecting", "error": None} for kind in self.groups}
        self.calls = {}
        self.threads = []
        self.channel = grpc.insecure_channel(connection["motion_addr"],
            options=(("grpc.max_receive_message_length", 32 * 1024 * 1024),))

    def start(self):
        for kind, targets in self.groups.items():
            thread = threading.Thread(target=self._receive, args=(kind, targets),
                name=f"rap-input-{self.connection['id']}-{kind}", daemon=True)
            self.threads.append(thread)
            thread.start()

    def _receive(self, kind, targets):
        address = self.connection["motion_addr"]
        upstream = RapConnection(self.channel, metrics_peer=address).state
        method = Reader(address, upstream).Read
        while not self.stop.is_set():
            stream_id = uuid.uuid4().hex
            try:
                call = method(pb.ReadRequest(targets=targets, mode=pb.CONTINUOUS,
                    rate_hz=self.connection.get("input_rate_hz", 5),
                    max_age_ms=INPUT_MAX_AGE_MS))
                with self.lock:
                    self.calls[kind] = call
                    if self.stop.is_set():
                        call.cancel()
                for frame in call:
                    if self.stop.is_set():
                        break
                    validate_frame(frame, targets)
                    with self.lock:
                        self.states[kind] = {"status": "streaming", "error": None,
                            "stream_id": stream_id, "received_at_unix_ms": time.time_ns() // 1_000_000,
                            "received_monotonic": time.monotonic(), "frame": frame}
                    self.notify()
                error = "input stream ended"
            except grpc.RpcError as exc:
                error = f"{exc.code().name}: {exc.details()}"
            except Exception as exc:
                error = str(exc)
            finally:
                with self.lock:
                    call = self.calls.pop(kind, None)
                if call is not None:
                    call.cancel()
            with self.lock:
                # Never expose a disconnected source's old frame as current.
                self.states[kind] = {"status": "disconnected", "error": error}
            self.notify()
            self.stop.wait(1)

    def snapshot(self, include_data=False):
        with self.lock:
            states = {kind: dict(value) for kind, value in self.states.items()}
        for value in states.values():
            received = value.pop("received_monotonic", None)
            if received is not None:
                value["age_ms"] = int((time.monotonic() - received) * 1000)
                if value["age_ms"] > max(2000, 3000 / self.connection.get("input_rate_hz", 5)):
                    value["status"] = "stale"
            if "frame" in value:
                value["frame"] = frame_payload(value["frame"], include_data)
        return states

    def close(self):
        self.stop.set()
        with self.lock:
            for call in self.calls.values():
                call.cancel()
        self.channel.close()
        for thread in self.threads:
            thread.join(timeout=2)


class InputPool:
    def __init__(self):
        self.condition = threading.Condition(threading.RLock())
        self.revision = 0
        self.targets = {}
        self.workers = {}
        self.started = False

    def _notify(self):
        with self.condition:
            self.revision += 1
            self.condition.notify_all()

    def sync(self, connections, profiles, *, defer_io=False):
        """Swap subscription metadata; optionally finish thread I/O after unlock."""
        targets = {key: (copy.deepcopy(connection), copy.deepcopy(profiles.get(key, {})))
                   for key, connection in connections.items()}
        removed, added = [], []
        with self.condition:
            for key, worker in list(self.workers.items()):
                if targets.get(key) != self.targets.get(key) or not self.started:
                    removed.append(self.workers.pop(key))
            self.targets = targets
            if self.started:
                for key, (connection, profile) in targets.items():
                    if key in self.workers or not connection.get("input_targets") or profile.get("discovery_error"):
                        continue
                    description = profile.get("descriptor", {})
                    if not description.get("rap_capabilities"):
                        continue
                    worker = Subscription(connection, description, self._notify)
                    self.workers[key] = worker
                    added.append(worker)
            self._notify()
        def finish():
            for worker in removed:
                worker.close()
            for worker in added:
                worker.start()

        if defer_io:
            return finish
        finish()

    def start(self, connections, profiles):
        self.started = True
        self.sync(connections, profiles)

    def close(self):
        with self.condition:
            self.started = False
            workers, self.workers = list(self.workers.values()), {}
            self._notify()
        for worker in workers:
            worker.close()

    def snapshot(self, system0_id=None, include_data=False):
        with self.condition:
            items = []
            for key, (connection, profile) in self.targets.items():
                if system0_id is not None and key != system0_id:
                    continue
                description = profile.get("descriptor", {})
                worker = self.workers.get(key)
                items.append({"system0_id": key, "runtime_id": description.get("runtime_id"),
                    "label": profile.get("label") or connection.get("label") or key, "address": connection["motion_addr"],
                    "targets": connection.get("input_targets", []), "rate_hz": connection.get("input_rate_hz", 5),
                    "capabilities": [cap for cap in description.get("rap_capabilities", [])
                                     if cap.get("definition", {}).get("kind") in {"state", "observation"}],
                    "error": profile.get("discovery_error"),
                    "streams": worker.snapshot(include_data) if worker else {}})
            return {"ok": True, "inputs": items}

    def read_once(self, system0_id, targets=None, *, inspection=False):
        if not isinstance(inspection,bool):
            raise ValueError('inspection must be boolean')
        with self.condition:
            connection, profile = self.targets[system0_id]
            connection = copy.deepcopy(connection)
            description = profile.get("descriptor", {})
        if targets is not None:
            validate_read_targets(targets)
            connection["input_targets"] = targets
        groups = selected_targets(connection, description, allow_read_services=True)
        if not groups:
            raise ValueError("select at least one input target")
        frames = {}
        rate = connection.get("input_rate_hz", 5)
        address = connection["motion_addr"]
        with grpc.insecure_channel(address,
                options=(("grpc.max_receive_message_length", 32 * 1024 * 1024),)) as channel:
            stub = Reader(address, RapConnection(channel, metrics_peer=address).state)
            for kind, selected in groups.items():
                if kind == "service":
                    frames[kind] = _read_native_service_once(channel, selected, connection["motion_addr"])
                    continue
                if inspection:
                    if kind!='state':raise ValueError('inspection supports state only')
                    from cerebellum_robot.platform_observations import local_service
                    service=local_service()
                    if service is None:raise ValueError('inspection requires resident observation service')
                    frame=service.inspect_state(connection['motion_addr'],pb.ReadRequest(targets=selected),timeout=5)
                    validate_frame(frame,selected)
                    frames[kind]=frame_payload(frame,include_data=True)
                    continue
                call = stub.Read(
                    pb.ReadRequest(targets=selected, rate_hz=rate,
                                   max_age_ms=INPUT_MAX_AGE_MS), timeout=5)
                try:
                    frame = next(call)
                    validate_frame(frame, selected)
                    frames[kind] = frame_payload(frame, include_data=True)
                finally:
                    call.cancel()
        return {"ok": True, "system0_id": system0_id, "runtime_id": description.get("runtime_id"), "frames": frames,
                **({'inspection':{'snapshot':True,'freshness_assessed':False}} if inspection else {})}

    def relay(self, handler, system0_id):
        with self.condition:
            if system0_id not in self.targets:
                handler._send(404, {"ok": False, "error": "unknown input System0"})
                return
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        handler.connection.settimeout(10)
        revision = -1
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.revision != revision or not self.started, timeout=5)
                    if not self.started or system0_id not in self.targets:
                        break
                    revision = self.revision
                    payload = self.snapshot(system0_id, include_data=True)
                handler.wfile.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
                handler.wfile.flush()
        except (OSError, ValueError):
            pass
