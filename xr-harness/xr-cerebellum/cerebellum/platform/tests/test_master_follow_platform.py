"""Follow policy persists locally and becomes RAP targets at execution time."""
import json
from unittest import mock

import pytest
import server
import data_sources.settings_store as settings_store


@pytest.fixture(autouse=True)
def isolated(tmp_path):
    with mock.patch.object(settings_store, "SETTINGS_PATH", str(tmp_path / "settings.json")), \
         mock.patch.dict(server._settings, {}, clear=True), \
         mock.patch.dict(server._active, {"task_id": None}, clear=True):
        yield tmp_path


def test_enable_validates_mapping_and_persists_without_motion(isolated):
    with mock.patch.object(server, "_rap_control_plan", return_value={"inputs": ["slave_left"]}) as plan:
        payload, code = server._master_follow_payload(True)
    assert code == 200 and payload["enabled"] and payload["pending"]
    plan.assert_called_once_with(follow=True)
    assert json.loads((isolated / "settings.json").read_text())["master_follow"] is True


def test_invalid_mapping_does_not_save_or_start_motion():
    with mock.patch.object(server, "_rap_control_plan", side_effect=ValueError("select connected RAP")):
        payload, code = server._master_follow_payload(True)
    assert code == 400 and "select connected" in payload["error"]
    assert not server._settings.get("master_follow")


def test_active_task_updates_next_chunk_configuration(isolated):
    server._active["task_id"] = "task"
    with mock.patch.object(server, "_run_file", return_value=str(isolated / "follow.json")):
        payload, code = server._master_follow_payload(False)
    assert code == 200 and payload["pending"]
    assert json.loads((isolated / "follow.json").read_text()) is None
    assert server._active["master_follow"] is False


def test_teleop_pause_releases_and_resume_rebases():
    previous, resumed = mock.Mock(), mock.Mock()
    previous.config = {"source": "input", "destination": "output"}
    with mock.patch.object(server, "_rap_teleop", previous), \
         mock.patch.object(server, "_rap_teleop_paused", False), \
         mock.patch("cerebellum_robot.rap_control.Teleoperation", return_value=resumed) as constructor:
        server._rap_teleop_pause(True)
        previous.stop.assert_called_once()
        server._rap_teleop_pause(False)
        constructor.assert_called_once_with(previous.config)
        resumed.start.assert_called_once()
        assert server._rap_teleop is resumed


def test_failed_start_with_unconfirmed_cleanup_retains_motion_owner():
    session = mock.Mock()
    session.start.side_effect = RuntimeError("start response lost")
    session.stop.side_effect = RuntimeError("cancellation unconfirmed")
    with mock.patch.object(server, "_rap_teleop", None), \
         mock.patch.dict(server._teleop_state, {"active": False}, clear=True), \
         mock.patch.object(server, "_rap_control_plan", return_value={}), \
         mock.patch("cerebellum_robot.rap_control.Teleoperation", return_value=session):
        with pytest.raises(RuntimeError, match="cancellation unconfirmed"):
            server._teleop_start("owner")
        assert server._rap_teleop is session
        assert server._teleop_state["active"]
        assert server._teleop_state["task_id"] == "owner"


def test_resume_failure_retains_the_new_session_until_cleanup():
    resumed = mock.Mock()
    resumed.start.side_effect = RuntimeError("response lost")
    resumed.stop.side_effect = RuntimeError("cleanup unconfirmed")
    with mock.patch.object(server, "_rap_teleop", mock.Mock(config={})), \
         mock.patch.object(server, "_rap_teleop_paused", True), \
         mock.patch("cerebellum_robot.rap_control.Teleoperation", return_value=resumed):
        with pytest.raises(RuntimeError, match="cleanup unconfirmed"):
            server._rap_teleop_pause(False)
        assert server._rap_teleop is resumed
