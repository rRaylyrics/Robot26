"""xinfer's documented production desktop envelope, without GPU/model fixtures."""
from unittest.mock import patch
import pytest
from cerebellum_robot import vla


def infer(response):
    return vla.infer_action_chunk(instruction='hold',uri='ws://example.test',
        state={key:[0]*7 for key in ('follow1_pos','follow2_pos')},
        views={key:b'image' for key in ('camera_front','camera_left','camera_right')},
        transport=lambda *args:({'model':'wallx2610'},response))


@pytest.mark.parametrize('status',['queue_full','per_robot_limit','unavailable','timeout','internal_error','invalid_request'])
def test_non_ok_status_cannot_be_treated_as_actions(status):
    with pytest.raises(vla.VLAProtocolError,match=status):
        infer(dict(status=status,error='engine rejected',follow1_pos=[[0]*7]*2,follow2_pos=[[0]*7]*2))


def test_ok_preserves_xinfer_stage_timings():
    timing=dict(infer_ms=23,prepare_ms=2,engine_ms=19,output_ms=2,frontend=1)
    result=infer(dict(status='ok',follow1_pos=[[0]*7]*3,follow2_pos=[[0]*7]*3,server_timing=timing))
    assert result['action_count']==2 and result['server_timing']==timing


def test_robot_connections_and_read_only_probes_are_isolated():
    with patch.object(vla,'_PERSISTENT_WS',{}),patch.object(vla,'_PersistentWebSocket') as factory:
        vla._persistent_websocket_request('ws://model',{},1,connection_scope='robot-a')
        vla._persistent_websocket_request('ws://model',{},1,connection_scope='robot-b')
        vla._persistent_websocket_request('ws://model',{},1,connection_scope='robot-a')
        assert factory.call_count==2
    with patch.object(vla,'_oneshot_ws_request',return_value=({},{})) as probe,patch.object(vla,'_websocket_request_sync') as persistent:
        with pytest.raises(vla.VLAProtocolError):
            vla.infer_action_chunk(instruction='hold',uri='ws://example.test',isolated_connection=True,
                state={key:[0]*7 for key in ('follow1_pos','follow2_pos')},
                views={key:b'image' for key in ('camera_front','camera_left','camera_right')})
        probe.assert_called_once();persistent.assert_not_called()


def test_auto_probe_can_identify_desktop_after_xinfer_rejects_public_dialect(monkeypatch):
    from data_sources import vla_registry as registry
    monkeypatch.setattr(registry,'_probe_observation',lambda:({'state':{},'views':{}},None))
    monkeypatch.setattr(registry,'vla_backends',lambda:{'options':[]})
    attempts=[]
    def request(**kwargs):
        attempts.append(kwargs['transport_name'])
        if len(attempts)==1:raise vla.VLAServiceError('wrong dialect',status='invalid_request')
        return {'metadata':{'model':'wallx2610'},'action_count':32,'roundtrip_ms':1}
    monkeypatch.setattr(vla,'infer_action_chunk',request)
    result=registry._probe_auto_action({},'ws://example.test','','auto')
    assert result['ok'] and result['transport']=='harrix-msgpack'
    assert attempts==['wallx-public-v2','harrix-msgpack']
