import copy
import json

import pytest
from jsonschema import ValidationError
from robot_toolset_mcp.proposal_edits import apply_edits, exact_diff
from test_robot_profile import setup


def test_sparse_edit_preserves_other_joints_and_original(tmp_path):
    p, now, env, inf, args = setup(tmp_path)
    original = copy.deepcopy(inf)
    proposal = p.propose(inf, env)
    edits = [{'op':'update','start':2,'end':5,'instance_id':'left',
              'joint_positions':[None,None,.3,None,None,None], 'gripper':.7,'steps':2}]
    batches, trace = p.resolve(**{**args,'proposal_id':proposal['proposal_id'],
        'proposal_edits':edits, 'correction_reason':'Missed grasp visible; change joint 2 and hold grip, verify lift in next images.'})
    assert inf == original
    assert batches[:2] == inf['batches'][:2] and batches[5:] == inf['batches'][5:]
    for row in batches[2:5]:
        assert row[0]['action']['joint_positions'] == [inf['batches'][0][0]['action']['joint_positions'][0],0,.3,0,0,0]
        assert row[0]['action']['gripper']==.7 and row[0]['action']['steps']==2
    audit=json.loads(open(trace['edit_artifact']['path']).read())
    assert trace['mode']=='vla_edited' and len(audit['diff'])==9
    assert audit['batches']==batches and audit['proposal_edits']==edits
    assert json.loads(open(trace['original_artifact']['path']).read())==original
    page=p.proposal_page(proposal['proposal_id'],env,2,3)
    assert page['batches'][0]['targets']==original['batches'][2] and page['next_offset']==5
    p.invalidate()
    with pytest.raises(ValueError,match='consumed'):p.proposal_page(proposal['proposal_id'],env)


def test_sequential_ranges_replace_insert_delete_and_offsets(tmp_path):
    _,_,_,inf,_=setup(tmp_path);original=inf['batches'][:4]
    replacement=copy.deepcopy(original[0]);replacement[0]['action']['gripper']=1
    edits=[{'op':'delete','start':0,'end':1},
           {'op':'replace','start':1,'end':2,'batches':[replacement,replacement]},
           {'op':'replace','start':0,'end':0,'batches':[replacement]},
           {'op':'update','start':4,'end':5,'instance_id':'left','joint_offsets':[.1,None,None,None,None,None]}]
    result=apply_edits(original,edits)
    assert len(result)==5 and result[0]==replacement and result[2:4]==[replacement,replacement]
    assert result[4][0]['action']['joint_positions'][0]==original[0][0]['action']['joint_positions'][0]+.1
    assert result[4][0]['action']['joint_positions'][1:]==[0]*5
    assert exact_diff(original,result)


@pytest.mark.parametrize('edit',[
 {'op':'update','start':0,'end':1,'instance_id':'left','gripper':2},
 {'op':'update','start':0,'end':1,'instance_id':'left','joint_positions':[0]*6,'joint_offsets':[0]*6},
 {'op':'update','start':0,'end':1,'instance_id':'left','joint_positions':[float('nan')]*6},
 {'op':'update','start':0,'end':1,'instance_id':'right','gripper':0},
 {'op':'update','start':0,'end':51,'instance_id':'left','gripper':0},
 {'op':'delete','start':0,'end':50},
 {'op':'update','start':0,'end':1,'instance_id':'left','steps':True},
])
def test_invalid_edits_do_not_mutate_source(tmp_path,edit):
    _,_,_,inf,_=setup(tmp_path);before=copy.deepcopy(inf['batches'])
    with pytest.raises((ValueError,ValidationError)):apply_edits(inf['batches'],[edit])
    assert inf['batches']==before


@pytest.mark.parametrize('bad',['time','step','episode'])
def test_edited_proposal_needs_current_source(tmp_path,bad):
    p,now,env,inf,args=setup(tmp_path);pid=p.propose(inf,env)['proposal_id']
    if bad=='time':now[0]=601
    if bad=='step':env['state']['steps']=1
    if bad=='episode':env['episode_id']='other'
    with pytest.raises(ValueError):p.resolve(**{**args,'proposal_id':pid,
        'correction_reason':'Fresh failed grasp; change gripper and verify next image.',
        'proposal_edits':[{'op':'update','start':0,'end':1,'instance_id':'left','gripper':0}]})
