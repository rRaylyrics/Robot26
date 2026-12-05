"""Deferred Home keeps the finished run's source, not the next selection."""
import copy
from types import SimpleNamespace
from unittest import mock

import pytest

import server
from client import runtime
from data_sources.run_source import RunSource
from domains import run_launch, rap
import test_declared_home_gateway as homes
import test_device_home_api as manual_homes


def original_source():
    profile = copy.deepcopy(homes.PROFILE)
    profile["descriptor"]["runtime_id"] = "runtime-home"
    profile["joint_zero_available"] = True
    return RunSource.capture(task_id="finished", machine_id="original",
                             motion_addr="original:50057", media_stream_base="",
                             profile=profile)


def test_cleanup_passes_closed_over_source_after_active_is_cleared():
    source = original_source()
    host = SimpleNamespace(_takeover_reset=mock.Mock(), _auto_home_on_run_end=mock.Mock())
    result = run_launch._complete_run_cleanup(
        host, "finished", release_errors={}, startup_started=True,
        execution_scheme="model", takeover_phase="idle", home_on_stop=True,
        home_on_stop_triggers=("complete",), execution_source=source, home_duration_s=3.4)
    assert result == (None, True)
    host._auto_home_on_run_end.assert_called_once_with(
        "finished", True, ("complete",), execution_source=source, duration_s=3.4)


def test_home_outcome_and_scheduling_keep_explicit_source(monkeypatch):
    source = original_source()
    with mock.patch.object(server, "_teleop_state", {}), \
            mock.patch.object(server, "_auto_home_outcome", return_value="complete"), \
            mock.patch.object(server, "_auto_home_after_run") as schedule:
        runtime._auto_home_on_run_end(
            "finished", True, ("complete",), execution_source=source)
    schedule.assert_called_once_with("finished", execution_source=source)


def test_background_home_keeps_source_without_reading_new_selection(monkeypatch):
    source = original_source()

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            self.target = target
            pending.append(self)

        def start(self):
            pass

    pending = []
    with homes._setup(), \
            mock.patch.object(server, "_system0_execution_id",
                              side_effect=AssertionError("read next selection")), \
            mock.patch.object(server, "_motion_return_home", return_value={"ok": True}) as home, \
            mock.patch.object(runtime.threading, "Thread", DeferredThread):
        assert runtime._auto_home_internal("finished", execution_source=source)
        assert len(pending) == 1
        # The old active source is gone and the registry can change before the
        # deferred body runs. Its retained source must still reach the writer.
        pending[0].target()
        assert home.call_args.kwargs["execution_source"] is source
        assert home.call_args.kwargs["system0_id"] == "original"


def test_existing_home_entry_captures_active_source_before_deferred_body():
    source = original_source()
    pending = []

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            pending.append(target)

        def start(self):
            pass

    with homes._setup(), \
            mock.patch.object(server, "_active", {"task_id": "finished", "_execution_source": source}), \
            mock.patch.object(server, "_motion_return_home", return_value={"ok": True}) as home, \
            mock.patch.object(runtime.threading, "Thread", DeferredThread):
        assert runtime._auto_home_internal("finished")
        server._active.clear()
        pending[0]()
        assert home.call_args.kwargs.get("execution_source") is source


def test_home_on_frozen_source_does_not_resolve_new_registry_entry():
    source = original_source()
    with homes._setup(), \
            mock.patch.object(server, "_system0_capability",
                              side_effect=AssertionError("read new profile")), \
            mock.patch.object(rap, "_select_runtime",
                              side_effect=AssertionError("resolve rebound id")), \
            mock.patch.object(rap, "_describe_once", return_value=(object(), homes.PUBLIC, "")) as describe:
        result = runtime._motion_return_home("finished", execution_source=source, duration_s=3.4)
    assert result["ok"], result
    assert len(homes.FakeTransport.calls) == 2
    assert all(target["action"] == {"duration_s": 3.4}
               for call in homes.FakeTransport.calls for target in call)
    assert {call.args[0]["motion_addr"] for call in describe.call_args_list} == {"original:50057"}


