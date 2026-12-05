from cerebellum_robot.action_catalog import catalog,same_connection


def test_model_source_is_not_a_url_protocol_or_device_conversion():
    options=[dict(id='native',label='2606',uri='ws://example.test',transport='harrix-msgpack'),
        dict(id='converted',label='init EE conversion',uri='ws://example.test',transport='harrix-msgpack',profile={'pose_reference':'init_ee_pose'}),
        dict(id='api',label='WALLX API',uri='wss://example.test/vla',transport='wallx-public-v2')]
    sources=catalog(options)
    assert len(sources)==1 and sources[0]['id']=='wall-x' and sources[0]['label']=='WALL X'
    assert len(sources[0]['connections'])==2 and len(sources[0]['connections'][0]['variants'])==2
    assert same_connection(options[0],options[1]) and not same_connection(options[0],options[2])


def test_system0_resolves_conversion_inside_the_same_connection_only():
    from types import SimpleNamespace
    from unittest.mock import patch
    from domains import system0
    base=dict(id='native',label='old',uri='ws://example.test',transport='harrix-msgpack')
    converted={**base,'id':'converted','profile':{'pose_reference':'init_ee_pose'}}
    cloud={**base,'id':'cloud','uri':'wss://example.test/vla','transport':'wallx-public-v2'}
    host=SimpleNamespace(_system0_execution_id=lambda:'robot',_system0_vla_options=lambda *a,**kw:[converted],
        _vla_backends=lambda:{'default':'native','by_id':{v['id']:v for v in (base,converted,cloud)}})
    with patch.object(system0,'_srv',return_value=host):
        assert system0._system0_vla_backend('robot','native')=='converted'
        assert system0._system0_vla_backend('robot','cloud')==''


def test_device_default_can_fall_back_but_explicit_service_cannot():
    from types import SimpleNamespace
    from unittest.mock import patch
    from domains import system0

    legacy = dict(id='legacy', label='Legacy', uri='ws://legacy.test', transport='harrix-msgpack')
    active = dict(id='active', label='Active', uri='wss://active.test', transport='wallx-public-v2')
    fallback = {**active, 'id': 'default', 'uri': 'wss://default.test'}
    registry = {'default': fallback['id'], 'by_id': {entry['id']: entry for entry in (legacy, active, fallback)}}
    host = SimpleNamespace(_system0_vla_options=lambda *args, **kwargs: [active, fallback],
                           _vla_backends=lambda: registry)
    with patch.object(system0, '_srv', return_value=host):
        assert system0._system0_vla_backend('robot', 'legacy') == ''
        assert system0._system0_vla_backend('robot', 'legacy', use_compatible_default=True) == 'default'
        assert system0._system0_vla_backend('robot', 'active', use_compatible_default=True) == 'active'


def test_url_protocol_handshake_is_independent_of_robot_selection():
    from unittest.mock import patch
    from data_sources import vla_registry as registry
    calls=[]
    def infer(**kwargs):
        calls.append(kwargs['transport_name'])
        if kwargs['transport_name']=='wallx-public-v2':raise ValueError('unsupported wire')
        return {'metadata':{'model':'wall-x'},'action_count':32,'roundtrip_ms':12}
    with patch.object(registry,'_probe_observation',return_value=({'state':{},'views':{}},None)), \
         patch.object(registry,'vla_backends',return_value={'options':[]}), \
         patch('cerebellum_robot.vla.infer_action_chunk',side_effect=infer):
        result=registry._probe_auto_action({'tcp':{'ok':True}},'ws://example.test','private','quanta_x1_pro')
    assert result['ok'] and result['transport']=='harrix-msgpack'
    assert calls==['wallx-public-v2','harrix-msgpack']
