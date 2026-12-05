"""Scene operations belong to the current slave, never the settings anchor."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import grpc
import pytest
from domains import system0


@pytest.mark.parametrize('execution,mode,status', [('g', 'restart', 202), ('desktop', 'restart', 409), ('g', 'fixed', 400)])
def test_scene_selection_on_native_input_does_not_promote_it(execution, mode, status):
    profile = dict(id='g', kind='input', descriptor={}, scenes=[dict(id='cup'), dict(id='blocks')],
                   scene_switch_mode=mode, scene_seed_available=True)
    host = SimpleNamespace(SYSTEM0_BY_ID={'g': profile}, SYSTEM0_REGISTRY=SimpleNamespace(connections={'g': {}}),
        _system0={'system0': 'desktop', 'slave': {'system0': 'g'}},
        _active={}, _teleop_state={}, _run_lock=threading.Lock(), SYSTEM0_LOCK=threading.Lock(),
        grpc=grpc, time=time, _discover_system0=Mock(), _invalidate_system0_observations=Mock(),
        _system0_snapshot=lambda: {'ok': True}, _system0_selected_id=lambda: 'desktop')
    with patch.object(system0, '_srv', return_value=host), \
         patch.object(system0, '_system0_execution_id', return_value=execution), \
         patch.object(system0, '_adapter_scene_call', return_value={'ok': True, 'ready': True}) as switch:
        payload, code = system0._system0_activate_payload('g', scene='blocks', seed=7)
        if code == 202:
            assert host._run_lock.acquire(timeout=2)
            host._run_lock.release()
    assert code == status, payload
    assert host._system0['system0'] == 'desktop'
    if status == 202:
        switch.assert_called_once_with('g', 'SelectScene', {'scene': 'blocks', 'seed': 7})
        assert profile['descriptor']['selected_scene'] == 'blocks'
    else:
        switch.assert_not_called()
