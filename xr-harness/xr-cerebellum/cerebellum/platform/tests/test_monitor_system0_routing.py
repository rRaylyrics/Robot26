"""Monitor's capture thread and analysis lane use the selected System0."""
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import memory_lane


def run_monitor(extra):
    argv = ['memory_lane.py', 'observe only', '--vlm-base-url', 'http://model.invalid/v1',
            '--vlm-model', 'test', '--no-long-lane', *extra]
    with mock.patch.dict(os.environ, {'CEREBELLUM_MOTION_ADDR': 'selected-simulator:50057'}), \
         mock.patch.object(sys, 'argv', argv), \
         mock.patch.object(memory_lane.threading, 'Thread') as thread, \
         mock.patch.object(memory_lane, 'MemoryLane') as lane, \
         mock.patch.object(memory_lane, 'log'):
        memory_lane.main()
    return thread.call_args.kwargs['args'][2], lane.call_args.kwargs['robot_address']


def test_monitor_routes_capture_and_analysis_to_run_environment():
    assert run_monitor([]) == ('selected-simulator:50057', 'selected-simulator:50057')


def test_explicit_run_address_takes_precedence_over_parent_default():
    assert run_monitor(['--robot-address', 'captured-robot:50054']) == (
        'captured-robot:50054', 'captured-robot:50054')
