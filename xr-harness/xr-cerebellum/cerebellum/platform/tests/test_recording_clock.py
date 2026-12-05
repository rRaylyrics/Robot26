import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from google.protobuf.json_format import ParseDict
from cerebellum_robot.rap_protocol import rap_pb2 as pb

import recording_clock as clocks
from observations.store import Store, SourceKey


class Pool:
    def __init__(self):
        self.store = Store(window_s=5)
        self.key = SourceKey('sim:1', 'world1', 'clock')
        self.epoch = self.store.begin(self.key)
        self.cap = SimpleNamespace(instance_id='world1', capability='clock')
        self.rule = dict(time_field='simulation_time_s', epoch_field='episode_id')
        self.position = 120.
        self.publish()

    def ensure(self, address, target, **kw):
        assert address == 'sim:1' and target.instance_id == 'world1'
        return self.key

    def touch(self, *args, **kwargs):
        pass

    def publish(self, position=None, episode='a'):
        if position is not None:
            self.position = position
        item = pb.Sample()
        # simulated_s resets for each action, and must NEVER be the run clock.
        ParseDict(dict(simulation_time_s=self.position, episode_id=episode,
                       simulated_s=0., requested_time_scale=16.), item.values)
        return self.store.publish(self.key, self.epoch, item.SerializeToString(),
                                  timestamp_ns=time.time_ns(), clock_id='native-host',
                                  timestamp_source='native_read', size=item.ByteSize())


def make_clock(tmp_path):
    pool = Pool()
    clock = clocks.Clock(pool, 'sim:1', pool.cap, pool.rule, tmp_path, int(time.time()*1000))
    # Deterministic tests own acceptance; stop the independent cursor first.
    clock.stop.set()
    clock.thread.join(1)
    return pool, clock


def finish(pool, clock):
    def publish():
        for _ in range(6):
            time.sleep(.03)
            pool.publish()
    thread = threading.Thread(target=publish)
    thread.start()
    result = clock.freeze()
    thread.join()
    return result


def test_actual_progress_holds_and_changes_speed_without_wall_extrapolation(tmp_path):
    pool, clock = make_clock(tmp_path)
    for position, want in [(120., 0.), (120.25, .25), (120.25, .25), (120.75, .75), (122.75, 2.75)]:
        clock.accept(pool.publish(position))
        assert clock.snapshot()['elapsed_s'] == want
    assert finish(pool, clock)['elapsed_s'] == 2.75
    fields = clocks.duration_fields(tmp_path, 9.)
    assert fields['duration_s'] == 2.75 and fields['wall_duration_s'] == 9.
    assert fields['recording_clock']['video_time_basis'] == 'wall'
    rows = [json.loads(row) for row in (tmp_path/'recording_clock.jsonl').read_text().splitlines()]
    assert rows[0]['simulation_time_s'] == 120.
    assert rows[-1]['elapsed_ms'] == 2750.
    assert rows[-1]['source_timestamp_ns'] > 0
    assert rows[-1]['source_clock_id'] == 'native-host'
    assert clock.snapshot()['elapsed_s'] == 2.75
    clock.accept(pool.publish(999.))  # Another run cannot change a frozen package.
    assert clock.snapshot()['elapsed_s'] == 2.75


def test_live_timer_holds_last_receipt_across_poll_gaps(tmp_path, monkeypatch):
    pool, clock = make_clock(tmp_path)
    clock.accept(pool.publish(125.))
    original = time.monotonic
    with monkeypatch.context() as patch:
        patch.setattr(time, 'monotonic', lambda: original() + 2.)
        held = clock.snapshot()
        assert held['status'] == 'unavailable' and held['holding_last_sample']
        assert held['elapsed_s'] == 5.
    clock.accept(pool.publish(126.))
    assert clock.snapshot()['status'] == 'ready'
    assert not clock.snapshot()['holding_last_sample']
    assert not clock.freeze(final_fence=False, missing_boundary=True)['holding_last_sample']


