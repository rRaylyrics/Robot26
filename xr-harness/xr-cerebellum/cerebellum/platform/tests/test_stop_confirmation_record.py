from types import SimpleNamespace

import server  # Initialize the resident runtime before its compatibility domains.
from domains import run_launch


def test_failed_release_remains_explicit_until_confirmed_retry(monkeypatch):
    saved = {'ended_at': 'process already ended'}
    monkeypatch.setattr(run_launch, '_srv', lambda: SimpleNamespace(
        _run_meta_patch=lambda task_id, patch: saved.update(patch)))
    attempts = iter([{'robot': 'connection refused'}, {}])
    service = SimpleNamespace(revoke_worker=lambda owner: next(attempts))
    assert run_launch._quiesce_control(service, 'owner', 'task', 'first')
    assert saved['control_release']['confirmed'] is False
    assert saved['control_release']['errors'] == {'robot': 'connection refused'}
    assert saved['ended_at'] == 'process already ended'
    assert run_launch._quiesce_control(service, 'owner', 'task', 'retry') == {}
    assert saved['control_release']['confirmed'] is True
    assert saved['control_release']['stage'] == 'retry'
    assert saved['control_release']['checked_at_unix_ms'] > 0


def test_service_exception_is_persisted_as_unconfirmed(monkeypatch):
    saved = {}
    monkeypatch.setattr(run_launch, '_srv', lambda: SimpleNamespace(
        _run_meta_patch=lambda task_id, patch: saved.update(patch)))
    def failed(owner): raise TimeoutError('stop acknowledgement missing')
    errors = run_launch._quiesce_control(SimpleNamespace(revoke_worker=failed), 'owner', 'task', 'first')
    assert errors == {'control_service': 'TimeoutError: stop acknowledgement missing'}
    assert saved['control_release']['confirmed'] is False


def test_final_cleanup_waits_for_an_inflight_scoped_stop(monkeypatch):
    saved = {}
    monkeypatch.setattr(run_launch, '_srv', lambda: SimpleNamespace(
        _run_meta_patch=lambda task_id, patch: saved.update(patch)))
    attempts = iter([{'robot': 'stop_in_progress'}, {}, {'robot': 'stop_unconfirmed'}])
    service = SimpleNamespace(revoke_worker=lambda owner: next(attempts))
    assert run_launch._quiesce_control(service, 'owner', 'task', 'after_takeover_cleanup') == {}
    assert saved['control_release']['confirmed'] is True
    assert run_launch._quiesce_control(service, 'owner', 'task', 'after_takeover_cleanup') == {
        'robot': 'stop_unconfirmed'}
    assert saved['control_release']['confirmed'] is False


def test_record_write_failure_does_not_skip_control_revocation(monkeypatch, capsys):
    calls = []
    def disk_full(*args): raise OSError('disk full')
    monkeypatch.setattr(run_launch, '_srv', lambda: SimpleNamespace(_run_meta_patch=disk_full))
    def revoke(owner):
        calls.append(owner)
        return {'robot': 'stop unconfirmed'}
    assert run_launch._quiesce_control(SimpleNamespace(revoke_worker=revoke), 'owner', 'task', 'first')
    assert calls == ['owner']
    assert 'could not persist stop confirmation' in capsys.readouterr().out
