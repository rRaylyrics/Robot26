from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from observations import ObservationError, SourceKey, Store


def key(name='front'):
    return SourceKey('robot-a', name, 'rgb')


def publish(store, source, epoch, stamp, payload=b'frame', clock='camera-clock'):
    return store.publish(source, epoch, payload, timestamp_ns=stamp,
                         clock_id=clock, timestamp_source='header', size=len(payload))


def test_sample_by_identity_returns_exact_bounded_history_or_none():
    store = Store(max_samples=2, max_bytes=10)
    source = key()
    epoch = store.begin(source)
    first = publish(store, source, epoch, 1, payload=b'a')
    second = publish(store, source, epoch, 2, payload=b'b')
    assert store.sample_by_identity(first.identity, key=source) is first
    assert store.sample_by_identity(second.identity, key=source) is second
    assert store.sample_by_identity(second.identity, key=key('left')) is None
    assert store.sample_by_identity('missing:1', key=source) is None


def test_replaced_source_rejects_in_flight_frame():
    store = Store()
    old = store.begin(key())
    publish(store, key(), old, 1)
    new = store.begin(key())
    assert publish(store, key(), old, 2) is None
    with pytest.raises(ObservationError, match='missing'):
        store.snapshot([key()], timeout_s=0)
    fresh = publish(store, key(), new, 3)
    assert store.snapshot([key()], timeout_s=0) == (fresh,)


def test_cursor_cannot_go_back_to_an_older_sample():
    store = Store()
    epoch = store.begin(key())
    publish(store, key(), epoch, 1)
    current = publish(store, key(), epoch, 2)
    with pytest.raises(ObservationError, match='no_new'):
        store.snapshot([key()], after={key():current.identity}, timeout_s=0)


def test_repeated_source_timestamp_does_not_refresh_frozen_camera():
    clock = [0.]
    store = Store(clock=lambda: clock[0])
    epoch = store.begin(key())
    first = publish(store, key(), epoch, 1)
    clock[0] = 2
    assert publish(store, key(), epoch, 1) is first
    with pytest.raises(ObservationError, match='stale'):
        store.snapshot([key()], timeout_s=0)


def test_alignment_uses_history_and_preserves_requested_order():
    store = Store()
    front, left = key(), key('left')
    fe, le = store.begin(front), store.begin(left)
    old = publish(store, front, fe, 1_000_000_000)
    publish(store, front, fe, 2_000_000_000)
    aligned = publish(store, left, le, 1_010_000_000)
    assert store.snapshot([left, front], max_skew_s=.02, timeout_s=0) == (aligned, old)


def test_unrelated_clocks_are_not_claimed_synchronized():
    store = Store()
    for name in ('front','left'):
        k=key(name)
        publish(store,k,store.begin(k),1,clock=name)
    with pytest.raises(ObservationError, match='clock_unaligned'):
        store.snapshot([key(),key('left')], max_skew_s=.1, timeout_s=0)
    assert len(store.snapshot([key(),key('left')],timeout_s=0)) == 2


def test_history_is_bounded_and_consumers_do_not_drain_each_other():
    store=Store(max_samples=2,max_bytes=10)
    epoch=store.begin(key())
    for stamp in range(1,5): publish(store,key(),epoch,stamp,payload=b'1234')
    a=store.snapshot([key()],timeout_s=0)
    assert store.snapshot([key()],timeout_s=0)==a
    status=store.status()[0]
    assert (status['samples'],status['bytes'],status['dropped'])==(2,8,2)


def test_slow_conversion_does_not_block_producer_or_duplicate_work():
    store=Store();epoch=store.begin(key());sample=publish(store,key(),epoch,1)
    entered,release=threading.Event(),threading.Event();calls=[]
    def convert(value):
        calls.append(value);entered.set();assert release.wait(2)
        return b'rgb'
    with ThreadPoolExecutor(2) as pool:
        a=pool.submit(store.derive,sample,('rgb24',),convert)
        assert entered.wait(1)
        b=pool.submit(store.derive,sample,('rgb24',),convert)
        assert publish(store,key(),epoch,2)
        release.set()
        assert a.result()==b.result()==b'rgb'
    assert len(calls)==1


