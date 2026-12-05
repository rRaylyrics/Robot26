from rap.tests.support.client_helpers import read_frame
from types import SimpleNamespace
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
import numpy as np
import pytest
from rap.adapters.robodojo.camera_geometry import inspect_camera as raw_inspect_camera, camera_metadata, calibration, pose_matrix, camera_descriptions

class Camera:
    def get_resolution(self): return (640, 480)
    def get_intrinsics_matrix(self): return np.array([[400, 0, 320], [0, 400, 240], [0, 0, 1]])
    def get_current_frame(self):
        return {'CameraParams': {'cameraProjection': np.diag([800/640, 800/480, -1, 0])}}
    def get_view_matrix_ros(self):
        T = np.eye(4); T[:3, 3] = [-1, -2, -3]; return T
    def get_lens_distortion_model(self): return 'pinhole'

def inspect_camera(camera, origin):
    return raw_inspect_camera(camera, origin, camera.get_current_frame().get('CameraParams'))


def render_parameters():
    return {name: SimpleNamespace(get_data=lambda: Camera().get_current_frame()['CameraParams'])
            for name in ('cam_head', 'cam_left_wrist', 'cam_right_wrist')}


def test_optical_pose_and_environment_origin():
    r = inspect_camera(Camera(), [1, 1, 1])
    assert np.allclose(np.array(r['T_world_camera'])[:3, 3], [0, 1, 2])
    assert r['distortion_model'] == 'none'
    for p in ([.1, .2, 1], [-.2, .1, 2]):
        T = np.array(r['T_world_camera']); world = T @ [*p, 1]
        q = np.linalg.inv(T) @ world
        assert np.allclose(q[:3], p)

def test_unknown_projection_rejected():
    c = Camera(); c.get_lens_distortion_model = lambda: 'fisheye'
    with pytest.raises(ValueError, match='projection'): inspect_camera(c, [0,0,0])

def test_render_projection_overrides_inconsistent_usd_aperture():
    c = Camera()
    c.get_intrinsics_matrix = lambda: np.array([[288,0,320],[0,336,240],[0,0,1]])
    projection = np.diag([576/640,576/480,-1,0])
    projection[2,0], projection[2,1] = .1, -.2
    c.get_current_frame = lambda: {'CameraParams': {'cameraProjection': projection.ravel()}}
    assert np.allclose(inspect_camera(c,[0,0,0])['K'], [[288,0,288],[0,288,192],[0,0,1]])

def test_missing_render_projection_does_not_use_wrong_sdk_intrinsics():
    c = Camera(); c.get_current_frame = lambda: {}
    with pytest.raises(ValueError, match='not ready'): inspect_camera(c,[0,0,0])

def test_metadata_has_common_capture_and_live_poses():
    c = Camera()
    env = SimpleNamespace(_rap_camera_params=render_parameters(), camera_manager=SimpleNamespace(camera_names=[['cam_head','cam_left_wrist','cam_right_wrist']], cameras=[[c,c,c]]), robot_manager=SimpleNamespace(scene=SimpleNamespace(env_origins=[[0,0,0]])))
    r = camera_metadata(env, episode_id='e1', simulation_step=10, capture_id='c1')
    assert len(r) == 3
    assert all(v['capture_id']=='c1' and v['simulation_step']==10 for v in r.values())
    c.get_view_matrix_ros = lambda: np.eye(4)
    r2 = camera_metadata(env, episode_id='e1', simulation_step=11, capture_id='c2')
    assert r2['camera.wrist1']['T_world_camera'] != r['camera.wrist1']['T_world_camera']

