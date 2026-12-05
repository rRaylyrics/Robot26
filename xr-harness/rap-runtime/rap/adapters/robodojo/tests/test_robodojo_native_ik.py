import math
import numpy as np
from rap.adapters.robodojo.native_ik import select_solution


def test_whole_turns_are_removed_without_changing_fk_angles():
    q=np.array([[.14, 2.01, .959, 1.043, -1.431, 3.134]])
    raw=q+2*math.pi*np.array([[-1,1,-1,-1,-1,0]])
    result=select_solution(raw,[True],q[0],np.array([[-3.2,3.2]]*6))
    assert np.allclose(result['joints'],q[0])
    assert np.allclose(np.sin(result['joints']),np.sin(raw[0]))
    assert result['turns']==[1,-1,1,1,1,0]


def test_nearest_successful_executable_branch_wins():
    q=[[2.5,1],[.1,.2],[.01,.01],[.2,2.5]]
    r=select_solution(q,[True,True,False,True],[0,0],[[-3,3],[-1,1]])
    assert r['index']==1 and r['valid_candidates']==2


def test_no_angle_clipping_or_pose_recovery_when_no_legal_turn_exists():
    assert select_solution([[2.,0]],[True],[0,0],[[-1,1],[-1,1]]) is None


def test_wide_joint_range_uses_nearest_representative_not_fixed_minus_pi_pi():
    r=select_solution([[-3.0]],[True],[3.1],[[-7,7]])
    assert np.allclose(r['joints'],[2*math.pi-3.0])


def test_same_executed_goal_keeps_branch_when_fresh_seeds_would_change():
    from rap.adapters.robodojo.native_ik import solve_goal
    pose=[.1,.2,.9,1,0,0,0]
    calls=[]
    def solve(reference):
        calls.append(reference)
        return {'status':'Success','joint_value':[.1]*6,'selection':{'raw_joint_positions':[6.383185]*6}}
    first=solve_goal(None,pose,[0]*6,solve)
    previous={'pose':pose,'solution':first}
    second=solve_goal(previous,pose,[.01]*6,lambda _: (_ for _ in ()).throw(AssertionError('IK rerolled')))
    assert second['joint_value']==first['joint_value']
    assert second['selection']['reused_exact_goal'] and not second['selection']['solver_called']
    assert first['selection']['solver_called']  # No mutation of historical diagnostics.
    changed=solve_goal(previous,[.2,*pose[1:]],[.01]*6,solve)
    assert calls[-1]==first['joint_value']
    assert changed['selection']['solver_called']


def test_constrained_local_branch_cannot_trigger_unplanned_reconfiguration():
    from rap.adapters.robodojo.native_ik import select_native_solution
    args = ([[.07, .03], [3.13, 2.8]], [False, True], [True, True],
            [0., 0.], [[-10., 10.], [-10., 10.]])
    local = select_native_solution(*args, preserve_branch=True)
    assert local['index'] == 0 and local['blocked_branch']
    initial = select_native_solution(*args, preserve_branch=False)
    assert initial['index'] == 1 and not initial['blocked_branch']
