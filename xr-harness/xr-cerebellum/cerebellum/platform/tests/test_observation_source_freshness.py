"""Cold source history must wait for actual fresh data within the same budget."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import time

import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.service import Service
from observations.store import Store, SourceKey, ObservationError


def test_service_waits_for_new_source_timestamp_without_archiving_rejected_first_sample(monkeypatch):
    service = Service(allowed=lambda: ['fixture:1'])
    key = SourceKey('fixture:1', 'arm1', 'state')
    epoch = service.store.begin(key)
    old_ns = time.time_ns() - 10_000_000_000
    old = pb.Sample(target=pb.TargetRef(instance_id='arm1', capability='state'),
                    timestamp_unix_ns=old_ns, timestamp_source='native', clock_id='device')
    service.store.publish(key, epoch, old.SerializeToString(), timestamp_ns=old_ns,
                          clock_id='device', timestamp_source='native')
    token = service.store.acquire_archive_lease(key.connection, consumer='recorder')
    monkeypatch.setattr(service, 'ensure', lambda *args, **kwargs: key)
    request = pb.ReadRequest(targets=[old.target], max_age_ms=500)
    try:
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(service.snapshot, key.connection, request, timeout=1)
            with pytest.raises(TimeoutError):
                future.result(.05)
            fresh_ns = time.time_ns()
            fresh = pb.Sample.FromString(old.SerializeToString())
            fresh.timestamp_unix_ns = fresh_ns
            fresh.values.update({'value': 7})
            selected = service.store.publish(key, epoch, fresh.SerializeToString(),
                timestamp_ns=fresh_ns, clock_id='device', timestamp_source='native')
            result = future.result(1)
        assert result.samples[0].timestamp_unix_ns == fresh_ns
        assert result.samples[0].clock_id == 'device'
        assert result.samples[0].timestamp_source == 'native'
        assert result.samples[0].values['value'] == 7
        consumed = service.store.seal_archive_lease(key.connection, token)
        assert [ref.identity for ref in consumed] == [selected.identity]
    finally:
        service.store.release_archive_lease(key.connection, token)
        service.close()


@pytest.mark.parametrize('stamp', [0, -1, 1])
def test_permanently_old_or_unknown_source_still_fails_without_consumed_reference(stamp):
    service = Service(allowed=lambda: ['fixture:1'])
    key = SourceKey('fixture:1', 'arm1', 'state')
    epoch = service.store.begin(key)
    sample = pb.Sample(target=pb.TargetRef(instance_id='arm1', capability='state'),
                       timestamp_unix_ns=max(0, stamp))
    service.store.publish(key, epoch, sample.SerializeToString(), timestamp_ns=stamp,
                          clock_id='device', timestamp_source='native')
    service.ensure = lambda *args, **kwargs: key
    token = service.store.acquire_archive_lease(key.connection, consumer='recorder')
    try:
        began = time.monotonic()
        with pytest.raises(ObservationError, match='stale_source_timestamp'):
            service.snapshot(key.connection, pb.ReadRequest(targets=[sample.target]), timeout=.05)
        assert .04 <= time.monotonic() - began < .5
        assert service.store.seal_archive_lease(key.connection, token) == ()
    finally:
        service.store.release_archive_lease(key.connection, token)
        service.close()


def test_source_freshness_filters_alignment_candidates_before_archiving():
    store = Store()
    keys = [SourceKey('fixture:1', f'arm{i}', 'state') for i in [1, 2]]
    epochs = [store.begin(key) for key in keys]
    now = time.time_ns()
    for key, epoch in zip(keys, epochs):
        store.publish(key, epoch, b'old', timestamp_ns=now-2_000_000_000,
                      clock_id='device', timestamp_source='native')
    fresh = store.publish(keys[0], epochs[0], b'new', timestamp_ns=now,
                           clock_id='device', timestamp_source='native')
    with pytest.raises(ObservationError, match='stale_source_timestamp'):
        store.snapshot(keys, max_source_age_s=.5, max_skew_s=3, timeout_s=0)
    other = store.publish(keys[1], epochs[1], b'new', timestamp_ns=now+1,
                          clock_id='device', timestamp_source='native')
    assert store.snapshot(keys, max_source_age_s=.5, max_skew_s=.1, timeout_s=0) == (fresh, other)


def test_source_age_filter_does_not_roll_back_a_changed_clock():
    store = Store()
    key = SourceKey('fixture:1', 'camera1', 'rgb')
    epoch = store.begin(key)
    now = time.time_ns()
    store.publish(key, epoch, b'prior-clock', timestamp_ns=now,
                  clock_id='prior', timestamp_source='native')
    store.publish(key, epoch, b'stale-new-clock', timestamp_ns=now-2_000_000_000,
                  clock_id='current', timestamp_source='native')
    with pytest.raises(ObservationError, match='stale_source_timestamp'):
        store.snapshot([key], align_by='prefer_source', max_skew_s=.1,
                       max_source_age_s=.5, timeout_s=0)
    current = store.publish(key, epoch, b'fresh-new-clock', timestamp_ns=now+1,
                            clock_id='current', timestamp_source='native')
    assert store.snapshot([key], align_by='prefer_source', max_skew_s=.1,
                          max_source_age_s=.5, timeout_s=0) == (current,)