def test_rap_camera_geometry_and_pixels_share_one_snapshot():
    import base64
    from rap.adapters.robodojo.adapter import RoboDojoAdapter
    from rap.protocol import rap_pb2 as pb
    from rap.model import dictionary
    calls=[]
    def call(method, **kwargs):
        calls.append((method,kwargs))
        return dict(timestamp_unix_ns=123, arms={}, images={'camera.front':base64.b64encode(b'jpeg').decode()},
                    camera_geometry={'camera.front':dict(K=[[1,0,0],[0,1,0],[0,0,1]],capture_id='capture',simulation_step=10)})
    adapter=RoboDojoAdapter(SimpleNamespace(info=FakeWorker.info,call=call))
    samples=adapter.read([pb.TargetRef(instance_id='camera.front',capability=c) for c in ['rgb','camera_geometry']])
    assert len(calls)==1 and calls[0]==('snapshot',{'images':True,'geometry':True,'depth':False})
    assert samples[0].timestamp_unix_ns==samples[1].timestamp_unix_ns==123
    assert dictionary(samples[1].values)['capture_id']=='capture'


def test_fixed_mount_is_invariant_when_parent_moves():
    parent = pose_matrix([1,2,3,0,0,np.sin(.4),np.cos(.4)])
    mount = pose_matrix([.02,-.03,.1,np.sin(.2),0,0,np.cos(.2)])
    record = inspect_camera(Camera(), [0,0,0])
    record['T_world_camera'] = (parent @ mount).tolist()
    first = calibration(record, 'left.tcp', parent)
    moved = pose_matrix([-2,1,.4,0,np.sin(.3),0,np.cos(.3)])
    record['T_world_camera'] = (moved @ mount).tolist()
    second = calibration(record, 'left.tcp', moved)
    assert np.allclose(first['mount']['T_parent_camera'], mount)
    assert np.allclose(second['mount']['T_parent_camera'], mount)
    assert 'T_world_camera' not in first
    assert first['K'] == record['K']


@pytest.mark.parametrize("joint_kind", ["direct", "fixed", "revolute", "disabled"])
def test_describe_reads_actual_usd_parent_and_sdk_optics(monkeypatch, joint_kind):
    import sys
    origin = np.array([10,20,30])
    parent = pose_matrix([11,22,33,0,0,np.sin(.4),np.cos(.4)])
    mount = pose_matrix([.03,.04,.05,0,0,0,1])
    camera = Camera()
    camera.get_view_matrix_ros = lambda: np.linalg.inv(parent @ mount)
    names = ['cam_head','cam_left_wrist','cam_right_wrist']
    robots = [SimpleNamespace(robot_name=arm, ee_link_name='tool') for arm in ('left','right')]
    env = SimpleNamespace(_rap_camera_params=render_parameters(), camera_manager=SimpleNamespace(
        camera_names=[names], cameras=[[Camera(),camera,camera]],
        camera_config={name:SimpleNamespace(camera={'mount_link':link}) for name,link in
            zip(names,[None,*[f'robot{i}/'+('tool' if joint_kind=='direct' else 'camera') for i in range(2)]])}), robot_manager=SimpleNamespace(
        scene=SimpleNamespace(env_origins=[origin]), robot_list=robots,
        robot_key=[SimpleNamespace(root_physx_view=SimpleNamespace(prim_paths=[f'/World/envs/env_0/robot{i}'])) for i in range(2)]))
    paths=[]
    class Joint:
        def __init__(self, a, b): self.a, self.b = a, b
        def IsA(self, cls): return joint_kind != 'revolute'
        def GetJointEnabledAttr(self): return SimpleNamespace(Get=lambda:joint_kind!='disabled')
        def GetBody0Rel(self): return SimpleNamespace(GetTargets=lambda:[self.a])
        def GetBody1Rel(self): return SimpleNamespace(GetTargets=lambda:[self.b])
    prefix='/World/envs/env_0/'
    joints=[Joint(prefix+f'robot{i}/'+a,prefix+f'robot{i}/'+b)
            for i in range(2) for a,b in [('tool','camera_base'),('camera_base','camera')]]
    stage=SimpleNamespace(GetPrimAtPath=lambda path: paths.append(path) or path,
                          Traverse=lambda:joints)
    monkeypatch.setitem(sys.modules,'pxr',SimpleNamespace(
        Usd=SimpleNamespace(TimeCode=SimpleNamespace(Default=lambda:0)),
        UsdPhysics=SimpleNamespace(FixedJoint=lambda prim:prim),
        UsdGeom=SimpleNamespace(Xformable=lambda prim:SimpleNamespace(ComputeLocalToWorldTransform=lambda t:parent.T))))
    monkeypatch.setitem(sys.modules,'isaacsim.core.utils.stage',SimpleNamespace(get_current_stage=lambda:stage))
    tools={a:dict(T_eef_tcp=np.eye(4).tolist(),definition='test grasp TCP') for a in ('left','right')}
    tools['left']['T_eef_tcp'][0][3]=.15
    cameras,tcps=camera_descriptions(env,robots,tools)
    expected='arm1.tcp' if joint_kind in ('direct','fixed') else 'robot0/camera'
    assert cameras['camera.wrist1']['mount']['parent_frame']==expected
    assert cameras['camera.front']['mount']['parent_frame']=='environment_world'
    assert cameras['camera.wrist1']['optical_frame_id']=='cam_left_wrist_optical'
    expected_mount=np.linalg.inv(tools['left']['T_eef_tcp'])@mount if joint_kind in ('direct','fixed') else mount
    assert np.allclose(cameras['camera.wrist1']['mount']['T_parent_camera'],expected_mount)
    assert tcps['arm1']['eef_link']=='tool'
    link='tool' if joint_kind in ('direct','fixed') else 'camera'
    assert paths==[prefix+f'robot{i}/'+link for i in range(2)]


