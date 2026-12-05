import os
import numpy as np
import pytest
from rap.adapters.robodojo.grasp_geometry import contact_center, describe_grasp


def test_contact_center_uses_innermost_face_and_area_not_vertex_average():
    # Two differently sized triangles: duplicate tessellation must not change centroid.
    face=np.array([[[0,0,0],[2,0,0],[0,0,1]],[[2,0,0],[2,0,1],[0,0,1]]],float)
    back=face.copy();back[:,:,1]=1
    assert np.allclose(contact_center(np.concatenate([face,back]),[0,-1,0]),[1,0,.5])
    moved=face+[3,4,5]
    assert np.allclose(contact_center(moved,[0,-1,0]),[4,4,5.5])


def test_missing_contact_face_does_not_invent_tool_offset():
    with pytest.raises(ValueError,match='contact face'):
        contact_center([[[0,0,0],[1,0,0],[0,1,0]]],[0,1,0])


def test_asset_geometry_transform_is_from_joints_not_authored_link_world_pose():
    path=os.environ.get('ROBODOJO_ASSET_USD')
    if not path:pytest.skip('set ROBODOJO_ASSET_USD for read-only official asset check')
    from pxr import Usd,UsdGeom
    stage=Usd.Stage.Open(path);root=str(stage.GetDefaultPrim().GetPath())
    first=describe_grasp(stage,root,['joint7','joint8'],[0,0],'link6')
    assert first['source'].startswith('RAP-derived')
    assert len(first['contacts'])==2
    from rap.adapters.robodojo.grasp_geometry import jaw_opening
    assert first['jaw_opening']['joint_coefficients'] == pytest.approx([1, 1])
    assert jaw_opening(first, [.017, .019]) - jaw_opening(first, [.007, .009]) == pytest.approx(.020)
    assert .087 < jaw_opening(first, [.044, .044]) < .089
    # Mutate only the anonymous session layer; never save the official asset.
    stage.SetEditTarget(stage.GetSessionLayer())
    prim=stage.GetPrimAtPath(root+'/link7')
    xform=UsdGeom.Xformable(prim);xform.ClearXformOpOrder();xform.AddTranslateOp().Set((1,2,3))
    changed=describe_grasp(stage,root,['joint7','joint8'],[0,0],'link6')
    assert np.allclose(changed['T_eef_tcp'],first['T_eef_tcp'])
    # Unequal *reference* joint values change the reference midpoint predictably.
    other=describe_grasp(stage,root,['joint7','joint8'],[.01,.03],'link6')
    assert not np.allclose(other['T_eef_tcp'],first['T_eef_tcp'])


def test_asset_fingertip_extent_and_opening_bounds_preserve_tcp():
    path = os.environ.get('ROBODOJO_ASSET_USD')
    if not path:
        pytest.skip('set ROBODOJO_ASSET_USD for official finger geometry')
    from pxr import Usd, UsdGeom, Gf
    stage = Usd.Stage.Open(path)
    root = str(stage.GetDefaultPrim().GetPath())
    geometry = describe_grasp(stage, root, ['joint7', 'joint8'], [0, 0], 'link6')
    # Previously validated grasp TCP must not become a fingertip TCP.
    assert np.allclose(np.asarray(geometry['T_eef_tcp'])[:3, 3],
                       [.14933504703616873, -.000002000480890274048, -.0008539872315003749], atol=1e-10)
    assert geometry['fingertip_extent']['offset_m'] == pytest.approx(.008234957427027068)
    # Real downward pose: TCP at z=.766 puts tips below table z=.765.
    from rap.adapters.robodojo.camera_geometry import pose_matrix
    T = pose_matrix([0, 0, .766, -.5, .5, .5, .5])
    for contact in geometry['contacts']:
        bounds = np.array(contact['collision_bounds_tcp_at_reference']) + np.array(contact['opening_axis_tcp']) * .044
        corners = np.array([[x,y,z] for x in bounds[:,0] for y in bounds[:,1] for z in bounds[:,2]])
        world = corners @ T[:3,:3].T + T[:3,3]
        assert world[:,2].min() == pytest.approx(.766-geometry['fingertip_extent']['offset_m'])
    # A changed asset must change the reported extent, not retain a constant 8 mm.
    stage.SetEditTarget(stage.GetSessionLayer())
    for contact in geometry['contacts']:
        for mesh_path in contact['mesh_paths']:
            mesh = UsdGeom.Mesh(stage.GetPrimAtPath(mesh_path))
            points = mesh.GetPointsAttr().Get()
            mesh.GetPointsAttr().Set([Gf.Vec3f(2*p[0], p[1], p[2]) for p in points])
    changed = describe_grasp(stage, root, ['joint7','joint8'], [0,0], 'link6')
    assert changed['fingertip_extent']['offset_m'] == pytest.approx(2*geometry['fingertip_extent']['offset_m'], abs=1e-7)


def test_total_jaw_gap_uses_both_joints_and_projected_asset_offset():
    from rap.adapters.robodojo.grasp_geometry import jaw_opening
    geometry = {'jaw_opening': {'reference_gap_m': .002,
        'reference_joint_positions_m': [.001, .003], 'joint_coefficients': [1., -1.]}}
    assert jaw_opening(geometry, [.011, -.017]) == pytest.approx(.032)
    assert jaw_opening(geometry, [-.01, .01]) == 0
