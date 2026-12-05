"""Hardware-free integration: real MediaMTX + FFmpeg + HTTPS WHEP + restart."""
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'adapter'), str(ROOT/'deploy'), str(ROOT)]
from xr_system0.runtime import AdapterRuntime
from xr_system0.media import stop_process


def wait_for(predicate, timeout=15):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if predicate(): return
        time.sleep(.1)
    raise AssertionError('timed out')


def main():
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(SYSTEM0_PUBLIC_HOST='127.0.0.1', SYSTEM0_DATA_DIR=directory)
        runtime=AdapterRuntime({'id':'media-smoke','cameras':[{'id':'camera_front','stream_path':'custom/roof'}]}, {'media':{'sources':{}}})
        media=runtime.media
        publisher=None
        try:
            wait_for(lambda: media.status()['process_running'] and media.status()['error'] is None)
            def publish():
                return subprocess.Popen(['ffmpeg','-nostdin','-hide_banner','-loglevel','error',
                    '-re','-f','lavfi','-i','testsrc2=size=160x120:rate=10','-c:v','libx264','-threads','1',
                    '-preset','ultrafast','-tune','zerolatency','-pix_fmt','yuv420p','-g','10',
                    '-f','rtsp','-rtsp_transport','tcp','rtsp://127.0.0.1:5010/custom/roof'],start_new_session=True)
            publisher=publish()
            wait_for(lambda: media.status()['ready'])
            first=media.status()['paths'][0]['bytes_received']
            wait_for(lambda: media.status()['paths'][0]['bytes_received']>first)
            offer='\r\n'.join([
                'v=0','o=- 1 1 IN IP4 127.0.0.1','s=-','t=0 0','a=group:BUNDLE 0',
                'm=video 9 UDP/TLS/RTP/SAVPF 96','c=IN IP4 0.0.0.0','a=mid:0','a=recvonly',
                'a=rtcp-mux','a=ice-ufrag:test1234','a=ice-pwd:012345678901234567890123',
                'a=fingerprint:sha-256 '+':'.join(['00']*32),'a=setup:actpass',
                'a=rtpmap:96 H264/90000','a=fmtp:96 packetization-mode=1;profile-level-id=42e01f;level-asymmetry-allowed=1',''])
            url=runtime.manifest['media']['stream_base']+'/custom/roof/whep'
            request=urllib.request.Request(url,data=offer.encode(),headers={'Content-Type':'application/sdp'})
            with urllib.request.urlopen(request,context=ssl._create_unverified_context(),timeout=10) as response:
                answer=response.read().decode()
                assert response.status==201 and 'H264/90000' in answer
            print('real HTTPS WHEP SDP and advancing encoded video OK')
            original=media.process
            original.kill()
            wait_for(lambda: media.process is not None and media.process is not original)
            stop_process(publisher); publisher=publish()
            wait_for(lambda: media.status()['ready'])
            assert media.restarts>=1
            print('media crash/restart and stream recovery OK')
        finally:
            stop_process(publisher)
            process=media.process
            runtime.close()
            assert not media.thread.is_alive()
            assert process is None or process.poll() is not None
            print('adapter shutdown reaps media process OK')


if __name__=='__main__': main()
