"""Watcher CLI must use the same RAP endpoint as the run's motion loop."""
import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launch import runtime_support

watcher_main = importlib.import_module("watcher.main")


@pytest.mark.parametrize("configured,extra,expected", [
    (None, [], "127.0.0.1:50055"),
    ("selected-robot:50057", [], "selected-robot:50057"),
    ("selected-robot:50057", ["--robot-address", "explicit-robot:50055"], "explicit-robot:50055"),
])
def test_watcher_endpoint(configured, extra, expected):
    env = {} if configured is None else {"CEREBELLUM_MOTION_ADDR": configured}
    with mock.patch.dict(os.environ, env, clear=True), \
         mock.patch.object(sys, "argv", ["watcher", "observe", "--watcher-scheme", "rules", *extra]), \
         mock.patch.object(watcher_main, "Watcher") as watcher:
        watcher_main.main()
    assert watcher.call_args.args[0].robot_address == expected


def test_run_environment_freezes_selected_system0(tmp_path):
    runtime = SimpleNamespace(EXAMPLES=str(tmp_path),
                              _system0_motion_addr=mock.Mock(return_value="selected-robot:50057"))
    with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_ADDR": "parent-default:50055"}), \
         mock.patch.object(runtime_support, "_runtime", return_value=runtime):
        env = runtime_support._source_env()
        runtime._system0_motion_addr.return_value = "another-robot:50055"
    assert env["CEREBELLUM_MOTION_ADDR"] == "selected-robot:50057"