def test_episode_reset_before_motion_can_reanchor_but_not_after_progress(tmp_path):
    pool, clock = make_clock(tmp_path)
    clock.accept(pool.publish(0., episode='b'))
    assert clock.snapshot()['elapsed_s'] == 0.
    clock.accept(pool.publish(1., episode='b'))
    with pytest.raises(ValueError, match='episode changed'):
        clock.accept(pool.publish(0., episode='c'))
    clock.error = 'episode changed'
    assert finish(pool, clock)['status'] == 'unavailable'
    assert clocks.duration_fields(tmp_path, 100.)['duration_s'] is None


def test_regression_rejected_and_final_cache_failure_not_hidden(tmp_path):
    pool, clock = make_clock(tmp_path)
    clock.accept(pool.publish(121.))
    with pytest.raises(ValueError, match='regressed'):
        clock.accept(pool.publish(119.))
    clock.error = 'regressed'
    assert finish(pool, clock)['status'] == 'unavailable'
    assert clocks.duration_fields(tmp_path, 9.)['duration_s'] is None


def test_final_sample_is_fenced_before_next_task_and_keeps_last_exact_counter(tmp_path):
    pool, clock = make_clock(tmp_path)
    pool.publish(124.)  # Completed since the background consumer last polled.
    result = finish(pool, clock)
    assert result['status'] == 'ready' and result['elapsed_s'] == 4.
    pool.publish(999.)
    assert clocks.metadata(tmp_path)['elapsed_s'] == 4.
    assert clocks.duration_fields(tmp_path, 10.)['duration_s'] == 4.


def test_stop_fences_two_slow_samples_without_inventing_an_endpoint(tmp_path):
    pool, clock = make_clock(tmp_path)
    def publish():
        for pos in (121., 122.):
            time.sleep(.45)
            pool.publish(pos)
    thread = threading.Thread(target=publish)
    thread.start()
    try:
        result = clock.freeze()
        assert result['status'] == 'ready' and result['elapsed_s'] == 2.
        assert result['frozen'] and result['stop_boundary'] == 'quiesced_final_sample'
    finally:
        thread.join()


def test_legacy_packages_preserve_original_wall_duration(tmp_path):
    assert clocks.duration_fields(tmp_path, 9.001) == dict(duration_s=9.001)


def test_observation_only_stop_does_not_count_a_later_controller(tmp_path):
    pool, clock = make_clock(tmp_path)
    clock.accept(pool.publish(122.))
    pool.publish(124.)  # Not selected by this observer before its stop.
    result = clock.freeze(final_fence=False)
    assert result['elapsed_s'] == 2.
    assert result['stop_boundary'] == 'last_measured_sample'


def test_missing_admission_boundary_is_explicit_and_never_reads_next_motion(tmp_path):
    pool, clock = make_clock(tmp_path)
    pool.publish(999.)
    result = clock.freeze(final_fence=False, missing_boundary=True)
    assert result['status'] == 'unavailable' and result['elapsed_s'] == 0.
    assert clocks.duration_fields(tmp_path, 15.)['duration_s'] is None


def test_crash_without_stop_does_not_publish_an_initial_zero_as_final_duration(tmp_path):
    (tmp_path/'recording_clock.json').write_text(json.dumps(dict(
        kind='simulation', status='ready', elapsed_s=0., frozen=False)))
    fields = clocks.duration_fields(tmp_path, 60.)
    assert fields['duration_s'] is None
    assert fields['recording_clock']['status'] == 'unavailable'


def test_clock_failure_marks_package_error_once_without_touching_motion():
    ctx = {'recording_clock': dict(kind='simulation', status='unavailable', error='lost source')}
    clocks.freeze(ctx)
    clocks.freeze(ctx)
    assert ctx['freeze_errors'] == ['recording clock: lost source']


def test_start_reattaches_a_source_retired_by_concurrent_resident_refresh(tmp_path):
    class RefreshingPool(Pool):
        calls = 0

        def ensure(self, address, target, **kw):
            self.calls += 1
            if self.calls == 1:
                self.store.remove_source(self.key)
            else:
                self.epoch = self.store.begin(self.key)
                self.publish(124.)
            return self.key
    pool = RefreshingPool()
    clock = clocks.Clock(pool, 'sim:1', pool.cap, pool.rule, tmp_path, int(time.time()*1000))
    try:
        assert pool.calls == 2
        assert clock.snapshot()['origin_simulation_time_s'] == 124.
        assert clock.snapshot()['elapsed_s'] == 0.
    finally:
        clock.freeze(final_fence=False)
