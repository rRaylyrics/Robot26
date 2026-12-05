import asyncio
import threading
import time
from http.client import HTTPConnection
import urllib.request
import urllib.error
from urllib.parse import quote,urljoin
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

import pytest
import av
from aiortc import RTCConfiguration,RTCPeerConnection,RTCSessionDescription
import server
from client.http_api import create_server
from client.http_api import create_server
from cpu_accounting import snapshot
from observations.media_http import Endpoint
from test_observation_rgb import camera


def test_relay_initialization_error_reaches_caller_without_leaking_thread(camera, monkeypatch):
    import observations.relay
    def fail(service):
        raise ValueError('invalid media configuration')
    monkeypatch.setattr(observations.relay, 'Relay', fail)
    endpoint=Endpoint(camera[0], lambda _: 'test')
    with pytest.raises(RuntimeError, match='initialization failed') as error:
        endpoint.start()
    assert isinstance(error.value.__cause__, ValueError)
    assert not endpoint.thread.is_alive()
    assert endpoint.loop.is_closed()
    endpoint.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('proxied',[False,True])
async def test_real_http_offer_and_delete_use_shared_relay(camera,proxied):
    service,pixels,receivers=camera
    before_cpu = snapshot()
    endpoint=Endpoint(service,lambda device:'test' if device=='registered' else None).start()
    httpd=create_server('127.0.0.1',0)
    httpd.media_relay=endpoint
    thread=threading.Thread(target=httpd.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{httpd.server_port}'
    proxy=None;forwarded=[]
    if proxied:
        class Proxy(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def forward(self):
                forwarded.append((self.command,self.path))
                body=self.rfile.read(int(self.headers.get('Content-Length',0)))
                connection=HTTPConnection('127.0.0.1',httpd.server_port,timeout=5)
                try:
                    connection.request(self.command,self.path,body,
                        {'Content-Type':self.headers.get('Content-Type','application/sdp')})
                    response=connection.getresponse();data=response.read()
                    self.send_response(response.status)
                    for key in ('Content-Type','Location','Access-Control-Allow-Origin',
                                'Access-Control-Expose-Headers','Access-Control-Allow-Methods',
                                'Access-Control-Allow-Headers'):
                        if response.getheader(key):self.send_header(key,response.getheader(key))
                    self.send_header('Content-Length',str(len(data)))
                    self.end_headers();self.wfile.write(data)
                finally:connection.close()
            do_POST=do_DELETE=do_OPTIONS=forward
        proxy=ThreadingHTTPServer(('127.0.0.1',0),Proxy)
        proxy_thread=threading.Thread(target=proxy.serve_forever,daemon=True);proxy_thread.start()
        base=f'http://127.0.0.1:{proxy.server_port}'
    pc=RTCPeerConnection(RTCConfiguration(iceServers=[]))
    track_ready=asyncio.get_running_loop().create_future()
    @pc.on('track')
    def on_track(track):track_ready.set_result(track)
    async def produce():
        while True:
            for source in receivers:
                if not source.stopped:
                    source.observer('camera.front',{'frame':av.VideoFrame.from_ndarray(pixels,format='rgb24'),
                        'timestamp_unix_ms':int(time.time()*1000),'clock_id':'platform.receipt',
                        'timestamp_source':'receive_wallclock'})
            await asyncio.sleep(.03)
    producer=asyncio.create_task(produce())
    def request(path,method='POST',data=b'',content_type='application/sdp'):
        req=urllib.request.Request(base+path,data=data if method=='POST' else None,
            method=method,headers={'Content-Type':content_type})
        try:
            with urllib.request.urlopen(req,timeout=5) as response:
                return response.status,dict(response.headers),response.read()
        except urllib.error.HTTPError as exc:
            return exc.code,dict(exc.headers),exc.read()
    try:
        code,cors,_=await asyncio.to_thread(request,'/media/whep/registered/camera_front',method='OPTIONS')
        assert code==204 and cors['Access-Control-Allow-Origin']=='*'
        assert 'DELETE' in cors['Access-Control-Allow-Methods']
        assert 'Content-Type' in cors['Access-Control-Allow-Headers']
        pc.addTransceiver('video',direction='recvonly')
        await pc.setLocalDescription(await pc.createOffer())
        offer=pc.localDescription.sdp.encode()
        code,headers,answer=await asyncio.to_thread(request,'/media/whep/registered/camera_front',data=offer)
        assert code==201
        assert headers['Content-Type']=='application/sdp'
        assert headers['Location'].startswith('/media/sessions/')
        assert headers['Access-Control-Allow-Origin']=='*'
        assert 'Location' in headers['Access-Control-Expose-Headers']
        await pc.setRemoteDescription(RTCSessionDescription(answer.decode(),'answer'))
        track=await asyncio.wait_for(track_ready,3)
        frame=await asyncio.wait_for(track.recv(),5)
        assert (frame.width,frame.height)==(pixels.shape[1],pixels.shape[0])
        assert len(receivers)==1
        after_cpu = snapshot()
        assert after_cpu["preview_convert"] > before_cpu.get("preview_convert", 0)
        assert after_cpu["preview_encode"] > before_cpu.get("preview_encode", 0)
        code,_,body=await asyncio.to_thread(request,headers['Location'],method='DELETE')
        assert code==204 and body==b''
        assert not endpoint.relay.sessions
        assert not receivers[0].stopped
        assert (await asyncio.to_thread(request,'/media/whep/unknown/camera_front',data=offer))[0]==404
        assert (await asyncio.to_thread(request,'/media/whep/registered/missing',data=offer))[0]==404
        assert (await asyncio.to_thread(request,'/media/whep/registered/camera_front',data=b'x'*65537))[0]==413
        assert (await asyncio.to_thread(request,'/media/whep/registered/camera_front',data=offer,
                                       content_type='application/json'))[0]==415
        assert not endpoint.relay.sessions
        if proxied:
            assert ('POST','/media/whep/registered/camera_front') in forwarded
            assert ('DELETE',headers['Location']) in forwarded
    finally:
        producer.cancel()
        await asyncio.gather(producer,return_exceptions=True)
        await pc.close()
        if proxy is not None:
            await asyncio.to_thread(proxy.shutdown)
            proxy.server_close();proxy_thread.join(2)
        await asyncio.to_thread(httpd.shutdown)
        httpd.server_close();thread.join(2)
        await asyncio.to_thread(endpoint.close)
        assert not endpoint.thread.is_alive()
    assert snapshot()["media_transport"] > before_cpu.get("media_transport", 0)


def test_original_mjpeg_route_reads_shared_pool_and_advertises_platform_relative_whep(camera,monkeypatch):
    import io
    from PIL import Image
    service,image,receivers=camera
    monkeypatch.delenv('CEREBELLUM_MEDIA_PUBLIC_ORIGIN',raising=False)
    selection=['registered',1]
    endpoint=Endpoint(service,lambda _: 'test',lambda:tuple(selection)).start()
    httpd=create_server("127.0.0.1", 0)
    httpd.media_relay=endpoint
    thread=threading.Thread(target=httpd.serve_forever,daemon=True);thread.start()
    try:
        assert endpoint.urls('registered','camera_front')=={
            'whep_url':'/media/whep/registered/camera_front','mjpeg_url':''}
        with urllib.request.urlopen(f'http://127.0.0.1:{httpd.server_port}/media/mjpeg/camera_front',timeout=5) as response:
            assert response.headers['Content-Type'].startswith('multipart/x-mixed-replace')
            assert response.readline()==b'--frame\r\n'
            assert response.readline()==b'Content-Type: image/jpeg\r\n'
            size=int(response.readline().split(b':')[1])
            assert response.readline()==b'\r\n'
            decoded=Image.open(io.BytesIO(response.read(size)))
            assert decoded.size==(image.shape[1],image.shape[0])
            selection[1]+=1
        assert len(receivers)==1 and service.stats['upstream_reads']==0
        assert not receivers[0].stopped
    finally:
        httpd.shutdown();httpd.server_close();thread.join(2)
        endpoint.close()


def test_default_whep_url_is_same_origin_encoded_and_resolves_relative_location(camera,monkeypatch):
    service,_,_=camera
    monkeypatch.delenv('CEREBELLUM_MEDIA_PUBLIC_ORIGIN',raising=False)
    endpoint=Endpoint(service,lambda _: 'test')
    device,camera='dev ice/one','cam?#二'
    whep=endpoint.urls(device,camera)['whep_url']
    assert whep=='/media/whep/'+quote(device,safe='')+'/'+quote(camera,safe='')
    assert whep.startswith('/media/whep/') and not whep.startswith('http')
    # Signaling is relative to the platform page; the browser/proxy supplies
    # the authority. A relative Location must resolve against that signal path,
    # not be interpreted as a new host.
    request=urljoin('http://platform.example:5006/console/',whep)
    location='/media/sessions/'+'a'*32
    assert request=='http://platform.example:5006'+whep
    assert urljoin(request,location)=='http://platform.example:5006'+location


def test_camera_streams_default_to_platform_relative_whep(camera,monkeypatch):
    service,_,_=camera
    monkeypatch.delenv('CEREBELLUM_MEDIA_PUBLIC_ORIGIN',raising=False)
    endpoint=Endpoint(service,lambda _: 'test')
    monkeypatch.setattr(server,'_media_relay',endpoint)
    from domains.system0 import _system0_camera_streams
    cameras=_system0_camera_streams()
    assert cameras
    for camera in cameras:
        assert camera['whep_url'].startswith('/media/whep/')
        assert camera['whep_url'].endswith('/'+quote(camera['id'],safe=''))
        assert camera['mjpeg_url']==''
        assert not camera['whep_url'].startswith('http')


def test_public_media_origin_and_legacy_snapshot_metadata(camera,monkeypatch):
    service,_,_=camera
    monkeypatch.setenv('CEREBELLUM_MEDIA_PUBLIC_ORIGIN','https://workbench.example:8443')
    endpoint=Endpoint(service,lambda _: 'test')
    monkeypatch.setattr(server,'_media_relay',endpoint)
    from domains.system0 import _system0_camera_streams
    cameras=_system0_camera_streams()
    assert cameras
    for camera in cameras:
        assert camera['whep_url'].startswith('https://workbench.example:8443/media/whep/')
        assert camera['mjpeg_url'] == ''  # fallback uses one multiplexed preview stream
    monkeypatch.setenv('CEREBELLUM_MEDIA_PUBLIC_ORIGIN','http://127.0.0.1:5006')
    with pytest.raises(ValueError,match='non-loopback'):
        Endpoint(service,lambda _: 'test')


def test_native_advertised_whep_uses_shared_platform_delivery_without_polling_describe(camera,monkeypatch):
    from types import SimpleNamespace
    from domains import system0
    import rap_discovery
    service,_,_=camera
    endpoint=Endpoint(service,lambda _: 'test')
    profile={'descriptor':{'rpc_service':'rap.v3.RAP','cameras':[{
        'id':'camera_front','role':'head','whep_url':'http://device/live/whep'}]}}
    source=SimpleNamespace(machine_id='native',motion_addr='device:1',media_stream_base='',profile_copy=lambda:profile)
    monkeypatch.setattr(system0,'read_source',lambda *a,**k:source)
    monkeypatch.setattr(server,'_media_relay',endpoint)
    monkeypatch.setattr(rap_discovery,'describe',lambda *a,**k:pytest.fail('ordinary camera poll issued Describe'))
    streams=system0._system0_camera_streams()
    assert streams[0]['whep_url']=='/media/whep/native/camera_front'
    assert profile['descriptor']['cameras'][0]['whep_url']=='http://device/live/whep'
