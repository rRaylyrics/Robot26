"""ROS2 and mock adapters for the robot Record service."""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# 通道层（L1.5 叶子包）在 cerebellum/ 根下；motion 进程 sys.path 只有 motion/。
_BINDINGS_ROOT = str(Path(__file__).resolve().parents[1])
if _BINDINGS_ROOT not in sys.path:
    sys.path.insert(0, _BINDINGS_ROOT)


def _recorder_interface() -> dict:
    """厂商录制接口（服务族 + 状态话题）——来自机器档案（M3）。

    6 个服务名此前写死在本模块；现在由 `bindings/vendor_record.py` 解析，
    内置兜底表也在那一层（厂商名只许住在 bindings/）。
    """
    from bindings import vendor_record as _vendor_record  # noqa: PLC0415

    return _vendor_record.recorder_interface()


UNKNOWN = 0
IDLE = 1
RECORDING = 2
PAUSING = 3
COMPRESSING = 4
AUDIO_DATA_PROCESSING = 5

STATUS_NAMES = {
    UNKNOWN: "UNKNOWN",
    IDLE: "IDLE",
    RECORDING: "RECORDING",
    PAUSING: "PAUSING",
    COMPRESSING: "COMPRESSING",
    AUDIO_DATA_PROCESSING: "AUDIO_DATA_PROCESSING",
}


@dataclass
class RecordStatusData:
    status: int = UNKNOWN
    upload_status: int = 0
    upload_percent: int = 0
    bag_num: int = 0
    recording_duration_sec: int = 0

    @property
    def status_name(self) -> str:
        return STATUS_NAMES.get(self.status, f"UNKNOWN_{self.status}")


@dataclass
class RecorderResponse:
    ok: bool
    voice_file: str = ""
    record_failed_topics: tuple[str, ...] = ()
    error: str = ""


@dataclass
class RecordBagList:
    ok: bool
    bags: tuple[str, ...] = ()
    error: str = ""


@dataclass
class RecordBagCheck:
    ok: bool
    complete: bool = False
    missing_topics: tuple[str, ...] = ()
    error: str = ""


@dataclass
class RecordUploadResult:
    ok: bool
    failed_bags: tuple[tuple[str, int], ...] = ()
    error: str = ""


# Vendor RecorderUpload act vocabulary (protocol/srv/RecorderUpload.srv).
UPLOAD_BAG = 1
UPLOAD_BAG_AND_STOP = 2
STOP_UPLOAD_BAG = 3
ENABLE_UPLOAD_ON_RECORD = 4
DISABLE_UPLOAD_ON_RECORD = 5
UPLOAD_ACT_NAMES = {
    UPLOAD_BAG: "UPLOAD_BAG",
    UPLOAD_BAG_AND_STOP: "UPLOAD_BAG_AND_STOP",
    STOP_UPLOAD_BAG: "STOP_UPLOAD_BAG",
    ENABLE_UPLOAD_ON_RECORD: "ENABLE_UPLOAD_ON_RECORD",
    DISABLE_UPLOAD_ON_RECORD: "DISABLE_UPLOAD_ON_RECORD",
}

# Vendor RecorderBagDelete act vocabulary (protocol/srv/RecorderBagDelete.srv).
DELETE_BAG = 1
DELETE_ALL_BAGS = 2


class RecordBackend(Protocol):
    name: str

    def get_status(self, timeout_s: float) -> RecordStatusData: ...

    def start(self, fields: dict, timeout_s: float) -> RecorderResponse: ...

    def stop(self, timeout_s: float, bag_process_mode: int = 1) -> RecorderResponse: ...

    def upload(self, action: int, timeout_s: float) -> RecordUploadResult: ...

    def upload_bags_batch(self, fields: dict, timeout_s: float) -> RecordUploadResult: ...

    def list_bags(self, start_index: int, max_nums: int, timeout_s: float) -> RecordBagList: ...

    def check_bag(self, bag_name: str, timeout_s: float) -> RecordBagCheck: ...

    def delete_bags(self, bag_names: tuple[str, ...], delete_all: bool, timeout_s: float) -> RecorderResponse: ...

    def close(self) -> None: ...