def test_wire_describe_static_calibration_and_read_dynamic_transform():
    import asyncio
    from rap.adapters.robodojo.tests.test_robodojo import running
    from rap.model import dictionary
    from rap.protocol import rap_pb2 as pb
    async def run():
        async with running(FakeWorker()) as (_,client):
            desc=await client.describe(pb.DescribeRequest())
            caps={(c.instance_id,c.capability):dictionary(c.definition.semantics) for c in desc.capabilities}
            for camera in ('camera.front','camera.wrist1','camera.wrist2'):
                static=caps[camera,'camera_geometry']['calibration']
                assert static['K'][0][0]==400 and len(static['mount']['T_parent_camera'])==4
                assert 'T_world_camera' not in static
            assert caps['arm1','state']['tcp_frame']=='arm1.tcp'
            frame=await read_frame(client, targets=[pb.TargetRef(instance_id=i,capability=c) for i,c in
                [('arm1','state'),('camera.wrist1','camera_geometry')]])
            tcp,camera=[dictionary(s.values) for s in frame.samples]
            assert tcp['capture_id']==camera['capture_id']
            assert np.allclose(np.linalg.inv(tcp['T_world_tcp']) @ camera['T_world_camera'],
                caps['camera.wrist1','camera_geometry']['calibration']['mount']['T_parent_camera'])
    asyncio.run(run())
def test_loaded_bases_and_explicit_virtual_midpoint_preserve_environment_origin():
    from types import SimpleNamespace
    from rap.adapters.robodojo.camera_geometry import base_references
    robots = [object(), object()]
    roots = [SimpleNamespace(data=SimpleNamespace(root_pos_w=[[x, 19.55, .765]],
        root_quat_w=[[np.sqrt(.5), 0, 0, np.sqrt(.5)]])) for x in (9.7, 10.3)]
    manager = SimpleNamespace(scene=SimpleNamespace(env_origins=[[10,20,0]]), robot_list=robots, robot_key=roots)
    bases, body = base_references(SimpleNamespace(robot_manager=manager), robots)
    assert bases[0][:3,3] == pytest.approx([-.3,-.45,.765])
    assert body[:3,3] == pytest.approx([0,-.45,.765])
    assert body[:3,:3] == pytest.approx(bases[0][:3,:3])
    roots[0].data.root_quat_w = [[0,0,0,0]]
    with pytest.raises(ValueError,match='quaternion'):
        base_references(SimpleNamespace(robot_manager=manager),robots)