def test_restarted_runtime_on_original_endpoint_is_rejected_before_home_write():
    source = original_source()
    changed = {**homes.PUBLIC, "runtime_id": "replacement-runtime"}
    with homes._setup(), \
            mock.patch.object(rap, "_describe_once", return_value=(object(), changed, "")):
        result = runtime._motion_return_home("finished", execution_source=source)
    assert result["ok"] is False
    assert homes.FakeTransport.calls == []
    assert result["arms"][0]["result"]["code"] == "runtime_identity_changed"
    assert result["arms"][1]["skipped"] is True


def test_missing_declared_home_never_synthesizes_joint_zeros():
    profile = {"descriptor": {"interfaces": ["ExecuteAction"], "rap_capabilities": [{
        "instance_id": "left", "capability": "move_joints", "definition": {
            "input": {"properties": {"joint_positions": {"minItems": 6, "maxItems": 6}}}}}]}}
    with homes._setup(), \
            mock.patch.object(server, "SYSTEM0_BY_ID", {"x2": profile}), \
            mock.patch.object(runtime.grpc, "insecure_channel") as channel:
        result = runtime._motion_return_home("no-home", system0_id="x2")
    assert result["ok"] is False
    assert result["code"] == "home_unsupported"
    channel.assert_not_called()
    assert homes.FakeTransport.calls == []


@pytest.mark.parametrize("change_after_first", [False, True])
def test_home_binding_change_does_not_dispatch_changed_capability(change_after_first):
    profile = original_source().profile_copy()
    public = copy.deepcopy(homes.PUBLIC)
    for cap in profile["descriptor"]["rap_capabilities"]:
        cap["binding_digest"] = "sha256:original"
    for cap in public["capabilities"]:
        cap["binding_digest"] = "sha256:original"
    changed = copy.deepcopy(public)
    for cap in changed["capabilities"]:
        cap["binding_digest"] = "sha256:changed"
    source = RunSource.capture(task_id="finished", machine_id="original",
                               motion_addr="original:50057", media_stream_base="", profile=profile)
    replies = [(object(), public, ""), (object(), changed, "")] if change_after_first else [
        (object(), changed, "")]
    with homes._setup(), mock.patch.object(rap, "_describe_once", side_effect=replies):
        result = runtime._motion_return_home("finished", execution_source=source)
    assert result["ok"] is False
    assert len(homes.FakeTransport.calls) == int(change_after_first)
    assert result["partial"] is change_after_first
    failed = result["arms"][1 if change_after_first else 0]
    assert failed["result"]["code"] == "binding_changed"


def test_registered_manual_home_copies_endpoint_and_profile_before_deferred_write():
    with manual_homes._setup():
        target, error, code = runtime._registered_home_target(manual_homes.G_ID)
        assert code == 200 and error is None
        server.SYSTEM0_REGISTRY.connections[manual_homes.G_ID]["motion_addr"] = "rebound:50055"
        # The old fixture is deliberately changed only after target resolution.
        with mock.patch.object(rap, "_select_runtime", side_effect=AssertionError("new selection")), \
                mock.patch.object(rap, "_describe_once", return_value=(object(), manual_homes.PUBLIC, "")) as describe:
            result = runtime._motion_return_home("manual", target=target, duration_s=2)
    assert result["ok"], result
    assert {call.args[0]["motion_addr"] for call in describe.call_args_list} == {"g:1"}


def test_home_calibration_reads_original_endpoint():
    source = original_source()
    with mock.patch.object(server, "_capture_home_ref", return_value=[1, 2, 3, 4, 5, 6]) as capture, \
            mock.patch.object(server, "_write_home_ref") as write:
        runtime._auto_calibrate_home_ref("finished", execution_source=source)
    capture.assert_called_once_with(motion_addr="original:50057")
    write.assert_called_once_with([1, 2, 3, 4, 5, 6])


def test_wrong_task_source_cannot_dispatch_home():
    with homes._setup(), mock.patch.object(rap, "_describe_once") as describe:
        result = runtime._motion_return_home("other-task", execution_source=original_source())
    assert result["ok"] is False and result["code"] == "target_mismatch"
    describe.assert_not_called()
    assert homes.FakeTransport.calls == []
