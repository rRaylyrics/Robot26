"""State RGB must preserve camera pixels, unlike lossy replay video/keyframes."""
from types import SimpleNamespace
import base64

import cv2
import numpy as np

from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.constants import CAMERAS
from rap.adapters.robodojo.media import encode_snapshot
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker


def test_native_pixels_survive_snapshot_and_state_read():
    # Fine colored edges expose both JPEG loss and RGB/BGR swaps. Give each
    # camera different pixels so accidentally sharing a frame also fails.
    rng = np.random.default_rng(29)
    frames = {name: rng.integers(0, 256, (37, 53, 3), dtype=np.uint8) for name in CAMERAS}
    calls = []

    def call(method, **kwargs):
        calls.append(method)
        assert method == 'snapshot'
        return encode_snapshot({'arms': {'left': {'capture_id': 'c1', 'episode_id': 'e1', 'simulation_step': 0}}, 'timestamp_unix_ns': 123, 'rgb': frames}, **kwargs)

    adapter = RoboDojoAdapter(SimpleNamespace(info=FakeWorker.info, call=call))
    samples = adapter.read([pb.TargetRef(instance_id='cam', capability='rgb')] + [pb.TargetRef(instance_id=name, capability='rgb') for name in CAMERAS])
    assert calls == ['snapshot']
    group = dictionary(samples[0].values)
    for image in group['images']:
        decoded = cv2.imdecode(np.frombuffer(base64.b64decode(image['data']), np.uint8), cv2.IMREAD_COLOR)
        np.testing.assert_array_equal(cv2.cvtColor(decoded, cv2.COLOR_BGR2RGB), frames[image['target']['instance_id']])
    for sample in samples[1:]:
        assert sample.encoding == 'png' and sample.data.startswith(b'\x89PNG\r\n\x1a\n')
        decoded = cv2.imdecode(np.frombuffer(sample.data, np.uint8), cv2.IMREAD_COLOR)
        np.testing.assert_array_equal(cv2.cvtColor(decoded, cv2.COLOR_BGR2RGB), frames[sample.target.instance_id])
    for cap in adapter.capabilities:
        if cap.capability == 'rgb' and cap.instance_id in CAMERAS:
            assert dictionary(cap.definition.output)['contentMediaType'] == 'image/png'
            assert dictionary(cap.definition.semantics)['encoding'] == 'png'
            assert dictionary(cap.definition.semantics)['lossless'] is True
