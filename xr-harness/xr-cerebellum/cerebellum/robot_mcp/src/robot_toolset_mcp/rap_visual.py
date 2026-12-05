"""Deliver RAP observation pixels through standard MCP content blocks."""
import base64
import copy
import hashlib
import io
import json
from pathlib import Path
import uuid

from PIL import Image
import numpy as np
from mcp.types import CallToolResult, ImageContent, TextContent
from .response import archive, compact


def observation_result(value, *, artifact_dir=None):
    value = copy.deepcopy(value)
    if artifact_dir is not None:
        value['full_result_artifact'] = archive(value, artifact_dir)
    content, frames, error = [], [], ''
    try:
        samples = [s for s in value.get('samples', [])
                   if s.get('path') and s.get('encoding', '').lower() in ('jpeg', 'jpg', 'png')]
        if not samples:
            raise ValueError('No RGB pixels in this observation; read robot_get_obs with RGB before motion.')
        if len(samples) > 12:
            raise ValueError('Too many image samples')
        for sample in samples:
            data = Path(sample['path']).read_bytes()
            if len(data) > 2_000_000:
                raise ValueError('Image exceeds 2 MB')
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                native_size = image.size
                image = image.convert('RGB')
                image.thumbnail((640, 480))
                buffer = io.BytesIO()
                image.save(buffer, format='JPEG', quality=80)
            pixels = buffer.getvalue()
            frame = {'camera': sample['target']['instance_id'], 'path': sample['path'],
                     'timestamp_unix_ns': sample.get('timestamp_unix_ns'),
                     'sha256': hashlib.sha256(pixels).hexdigest(), 'mime_type': 'image/jpeg'}
            frame['width'], frame['height'] = image.size
            frame['native_width'], frame['native_height'] = native_size
            geometry_samples = [g for g in value.get('samples', [])
                if g.get('target', {}).get('instance_id') == sample['target']['instance_id']
                and g.get('target', {}).get('capability') == 'camera_geometry']
            if geometry_samples:
                if len(geometry_samples) != 1:
                    raise ValueError('Duplicate camera geometry')
                g = geometry_samples[0]
                calibration = {**copy.deepcopy(g.get('semantics', {}).get('calibration', {})),
                               **copy.deepcopy(g['values'])}
                if (str(g.get('timestamp_unix_ns')) != str(sample.get('timestamp_unix_ns'))
                    or g.get('clock_id') != sample.get('clock_id')
                    or (calibration['width'], calibration['height']) != native_size):
                    raise ValueError('Camera geometry does not match RGB capture')
                sx, sy = image.width / native_size[0], image.height / native_size[1]
                K = calibration['K']
                K[0] = [sx * K[0][0], sx * K[0][1], sx * (K[0][2] + .5) - .5]
                K[1] = [sy * K[1][0], sy * K[1][1], sy * (K[1][2] + .5) - .5]
                calibration.update(width=image.width, height=image.height,
                    image_transform='PIL thumbnail; pixel-center mapping',
                    native_to_display=[[sx, 0, (sx-1)/2], [0, sy, (sy-1)/2], [0, 0, 1]])
                transforms = {}
                for state in value.get('samples', []):
                    tcp = state.get('values', {})
                    if 'T_world_tcp' not in tcp:
                        continue
                    if (str(state.get('timestamp_unix_ns')) != str(g.get('timestamp_unix_ns'))
                            or state.get('clock_id') != g.get('clock_id')
                            or any(tcp.get(k) is None or tcp[k] != calibration.get(k)
                                   for k in ('capture_id', 'episode_id', 'simulation_step'))):
                        raise ValueError('TCP and camera geometry do not share one capture')
                    transforms[tcp['tcp_frame']] = np.linalg.solve(
                        np.asarray(tcp['T_world_tcp']), np.asarray(calibration['T_world_camera'])).tolist()
                if transforms:
                    calibration['T_tcp_camera'] = transforms
                frame['camera_geometry'] = calibration
            frames.append(frame)
            content.extend([TextContent(type='text', text=json.dumps({'camera': frame['camera'],
                                'frame': len(frames) - 1, 'width': image.width, 'height': image.height})),
                            ImageContent(type='image', mimeType='image/jpeg',
                                         data=base64.b64encode(pixels).decode())])
    except Exception as exc:
        content, frames, error = [], [], str(exc)
    episodes = {s.get('values', {}).get('episode_id') for s in value.get('samples', [])
                if s.get('values', {}).get('episode_id')}
    value['visual_feedback'] = {'id': uuid.uuid4().hex if frames else '',
        'status': 'ready' if frames else 'unavailable', 'source': 'observation',
        'frames': frames, 'error': error,
        'episode_id': next(iter(episodes)) if len(episodes) == 1 else None}
    # Geometry for displayed RGB lives once beside its frame, including resized K
    # and same-capture TCP transforms. Explicit geometry-only reads keep samples.
    cameras = {f['camera'] for f in frames if 'camera_geometry' in f}
    value['samples'] = [s for s in value.get('samples', []) if not (
        s.get('target', {}).get('instance_id') in cameras and
        s.get('target', {}).get('capability') == 'camera_geometry')]
    for sample in value['samples']:
        if sample.get('target', {}).get('capability') == 'camera_geometry':
            sample['values'] = {**sample.get('semantics', {}).get('calibration', {}),
                                **sample.get('values', {})}
    value = compact(value)
    return CallToolResult(content=[TextContent(type='text', text=json.dumps(value))] + content,
                          structuredContent=value)
