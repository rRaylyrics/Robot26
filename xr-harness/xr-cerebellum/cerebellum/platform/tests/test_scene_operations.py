import threading
import time
import pytest
from scene_operations import SceneChanges


def test_scene_job_returns_before_native_completion_holds_owner_and_reports_failure():
    changes = SceneChanges()
    gate = threading.Lock(); gate.acquire()
    entered, finish = threading.Event(), threading.Event()
    def execute():
        entered.set()
        assert finish.wait(2)
        return {'ready': True}
    operation = changes.begin('sim', 'heavy', 21, 'old', execute, gate.release)
    assert entered.wait(1)
    assert operation['operation_id']
    assert changes.status('sim')['scene_state'] == 'loading'
    assert changes.status('sim')['current_scene'] == 'old'
    assert gate.locked()
    with pytest.raises(ValueError, match='in progress'):
        changes.begin('sim', 'duplicate', 21, 'old', execute, lambda: None)
    assert changes.clear('sim') is False
    finish.set()
    for _ in range(100):
        if not gate.locked(): break
        time.sleep(.001)
    assert not gate.locked()
    assert changes.status('sim')['scene_state'] == 'ready'
    assert changes.status('sim')['current_scene'] == 'heavy'
    gate.acquire()
    def fail(): raise TimeoutError('native initialization timeout')
    changes.begin('sim', 'failure', 22, 'heavy', fail, gate.release)
    for _ in range(100):
        if not gate.locked(): break
        time.sleep(.001)
    status = changes.status('sim')
    assert status['scene_state'] == 'failed' and not status['ready']
    assert status['current_scene'] == 'heavy'
    assert 'timeout' in status['error']
    assert not gate.locked()