def test_source_failure_does_not_return_old_frame_as_healthy():
    store=Store();epoch=store.begin(key());publish(store,key(),epoch,1)
    store.fail(key(),epoch,'camera disconnected')
    with pytest.raises(ObservationError,match='source_unavailable'):
        store.snapshot([key()],timeout_s=0)


def test_close_wakes_waiting_consumers():
    store=Store();entered=threading.Event()
    def read():
        entered.set()
        return store.snapshot([key()],timeout_s=2)
    with ThreadPoolExecutor(1) as pool:
        future=pool.submit(read);assert entered.wait(1);store.close()
        with pytest.raises(ObservationError,match='closed'): future.result(timeout=1)


def test_derived_cache_has_independent_byte_bound():
    store=Store(max_bytes=8)
    source=key();epoch=store.begin(source)
    sample=store.publish(source,epoch,b'raw',size=3)
    assert store.derive(sample,('a',),lambda _:b'123456')==b'123456'
    assert store.derive(sample,('b',),lambda _:b'789012')==b'789012'
    assert store.status()[0]['derived_bytes']==6
    with pytest.raises(ObservationError,match='derivative_exceeds_capacity'):
        store.derive(sample,('large',),lambda _:b'123456789')


def test_device_budget_evicts_history_before_other_sources_latest():
    store=Store(max_bytes=100,device_bytes=12,total_bytes=100)
    state=SourceKey('robot-a','arm','state')
    camera=key()
    state_epoch=store.begin(state);camera_epoch=store.begin(camera)
    state_sample=publish(store,state,state_epoch,1,b'pose')
    first=publish(store,camera,camera_epoch,1,b'pixels')
    latest=publish(store,camera,camera_epoch,2,b'pixels')
    assert store.snapshot([state,camera],timeout_s=0)==(state_sample,latest)
    assert sum(s['bytes']+s['derived_bytes'] for s in store.status())==10
    with pytest.raises(ObservationError,match='sample_evicted'):
        store.derive(first,('rgb',),lambda p:p)
    # Independent readers observe the same retained frames without consuming them.
    assert store.snapshot([state,camera],timeout_s=0)==(state_sample,latest)


def test_total_budget_applies_across_devices_and_derivatives():
    store=Store(max_bytes=100,device_bytes=100,total_bytes=12)
    a=key();b=SourceKey('robot-b','front','rgb')
    ea=store.begin(a);eb=store.begin(b)
    sa=publish(store,a,ea,1,b'aaaa')
    sb=publish(store,b,eb,1,b'bbbb')
    assert store.derive(sa,('rgb',),lambda p:b'1234')==b'1234'
    assert store.derive(sb,('rgb',),lambda p:b'5678')==b'5678'
    assert sum(s['bytes']+s['derived_bytes'] for s in store.status())<=12
    assert store.snapshot([a,b],timeout_s=0)==(sa,sb)
    # Evicted derivative can be recomputed; other consumers retain valid results.
    assert store.derive(sa,('rgb',),lambda p:b'abcd')==b'abcd'
    assert sum(s['bytes']+s['derived_bytes'] for s in store.status())<=12


def test_budget_rejects_single_oversized_payload_and_releases_removed_source():
    store=Store(max_bytes=100,device_bytes=8,total_bytes=10)
    a=key();ea=store.begin(a)
    with pytest.raises(ObservationError,match='sample_exceeds_capacity'):
        publish(store,a,ea,1,b'123456789')
    sa=publish(store,a,ea,2,b'1234')
    with pytest.raises(ObservationError,match='derivative_exceeds_capacity'):
        store.derive(sa,('large',),lambda p:b'123456789')
    store.remove_source(a)
    b=SourceKey('robot-b','front','rgb');eb=store.begin(b)
    sb=publish(store,b,eb,1,b'12345678')
    assert store.snapshot([b],timeout_s=0)==(sb,)
    assert sum(s['bytes'] for s in store.status())==8


@pytest.mark.parametrize('value',[0,-1,float('inf'),float('nan'),True])
def test_invalid_aggregate_budget_is_rejected(value):
    with pytest.raises(ValueError,match='bounds'): Store(total_bytes=value)
    with pytest.raises(ValueError,match='bounds'): Store(device_bytes=value)


