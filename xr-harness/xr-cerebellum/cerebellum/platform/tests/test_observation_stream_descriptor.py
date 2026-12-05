from types import SimpleNamespace

import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.service import Service
from observations.store import SourceKey


@pytest.mark.parametrize('value,expected', [
    ({'transport':'whep','encoding':'h264','endpoint':'http://sim:19580/front/whep','ready':True},'http://sim:19580/front/whep'),
    ({'transport':'whep','encoding':'h264','endpoint':'/front/whep','port':19580,'ready':True},'http://sim:19580/front/whep'),
    ({'transport':'whep','encoding':'h264','url':'http://sim:19580/front/whep'},'http://sim:19580/front/whep'),
    ({'transport':'whep','endpoint':'http://sim:19580/front/whep','ready':False},'http://sim:19580/front/whep'),
    ({'transport':'whep','ready':False},None),
])
def test_native_stream_descriptor_prevents_redundant_rpc_rgb(value,expected):
    rgb=pb.CapabilityInstance(instance_id='camera.front',capability='rgb',
        definition=pb.CapabilityDefinition(kind='observation'))
    stream=pb.CapabilityInstance(instance_id='camera.front',capability='rgb_stream',
        definition=pb.CapabilityDefinition(kind='state'))
    seen=[]
    class Call:
        def __iter__(self): return self
        def __next__(self):
            result=pb.DataFrame();result.samples.add().values.update(value);return result
        def cancel(self): pass
    def read(request,**kwargs):
        seen.append(request.targets[0].capability)
        return Call()
    device=SimpleNamespace(state=SimpleNamespace(Read=read),describe=lambda timeout:pb.Description(
        protocol_version='3',capabilities=[rgb,stream]),channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['sim:19605'],device_factory=lambda _:device)
    try:
        assert service._media_url(SourceKey('sim:19605','camera.front','rgb'),rgb)==expected
        assert seen==['rgb_stream']
        stream.channels.add(transport='whep',endpoint='http://sim:19580/front/whep',port=19580,encoding='h264')
        service.device('sim:19605').describe=lambda timeout:pb.Description(protocol_version='3',capabilities=[rgb,stream])
        seen.clear()
        assert service._media_url(SourceKey('sim:19605','camera.front','rgb'),rgb)=='http://sim:19580/front/whep'
        assert not seen
    finally:
        service.close()


def test_stream_unavailable_during_encoder_warmup_is_retried_before_rgb_fallback():
    import grpc
    rgb=pb.CapabilityInstance(instance_id='camera.front',capability='rgb',
        definition=pb.CapabilityDefinition(kind='observation'))
    stream=pb.CapabilityInstance(instance_id='camera.front',capability='rgb_stream',
        definition=pb.CapabilityDefinition(kind='state'))
    class Pending(grpc.RpcError):
        def code(self): return grpc.StatusCode.UNAVAILABLE
    calls=[]
    class Call:
        def __iter__(self): return self
        def __next__(self):
            if len(calls)==1: raise Pending()
            result=pb.DataFrame();result.samples.add().values.update({
                'transport':'whep','ready':True,'endpoint':'http://sim:19580/front/whep'})
            return result
        def cancel(self): calls[-1]['cancelled']=True
    def read(request,**kwargs):
        calls.append({'capability':request.targets[0].capability,**kwargs})
        return Call()
    device=SimpleNamespace(state=SimpleNamespace(Read=read),describe=lambda timeout:pb.Description(
        protocol_version='3',capabilities=[rgb,stream]),channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['sim:19605'],device_factory=lambda _:device)
    try:
        assert service._media_url(SourceKey('sim:19605','camera.front','rgb'),rgb)=='http://sim:19580/front/whep'
        assert len(calls)==2 and all(c['cancelled'] and c['capability']=='rgb_stream' for c in calls)
        assert all(0<c['timeout']<=3 for c in calls)
        assert service.stats['fallbacks']==0
    finally:service.close()
