from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from cerebellum_robot.bridge import ToolsetBridge


@pytest.mark.parametrize('execute',[False,True])
def test_bridge_passes_shared_rgb_to_model_without_file_conversion(execute):
    image=np.zeros((12,16,3),dtype=np.uint8);image.setflags(write=False)
    robot=Mock();robot.infer_and_execute.return_value={'ok':True}
    bridge=ToolsetBridge.__new__(ToolsetBridge)
    bridge._client=SimpleNamespace(robot=robot)
    kwargs=dict(instruction='test',views={'camera_front':image},state={},timeout_s=1,
                image_quality=95,skip_first_step=False,max_action_steps=4,vla_uri='ws://local.test')
    if execute:
        bridge.vla_infer_and_execute(**kwargs,control_dt_s=.04,interpolation=1,
                                    interpolation_mode='linear',confirm_motion=True)
        call=robot.infer_and_execute
    else:
        bridge.vla_infer(**kwargs)
        call=robot.send_vla_request
    assert call.call_args.kwargs['views']['camera_front'] is image
    assert not image.flags.writeable


@pytest.mark.parametrize('image',[np.zeros((0,4,3),dtype=np.uint8),np.zeros((4,4)),
                                  np.zeros((4,4,4),dtype=np.uint8),np.zeros((4,4,3),dtype=float)])
def test_bridge_rejects_malformed_shared_rgb(image):
    with pytest.raises(ValueError,match='RGB array'):
        ToolsetBridge._vla_views({'front':image})


def test_bridge_retains_legacy_path_validation(tmp_path):
    image=tmp_path/'frame.jpg';image.write_bytes(b'image')
    assert ToolsetBridge._vla_views({'front':str(image)})=={'front':str(image.resolve())}
    with pytest.raises(FileNotFoundError):ToolsetBridge._vla_views({'front':str(tmp_path/'missing.jpg')})