def test_historical_pairing_uses_nearest_state_not_latest_and_declares_clock_basis():
    now=[1.]
    store=Store(clock=lambda:now[0])
    camera=key();state=SourceKey('robot-a','left','state')
    ce=store.begin(camera);se=store.begin(state)
    old=publish(store,state,se,1000000000,b'old',clock='robot')
    now[0]=1.02
    anchor=publish(store,camera,ce,9000000000,b'frame',clock='platform.receipt')
    now[0]=1.3
    latest=publish(store,state,se,1300000000,b'new',clock='robot')
    paired,alignment=store.align_history([anchor],[state])
    assert paired==(old,) and paired!=(latest,)
    assert alignment['quality']=='receipt_only'
    assert alignment['skew_ms']==pytest.approx(20)
    store.begin(camera)
    with pytest.raises(ObservationError,match='source_replaced'):
        store.align_history([anchor],[state])


def test_historical_source_clock_pairing_rejects_skew_and_expiration():
    now=[1.]
    store=Store(clock=lambda:now[0])
    camera=key();state=SourceKey('robot-a','left','state')
    ce=store.begin(camera);se=store.begin(state)
    anchor=publish(store,camera,ce,1000000000,clock='robot')
    now[0]=1.4
    match=publish(store,state,se,1010000000,clock='robot')
    paired,alignment=store.align_history([anchor],[state])
    assert paired==(match,) and alignment['quality']=='source_clock'
    with pytest.raises(ObservationError,match='alignment_unavailable') as failure:
        store.align_history([anchor],[state],max_skew_s=.001)
    assert failure.value.alignment['cause'] == 'state_offset'
    assert failure.value.alignment['time_basis'] == 'source_clock'
    assert failure.value.alignment['state_newest_offset_ms'] == pytest.approx(10)
    now[0]=10
    with pytest.raises(ObservationError,match='history_expired'):
        store.align_history([anchor],[state])


def test_prefer_source_preserves_shared_clock_skew_and_receipt_fallback_bounds():
    clock = [0.]
    store = Store(clock=lambda: clock[0])
    a, b = key(), key('left')
    ae, be = store.begin(a), store.begin(b)
    publish(store, a, ae, 1_000_000_000)
    publish(store, b, be, 2_000_000_000)
    # Same real source clock must not silently fall back to close receipt times.
    with pytest.raises(ObservationError, match='alignment_unavailable'):
        store.snapshot([a,b], align_by='prefer_source', max_skew_s=.1, timeout_s=0)
    publish(store, b, be, 2_000_000_001, clock='platform.receipt')
    result = store.snapshot([a,b], align_by='prefer_source', max_skew_s=.1, timeout_s=0)
    assert {s.clock_id for s in result} == {'camera-clock', 'platform.receipt'}
    clock[0] = .3
    publish(store, b, be, 2_000_000_002, clock='platform.receipt')
    with pytest.raises(ObservationError, match='alignment_unavailable'):
        store.snapshot([a,b], after={b:result[1].identity}, align_by='prefer_source', max_skew_s=.1, timeout_s=0)
    clock[0] = 1.
    with pytest.raises(ObservationError, match='stale'):
        store.snapshot([a,b], align_by='prefer_source', max_skew_s=.1, timeout_s=0)


def test_derive_inflight_capacity_waits_for_short_burst_then_succeeds():
    import time
    store=Store(max_derivatives=1)
    source=key();epoch=store.begin(source)
    first=publish(store,source,epoch,1,b'first')
    second=publish(store,source,epoch,2,b'second')
    entered=threading.Event();release=threading.Event()
    def slow(payload):
        entered.set();release.wait(2)
        return b'slow'
    with ThreadPoolExecutor(2) as pool:
        owner=pool.submit(store.derive,first,('rgb',),slow)
        assert entered.wait(1)
        waiter=pool.submit(store.derive,second,('rgb',),lambda payload:b'fast',wait_s=2)
        time.sleep(.05)
        assert not waiter.done(), 'derive admission must wait instead of dropping on a burst'
        release.set()
        assert owner.result(2)==b'slow'
        assert waiter.result(2)==b'fast'
    assert store.status()[0]['derived_bytes']>0


