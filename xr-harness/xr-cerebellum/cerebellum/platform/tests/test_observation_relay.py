"""Actual viewer SDP / ICE / RTP uses the same frames as model consumption."""
import asyncio
import time
from types import SimpleNamespace

import av
import numpy as np
import pytest
from aiortc import RTCConfiguration, RTCPeerConnection
from aiortc import RTCSessionDescription
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.service import Service
from observations.relay import Relay
from observations.consumer import Frames
from observations.store import ObservationError


@pytest.mark.asyncio
async def test_first_frame_can_arrive_after_live_stall_budget_but_later_stalls_still_end():
    from aiortc.mediastreams import MediaStreamError
    from observations.relay import SharedTrack
    from observations.store import Store,SourceKey
    key=SourceKey('robot','front','rgb');store=Store();epoch=store.begin(key)
    service=SimpleNamespace(store=store,touch=lambda *a:None,
                            sample_rgb=lambda sample:np.zeros((2,2,3),dtype=np.uint8))
    track=SharedTrack(service,key,stale_timeout=.05,startup_timeout=.5)
    pending=asyncio.create_task(track.recv())
    try:
        await asyncio.sleep(.3)
        assert not pending.done()
        store.publish(key,epoch,{'frame':object()},timestamp_ns=time.time_ns(),
                      clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
        frame=await asyncio.wait_for(pending,.5)
        assert (frame.width,frame.height)==(2,2)
        # Once live, a stalled source must use the short existing deadline.
        with pytest.raises(MediaStreamError):
            await asyncio.wait_for(track.recv(),.5)
    finally:
        pending.cancel();await asyncio.gather(pending,return_exceptions=True)
        track.stop();store.close()


@pytest.mark.asyncio
async def test_source_retirement_ends_first_frame_wait_without_spending_startup_budget():
    from aiortc.mediastreams import MediaStreamError
    from observations.relay import SharedTrack
    from observations.store import Store,SourceKey
    key=SourceKey('robot','front','rgb');store=Store();store.begin(key)
    service=SimpleNamespace(store=store,touch=lambda *a:None)
    track=SharedTrack(service,key,stale_timeout=.05,startup_timeout=15)
    pending=asyncio.create_task(track.recv())
    try:
        await asyncio.sleep(.02)
        store.remove_source(key)
        with pytest.raises(MediaStreamError):
            await asyncio.wait_for(pending,.5)
    finally:
        pending.cancel();await asyncio.gather(pending,return_exceptions=True)
        track.stop();store.close()


@pytest.mark.asyncio
async def test_two_viewers_and_model_share_source_and_independent_clocks():
    description=pb.Description(protocol_version='2',capabilities=[pb.CapabilityInstance(
        instance_id='camera.front',capability='rgb',definition=pb.CapabilityDefinition(kind='observation'))])
    target=pb.TargetRef(instance_id='camera.front',capability='rgb')
    sources=[]
    class Media:
        def __init__(self,urls,frame_observer):
            self.observer=frame_observer;self.ready={'camera.front'};self.stopped=False
            sources.append(self)
        def start(self): pass
        def wait_some(self,timeout): pass
        def stop(self): self.stopped=True
    device=SimpleNamespace(describe=lambda timeout:description,channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['robot'],device_factory=lambda _:device,media_factory=Media)
    service._media_url=lambda *args:'http://unused/whep'
    relay=Relay(service,max_sessions=2)
    recorder=Frames(service,'robot','recorder-during-viewer-reconnect')
    clients=[];frames=[];running=True;transport_epoch='initial'
    async def produce():
        while running:
            for source in sources:
                if not source.stopped:
                    pixels=np.zeros((48,64,3),dtype=np.uint8);pixels[:,:,1]=180
                    frame=av.VideoFrame.from_ndarray(pixels,format='rgb24')
                    frame.pts=12345
                    frames.append(frame)
                    source.observer('camera.front',{'frame':frame,'timestamp_unix_ms':int(time.time()*1000),
                        'stream_epoch':transport_epoch,'width':64,'height':48,
                        'clock_id':'platform.receipt','timestamp_source':'receive_wallclock'})
            await asyncio.sleep(.04)
    producer=asyncio.create_task(produce())
    async def viewer():
        pc=RTCPeerConnection(RTCConfiguration(iceServers=[]));clients.append(pc)
        track_ready=asyncio.get_running_loop().create_future()
        @pc.on('track')
        def track(track): track_ready.set_result(track)
        pc.addTransceiver('video',direction='recvonly')
        await pc.setLocalDescription(await pc.createOffer())
        token,sdp=await relay.offer('robot',target,pc.localDescription.sdp)
        await pc.setRemoteDescription(RTCSessionDescription(sdp,'answer'))
        track=await track_ready
        frame=await asyncio.wait_for(track.recv(),5)
        assert frame.to_ndarray(format='rgb24')[:,:,1].mean()>160
        return token,track
    try:
        (first,_),(second,track)=await asyncio.gather(viewer(),viewer())
        model=await asyncio.to_thread(service.rgb,'robot')
        assert model['rgb_arrays']['camera_front'][:,:,1].mean()==180
        assert len(sources)==1 and service.stats['upstream_reads']==0
        assert all(frame.pts==12345 for frame in frames)
        with pytest.raises(ObservationError,match='media_capacity'):
            await relay.offer('robot',target,'unused')
        assert await relay.delete(first)
        assert not await relay.delete(first)
        assert not sources[0].stopped
        await asyncio.wait_for(track.recv(),3)
        # Repeated browser reconnects borrow the same source. A continuous
        # recording consumer and the other viewer must keep receiving data.
        previous_recorded=None
        for reconnect in range(3):
            # Recovery of the upstream peer must not kill the surviving
            # browser's existing SDP session or its recording cursor.
            transport_epoch=f'recovered-upstream-{reconnect}'
            token,new_track=await viewer()
            await asyncio.wait_for(new_track.recv(),3)
            await asyncio.wait_for(track.recv(),3)
            model=await asyncio.to_thread(service.rgb,'robot')
            expected=model['metadata']['camera_front']['frame_id']
            captured=set()
            deadline=time.monotonic()+2
            while expected not in captured and time.monotonic()<deadline:
                item=await asyncio.to_thread(recorder.take,.05)
                if item is not None: captured.add(item['frame_id'])
            assert expected in captured
            assert expected!=previous_recorded
            previous_recorded=expected
            if reconnect == 1:
                # Closing the remote peer bypasses the WHEP DELETE route.
                await clients[-1].close()
                deadline=time.monotonic()+3
                while token in relay.sessions and time.monotonic()<deadline:
                    await asyncio.sleep(.01)
                assert token not in relay.sessions
            else:
                assert await relay.delete(token)
            assert len(sources)==1 and not sources[0].stopped
            assert len(relay.sessions)==1
        await relay.delete(second)
        assert not relay.sessions
    finally:
        running=False
        await producer
        await relay.close()
        recorder.stop()
        await asyncio.gather(*(pc.close() for pc in clients))
        await asyncio.to_thread(service.close)


@pytest.mark.asyncio
async def test_invalid_offer_and_unauthorized_device_release_session_capacity():
    service=Service(allowed=lambda:[])
    relay=Relay(service,max_sessions=1)
    try:
        with pytest.raises(ObservationError,match='unregistered_device'):
            await relay.offer('unknown',pb.TargetRef(), 'v=0\r\n')
        assert not relay.sessions
        with pytest.raises(ValueError,match='size'):
            await relay.offer('unknown',pb.TargetRef(),'x'*65537)
        assert not relay.sessions
    finally:
        await relay.close()
        service.close()


@pytest.mark.asyncio
async def test_unconnected_offer_expires_and_shutdown_does_not_resurrect_session():
    from observations.store import Store,SourceKey
    key=SourceKey('robot','front','rgb')
    store=Store();store.begin(key)
    service=SimpleNamespace(ensure=lambda *args:key,store=store)
    relay=Relay(service,connect_timeout=.05)
    pc=RTCPeerConnection(RTCConfiguration(iceServers=[]))
    try:
        pc.addTransceiver('video',direction='recvonly')
        await pc.setLocalDescription(await pc.createOffer())
        token,_=await relay.offer('robot',pb.TargetRef(),pc.localDescription.sdp)
        assert token in relay.sessions
        deadline=time.monotonic()+2
        while relay.sessions and time.monotonic()<deadline: await asyncio.sleep(.01)
        assert not relay.sessions
        await relay.close()
        with pytest.raises(ObservationError,match='closed'):
            await relay.offer('robot',pb.TargetRef(),pc.localDescription.sdp)
    finally:
        await relay.close()
        await pc.close()
        store.close()


@pytest.mark.asyncio
async def test_stale_source_timestamp_stops_preview_without_replaying_frame():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    from aiortc.mediastreams import MediaStreamError
    store=Store();key=SourceKey('robot','front','rgb');epoch=store.begin(key)
    store.publish(key,epoch,object(),timestamp_ns=time.time_ns()-10_000_000_000,size=1)
    service=SimpleNamespace(store=store,touch=lambda *args:None)
    track=SharedTrack(service,key,stale_timeout=.05)
    try:
        with pytest.raises(MediaStreamError): await asyncio.wait_for(track.recv(),1)
        assert track.readyState=='ended'
        assert store.status()[0]['samples']==1
    finally: store.close()


@pytest.mark.asyncio
async def test_shared_track_accepts_fresh_receipt_with_source_clock_timestamp():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key)
    # A device clock can be boot/monotonic-relative; it must not be compared
    # with wall time. Receipt freshness is the store's received_mono deadline.
    source_stamp=time.monotonic_ns()
    store.publish(key,epoch,object(),timestamp_ns=source_stamp,
                  clock_id='device.clock',timestamp_source='header',size=1)
    calls=[]
    def rgb(sample):
        calls.append(sample.identity)
        return np.zeros((4,6,3),dtype=np.uint8)
    service=SimpleNamespace(store=store,touch=lambda *args:None,sample_rgb=rgb,
        ensure=lambda *args: (_ for _ in ()).throw(AssertionError('new upstream')))
    first=SharedTrack(service,key);second=SharedTrack(service,key)
    try:
        a=await asyncio.wait_for(first.recv(),1)
        b=await asyncio.wait_for(second.recv(),1)
        assert (a.width,a.height,b.width,b.height)==(6,4,6,4)
        assert calls==['{}:1'.format(epoch)]*2
        assert store.status()[0]['samples']==1
    finally: store.close()


