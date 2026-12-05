"""WHEP's slow media consumer cannot backpressure the simulation producer."""
import os
import subprocess
import sys
import time

import pytest
from rap.adapters.robodojo.whep import write_frame, stop, stream_descriptions
from rap.adapters.robodojo.transport import WorkerProcess


def test_stalled_encoder_pipe_has_bounded_wait():
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                               stdin=subprocess.PIPE, bufsize=0)
    os.set_blocking(process.stdin.fileno(), False)
    began = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            write_frame(process, b'x' * (4 * 1024 * 1024), timeout=.05)
        assert time.monotonic() - began < 1
    finally:
        stop(process)
    assert process.poll() is not None


def test_descriptors_and_pair_validation():
    descriptions = stream_descriptions('http://192.168.1.10:8889')
    assert len(descriptions) == 3
    assert descriptions['camera.front']['url'] == 'http://192.168.1.10:8889/camera.front/whep'
    assert descriptions['camera.front']['transport'] == 'whep'
    assert descriptions['camera.front']['max_rate_hz'] == 30
    with pytest.raises(ValueError, match='both WHEP'):
        WorkerProcess(root='unused', whep_bind='0.0.0.0:8889')
    with pytest.raises(ValueError, match='HTTP'):
        stream_descriptions('file:///tmp/video')
