
from rap.tests import ROOT
from rap.tests.support.client_helpers import read_frame
"""HTTP preview and RAP descriptor contract, without starting Isaac."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import urlopen

import cv2
import numpy as np
import pytest

from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.preview import PreviewServer, stream_descriptions
from rap.adapters.robodojo.whep import stream_descriptions as whep_descriptions
from rap.adapters.robodojo.transport import Channel, WorkerProcess
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.adapters.robodojo.tests.test_media import ring  # shared raw-frame fixture
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, running


def read_part(response):
    assert response.readline() == b'--frame\r\n'
    headers = {}
    while (line := response.readline()) != b'\r\n':
        key, value = line.decode().strip().split(': ', 1)
        headers[key] = value
    jpeg = response.read(int(headers['Content-Length']))
    assert response.read(2) == b'\r\n'
    pixels = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    assert pixels is not None
    return headers, pixels


@pytest.fixture
def preview(ring):
    server = PreviewServer(('127.0.0.1', 0), ring.frames)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server, f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    server.server_close()
    thread.join()


def test_http_fanout_uses_latest_capture_and_preserves_color(preview, ring):
    server, base = preview
    raw = ring.raw()
    colors = [(230, 30, 10), (10, 230, 30), (30, 10, 230)]
    for camera, color in zip(raw['rgb'], colors):
        raw['rgb'][camera][:] = color
    ring.frames.publish(raw)
    sequence = ring.frames.latest()
    urls = [item['url'] for item in stream_descriptions(base).values()]
    def fetch(url):
        with urlopen(url, timeout=5) as response:
            assert response.headers['Content-Type'].startswith('multipart/x-mixed-replace')
            return read_part(response)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(fetch, [*urls, urls[0]]))
    for (headers, pixels), color in zip(results, [*colors, colors[0]]):
        assert int(headers['X-Capture-Sequence']) == sequence
        assert int(headers['X-Timestamp-Unix-Ns']) == raw['timestamp_unix_ns']
        np.testing.assert_allclose(pixels[0, 0][::-1], color, atol=3)
    assert ring.frames.latest() == sequence  # reads do not publish or step physics
    with urlopen(urls[0], timeout=5) as response:
        read_part(response)
        newest = ring.raw()
        newest['rgb']['camera.front'][:] = (30, 60, 90)
        for _ in range(12):
            ring.frames.publish(newest)
        headers, pixels = read_part(response)
        assert int(headers['X-Capture-Sequence']) > sequence
        np.testing.assert_allclose(pixels[0, 0][::-1], (30, 60, 90), atol=3)


def test_http_missing_camera_and_unavailable_capture(preview, ring):
    server, base = preview
    with pytest.raises(HTTPError) as error:
        urlopen(base + '/rgb/not-a-camera.mjpg')
    assert error.value.code == 404
    raw = ring.raw()
    raw['camera_error'] = 'renderer unavailable'
    ring.frames.publish(raw)
    with pytest.raises(HTTPError) as error:
        urlopen(base + '/rgb/camera.front.mjpg', timeout=5)
    assert error.value.code == 503
    assert 'renderer unavailable' in server.error


def test_stale_capture_is_not_repeated_as_live_video(preview, ring):
    _, base = preview
    raw = ring.raw()
    raw['timestamp_unix_ns'] -= 3_000_000_000
    ring.frames.publish(raw)
    with pytest.raises(HTTPError) as error:
        urlopen(base + '/rgb/camera.front.mjpg', timeout=5)
    assert error.value.code == 503


def test_reconnect_after_idle_waits_for_fresh_encoding(preview, ring):
    server, base = preview
    # Encoding pauses with no viewers; the cached JPEG may be old when a new
    # viewer arrives, even though Isaac continues to publish fresh captures.
    with server.changed:
        server.latest = 1, time.time_ns() - 3_000_000_000, {}
    raw = ring.raw()
    ring.frames.publish(raw)
    with urlopen(base + '/rgb/camera.front.mjpg', timeout=5) as response:
        headers, pixels = read_part(response)
    assert int(headers['X-Timestamp-Unix-Ns']) == raw['timestamp_unix_ns']
    assert pixels.shape == (64, 96, 3)


@pytest.mark.parametrize('descriptions', [stream_descriptions,
    pytest.param(whep_descriptions, id='whep')])
def test_describe_and_read_streams_without_encoding_images(descriptions):
    async def run():
        worker = FakeWorker()
        assert not any(c.capability == 'rgb_stream' for c in RoboDojoAdapter(worker).capabilities)
        streams = descriptions('http://192.168.1.10:53158')
        worker.info = dict(worker.info, rgb_streams=streams)
        async with running(worker) as (_, client):
            desc = await client.describe(pb.DescribeRequest())
            caps = [c for c in desc.capabilities if c.capability == 'rgb_stream']
            assert len(caps) == 4 and all(c.definition.kind == 'state' for c in caps)
            targets = [pb.TargetRef(instance_id=c.instance_id, capability=c.capability) for c in caps]
            frame = await read_frame(client, targets=targets)
            for sample in frame.samples:
                expected = ({'streams': list(streams.values())} if sample.target.instance_id == 'cam'
                            else streams[sample.target.instance_id])
                assert dictionary(sample.values) == expected
                assert not sample.data
            assert not any(method == 'snapshot' for method, _ in worker.calls)
            mixed = await read_frame(client, targets=[targets[0], pb.TargetRef(instance_id='camera.front', capability='rgb')])
            assert mixed.samples[1].data and mixed.skew_ms == 0
            whep=next(iter(streams.values()))['transport']=='whep'
            assert mixed.samples[1].encoding==('jpeg' if whep else 'png')
            rgb=next(c for c in desc.capabilities if c.instance_id=='camera.front' and c.capability=='rgb')
            assert dictionary(rgb.definition.semantics)['lossless']==(not whep)
    asyncio.run(run())


def test_preview_subprocess_starts_and_closes_with_parent(ring, tmp_path):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    channel = Channel([sys.executable, '-m', 'rap.adapters.robodojo.preview',
        '--frames-fd', str(ring.file.fileno()), '--bind', f'127.0.0.1:{port}'],
        env=dict(os.environ, PYTHONPATH=str(ROOT)),
        directory=tmp_path, log=tmp_path / 'preview.log', pass_fds=(ring.file.fileno(),))
    try:
        with urlopen(f'http://127.0.0.1:{port}/rgb/camera.front.mjpg', timeout=5) as response:
            read_part(response)
    finally:
        channel.close()
    assert channel.process.poll() == 0


def test_configuration_rejects_missing_or_non_http_public_address_before_launch():
    with pytest.raises(ValueError, match='both'):
        WorkerProcess(root='unused', rgb_stream_bind='0.0.0.0:50057')
    with pytest.raises(ValueError, match='HTTP'):
        WorkerProcess(root='unused', rgb_stream_bind='0.0.0.0:50057', rgb_stream_url='file:///tmp/foo')