class Ros2RecordBackend:
    """Typed ROS2 client sharing the Robocontrol robot node/executor."""

    name = "ros2"

    def __init__(self, node):
        from protocol.msg import BagRecordStatus
        from protocol.srv import (
            RecorderAct,
            RecorderBagCheck,
            RecorderBagDelete,
            RecorderBagInventory,
            RecorderUpload,
            UploadBagsBatch,
        )
        from rclpy.qos import (
            DurabilityPolicy,
            HistoryPolicy,
            QoSProfile,
            ReliabilityPolicy,
        )

        self._node = node
        self._BagRecordStatus = BagRecordStatus
        self._RecorderAct = RecorderAct
        self._RecorderUpload = RecorderUpload
        self._UploadBagsBatch = UploadBagsBatch
        self._RecorderBagInventory = RecorderBagInventory
        self._RecorderBagCheck = RecorderBagCheck
        self._RecorderBagDelete = RecorderBagDelete
        self._condition = threading.Condition()
        self._status: RecordStatusData | None = None
        self._closed = False
        # 服务族来自机器档案（M3）：厂商服务名此前写死在这张表里，换机器要改代码。
        # 键名是本模块的词汇（act/upload/…），厂商拼写只许住在 bindings/vendor_record.py。
        interface = _recorder_interface()
        services = interface.get("services") or {}
        if not services:
            raise RuntimeError(
                "本机没有录制服务绑定（record.bag 的 service_family）——"
                "该机器不支持厂商 RecorderAct；用例外的内建录制后端"
                "（CEREBELLUM_MOTION_RECORD_BACKEND=native/mock）")
        client_types = {
            "act": RecorderAct,
            "upload": RecorderUpload,
            "upload_batch": UploadBagsBatch,
            "inventory": RecorderBagInventory,
            "check": RecorderBagCheck,
            "delete": RecorderBagDelete,
        }
        self._clients = {
            key: node.create_client(client_types[key], name)
            for key, name in services.items()
            if key in client_types
        }
        status_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=1,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
        )
        status_topic = str(interface.get("status_topic") or "")
        self._status_topic = status_topic
        self._subscription = (
            node.create_subscription(
                BagRecordStatus, status_topic, self._on_status, status_qos)
            if status_topic else None
        )

    def _on_status(self, message) -> None:
        status = RecordStatusData(
            status=int(message.bag_record_status),
            upload_status=int(message.bag_upload_status),
            upload_percent=int(message.upload_percent),
            bag_num=int(message.bag_num),
            # Older robot protocol builds do not expose this optional field.
            recording_duration_sec=int(
                getattr(message, "recording_duration_sec", 0)
            ),
        )
        with self._condition:
            self._status = status
            self._condition.notify_all()

    def get_status(self, timeout_s: float) -> RecordStatusData:
        deadline = time.monotonic() + timeout_s
        with self._condition:
            while self._status is None and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    label = self._status_topic or "状态话题"
                    raise TimeoutError(f"timed out waiting for {label}")
                self._condition.wait(remaining)
            if self._status is None:
                raise RuntimeError("Record backend is closed")
            return RecordStatusData(**vars(self._status))

    def _service_call(self, client_key: str, request, timeout_s: float, label: str):
        client = self._clients[client_key]
        if not client.wait_for_service(timeout_sec=timeout_s):
            raise TimeoutError(f"timed out waiting for {label}")
        future = client.call_async(request)
        completed = threading.Event()
        future.add_done_callback(lambda _: completed.set())
        if not completed.wait(timeout_s):
            future.cancel()
            raise TimeoutError(f"{label} call timed out")
        response = future.result()
        if response is None:
            raise RuntimeError(f"{label} returned no response")
        return response

    def _call(self, request, timeout_s: float) -> RecorderResponse:
        response = self._service_call(
            "act", request, timeout_s, self._clients["act"].service_name
        )
        return RecorderResponse(
            ok=bool(response.res),
            voice_file=response.voice_file,
            record_failed_topics=tuple(response.record_failed_topics),
            error=response.error_msg,
        )

    def start(self, fields: dict, timeout_s: float) -> RecorderResponse:
        request = self._RecorderAct.Request()
        request.act = 1
        request.voice_source = 0
        request.voice_record_request = 0
        request.bag_name = fields["bag_name"]
        request.topic_name = fields["topic_name"]
        request.collection_id = fields.get("collection_id", "")
        request.task_id = fields.get("task_id", "")
        request.data_id = fields.get("data_id", "")
        request.action_timestamp = 0
        request.bag_process_mode = int(fields.get("bag_process_mode", 1))
        return self._call(request, timeout_s)

    def stop(self, timeout_s: float, bag_process_mode: int = 1) -> RecorderResponse:
        request = self._RecorderAct.Request()
        request.act = 3
        request.bag_process_mode = int(bag_process_mode)
        return self._call(request, timeout_s)

    def upload(self, action: int, timeout_s: float) -> RecordUploadResult:
        request = self._RecorderUpload.Request()
        request.act = int(action)
        response = self._service_call(
            "upload", request, timeout_s, self._clients["upload"].service_name
        )
        return RecordUploadResult(
            ok=bool(response.res),
            failed_bags=tuple(
                (bag.bag_name, int(bag.error_code))
                for bag in response.failed_bags
            ),
        )

    def upload_bags_batch(self, fields: dict, timeout_s: float) -> RecordUploadResult:
        request = self._UploadBagsBatch.Request()
        request.id = fields.get("correlation_id", "")
        request.task_id = fields.get("task_id", "")
        request.data_id = fields.get("data_id", "")
        request.file_path = fields.get("file_path", "")
        request.s3_upload_path = fields.get("s3_upload_path", "")
        request.bag_names = list(fields["bag_names"])
        response = self._service_call(
            "upload_batch", request, timeout_s,
            self._clients["upload_batch"].service_name
        )
        return RecordUploadResult(
            ok=bool(response.res),
            failed_bags=tuple(
                (bag.bag_name, int(bag.error_code))
                for bag in response.failed_bags
            ),
        )

    def list_bags(self, start_index: int, max_nums: int, timeout_s: float) -> RecordBagList:
        request = self._RecorderBagInventory.Request()
        request.command = 1  # CHECK_BAGS
        request.start_index = int(start_index)
        request.max_nums = int(max_nums)
        response = self._service_call(
            "inventory", request, timeout_s,
            self._clients["inventory"].service_name
        )
        return RecordBagList(ok=bool(response.res), bags=tuple(response.bags))

    def check_bag(self, bag_name: str, timeout_s: float) -> RecordBagCheck:
        request = self._RecorderBagCheck.Request()
        request.bag_name = bag_name
        response = self._service_call(
            "check", request, timeout_s, self._clients["check"].service_name
        )
        return RecordBagCheck(
            ok=bool(response.res),
            complete=bool(response.complete),
            missing_topics=tuple(response.missing_topics),
            error=response.error_msg or "",
        )

    def delete_bags(self, bag_names: tuple[str, ...], delete_all: bool, timeout_s: float) -> RecorderResponse:
        request = self._RecorderBagDelete.Request()
        request.act = DELETE_ALL_BAGS if delete_all else DELETE_BAG
        request.bag_names = list(bag_names)
        response = self._service_call(
            "delete", request, timeout_s, self._clients["delete"].service_name
        )
        return RecorderResponse(ok=bool(response.res))

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        try:
            self._node.destroy_subscription(self._subscription)
        finally:
            for client in self._clients.values():
                self._node.destroy_client(client)


