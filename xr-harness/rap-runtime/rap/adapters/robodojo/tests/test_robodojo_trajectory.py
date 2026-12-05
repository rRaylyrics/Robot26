import numpy as np
import pytest
from rap.adapters.robodojo.extensions.trajectory import active_trajectory


def test_named_columns_override_equal_dimensions():
    result=active_trajectory([[10,20,30],[40,50,60]],['a','b','c'],['a','b','c'],[0,1,2],joint_names=['c','a','b'])
    assert result.tolist()==[[20,30,10],[50,60,40]]


def test_locked_joints_removed_and_batch_axes_preserved():
    data=np.arange(24).reshape(2,1,3,4)
    result=active_trajectory(data,['a','b'],['a','b'],[0,1],batched=True,joint_names=['finger','b','a','locked'])
    np.testing.assert_equal(result,data[:,0,:,:][...,[2,1]])


@pytest.mark.parametrize('names',[['a','x'],['a','a'],['a']])
def test_bad_names_cannot_silently_fall_back_to_dimension(names):
    with pytest.raises(ValueError):active_trajectory([[1,2]],['a','b'],['a','b'],[0,1],joint_names=names)


def test_unknown_dimensions_rejected():
    with pytest.raises(ValueError):active_trajectory([[1,2,3]],['a','b'],['a','b'],[0,1])
