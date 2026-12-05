import numpy as np
from rap.adapters.robodojo.track_rate import sample, stopping_position


def test_large_move_limits_velocity_acceleration_and_reaches_without_overshoot():
    rows=sample([0.]*6,[0.]*6,[2.1,-1.7,.01,0.,.5,-.03],.004,1100,[.8]*6)
    q=np.array([r['position'] for r in rows]);v=np.array([[0.]*6]+[r['velocity'] for r in rows])
    assert np.max(abs(v)) <= .8+1e-10
    assert np.max(abs(np.diff(v,axis=0)/.004)) <= 2.+1e-8
    assert np.allclose(q[-1],[2.1,-1.7,.01,0.,.5,-.03]) and np.allclose(v[-1],0)
    assert np.all(q[:,0] <= 2.1+1e-10) and np.all(q[:,1]>=-1.7-1e-10)


def test_retarget_across_input_boundaries_preserves_acceleration_even_when_reversing():
    q,v=[0.],[0.];vel=[v];rng=np.random.default_rng(4)
    for goal in rng.uniform(-2,2,100):
        rows=sample(q,v,[goal],.004,10,[.8]);q,v=rows[-1]['position'],rows[-1]['velocity'];vel.extend(r['velocity'] for r in rows)
    assert np.max(np.abs(vel))<=.8+1e-10
    assert np.max(abs(np.diff(vel,axis=0)/.004))<=2.+1e-8
    rows=sample(q,v,[.3],.004,1100,[.8]);assert np.allclose(rows[-1]['position'],[.3]) and np.allclose(rows[-1]['velocity'],0)


def test_omitted_or_failed_goal_brakes_without_velocity_reset():
    q,v=[.4,-.3],[.8,-.6];goal=stopping_position(q,v)
    rows=sample(q,v,goal,.004,150,[.8,.8])
    assert np.allclose(rows[-1]['position'],[.56,-.39]);assert np.allclose(rows[-1]['velocity'],0)
    vel=np.array([v]+[r['velocity'] for r in rows]);assert np.max(abs(np.diff(vel,axis=0)/.004))<=2.+1e-8
