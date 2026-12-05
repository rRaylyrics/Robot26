"""Real RAP Runtime/adapter → MCP tools, with a no-physics worker."""
import asyncio
import os
from pathlib import Path
import tempfile
import unittest

from compact_rap_fixture import running
from robot_toolset_mcp.config import McpConfig
from robot_toolset_mcp.server import build_mcp


@unittest.skipUnless(os.environ.get('RAP_ROBODOJO_ROOT'), 'set RAP_ROBODOJO_ROOT')
class CalibrationIntegration(unittest.TestCase):
    def test_describe_and_rgb_tcp_without_depth(self):
        with running() as address, tempfile.TemporaryDirectory() as tmp:
            config=McpConfig(sam3_address='',pose_address='',grasp_address='',robot_address='',
                rap_endpoint=address, artifact_dir=Path(tmp), log_path=Path(tmp)/'audit.jsonl',
                policy_dir=Path(__file__).parents[1]/'policies')
            async def check():
                server=build_mcp(config)
                self.assertIn('not depth', server.instructions)
                for name in ('camera.front','camera.left_wrist','camera.right_wrist'):
                    description=(await server.call_tool('robot_describe',dict(
                        instance_id=name,capability='camera_geometry',section='semantics')))[1]['data']
                    self.assertEqual(description['calibration']['K'][0][0],400)
                    self.assertIn('T_parent_camera',description['calibration']['mount'])
                    stream=(await server.call_tool('robot_describe',dict(
                        instance_id=name,capability='rgb_stream',section='semantics')))[1]['data']
                    self.assertNotIn('RGBD', stream['synchronization'])
                with self.assertRaisesRegex(Exception, 'not one of'):
                    await server.call_tool('robot_describe',dict(
                        instance_id='camera.front',capability='depth',section='output'))
                result=(await server.call_tool('robot_get_obs',{})).structuredContent
                self.assertFalse(any(s['target']['capability']=='depth' for s in result['samples']))
                self.assertEqual(result['visual_feedback']['status'],'ready')
                state=next(s['values'] for s in result['samples'] if s['target']==dict(instance_id='left',capability='state'))
                self.assertAlmostEqual(state['T_world_tcp'][0][3]-state['T_world_eef'][0][3],.1)
                self.assertEqual(len(result['visual_feedback']['frames']),3)
                for frame in result['visual_feedback']['frames']:
                    geometry=frame['camera_geometry']
                    self.assertIn('mount',geometry)
                    self.assertAlmostEqual(geometry['T_tcp_camera']['left.tcp'][2][3],.1)
                    self.assertIn('right.tcp',geometry['T_tcp_camera'])
                with self.assertRaisesRegex(Exception, 'not valid under any'):
                    await server.call_tool('robot_get_obs',dict(targets=[dict(instance_id='camera.front',capability='depth')]))
            asyncio.run(check())
