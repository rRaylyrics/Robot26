"""Pause/resume must finish while a status/event request reads the runtime."""
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
import server
from domains import status


class BoundedRLock:
    """Make a lock inversion fail the test instead of hanging the test runner."""
    def __init__(self):
        self.lock = threading.RLock()

    def __enter__(self):
        if not self.lock.acquire(timeout=1):
            raise TimeoutError("status/control lock inversion")
        return self

    def __exit__(self, *_):
        self.lock.release()


@pytest.mark.parametrize("operation", ["pause", "resume"])
def test_status_and_run_control_do_not_invert_locks(tmp_path, operation):
    reading_runtime = threading.Event()
    control_entered = threading.Event()
    registry_lock = BoundedRLock()
    runtime_snapshot = server._runtime_snapshot_payload
    task_id = "run-pause-concurrency"
    active = {**server._active, "instruction": "test", "task_id": task_id, "plan_file": None}

    def snapshot(task):
        reading_runtime.set()
        assert control_entered.wait(1)
        return runtime_snapshot(task)

    def control():
        assert reading_runtime.wait(1)
        with registry_lock:
            control_entered.set()
            return getattr(server, f"_{operation}_payload")()

    with patch.multiple(server, _state_lock=BoundedRLock(),
                        _runtime_registry_lock=registry_lock, _runtime_registry={},
                        _active=active, RUNS_ROOT=str(tmp_path)), \
            patch.object(server, "_runtime_snapshot_payload", side_effect=snapshot), \
            patch.object(server, "_sentinel_file", side_effect=lambda kind, task: str(tmp_path / f"{kind}_{task}")), \
            patch.object(server, "_emit_system_event"), \
            patch.object(status, "_home_zone_fields", return_value={}), \
            ThreadPoolExecutor(max_workers=2) as pool:
        read = pool.submit(server._snapshot)
        write = pool.submit(control)
        payload, code = write.result(timeout=3)
        result = read.result(timeout=3)
    assert code == 200 and payload["ok"]
    assert result["active_task_id"] == task_id
