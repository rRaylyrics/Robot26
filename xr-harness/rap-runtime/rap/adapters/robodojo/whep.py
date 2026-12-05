"""Optional WHEP preview. CPU encoders read the capture ring, never Isaac.

One encoder per camera is shared by all viewers through MediaMTX. Slow encoders
skip captures; bounded pipe writes and stale-frame shutdown prevent a backlog.
"""
import argparse
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from .constants import CAMERAS
from .frames import Frames
from .preview import stream_descriptions as mjpeg_descriptions
from .transport import receive, send

MAX_PREVIEW_HZ = 30


def stream_descriptions(url):
    mjpeg_descriptions(url)  # same public HTTP URL rules
    return {camera: dict(url=f"{url.rstrip('/')}/{camera}/whep", transport="whep",
                         encoding="h264", media_type="application/sdp", instance_id=camera,
                         max_rate_hz=MAX_PREVIEW_HZ) for camera in CAMERAS}


def stop(process):
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    if process.stdin:
        process.stdin.close()


def write_frame(process, data, timeout=.5):
    """Finish one raw frame or restart the encoder; never queue partial frames."""
    fd, data = process.stdin.fileno(), memoryview(data)
    deadline = time.monotonic() + timeout
    while data:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
            raise TimeoutError("preview encoder stopped consuming frames")
        try:
            data = data[os.write(fd, data):]
        except BlockingIOError:
            pass


def publish(fd, camera, rtsp):
    frames, encoder = Frames(fd), None
    last_sent, last_stamp = None, 0
    try:
        while True:
            began = time.monotonic()
            try:
                sequence = frames.latest()
                if (sequence == last_sent and encoder is not None and encoder.poll() is None
                        and time.time_ns() - last_stamp <= 2_000_000_000):
                    time.sleep(1 / MAX_PREVIEW_HZ)
                    continue
                stamp, (pixels, height, width) = frames.read(sequence, camera=camera)
                if time.time_ns() - stamp > 2_000_000_000:
                    raise RuntimeError("preview capture unavailable")
                if encoder is None or encoder.poll() is not None:
                    stop(encoder)
                    encoder = subprocess.Popen([
                        'ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'rawvideo',
                        '-pixel_format', 'rgb24', '-video_size', f'{width}x{height}',
                        '-framerate', str(MAX_PREVIEW_HZ), '-use_wallclock_as_timestamps', '1', '-i', 'pipe:0', '-an',
                        '-c:v', 'libx264', '-threads', '1', '-preset', 'ultrafast',
                        '-tune', 'zerolatency', '-pix_fmt', 'yuv420p', '-profile:v', 'baseline',
                        '-bf', '0', '-g', str(MAX_PREVIEW_HZ), '-force_key_frames', 'expr:gte(t,n_forced*1)',
                        '-x264-params', 'repeat-headers=1', '-crf', '23', '-vsync', 'vfr',
                        '-f', 'rtsp', '-rtsp_transport', 'tcp', rtsp], stdin=subprocess.PIPE,
                        bufsize=0)
                    os.set_blocking(encoder.stdin.fileno(), False)
                write_frame(encoder, pixels)
                last_sent, last_stamp = sequence, stamp
            except (RuntimeError, LookupError, OSError, TimeoutError) as exc:
                stop(encoder)
                encoder = None
                print(f'{camera}: {exc}', file=sys.stderr, flush=True)
                time.sleep(.5)
            time.sleep(max(0, 1 / MAX_PREVIEW_HZ - (time.monotonic() - began)))
    finally:
        stop(encoder)
        frames.close()


class Preview:
    def __init__(self, fd, bind, url, udp_port, directory):
        self.processes = []
        stream_descriptions(url)
        if not 1 <= udp_port <= 65535:
            raise ValueError('invalid WHEP UDP port')
        if not shutil.which('mediamtx') or not shutil.which('ffmpeg'):
            raise RuntimeError('WHEP requires mediamtx and ffmpeg')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            rtsp_port = listener.getsockname()[1]
        config = dict(logLevel='warn', rtspAddress=f'127.0.0.1:{rtsp_port}', rtspTransports=['tcp'],
                      rtmp=False, hls=False, srt=False, moq=False, webrtcAddress=bind,
                      webrtcAllowOrigins=['*'], webrtcLocalUDPAddress=f':{udp_port}',
                      webrtcIPsFromInterfaces=False, webrtcAdditionalHosts=[urlsplit(url).hostname],
                      paths={camera: {'source': 'publisher'} for camera in CAMERAS})
        path = Path(directory) / 'mediamtx.json'
        path.write_text(json.dumps(config))  # JSON is YAML; no YAML runtime dependency.
        try:
            server = subprocess.Popen(['mediamtx', str(path)])
            self.processes.append(server)
            deadline = time.monotonic() + 10
            while True:
                if server.poll() is not None:
                    raise RuntimeError('MediaMTX exited during startup')
                try:
                    with socket.create_connection(('127.0.0.1', rtsp_port), timeout=.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('MediaMTX startup timed out')
                    time.sleep(.05)
            for camera in CAMERAS:
                self.processes.append(subprocess.Popen([
                    sys.executable, '-m', 'rap.adapters.robodojo.whep', '--frames-fd', str(fd),
                    '--camera', camera, '--rtsp', f'rtsp://127.0.0.1:{rtsp_port}/{camera}'], pass_fds=(fd,)))
        except BaseException:
            self.close()
            raise

    def close(self):
        # Publishers stop first; their finally blocks close the encoder pipes.
        for process in reversed(self.processes):
            stop(process)
        self.processes.clear()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frames-fd', type=int, required=True)
    parser.add_argument('--camera', choices=CAMERAS)
    parser.add_argument('--rtsp')
    parser.add_argument('--fd', type=int)
    parser.add_argument('--bind')
    parser.add_argument('--url')
    parser.add_argument('--udp-port', type=int, default=8189)
    args = parser.parse_args()
    import signal
    def terminate(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    if args.camera:
        publish(args.frames_fd, args.camera, args.rtsp)
        return
    sock = socket.socket(fileno=args.fd)
    with tempfile.TemporaryDirectory(prefix='rap-whep-') as directory:
        preview = Preview(args.frames_fd, args.bind, args.url, args.udp_port, directory)
        try:
            send(sock, {'ok': True, 'result': {}})
            receive(sock)
        except EOFError:
            pass
        finally:
            preview.close()
    try:
        send(sock, {'ok': True, 'result': {}})
    except BrokenPipeError:
        pass
    sock.close()


if __name__ == '__main__':
    main()