@pytest.mark.asyncio
async def test_shared_track_fails_closed_on_stale_receipt_before_reconnecting():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    from aiortc.mediastreams import MediaStreamError
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key)
    store.publish(key,epoch,object(),timestamp_ns=time.time_ns()-2_000_000_000,
                  clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
    service=SimpleNamespace(store=store,touch=lambda *args:None,
        sample_rgb=lambda _: (_ for _ in ()).throw(AssertionError('stale frame encoded')))
    track=SharedTrack(service,key,stale_timeout=30)
    try:
        # This must end promptly even though the generic no-frame tolerance is
        # much longer: an invalid receipt timestamp is not retried indefinitely.
        with pytest.raises(MediaStreamError): await asyncio.wait_for(track.recv(),.5)
        assert track.readyState=='ended'
        assert store.status()[0]['samples']==1
    finally: store.close()


@pytest.mark.asyncio
async def test_shared_track_fails_closed_when_source_generation_is_replaced():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    from aiortc.mediastreams import MediaStreamError
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key)
    now=time.time_ns()
    store.publish(key,epoch,object(),timestamp_ns=now,
                  clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
    service=SimpleNamespace(store=store,touch=lambda *args:None,
        sample_rgb=lambda _: np.zeros((2,2,3),dtype=np.uint8))
    track=SharedTrack(service,key)
    try:
        await asyncio.wait_for(track.recv(),1)
        replacement=store.begin(key)
        store.publish(key,replacement,object(),timestamp_ns=time.time_ns(),
                      clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
        # A viewer negotiated against the old generation must renegotiate; the
        # relay must not silently bridge the replacement or start another source.
        with pytest.raises(MediaStreamError): await asyncio.wait_for(track.recv(),1)
        assert track.readyState=='ended'
        assert store.status()[0]['epoch']==replacement
    finally: store.close()


@pytest.mark.asyncio
async def test_shared_track_rejects_source_clock_replay_without_new_upstream():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    from aiortc.mediastreams import MediaStreamError
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key)
    service=SimpleNamespace(store=store,touch=lambda *args:None,
        sample_rgb=lambda _: np.zeros((2,2,3),dtype=np.uint8),
        ensure=lambda *args: (_ for _ in ()).throw(AssertionError('new upstream')))
    track=SharedTrack(service,key)
    try:
        stamp=time.monotonic_ns()
        store.publish(key,epoch,object(),timestamp_ns=stamp,
                      clock_id='device.clock',timestamp_source='header',size=1)
        await asyncio.wait_for(track.recv(),1)
        store.publish(key,epoch,object(),timestamp_ns=stamp-1,
                      clock_id='device.clock',timestamp_source='header',size=1)
        with pytest.raises(MediaStreamError): await asyncio.wait_for(track.recv(),1)
        assert track.readyState=='ended'
    finally: store.close()


@pytest.mark.asyncio
async def test_decode_failure_ends_only_affected_viewer():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    from aiortc.mediastreams import MediaStreamError
    store=Store();key=SourceKey('robot','front','rgb');epoch=store.begin(key)
    store.publish(key,epoch,object(),timestamp_ns=time.time_ns(),size=1)
    def fail(_): raise ValueError('corrupt pixels')
    service=SimpleNamespace(store=store,touch=lambda *args:None,decoded_frame=fail)
    track=SharedTrack(service,key)
    try:
        with pytest.raises(MediaStreamError): await asyncio.wait_for(track.recv(),1)
        assert track.readyState=='ended'
        # The sender must not close or invalidate the source used by others.
        assert not store.closed and store.status()[0]['epoch']==epoch
    finally: store.close()


@pytest.mark.asyncio
async def test_source_removal_ends_waiting_viewer():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    from aiortc.mediastreams import MediaStreamError
    store=Store();key=SourceKey('robot','front','rgb');store.begin(key)
    service=SimpleNamespace(store=store,touch=lambda *args:None)
    track=SharedTrack(service,key)
    task=asyncio.create_task(track.recv())
    await asyncio.sleep(.01)
    store.remove_source(key)
    try:
        with pytest.raises(MediaStreamError): await asyncio.wait_for(task,1)
        assert track.readyState=='ended'
    finally: store.close()


@pytest.mark.asyncio
async def test_cache_eviction_keeps_fresh_immutable_conversion_without_closing_viewer():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key)
    def publish():
        return store.publish(key,epoch,object(),timestamp_ns=time.time_ns(),clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
    initial=publish();seen=[]
    def rgb(sample):
        seen.append(sample.identity)
        if len(seen)==1:
            with store.condition:
                store.sources[key].samples.clear()
            publish()
        return np.zeros((2,2,3),dtype=np.uint8)
    track=SharedTrack(SimpleNamespace(store=store,touch=lambda *a:None,sample_rgb=rgb),key)
    try:
        frame=await asyncio.wait_for(track.recv(),1)
        assert track.readyState=='live' and frame.width==2 and len(seen)==1
        assert track.cursor==initial.identity and store.status()[0]['epoch']==epoch
    finally:track.stop();store.close()


@pytest.mark.asyncio
async def test_established_preview_skips_expired_receipt_then_resumes_same_track():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key);seen=[]
    def publish(age=0):
        return store.publish(key,epoch,object(),timestamp_ns=time.time_ns()-int(age*1e9),clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
    track=SharedTrack(SimpleNamespace(store=store,touch=lambda *a:None,sample_rgb=lambda sample:seen.append(sample.identity) or np.zeros((2,2,3),dtype=np.uint8)),key)
    try:
        publish();await asyncio.wait_for(track.recv(),1)
        stale=publish(2)
        waiting=asyncio.create_task(track.recv());await asyncio.sleep(.02)
        assert track.readyState=='live' and stale.identity not in seen
        fresh=publish();await asyncio.wait_for(waiting,1)
        assert track.readyState=='live' and seen[-1]==fresh.identity
    finally:track.stop();store.close()


@pytest.mark.asyncio
async def test_slow_conversion_does_not_deliver_pixels_past_freshness_budget():
    from observations.store import Store,SourceKey
    from observations.relay import SharedTrack
    store=Store();key=SourceKey('platform','front','rgb');epoch=store.begin(key);calls=[]
    def publish():return store.publish(key,epoch,object(),timestamp_ns=time.time_ns(),clock_id='platform.receipt',timestamp_source='receive_wallclock',size=1)
    first=publish()
    def rgb(sample):
        calls.append(sample.identity)
        if len(calls)==1:
            time.sleep(.52);publish()
        return np.zeros((2,2,3),dtype=np.uint8)
    track=SharedTrack(SimpleNamespace(store=store,touch=lambda *a:None,sample_rgb=rgb),key)
    try:
        frame=await asyncio.wait_for(track.recv(),2)
        assert frame.width==2 and len(calls)==2 and track.cursor!=first.identity
        assert track.readyState=='live'
    finally:track.stop();store.close()
