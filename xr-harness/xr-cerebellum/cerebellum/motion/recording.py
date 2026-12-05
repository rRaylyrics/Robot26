"""Record session ownership and lifecycle for Robocontrol RPC."""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from controller import (
    ActionController,
    ControllerBusy,
    InvalidArgument,
    LeaseError,
    SafetyConfig,
)
from record_backend import (
    AUDIO_DATA_PROCESSING,
    COMPRESSING,
    IDLE,
    PAUSING,
    RECORDING,
    STATUS_NAMES,
    UNKNOWN,
    UPLOAD_ACT_NAMES,
    RecordBackend,
    RecordStatusData,
)


_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")


@dataclass
class RecordSession:
    token: str
    owner_client_id: str
    bag_name: str
    topic_name: str
    instruction: str
    correlation_id: str
    started_at_unix_ms: int
    bag_process_mode: int = 1
    seen_recording: bool = False
    stop_requested: bool = False
    unexpected_stop: bool = False


class RecordManager:
    def __init__(
        self,
        backend: RecordBackend,
        controller: ActionController,
        config: SafetyConfig,
    ):
        self.backend = backend
        self.controller = controller
        self.config = config
        self._lock = threading.RLock()
        self._operation_lock = threading.Lock()
        self._session: RecordSession | None = None
        self._last_status = RecordStatusData()
        self._last_status_code: int | None = None
        self._cache: OrderedDict[str, dict] = OrderedDict()
        self._closed = threading.Event()
        self._monitor = threading.Thread(
            target=self._monitor_loop,
            name="robocontrol-record-monitor",
            daemon=True,
        )
        self._monitor.start()

    def get_status(self) -> dict:
        try:
            status = self._read_status()
            return self._status_dict(status)
        except Exception as exc:
            with self._lock:
                return self._status_dict(
                    self._last_status,
                    error=f"{type(exc).__name__}: {exc}",
                )

    def start(
        self,
        *,
        lease_token: str,
        request_id: str,
        bag_name: str,
        topic_name: str,
        instruction: str,
        correlation_id: str,
        collection_id: str,
        task_id: str,
        data_id: str,
        wait_for_idle_timeout_s: float,
        wait_for_recording_timeout_s: float,
        bag_process_mode: int | None = None,
    ) -> dict:
        request_id = self._request_id(request_id)
        if bag_process_mode is None:
            bag_process_mode = self.config.record_bag_process_mode
        if bag_process_mode not in (0, 1):
            raise InvalidArgument("bag_process_mode must be 0 or 1")
        bag_name = self._safe_name("bag_name", bag_name)
        topic_name = self._safe_name("topic_name", topic_name)
        instruction = self._text("instruction", instruction, 1000)
        correlation_id = self._text("correlation_id", correlation_id, 128)
        collection_id = self._text("collection_id", collection_id, 128)
        task_id = self._text("task_id", task_id, 128)
        data_id = self._text("data_id", data_id, 128)
        del lease_token
        client_id = "lease-free"
        cache_key = f"record-start:{request_id}"
        cached = self._cached(cache_key)
        if cached is not None:
            return {**cached, "deduplicated": True}
        idle_timeout = self._timeout(
            "wait_for_idle_timeout_s",
            wait_for_idle_timeout_s,
            self.config.record_start_idle_timeout_s,
            1800.0,
        )
        confirm_timeout = self._timeout(
            "wait_for_recording_timeout_s",
            wait_for_recording_timeout_s,
            self.config.record_start_confirm_timeout_s,
            60.0,
        )
        if not self._operation_lock.acquire(blocking=False):
            raise ControllerBusy("another Record operation is active")
        started = time.perf_counter()
        try:
            status, _ = self._wait_until_idle(idle_timeout, fail_if_recording=True)
            if status.status != IDLE:
                raise RuntimeError(
                    f"recorder did not become IDLE: {status.status_name}"
                )
            token = secrets.token_urlsafe(32)
            session = RecordSession(
                token=token,
                owner_client_id=client_id,
                bag_name=bag_name,
                topic_name=topic_name,
                instruction=instruction,
                correlation_id=correlation_id,
                started_at_unix_ms=int(time.time() * 1000),
                bag_process_mode=bag_process_mode,
            )
            start_fields = {
                "bag_name": bag_name,
                "topic_name": topic_name,
                "collection_id": collection_id,
                "task_id": task_id,
                "data_id": data_id,
                "bag_process_mode": bag_process_mode,
            }
            try:
                response = self.backend.start(
                    start_fields,
                    self.config.record_service_timeout_s,
                )
            except Exception as exc:
                # A timed-out ROS2 call may still have reached the recorder.
                # Retain an owned session and return its token so the caller can
                # always issue a preserving StopRecord cleanup.
                with self._lock:
                    self._session = session
                status = self._read_status()
                error = (
                    "RecorderAct start outcome is unknown: "
                    f"{type(exc).__name__}: {exc}"
                )
                result = self._result(
                    ok=False,
                    request_id=request_id,
                    recording_token=token,
                    bag_name=bag_name,
                    started=started,
                    status=status,
                    recorder_error=error,
                    error=error,
                )
                self.controller.log_event(
                    "record_start",
                    request_id=request_id,
                    client_id=client_id,
                    bag_name=bag_name,
                    topic_name=topic_name,
                    instruction=instruction,
                    correlation_id=correlation_id,
                    ok=False,
                    status=status.status_name,
                    error=error,
                )
                self._cache_result(cache_key, result)
                return result
            if response.ok:
                with self._lock:
                    self._session = session
                try:
                    status = self._wait_for_status(
                        {RECORDING}, confirm_timeout
                    )
                    session.seen_recording = True
                    error = ""
                except Exception as exc:
                    status = self._read_status()
                    error = (
                        "RecorderAct start succeeded but RECORDING was not "
                        f"confirmed: {type(exc).__name__}: {exc}"
                    )
            else:
                error = response.error or "RecorderAct rejected start"
                status = self._read_status()
                if status.status == RECORDING:
                    session.seen_recording = True
                    with self._lock:
                        self._session = session
                else:
                    token = ""
            result = self._result(
                ok=response.ok and not error,
                request_id=request_id,
                recording_token=token,
                bag_name=bag_name,
                started=started,
                status=status,
                record_failed_topics=response.record_failed_topics,
                recorder_error=response.error,
                error=error,
            )
            self.controller.log_event(
                "record_start",
                request_id=request_id,
                client_id=client_id,
                bag_name=bag_name,
                topic_name=topic_name,
                instruction=instruction,
                correlation_id=correlation_id,
                ok=result["ok"],
                status=result["status"]["status_name"],
                error=result["error"],
            )
            self._cache_result(cache_key, result)
            return result
        finally:
            self._operation_lock.release()

    def stop(
        self,
        *,
        recording_token: str,
        lease_token: str,
        request_id: str,
        wait_for_idle_timeout_s: float,
    ) -> dict:
        request_id = self._request_id(request_id)
        recording_token = recording_token.strip()
        del lease_token
        if recording_token:
            cache_key = f"record-stop:{recording_token}:{request_id}"
            cached = self._cached(cache_key)
            if cached is not None:
                return {**cached, "deduplicated": True}
        else:
            cache_key = f"record-stop-current:{request_id}"
            cached = self._cached(cache_key)
            if cached is not None:
                return {**cached, "deduplicated": True}
        timeout = self._timeout(
            "wait_for_idle_timeout_s",
            wait_for_idle_timeout_s,
            self.config.record_stop_idle_timeout_s,
            1800.0,
        )
        if not self._operation_lock.acquire(blocking=False):
            raise ControllerBusy("another Record operation is active")
        started = time.perf_counter()
        try:
            with self._lock:
                session = self._session
                if recording_token:
                    if session is None or not secrets.compare_digest(
                        session.token, recording_token
                    ):
                        raise LeaseError("invalid recording_token")
                bag_name = session.bag_name if session else ""
                effective_token = recording_token or (
                    session.token if session else ""
                )

            status = self._read_status()
            already_stopped = status.status in (
                IDLE,
                COMPRESSING,
                AUDIO_DATA_PROCESSING,
            )
            compression_observed = status.status == COMPRESSING
            failed_topics: tuple[str, ...] = ()
            recorder_error = ""
            error = ""
            if status.status in (RECORDING, PAUSING):
                if session:
                    session.stop_requested = True
                response = self.backend.stop(
                    self.config.record_service_timeout_s,
                    bag_process_mode=(
                        session.bag_process_mode if session
                        else self.config.record_bag_process_mode
                    ),
                )
                failed_topics = response.record_failed_topics
                recorder_error = response.error
                if not response.ok:
                    error = response.error or "RecorderAct rejected stop"
            elif status.status == UNKNOWN:
                error = "recorder status is UNKNOWN; stop was not sent"

            if not error:
                try:
                    status, saw_compressing = self._wait_until_idle(
                        timeout, fail_if_recording=False
                    )
                    compression_observed = (
                        compression_observed or saw_compressing
                    )
                except Exception as exc:
                    status = self._read_status()
                    error = f"{type(exc).__name__}: {exc}"

            result = self._result(
                ok=not error and status.status == IDLE,
                request_id=request_id,
                recording_token=effective_token,
                bag_name=bag_name,
                started=started,
                status=status,
                already_stopped=already_stopped,
                compression_observed=compression_observed,
                record_failed_topics=failed_topics,
                recorder_error=recorder_error,
                error=error,
            )
            if result["ok"]:
                with self._lock:
                    if self._session is session:
                        self._session = None
            self.controller.log_event(
                "record_stop",
                request_id=request_id,
                client_id=session.owner_client_id if session else "lease-free",
                bag_name=bag_name,
                ok=result["ok"],
                already_stopped=already_stopped,
                compression_observed=compression_observed,
                record_failed_topics=list(failed_topics),
                recorder_error=recorder_error,
                error=error,
            )
            self._cache_result(cache_key, result)
            return result
        finally:
            self._operation_lock.release()

    # ── Vendor managed-bag queue（upload/check/list/delete）─────────────────
    # 只看得见 bag_process_mode=0 录出的包（厂商 bags/ 队列）；mode 1 本地包
    # 厂商侧不可见（机器人侧录制目录由部署配置指定）。

    def upload_bags(
        self,
        *,
        request_id: str,
        action: int = 0,
        bag_names=(),
        correlation_id: str = "",
        task_id: str = "",
        data_id: str = "",
    ) -> dict:
        """Upload managed bags via the vendor recorder.

        ``bag_names`` non-empty → vendor UploadBagsBatch for exactly those
        bags; empty → RecorderUpload ``action`` applied to the whole managed
        queue (see record_backend.UPLOAD_ACT_NAMES)."""
        request_id = self._request_id(request_id)
        bag_names = tuple(
            self._text("bag_names", name, 300) for name in bag_names
        )
        correlation_id = self._text("correlation_id", correlation_id, 128)
        task_id = self._text("task_id", task_id, 128)
        data_id = self._text("data_id", data_id, 128)
        if bag_names:
            for name in bag_names:
                if not name.strip():
                    raise InvalidArgument("bag_names entries must be non-empty")
        elif int(action) not in UPLOAD_ACT_NAMES:
            raise InvalidArgument(
                f"action must be one of {sorted(UPLOAD_ACT_NAMES)} "
                "when bag_names is empty"
            )
        if not self._operation_lock.acquire(blocking=False):
            raise ControllerBusy("another Record operation is active")
        started = time.perf_counter()
        try:
            if bag_names:
                result = self.backend.upload_bags_batch(
                    {
                        "bag_names": bag_names,
                        "correlation_id": correlation_id,
                        "task_id": task_id,
                        "data_id": data_id,
                    },
                    self.config.record_service_timeout_s,
                )
            else:
                result = self.backend.upload(
                    int(action), self.config.record_service_timeout_s
                )
            out = {
                "ok": result.ok,
                "request_id": request_id,
                "failed_bags": [
                    {"bag_name": name, "error_code": code}
                    for name, code in result.failed_bags
                ],
                "elapsed_ms": (time.perf_counter() - started) * 1000,
                "error": result.error,
            }
            self.controller.log_event(
                "record_upload",
                request_id=request_id,
                action=int(action),
                bag_names=list(bag_names),
                ok=out["ok"],
                failed_bags=out["failed_bags"],
                error=out["error"],
            )
            return out
        finally:
            self._operation_lock.release()

    def list_bags(self, *, start_index: int = 0, max_nums: int = 100) -> dict:
        start_index = max(0, int(start_index))
        max_nums = min(255, max(1, int(max_nums or 100)))
        result = self.backend.list_bags(
            start_index, max_nums, self.config.record_service_timeout_s
        )
        return {"ok": result.ok, "bags": list(result.bags), "error": result.error}

    def check_bag(self, *, bag_name: str) -> dict:
        bag_name = self._text("bag_name", bag_name, 300)
        if not bag_name.strip():
            raise InvalidArgument("bag_name must be non-empty")
        result = self.backend.check_bag(
            bag_name.strip(), self.config.record_service_timeout_s
        )
        return {
            "ok": result.ok,
            "complete": result.complete,
            "missing_topics": list(result.missing_topics),
            "error": result.error,
        }

    def delete_bags(
        self,
        *,
        request_id: str,
        bag_names=(),
        delete_all: bool = False,
    ) -> dict:
        request_id = self._request_id(request_id)
        bag_names = tuple(
            self._text("bag_names", name, 300).strip() for name in bag_names
        )
        if not delete_all and not bag_names:
            raise InvalidArgument(
                "delete_bags requires bag_names or delete_all=true"
            )
        if any(not name for name in bag_names):
            raise InvalidArgument("bag_names entries must be non-empty")
        if not self._operation_lock.acquire(blocking=False):
            raise ControllerBusy("another Record operation is active")
        try:
            response = self.backend.delete_bags(
                bag_names, delete_all, self.config.record_service_timeout_s
            )
            self.controller.log_event(
                "record_delete",
                request_id=request_id,
                bag_names=list(bag_names),
                delete_all=delete_all,
                ok=response.ok,
                error=response.error,
            )
            if not response.ok:
                raise RuntimeError(response.error or "vendor rejected delete")
            return {"ok": True, "request_id": request_id, "error": ""}
        finally:
            self._operation_lock.release()

    def _read_status(self) -> RecordStatusData:
        status = self.backend.get_status(self.config.record_status_timeout_s)
        with self._lock:
            self._last_status = status
            session = self._session
            if session:
                if status.status == RECORDING:
                    session.seen_recording = True
                elif (
                    session.seen_recording
                    and status.status in (
                        COMPRESSING,
                        AUDIO_DATA_PROCESSING,
                        IDLE,
                    )
                    and not session.stop_requested
                ):
                    session.unexpected_stop = True
            if status.status != self._last_status_code:
                self._last_status_code = status.status
                self.controller.log_event(
                    "record_status",
                    status=status.status,
                    status_name=status.status_name,
                    bag_num=status.bag_num,
                    recording_duration_sec=status.recording_duration_sec,
                )
        return status

    def _status_dict(
        self, status: RecordStatusData, error: str = ""
    ) -> dict:
        with self._lock:
            session = self._session
            return {
                "status": status.status,
                "status_name": status.status_name,
                "upload_status": status.upload_status,
                "upload_percent": status.upload_percent,
                "bag_num": status.bag_num,
                "recording_duration_sec": status.recording_duration_sec,
                "session_owned": session is not None,
                "bag_name": session.bag_name if session else "",
                "topic_name": session.topic_name if session else "",
                "instruction": session.instruction if session else "",
                "correlation_id": session.correlation_id if session else "",
                "started_at_unix_ms": (
                    session.started_at_unix_ms if session else 0
                ),
                "unexpected_stop": (
                    session.unexpected_stop if session else False
                ),
                # 后端实现名上抛（"mock" 一眼可见）——杜绝 run-647c749ea087 式
                # 「内存假后端返回完美 ok、实际一帧未录」的无声假象。
                "record_backend": self.backend.name,
                "bag_process_mode": (
                    session.bag_process_mode if session
                    else self.config.record_bag_process_mode
                ),
                "error": error,
            }

    def _wait_for_status(
        self, accepted: set[int], timeout_s: float
    ) -> RecordStatusData:
        deadline = time.monotonic() + timeout_s
        last = self._read_status()
        while last.status not in accepted:
            if time.monotonic() >= deadline:
                names = ", ".join(STATUS_NAMES.get(code, str(code)) for code in accepted)
                raise TimeoutError(
                    f"timed out waiting for Record status {names}; "
                    f"last={last.status_name}"
                )
            if self._closed.wait(0.1):
                raise RuntimeError("Record manager is closing")
            last = self._read_status()
        return last

    def _wait_until_idle(
        self, timeout_s: float, *, fail_if_recording: bool
    ) -> tuple[RecordStatusData, bool]:
        deadline = time.monotonic() + timeout_s
        saw_compressing = False
        status = self._read_status()
        while status.status != IDLE:
            if fail_if_recording and status.status in (RECORDING, PAUSING):
                raise ControllerBusy(
                    f"recorder already active: {status.status_name}"
                )
            saw_compressing = saw_compressing or status.status == COMPRESSING
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"timed out waiting for Record IDLE; "
                    f"last={status.status_name}"
                )
            if self._closed.wait(0.1):
                raise RuntimeError("Record manager is closing")
            status = self._read_status()
        return status, saw_compressing

    def _result(
        self,
        *,
        ok: bool,
        request_id: str,
        recording_token: str,
        bag_name: str,
        started: float,
        status: RecordStatusData,
        deduplicated: bool = False,
        already_stopped: bool = False,
        compression_observed: bool = False,
        record_failed_topics=(),
        recorder_error: str = "",
        error: str = "",
    ) -> dict:
        return {
            "ok": ok,
            "request_id": request_id,
            "recording_token": recording_token,
            "bag_name": bag_name,
            "deduplicated": deduplicated,
            "already_stopped": already_stopped,
            "compression_observed": compression_observed,
            "record_failed_topics": list(record_failed_topics),
            "recorder_error": recorder_error,
            "elapsed_ms": (time.perf_counter() - started) * 1000,
            "error": error,
            "status": self._status_dict(status),
        }

    @staticmethod
    def _request_id(value: str) -> str:
        value = value.strip()
        if not value or len(value) > 128:
            raise InvalidArgument("request_id must contain 1..128 characters")
        return value

    @staticmethod
    def _safe_name(name: str, value: str) -> str:
        value = value.strip()
        if not _SAFE_NAME.fullmatch(value):
            raise InvalidArgument(
                f"{name} must match {_SAFE_NAME.pattern!r}"
            )
        return value

    @staticmethod
    def _text(name: str, value: str, max_length: int) -> str:
        value = value.strip()
        if len(value) > max_length:
            raise InvalidArgument(f"{name} exceeds {max_length} characters")
        return value

    @staticmethod
    def _timeout(
        name: str, value: float, default: float, maximum: float
    ) -> float:
        value = float(value or default)
        if not 0.1 <= value <= maximum:
            raise InvalidArgument(f"{name} must be in [0.1, {maximum}]")
        return value

    def _cached(self, key: str) -> dict | None:
        with self._lock:
            result = self._cache.get(key)
            if result is not None:
                self._cache.move_to_end(key)
            return result

    def _cache_result(self, key: str, result: dict) -> None:
        with self._lock:
            self._cache[key] = result
            self._cache.move_to_end(key)
            while len(self._cache) > self.config.idempotency_cache_size:
                self._cache.popitem(last=False)

    def _monitor_loop(self) -> None:
        while not self._closed.wait(self.config.record_monitor_interval_s):
            try:
                self._read_status()
            except Exception as exc:
                self.controller.log_event(
                    "record_status_error",
                    error=f"{type(exc).__name__}: {exc}",
                )

    def close(self) -> None:
        if self._closed.is_set():
            return
        # Preserve any active bag on RPC shutdown. Do not wait for compression,
        # because shutdown must still release the robot control lock promptly.
        try:
            status = self._read_status()
            with self._lock:
                owned_session = self._session
            if (
                owned_session is not None
                and status.status in (RECORDING, PAUSING)
            ):
                owned_session.stop_requested = True
                response = self.backend.stop(
                    self.config.record_service_timeout_s
                )
                self.controller.log_event(
                    "record_stop_on_shutdown",
                    ok=response.ok,
                    record_failed_topics=list(response.record_failed_topics),
                    error=response.error,
                )
        except Exception as exc:
            self.controller.log_event(
                "record_stop_on_shutdown_error",
                error=f"{type(exc).__name__}: {exc}",
            )
        self._closed.set()
        self._monitor.join(timeout=2.0)
        self.backend.close()