class OwnedRos2RecordBackend:
    """Recorder client with its own non-Robocontrol ROS2 node and executor."""

    name = "ros2_owned"

    def __init__(self, node_name: str = "agent_control_recorder"):
        import rclpy
        from rclpy.executors import SingleThreadedExecutor

        self._rclpy = rclpy
        self._owns_context = False
        self._node = None
        self._executor = None
        self._thread = None
        self._delegate = None
        self._closed = False
        try:
            if not rclpy.ok():
                rclpy.init(args=None)
                self._owns_context = True
            self._node = rclpy.create_node(node_name)
            self._executor = SingleThreadedExecutor()
            self._executor.add_node(self._node)
            self._delegate = Ros2RecordBackend(self._node)
            self._thread = threading.Thread(
                target=self._spin,
                name="agent-control-record-ros2",
                daemon=True,
            )
            self._thread.start()
        except Exception:
            self.close()
            raise

    def _spin(self) -> None:
        try:
            self._executor.spin()
        except Exception:
            # Shutdown intentionally interrupts spin. Runtime RPC failures are
            # surfaced by the delegate's service/status timeouts.
            if not self._closed:
                raise

    @property
    def delegate(self) -> Ros2RecordBackend:
        if self._delegate is None:
            raise RuntimeError("owned ROS2 Record backend is closed")
        return self._delegate

    def get_status(self, timeout_s: float) -> RecordStatusData:
        return self.delegate.get_status(timeout_s)

    def start(self, fields: dict, timeout_s: float) -> RecorderResponse:
        return self.delegate.start(fields, timeout_s)

    def stop(self, timeout_s: float, bag_process_mode: int = 1) -> RecorderResponse:
        return self.delegate.stop(timeout_s, bag_process_mode)

    def upload(self, action: int, timeout_s: float) -> RecordUploadResult:
        return self.delegate.upload(action, timeout_s)

    def upload_bags_batch(self, fields: dict, timeout_s: float) -> RecordUploadResult:
        return self.delegate.upload_bags_batch(fields, timeout_s)

    def list_bags(self, start_index: int, max_nums: int, timeout_s: float) -> RecordBagList:
        return self.delegate.list_bags(start_index, max_nums, timeout_s)

    def check_bag(self, bag_name: str, timeout_s: float) -> RecordBagCheck:
        return self.delegate.check_bag(bag_name, timeout_s)

    def delete_bags(self, bag_names: tuple[str, ...], delete_all: bool, timeout_s: float) -> RecorderResponse:
        return self.delegate.delete_bags(bag_names, delete_all, timeout_s)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._delegate is not None:
            try:
                self._delegate.close()
            finally:
                self._delegate = None
        if self._executor is not None:
            try:
                if self._node is not None:
                    self._executor.remove_node(self._node)
            finally:
                self._executor.shutdown(timeout_sec=1.0)
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._node is not None:
            self._node.destroy_node()
            self._node = None
        if self._owns_context and self._rclpy.ok():
            self._rclpy.shutdown()
        self._executor = None


