"""Real local WHEP SDP/ICE/video exchange, without camera hardware."""
import asyncio
from types import SimpleNamespace

import numpy as np
import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cpu_accounting import snapshot
from observations.service import Service


@pytest.mark.asyncio
async def test_real_whep_decodes_once_for_multiple_model_consumers():
    before_cpu = snapshot()
    av=pytest.importorskip('av')
    aiortc=pytest.importorskip('aiortc')
    from aiohttp import web
    peers=[]
    class Video(aiortc.VideoStreamTrack):
        async def recv(self):
            pts,time_base=await self.next_timestamp()
            pixels=np.zeros((48,64,3),dtype=np.uint8);pixels[:,:,1]=180
            frame=av.VideoFrame.from_ndarray(pixels,format='rgb24')
            frame.pts=pts;frame.time_base=time_base
            return frame
    async def offer(request):
        pc=aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]));peers.append(pc)
        await pc.setRemoteDescription(aiortc.RTCSessionDescription(await request.text(),'offer'))
        pc.addTrack(Video())
        await pc.setLocalDescription(await pc.createAnswer())
        return web.Response(status=201,text=pc.localDescription.sdp,content_type='application/sdp')
    app=web.Application();app.router.add_post('/whep',offer)
    runner=web.AppRunner(app);await runner.setup()
    site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    port=site._server.sockets[0].getsockname()[1]
    description=pb.Description(protocol_version='2',capabilities=[pb.CapabilityInstance(
        instance_id='camera.front',capability='rgb',definition=pb.CapabilityDefinition(kind='observation'))])
    device=SimpleNamespace(describe=lambda timeout:description,channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['camera'],device_factory=lambda _:device)
    service._media_url=lambda *args:f'http://127.0.0.1:{port}/whep'
    try:
        results=await asyncio.wait_for(asyncio.gather(*[
            asyncio.to_thread(service.rgb,'camera',timeout=8) for _ in range(4)]),10)
        assert len(peers)==1
        assert service.stats['upstream_reads']==0
        assert service.stats['fallbacks']==0
        for result in results:
            pixels=result['rgb_arrays']['camera_front']
            assert pixels.shape==(48,64,3)
            assert pixels[:,:,1].mean()>160
            assert result['metadata']['camera_front']['clock_id']=='platform.receipt'
        # Simulate a failed upstream WebRTC peer. Decoded frames from the new
        # transport must resume the existing camera source, with new identity.
        from observations.store import SourceKey
        key=SourceKey('camera','camera.front','rgb')
        before=service.store.snapshot([key],max_age_s=.5,timeout_s=0)[0]
        await peers[0].close()
        async def recovered():
            while True:
                sample=service.store.snapshot([key],max_age_s=5,timeout_s=0)[0]
                if sample.payload['stream_epoch'] != before.payload['stream_epoch']:
                    return sample
                await asyncio.sleep(.025)
        after=await asyncio.wait_for(recovered(),5)
        assert len(peers)==2
        assert after.epoch==before.epoch
        assert after.identity!=before.identity
        assert service.stats['fallbacks']==0
    finally:
        await asyncio.to_thread(service.close)
        await asyncio.gather(*(pc.close() for pc in peers))
        await runner.cleanup()
    after_cpu = snapshot()
    assert after_cpu["camera_decode"] > before_cpu.get("camera_decode", 0)
    assert after_cpu["media_transport"] > before_cpu.get("media_transport", 0)


@pytest.mark.asyncio
async def test_retire_cancels_whep_even_when_sdp_server_never_answers():
    import time
    from aiohttp import web
    entered=asyncio.Event()
    async def hang(request):
        entered.set()
        await asyncio.Event().wait()
    app=web.Application();app.router.add_post('/whep',hang)
    runner=web.AppRunner(app,shutdown_timeout=.1);await runner.setup()
    site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    port=site._server.sockets[0].getsockname()[1]
    target=pb.TargetRef(instance_id='camera.front',capability='rgb')
    description=pb.Description(protocol_version='2',capabilities=[pb.CapabilityInstance(
        instance_id=target.instance_id,capability=target.capability,
        definition=pb.CapabilityDefinition(kind='observation'))])
    device=SimpleNamespace(describe=lambda timeout:description,channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['camera'],device_factory=lambda _:device)
    service._media_url=lambda *args:f'http://127.0.0.1:{port}/whep'
    try:
        service.ensure('camera',target)
        await asyncio.wait_for(entered.wait(),3)
        media=list(service.media.values())[0]
        workers=list(service.workers.values())
        began=time.monotonic()
        await asyncio.to_thread(service.retire,'camera')
        assert time.monotonic()-began<2
        assert not media.thread.is_alive()
        assert all(not worker.is_alive() for worker in workers)
        assert service.store.status()==[]
    finally:
        await asyncio.to_thread(service.close)
        await runner.cleanup()


def test_receive_buffer_tuning_is_scoped_and_bounded():
    import socket
    from observations.whep import _receive_buffers
    calls=[]
    class Socket:
        def fileno(self):return 7
        def setsockopt(self,level,key,value):
            assert (level,key)==(socket.SOL_SOCKET,socket.SO_RCVBUF)
            calls.append(value)
            if value>1024*1024:raise OSError('kernel cap')
        def getsockopt(self,*args):return 1024*1024
    sock=Socket();protocol=SimpleNamespace(transport=SimpleNamespace(get_extra_info=lambda key:sock))
    receiver=SimpleNamespace(transport=SimpleNamespace(transport=SimpleNamespace(iceGatherer=SimpleNamespace(_connection=SimpleNamespace(_protocols=[protocol,protocol])))))
    assert _receive_buffers(SimpleNamespace(getReceivers=lambda:[receiver]))==[1024*1024]
    assert calls==[4*1024*1024,1024*1024]
    assert _receive_buffers(SimpleNamespace())==[]
