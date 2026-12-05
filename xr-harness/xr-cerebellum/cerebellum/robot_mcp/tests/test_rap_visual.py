import base64
import io
from pathlib import Path
import tempfile
import unittest
import numpy as np

from PIL import Image
from robot_toolset_mcp.rap_visual import observation_result


class VisualTests(unittest.TestCase):
    def test_mount_and_live_camera_to_tcp_share_one_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'rgb.png'; Image.new('RGB',(640,480),'red').save(path)
            world_camera=np.eye(4); world_camera[:3,3]=[1,2,3]
            world_tcp=np.array([[0,-1,0,.5],[1,0,0,1],[0,0,1,2],[0,0,0,1.]])
            stamp=dict(timestamp_unix_ns='123',clock_id='sim')
            capture=dict(capture_id='c',episode_id='e',simulation_step=10)
            mount=dict(parent_frame='left.tcp',T_parent_camera=np.eye(4).tolist())
            rgb=dict(target=dict(instance_id='camera.front',capability='rgb'),path=str(path),encoding='png',**stamp)
            geometry=dict(target=dict(instance_id='camera.front',capability='camera_geometry'),**stamp,
                semantics=dict(calibration=dict(mount=mount,optical_frame_id='cam_head_optical')),
                values=dict(width=640,height=480,K=[[400,0,320],[0,400,240],[0,0,1]],
                    T_world_camera=world_camera.tolist(),**capture))
            state=dict(target=dict(instance_id='left',capability='state'),**stamp,
                values=dict(T_world_tcp=world_tcp.tolist(),tcp_frame='left.tcp',**capture))
            data=dict(samples=[rgb,geometry,state])
            result=observation_result(data)
            calibration=result.structuredContent['visual_feedback']['frames'][0]['camera_geometry']
            self.assertEqual(calibration['mount'],mount)
            expected=np.linalg.inv(world_tcp) @ world_camera
            self.assertTrue(np.allclose(calibration['T_tcp_camera']['left.tcp'],expected))
            self.assertNotIn('T_tcp_camera',geometry['values'])
            state['values']['capture_id']='different'
            rejected=observation_result(data).structuredContent['visual_feedback']
            self.assertEqual(rejected['status'],'unavailable')
            self.assertIn('one capture',rejected['error'])

    def test_pixels_and_state_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'rgb.png'
            Image.new('RGB', (800, 600), 'red').save(path)
            value = {'samples': [dict(target={'instance_id': 'camera.front', 'capability': 'rgb'},
                                      path=str(path), encoding='png'),
                                 dict(target={'instance_id': 'left', 'capability': 'state'}, values={'x': 1})]}
            result = observation_result(value)
            self.assertNotIn('visual_feedback', value)
            self.assertEqual(result.structuredContent['samples'], value['samples'])
            self.assertEqual(result.structuredContent['visual_feedback']['status'], 'ready')
            images = [c for c in result.content if c.type == 'image']
            self.assertEqual(len(images), 1)
            with Image.open(io.BytesIO(base64.b64decode(images[0].data))) as image:
                self.assertEqual(image.size, (640, 480))

    def test_invalid_or_absent_pixels_cannot_unlock_visual_gate(self):
        for samples in ([], [dict(path='/missing/rgb.jpg', encoding='jpg')]):
            result = observation_result({'samples': samples})
            self.assertEqual(result.structuredContent['visual_feedback']['status'], 'unavailable')
            self.assertEqual(result.structuredContent['visual_feedback']['id'], '')
            self.assertFalse(any(c.type == 'image' for c in result.content))

    def test_calibration_tracks_display_resize_and_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'rgb.png'; Image.new('RGB',(800,600),'red').save(path)
            geometry = dict(width=800,height=600,K=[[500,0,400],[0,500,300],[0,0,1]],capture_id='c')
            sample = dict(target=dict(instance_id='camera.front',capability='rgb'),path=str(path),encoding='png',timestamp_unix_ns='123')
            state = dict(target=dict(instance_id='camera.front',capability='camera_geometry'),values=geometry,timestamp_unix_ns='123')
            result = observation_result(dict(samples=[sample,state]))
            frame = result.structuredContent['visual_feedback']['frames'][0]
            self.assertEqual(frame['camera_geometry']['K'],[[400,0,319.90000000000003],[0,400,239.9],[0,0,1]])
            self.assertEqual(geometry['width'],800)
            state['timestamp_unix_ns']='124'
            self.assertEqual(observation_result(dict(samples=[sample,state])).structuredContent['visual_feedback']['status'],'unavailable')