class MockRecordBackend:
    """In-memory recorder with a short simulated compression phase.

    Also simulates the vendor managed bag queue: bags recorded in
    upload-queue mode (bag_process_mode 0) become visible to list/check/
    upload/delete exactly like the real recorder; local-only bags (mode 1)
    stay invisible."""

    name = "mock"

    def __init__(self, compression_delay_s: float = 0.05):
        self._condition = threading.Condition()
        self._status = RecordStatusData(
            status=IDLE,
            upload_status=0,
            upload_percent=100,
        )
        self._compression_delay_s = compression_delay_s
        self._started_monotonic = 0.0
        self._current_bag_name = ""
        self._current_bag_process_mode = 1
        self._managed_bags: list[str] = []
        self.upload_on_record_enabled = False
        self._closed = False

    def _snapshot_locked(self) -> RecordStatusData:
        duration = self._status.recording_duration_sec
        if self._status.status == RECORDING:
            duration = int(time.monotonic() - self._started_monotonic)
        return RecordStatusData(
            status=self._status.status,
            upload_status=self._status.upload_status,
            upload_percent=self._status.upload_percent,
            bag_num=self._status.bag_num,
            recording_duration_sec=duration,
        )

    def get_status(self, timeout_s: float) -> RecordStatusData:
        del timeout_s
        with self._condition:
            if self._closed:
                raise RuntimeError("mock Record backend is closed")
            return self._snapshot_locked()

    def start(self, fields: dict, timeout_s: float) -> RecorderResponse:
        del timeout_s
        with self._condition:
            if self._status.status != IDLE:
                return RecorderResponse(
                    ok=False,
                    error=f"mock recorder is {self._status.status_name}",
                )
            self._started_monotonic = time.monotonic()
            self._current_bag_name = fields.get("bag_name", "")
            self._current_bag_process_mode = int(fields.get("bag_process_mode", 1))
            self._status.status = RECORDING
            self._status.recording_duration_sec = 0
            self._condition.notify_all()
            return RecorderResponse(ok=True)

    def stop(self, timeout_s: float, bag_process_mode: int = 1) -> RecorderResponse:
        del timeout_s, bag_process_mode
        with self._condition:
            if self._status.status not in (RECORDING, PAUSING):
                return RecorderResponse(
                    ok=False,
                    error=f"mock recorder is {self._status.status_name}",
                )
            self._status.recording_duration_sec = int(
                time.monotonic() - self._started_monotonic
            )
            self._status.status = COMPRESSING
            self._condition.notify_all()
        threading.Thread(
            target=self._finish_compression,
            name="mock-record-compression",
            daemon=True,
        ).start()
        return RecorderResponse(ok=True)

    def _finish_compression(self) -> None:
        time.sleep(self._compression_delay_s)
        with self._condition:
            if self._closed:
                return
            # Only upload-queue bags enter the vendor-managed queue.
            if self._current_bag_process_mode == 0 and self._current_bag_name:
                if self._current_bag_name not in self._managed_bags:
                    self._managed_bags.append(self._current_bag_name)
            self._current_bag_name = ""
            self._status.status = IDLE
            self._status.bag_num += 1
            self._status.recording_duration_sec = 0
            self._condition.notify_all()

    def upload(self, action: int, timeout_s: float) -> RecordUploadResult:
        del timeout_s
        if action not in UPLOAD_ACT_NAMES:
            return RecordUploadResult(ok=False, error=f"unknown upload act {action}")
        if action in (ENABLE_UPLOAD_ON_RECORD, DISABLE_UPLOAD_ON_RECORD):
            self.upload_on_record_enabled = action == ENABLE_UPLOAD_ON_RECORD
            return RecordUploadResult(ok=True)
        if action == STOP_UPLOAD_BAG:
            with self._condition:
                self._status.upload_status = 0
                self._status.upload_percent = 100
            return RecordUploadResult(ok=True)
        # UPLOAD_BAG / UPLOAD_BAG_AND_STOP: pretend the whole queue went out.
        with self._condition:
            self._status.upload_status = 1
            self._status.upload_percent = 100
            self._status.upload_status = 0
        return RecordUploadResult(ok=True)

    def upload_bags_batch(self, fields: dict, timeout_s: float) -> RecordUploadResult:
        del timeout_s
        missing = tuple(
            (name, 0) for name in fields["bag_names"]
            if name not in self._managed_bags
        )
        return RecordUploadResult(ok=not missing, failed_bags=missing)

    def list_bags(self, start_index: int, max_nums: int, timeout_s: float) -> RecordBagList:
        del timeout_s
        with self._condition:
            bags = tuple(self._managed_bags[start_index:start_index + max_nums])
        return RecordBagList(ok=True, bags=bags)

    def check_bag(self, bag_name: str, timeout_s: float) -> RecordBagCheck:
        del timeout_s
        with self._condition:
            if bag_name in self._managed_bags:
                return RecordBagCheck(ok=True, complete=True)
        return RecordBagCheck(ok=True, complete=False, error="bag not found")

    def delete_bags(self, bag_names: tuple[str, ...], delete_all: bool, timeout_s: float) -> RecorderResponse:
        del timeout_s
        with self._condition:
            if delete_all:
                self._managed_bags.clear()
            else:
                self._managed_bags = [
                    name for name in self._managed_bags if name not in bag_names
                ]
        return RecorderResponse(ok=True)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class NativeRecordBackend(MockRecordBackend):
    """Platform-owned recording session coordinator.

    The actual media is captured by ``ReplayStore`` (synchronised JPEG frames,
    robot state and command trajectory) and encoded by the platform when the
    task is finalised.  This small backend intentionally implements the same
    lifecycle as the legacy RecorderAct API so the public gRPC/MCP contract
    stays stable while no vendor ``/bag_recorder`` service is required.

    It is deliberately separate from ``MockRecordBackend`` in status output:
    operators can distinguish a real native package from an offline mock.  The
    inherited in-memory state machine only coordinates start/stop and provides
    harmless no-op bag-management calls for old clients.
    """

    name = "native"

    def __init__(self):
        # Native finalisation already owns the expensive encode step.  The
        # lifecycle acknowledgement itself should be immediate.
        super().__init__(compression_delay_s=0.0)