def test_derive_inflight_capacity_timeout_is_explicit():
    import time
    store=Store(max_derivatives=1)
    source=key();epoch=store.begin(source)
    first=publish(store,source,epoch,1,b'first')
    second=publish(store,source,epoch,2,b'second')
    entered=threading.Event();release=threading.Event()
    def slow(payload):
        entered.set();release.wait(2)
        return b'slow'
    with ThreadPoolExecutor(1) as pool:
        owner=pool.submit(store.derive,first,('rgb',),slow)
        assert entered.wait(1)
        with pytest.raises(ObservationError) as info:
            store.derive(second,('rgb',),lambda payload:b'fast',wait_s=.1)
        assert info.value.code=='conversion_capacity'
        release.set()
        owner.result(2)


def test_derive_capacity_wait_cancels_on_source_replacement():
    import time
    store=Store(max_derivatives=1)
    source=key();epoch=store.begin(source)
    first=publish(store,source,epoch,1,b'first')
    second=publish(store,source,epoch,2,b'second')
    entered=threading.Event();release=threading.Event()
    def slow(payload):
        entered.set();release.wait(2)
        return b'slow'
    with ThreadPoolExecutor(2) as pool:
        owner=pool.submit(store.derive,first,('rgb',),slow)
        assert entered.wait(1)
        waiter=pool.submit(store.derive,second,('rgb',),lambda payload:b'fast',wait_s=5)
        time.sleep(.05)
        store.begin(source)  # replacement must wake/cancel the capacity waiter
        with pytest.raises(ObservationError) as info:
            waiter.result(2)
        assert info.value.code=='source_replaced'
        release.set()
        with pytest.raises(ObservationError) as info:
            owner.result(2)
        assert info.value.code=='source_replaced'


def test_consumed_payload_survives_eviction_and_epoch_retirement():
    clock=[0.]
    store=Store(max_samples=1,clock=lambda:clock[0])
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    old=publish(store,state,epoch,1,b'pose-old',clock='robot')
    store.acquire_archive_lease('robot-a')
    assert store.snapshot([state],timeout_s=0)==(old,)
    clock[0]=.1
    publish(store,state,epoch,2,b'pose-new',clock='robot')
    assert [ref.payload for ref in store.consumed_refs([state])]==[b'pose-old']
    store.begin(state)  # retire the epoch while the archive lease is active
    refs=store.consumed_refs(None)
    assert [(ref.identity,ref.payload) for ref in refs]==[(old.identity,b'pose-old')]
    store.ack_consumed(refs)
    assert not store.consumed_refs(None)
    assert store._consumed_count==0


def test_old_archive_ack_cannot_erase_new_lease_selection_of_same_state():
    store=Store(clock=lambda:0.)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'pose',clock='robot')
    old_lease=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    old_refs=store.consumed_refs([state])
    store.release_archive_lease('robot-a',old_lease)
    store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    new_refs=store.consumed_refs([state])
    # Equal timestamps and physical identities still represent a new archive
    # selection. The old recorder must not acknowledge the new run's payload.
    store.ack_consumed(old_refs)
    assert store.consumed_refs([state])==new_refs
    assert store._consumed_count==1
    store.ack_consumed(new_refs)
    assert store._consumed_count==0


def test_sealed_archive_allows_next_lease_without_losing_payload_or_budget():
    store=Store(clock=lambda:0.,max_consumed=2)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'pose',clock='robot')
    old=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    refs=store.seal_archive_lease('robot-a',old)
    assert store.seal_archive_lease('robot-a',old) is refs
    assert store._consumed_count==1 and store._consumed_bytes==4
    new=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    assert store._consumed_count==2
    store.ack_consumed(refs)
    assert store._consumed_count==2
    assert store.release_archive_lease('robot-a',old)
    assert not store.release_archive_lease('robot-a',old)
    assert store.archive_leases['robot-a'] is new
    assert store._consumed_count==1 and store._consumed_bytes==4
    assert store.consumed_refs([state])[0].payload==b'pose'
    store.release_archive_lease('robot-a',new)
    assert store._consumed_count==0 and store._consumed_bytes==0


