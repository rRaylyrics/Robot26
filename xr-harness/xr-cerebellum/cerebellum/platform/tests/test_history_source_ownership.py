"""History consumes the resident source; missing ownership never opens cameras."""
from types import SimpleNamespace

import pytest
import platform_recording
import server_obs
from cerebellum_robot import platform_observations as client


def test_managed_history_without_local_service_never_opens_legacy_source(monkeypatch):
    monkeypatch.setattr(client, '_LOCAL', None)
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_URL', 'http://127.0.0.1:1/observations')
    monkeypatch.setattr(platform_recording, 'start_resident_look_stream',
                        lambda *_: pytest.fail('opened an independent camera source'))
    monkeypatch.setattr(server_obs, '_srv',
                        lambda: pytest.fail('tried to discover legacy camera URLs'))
    result = server_obs._start_resident_look()
    assert result['ok'] is False
    assert 'resident platform' in result['error']


def test_local_history_uses_shared_service_and_propagates_failure(monkeypatch):
    ring = object()
    calls = []
    def start_history(address, history):
        calls.append((address, history))
        raise RuntimeError('shared source closed')
    monkeypatch.setattr(client, '_LOCAL', SimpleNamespace(start_history=start_history))
    monkeypatch.setattr(server_obs, '_srv',
                        lambda: SimpleNamespace(_system0_motion_addr=lambda: 'mock:1'))
    monkeypatch.setattr(server_obs, '_look_ring', lambda: ring)
    monkeypatch.setattr(platform_recording, 'start_resident_look_stream',
                        lambda *_: pytest.fail('fell back after shared source failure'))
    with pytest.raises(RuntimeError, match='shared source closed'):
        server_obs._start_resident_look()
    assert calls == [('mock:1', ring)]
