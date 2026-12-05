"""Stop captures the run source before its sentinel lets that run exit."""
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from data_sources.run_source import RunSource
from domains import run_control


@pytest.mark.parametrize("mode", ["bounded", "background", "legacy_sync", "legacy_background"])
def test_stop_retains_source_when_run_exits_at_sentinel(monkeypatch, tmp_path, mode):
    source = RunSource.capture(task_id="original-task", machine_id="original",
                               motion_addr="original:50057", media_stream_base="",
                               profile={"descriptor": {"runtime_id": "original-runtime"}})
    done = threading.Event()
    seen = []

    def stop_action():
        done.set()
        return {"ok": True}

    def prepare(address, reason, **kwargs):
        seen.append(address)
        assert kwargs["reservation"] == "original-owner"
        return stop_action

    def legacy_stop(reason, *, motion_addr=None):
        seen.append(motion_addr)
        return stop_action()

    gateway = SimpleNamespace(prepare_stop=prepare, snapshot=mock.Mock(return_value={}))
    service = SimpleNamespace(gateway=gateway, task_owner=lambda task: "original-owner")
    host = SimpleNamespace(
        _state_lock=threading.Lock(), _stop_epoch=0,
        _active={"task_id": "original-task", "_execution_source": source},
        _system0_motion_addr=lambda: "next-task:50055",
        _command_service=None if mode.startswith("legacy") else service,
        _motion_safe_stop=legacy_stop, _emit_system_event=lambda *args, **kwargs: None,
    )

    def sentinel(kind, task):
        assert task == "original-task"
        # The run exits immediately after it observes its own stop sentinel.
        # All later global lookups now belong to the next task/selection.
        host._active = {"task_id": None, "_execution_source": None}
        return str(tmp_path / "stop")

    host._sentinel_file = sentinel
    monkeypatch.setattr(run_control, "_srv", lambda: host)
    payload = run_control._stop_payload(
        "stop original", task_id="original-task",
        wait_s=1.0 if mode == "bounded" else None,
        wait_safe_stop=mode == "legacy_sync")
    assert done.wait(2), payload
    assert seen == ["original:50057"]
    if not mode.startswith("legacy"):
        assert gateway.snapshot.call_args_list
        assert all(call.args == ("original:50057",) for call in gateway.snapshot.call_args_list)
