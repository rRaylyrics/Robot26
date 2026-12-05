"""MCP System0 master/slave assignment uses the canonical capability-gated path."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

import control_plane as control_lease

from domains import control_plane


def test_assign_forwards_master_slave_to_canonical_save(monkeypatch):
    calls = []
    host = SimpleNamespace(
        _system0_selected_id=lambda: 'main',
        _system0_save_payload=lambda *args, **kwargs: calls.append((args, kwargs)) or ({'ok': True}, 200))
    monkeypatch.setattr(control_plane, '_srv', lambda: host)
    monkeypatch.setattr(control_plane, '_control_guarded', lambda *args, **kwargs: nullcontext())
    payload, status = control_plane._control_plane_operation({
        'domain': 'system0', 'operation': 'assign',
        'payload': {'slave': {'system0': 'g-native'}}})
    assert status == 200
    assert calls == [(('main',), {'master': None, 'slave': {'system0': 'g-native'}})]


def test_assign_rejects_non_mapping_device_selection(monkeypatch):
    host = SimpleNamespace(_system0_selected_id=lambda: 'main')
    monkeypatch.setattr(control_plane, '_srv', lambda: host)
    monkeypatch.setattr(control_plane, '_control_guarded', lambda *args, **kwargs: nullcontext())
    try:
        control_plane._control_plane_operation({
            'domain': 'system0', 'operation': 'assign',
            'payload': {'slave': 'not-a-device'}})
    except control_lease.ControlPlaneError as exc:
        assert exc.code == 'invalid_arguments'
    else:
        raise AssertionError('invalid master/slave selection must not reach the device writer')