def test_sealed_payloads_still_enforce_global_consumed_budget():
    store=Store(clock=lambda:0.,max_consumed=1)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'pose',clock='robot')
    old=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    refs=store.seal_archive_lease('robot-a',old)
    new=store.acquire_archive_lease('robot-a')
    with pytest.raises(ObservationError,match='consumed state refs exceed'):
        store.snapshot([state],timeout_s=0)
    assert refs[0].payload==b'pose'
    assert not store.release_archive_lease('robot-b',old)
    assert store._consumed_count==1
    store.release_archive_lease('robot-a',old)
    store.snapshot([state],timeout_s=0)
    assert store.archive_leases['robot-a'] is new


def test_sealing_retired_epoch_keeps_exact_payload_until_old_release():
    store=Store(clock=lambda:0.)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'old',clock='robot')
    old=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    store.begin(state)
    refs=store.seal_archive_lease('robot-a',old)
    assert refs[0].epoch==epoch and refs[0].payload==b'old'
    assert not store.retired_consumed
    assert store._consumed_bytes==3
    store.release_archive_lease('robot-a',old)
    assert store._consumed_bytes==0 and not store.sealed_archives


def test_close_clears_sealed_and_active_payload_accounting():
    store=Store(clock=lambda:0.)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'pose',clock='robot')
    token=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    store.seal_archive_lease('robot-a',token)
    store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    assert store._consumed_count==2
    store.close()
    assert store._consumed_count==0 and store._consumed_bytes==0
    assert not store.archive_leases and not store.sealed_archives


def test_unleased_reads_past_default_bound_do_not_accumulate():
    store=Store()
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    for index in range(1100):
        publish(store,state,epoch,index+1,b'pose')
        store.snapshot([state],timeout_s=0)
    assert not store.consumed_refs(None)
    assert store._consumed_count==0


def test_active_lease_consumed_overflow_is_explicit():
    store=Store(max_consumed=1)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    store.acquire_archive_lease('robot-a')
    publish(store,state,epoch,1,b'first')
    store.snapshot([state],timeout_s=0)
    publish(store,state,epoch,2,b'second')
    with pytest.raises(ObservationError) as info:
        store.snapshot([state],timeout_s=0)
    assert info.value.code=='consumed_archive_capacity'


def test_selection_of_earlier_received_frame_after_start_belongs_to_run():
    clock=[0.]
    store=Store(clock=lambda:clock[0])
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    received=publish(store,state,epoch,1,b'pose',clock='robot')
    clock[0]=5.0
    store.acquire_archive_lease('robot-a')
    assert store.snapshot([state],max_age_s=10,timeout_s=0)==(received,)
    refs=store.consumed_refs([state],since_mono=5.0)
    assert [ref.identity for ref in refs]==[received.identity]
    assert refs[0].consumed_mono==5.0


def test_recorder_stop_flushes_retired_state_then_releases_lease(tmp_path):
    import json
    from platform_recording import PlatformRecorder
    store=Store()
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    received=publish(store,state,epoch,1,b'pose',clock='robot')
    token=store.acquire_archive_lease('robot-a')
    assert store.snapshot([state],timeout_s=0)==(received,)
    store.begin(state)  # pending payload must survive epoch replacement
    class Service: pass
    service=Service();service.store=store
    recorder=PlatformRecorder('task','robot-a',tmp_path)
    recorder._shared_service=service
    recorder._archive_lease=token
    recorder._consumed_since=0
    result=recorder.stop()
    entries=[json.loads(line) for line in (tmp_path/'consumed_states.jsonl').read_text().splitlines()]
    assert [entry['frame_id'] for entry in entries]==[received.identity]
    assert entries[0]['payload_b64']
    assert result['error_count']==0
    assert not store.consumed_refs(None)
    assert not store.archive_leases


def test_recorder_start_failure_releases_lease(tmp_path,monkeypatch):
    import platform_recording
    from cerebellum_robot import platform_observations
    from observations import consumer
    store=Store()
    class Service: pass
    service=Service();service.store=store
    monkeypatch.setattr(platform_observations,'configured',lambda:True)
    monkeypatch.setattr(platform_observations,'local_service',lambda:service)
    def fail(*args,**kwargs):
        raise RuntimeError('frames unavailable')
    monkeypatch.setattr(consumer,'Frames',fail)
    monkeypatch.setattr('observations.native_recording.discover', lambda service,address: None)
    recorder=platform_recording.PlatformRecorder('task','robot-a',tmp_path)
    with pytest.raises(RuntimeError,match='frames unavailable'):
        recorder.start()
    assert not store.archive_leases


