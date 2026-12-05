"""Group timestamps and missing sensors must not be disguised as synchronization."""
import time

import pytest

from rap.adapters.common.camera_group import CameraGroup
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb


class Source(CameraGroup):
    def __init__(self,*,skew=0,missing=False):
        self.calls=0
        self.skew,self.missing=skew,missing
        self.devices=[pb.Device(instance_id='robot',type='robot'),
            *[pb.Device(instance_id=c,type='camera',parent_id='robot') for c in ('a','b')]]
        self.capabilities=[pb.CapabilityInstance(instance_id=c,capability='rgb',
            definition=pb.CapabilityDefinition(access='read')) for c in ('a','b')]
        self.install_camera_group()

    def read_native(self,targets):
        self.calls+=1
        stamp=time.time_ns()
        return [pb.Sample(target=t,data=b'' if self.missing else b'image',encoding='jpeg',
            timestamp_unix_ns=stamp+(self.skew if t.instance_id=='b' else 0),
            clock_id='sensor:unix',timestamp_source='header') for t in targets]


@pytest.mark.parametrize('skew,missing',[(101_000_000,False),(0,True)])
def test_group_rejects_unaligned_or_missing_frames(skew,missing):
    source=Source(skew=skew,missing=missing)
    with pytest.raises(RuntimeError,match='missing image or source skew'):
        source.read([pb.TargetRef(instance_id='cam',capability='rgb')])
    assert source.calls==1


def test_leaf_and_group_read_share_one_native_call():
    source=Source()
    samples=source.read([pb.TargetRef(instance_id='a',capability='rgb'),
                        pb.TargetRef(instance_id='cam',capability='rgb')])
    assert source.calls==1 and len(samples)==2
    assert len(dictionary(samples[1].values)['images'])==2
