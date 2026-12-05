"""Inspecting a registered device never redirects execution or camera identity."""
from copy import deepcopy
from types import SimpleNamespace
import threading

from domains import system0
from data_sources.run_source import RunSource


def make_host(monkeypatch, *, online=True, cameras=True):
    profile = {'id': 'preview', 'descriptor': {'cameras': [
        {'id': 'camera_front', 'stream_id': 'front', 'whep_url': 'http://preview/front/whep'}] if cameras else None},
        'connection': {'motion_addr': 'preview:50055'}}
    active = RunSource.capture(task_id='running', machine_id='executor', motion_addr='executor:50055',
        media_stream_base='', profile={'descriptor': {'cameras': [{'id': 'camera_left', 'whep_url': 'http://executor/left/whep'}]}})
    selection = {'system0': 'executor', 'slave': {'system0': 'executor'}}
    host = SimpleNamespace(_active={'_execution_source': active}, _system0=selection,
        SYSTEM0_LOCK=threading.RLock(), SYSTEM0_BY_ID={'preview': profile},
        SYSTEM0_REGISTRY=SimpleNamespace(connections={'preview': profile['connection']}, errors={}),
        SYSTEM0_SELECTION_ERROR='', CEREBELLUM_MEDIA_STREAM_BASE='', CEREBELLUM_MANAENV_MEDIA_STREAM_BASE='',
        motion_client=SimpleNamespace(stub=lambda _: SimpleNamespace(status=lambda **_: SimpleNamespace(capabilities=[]))),
        _media_relay=SimpleNamespace(urls=lambda device, camera: {'whep_url': f'/media/whep/{device}/{camera}', 'mjpeg_url': ''}))
    host._system0_media_stream_base = system0._system0_media_stream_base
    monkeypatch.setattr(system0, '_srv', lambda: host)
    monkeypatch.setattr(system0.system0_devices, 'machines_payload', lambda *_, **__: [
        {'id': 'preview', 'address': 'preview:50055', 'online': online}])
    return host


def test_detail_advertises_only_the_requested_devices_cameras_during_an_active_run(monkeypatch):
    host = make_host(monkeypatch)
    before = deepcopy(host._system0)
    result = system0._system0_machines_payload(include_capabilities=True, machine_id='preview')
    streams = result['machine']['camera_streams']
    assert [camera['id'] for camera in streams] == ['camera_front']
    assert streams[0]['whep_url'] == '/media/whep/preview/camera_front'
    assert host._system0 == before
    assert host._active['_execution_source'].machine_id == 'executor'


def test_offline_device_and_no_camera_device_do_not_invent_camera_slots(monkeypatch):
    make_host(monkeypatch, online=False)
    assert system0._system0_machines_payload(machine_id='preview')['machine']['camera_streams'] == []
    make_host(monkeypatch, cameras=False)
    assert system0._system0_machines_payload(machine_id='preview')['machine']['camera_streams'] == []


def test_inventory_and_unknown_device_do_not_fetch_camera_descriptors(monkeypatch):
    make_host(monkeypatch)
    monkeypatch.setattr(system0, '_system0_camera_streams', lambda *_, **__: (_ for _ in ()).throw(AssertionError('unexpected discovery')))
    assert 'camera_streams' not in system0._system0_machines_payload()['machines'][0]
    assert system0._system0_machines_payload(machine_id='missing')['machine'] is None