def test_recorder_stop_flush_failure_is_explicit_and_releases_lease(tmp_path,monkeypatch):
    from platform_recording import PlatformRecorder
    store=Store()
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'pose',clock='robot')
    token=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    class Service: pass
    service=Service();service.store=store
    recorder=PlatformRecorder('task','robot-a',tmp_path)
    recorder._shared_service=service
    recorder._archive_lease=token
    recorder._consumed_since=0
    monkeypatch.setattr(recorder,'_archive_consumed_states',lambda refs:False)
    result=recorder.stop()
    assert result['error_count']>=1
    assert any(event['stage']=='consumed_state_archive' for event in result['failures'])
    assert not store.archive_leases


def test_recorder_drains_all_consumed_device_states_not_only_camera_pair(tmp_path):
    from types import SimpleNamespace
    from platform_recording import PlatformRecorder
    store=Store(max_consumed=5)
    keys=[SourceKey('robot-a',arm,'state') for arm in
          ('slave_left','slave_right','master_left','master_right')]
    other=SourceKey('robot-b','slave_left','state')
    epochs={key:store.begin(key) for key in [*keys,other]}
    token=store.acquire_archive_lease('robot-a')
    store.acquire_archive_lease('robot-b')
    publish(store,other,epochs[other],1,b'other',clock='robot')
    store.snapshot([other],timeout_s=0)
    recorder=PlatformRecorder('task','robot-a',tmp_path)
    recorder._shared_service=SimpleNamespace(store=store)
    recorder._archive_lease=token
    for cycle in range(10):
        for key in keys:
            publish(store,key,epochs[key],cycle+1,b'pose',clock='robot')
        store.snapshot(keys,timeout_s=0)
        pending=recorder._consumed_refs(keys[:2])
        assert {ref.source for ref in pending}==set(keys)
        assert recorder._archive_consumed_states(pending)
        store.ack_consumed(pending)
        assert len(store.consumed_refs(None))==1
        assert store.consumed_refs(None)[0].source==other
    recorder.stop()


def test_sealed_old_ack_cannot_remove_new_selection_or_release_its_lease():
    store=Store(clock=lambda:0.)
    state=SourceKey('robot-a','slave_left','state')
    epoch=store.begin(state)
    publish(store,state,epoch,1,b'old',clock='robot')
    old=store.acquire_archive_lease('robot-a')
    store.snapshot([state],timeout_s=0)
    old_refs=store.consumed_refs([state])
    sealed=store.seal_archive_lease('robot-a',old)
    assert sealed==tuple(old_refs)
    new=store.acquire_archive_lease('robot-a')
    publish(store,state,epoch,2,b'new',clock='robot')
    store.snapshot([state],timeout_s=0)
    new_refs=store.consumed_refs([state])
    assert [ref.payload for ref in new_refs]==[b'new']
    # Exact old refs are sealed; acking them after turnover is a no-op.
    store.ack_consumed(old_refs)
    assert store.consumed_refs([state])==tuple(new_refs)
    assert store._consumed_count==2 and store._consumed_bytes==6
    # Releasing the sealed old token drops only old payload/budget and never
    # touches the new active lease or its selection.
    assert store.release_archive_lease('robot-a',old)
    assert store.archive_leases['robot-a'] is new
    assert store.consumed_refs([state])==tuple(new_refs)
    assert store._consumed_count==1 and store._consumed_bytes==3
    assert not store.release_archive_lease('robot-a',old)
    store.release_archive_lease('robot-a',new)
    assert store._consumed_count==0 and store._consumed_bytes==0


def test_status_measures_arrivals_and_does_not_report_expired_rate():
    clock = [1.]
    store = Store(clock=lambda: clock[0])
    target = SourceKey('robot-a', 'arm', 'state')
    epoch = store.begin(target)
    for frame in range(1, 12):
        clock[0] = frame * .05
        publish(store, target, epoch, frame)
    row = store.status(include_rate=True)[0]
    assert row['received_hz'] == 20
    assert row['retained_ms'] == 500
    assert 'received_hz' not in store.status()[0]
    clock[0] += 3
    row = store.status(include_rate=True)[0]
    assert row['received_hz'] is None
    assert row['retained_ms'] == 500
