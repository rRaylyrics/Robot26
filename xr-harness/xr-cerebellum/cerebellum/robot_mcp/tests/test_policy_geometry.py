import math

import numpy as np
import pytest

from robot_toolset_mcp.policy_geometry import triangulate


def views(point=(.07, .04, 1.2), count=3):
    result = []
    for x, yaw in [(-.2, .15), (.2, -.15), (.04, .08)][:count]:
        T = np.eye(4)
        c, s = math.cos(yaw), math.sin(yaw)
        T[:3, :3] = [[c, 0, s], [0, 1, 0], [-s, 0, c]]
        T[:3, 3] = [x, -.01*x, .03*x]
        K = np.array([[510, 2, 321], [0, 490, 239], [0, 0, 1]])
        p = K @ (T[:3, :3].T @ (np.asarray(point)-T[:3, 3]))
        result.append(dict(pixel=(p[:2]/p[2]).tolist(), K=K.tolist(), T_world_camera=T.tolist()))
    return result


@pytest.mark.parametrize('count', [2, 3])
def test_rotated_cameras_recover_known_point(count):
    output = triangulate(views(count=count))
    assert output['ok']
    assert output['point_world_m'] == pytest.approx([.07, .04, 1.2], abs=1e-10)
    assert max(output['reprojection_errors_px']) < 1e-9
    assert max(output['ray_distances_m']) < 1e-10


def test_noise_has_measured_error_and_mismatch_is_rejected():
    samples = views()
    samples[1]['pixel'][1] += .5
    output = triangulate(samples)
    assert output['ok'] and 0 < max(output['reprojection_errors_px']) < 1
    assert np.linalg.norm(np.array(output['point_world_m'])-[.07, .04, 1.2]) < .002
    samples[1]['pixel'][1] += 40
    output = triangulate(samples)
    assert not output['ok'] and output['point_world_m'] is None
    assert 'Reprojection' in output['reason']


def test_parallel_and_behind_camera_return_no_point():
    a = dict(pixel=[320, 240], K=[[500, 0, 320], [0, 500, 240], [0, 0, 1]], T_world_camera=np.eye(4).tolist())
    b = {**a, 'T_world_camera': np.eye(4).tolist()}
    b['T_world_camera'][0][3] = .2
    output = triangulate([a, b])
    assert not output['ok'] and output['point_world_m'] is None
    output = triangulate(views(point=[0, 0, -1]))
    assert not output['ok'] and output['point_world_m'] is None
    assert 'behind' in output['reason']


@pytest.mark.parametrize('bad', ['distortion', 'nonfinite', 'singular', 'nonrigid'])
def test_invalid_calibration_is_not_used(bad):
    samples = views()
    if bad == 'distortion': samples[0]['distortion_coefficients'] = [.1]
    if bad == 'nonfinite': samples[0]['pixel'][0] = float('nan')
    if bad == 'singular': samples[0]['K'][0] = [0, 0, 0]
    if bad == 'nonrigid': samples[0]['T_world_camera'][0][0] = 2
    with pytest.raises(ValueError): triangulate(samples)


@pytest.mark.parametrize('bad', ['reflection', 'negative_focal', 'projective_K', 'out_of_image', 'bad_size'])
def test_real_camera_coordinate_mistakes_are_rejected(bad):
    samples = views()
    if bad == 'reflection':
        T = np.array(samples[0]['T_world_camera'])
        T[:3, 0] *= -1  # Orthonormal but left-handed: not a camera rotation.
        samples[0]['T_world_camera'] = T.tolist()
    if bad == 'negative_focal': samples[0]['K'][0][0] *= -1
    if bad == 'projective_K': samples[0]['K'][2][0] = .01
    if bad == 'out_of_image':
        samples[0]['image_size'] = [640, 480]
        samples[0]['pixel'][0] = 640
    if bad == 'bad_size': samples[0]['image_size'] = [640, 0]
    with pytest.raises(ValueError): triangulate(samples)


def test_native_image_bounds_and_noisy_multiview_points():
    rng = np.random.default_rng(42)
    for _ in range(50):
        point = rng.uniform([-.12, -.1, .6], [.12, .1, 1.5])
        samples = views(point)
        for sample in samples:
            sample['image_size'] = [640, 480]
            sample['pixel'] = (np.array(sample['pixel']) + rng.normal(0, .15, 2)).tolist()
        result = triangulate(samples)
        assert result['ok']
        assert np.linalg.norm(np.asarray(result['point_world_m']) - point) < .005


def test_low_residual_is_not_correspondence_proof():
    samples = views(count=2)
    # A wrong image pair can exactly describe another point. The caller must
    # verify visual identity; the numeric helper must not claim confidence.
    wrong = views(point=[.09, .03, .8], count=2)
    for sample, other in zip(samples, wrong): sample['pixel'] = other['pixel']
    result = triangulate(samples)
    assert result['ok'] and max(result['reprojection_errors_px']) < 1e-9
    assert np.linalg.norm(np.asarray(result['point_world_m']) - [.07, .04, 1.2]) > .4
    assert 'confidence' not in result
