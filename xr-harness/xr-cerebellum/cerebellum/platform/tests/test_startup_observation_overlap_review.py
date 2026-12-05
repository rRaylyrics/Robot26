"""Production reuse requires a current source-generation proof, not a fake-only probe."""
import time
from types import SimpleNamespace
import pytest
import motion_loop


@pytest.mark.parametrize('captured', [None, 1])
def test_missing_current_generation_must_discard_candidate(captured):
    stamp=time.time()*1000
    observation={'timestamp_unix_ms':stamp,'metadata':{'camera_front':{
        'frame_id':'old-epoch:1','timestamp_unix_ms':stamp,'clock_id':'platform.receipt'}}}
    bridge=SimpleNamespace(config=SimpleNamespace(robot_address='robot'))
    candidate={'artifacts':False,'device':'robot','captured_monotonic':time.monotonic(),
               'observation':observation,'bridge_source_generation':captured}
    assert motion_loop._initial_snapshot_freshness_issue(
        candidate,now=time.monotonic(),bridge=bridge,artifacts=False) is not None
