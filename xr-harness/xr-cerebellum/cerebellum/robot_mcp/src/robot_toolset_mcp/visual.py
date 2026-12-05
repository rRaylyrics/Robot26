"""Deliver actual pixels as MCP image blocks, keeping JSON and motion outcomes separate."""
import base64
import copy
import hashlib
import io
import json
import uuid
from pathlib import Path

from PIL import Image
from mcp.types import CallToolResult, ImageContent, TextContent
from .response import archive, compact


def visual_result(value, *, observation=False, source='action_recording',
                  artifact_dir=None, frame_selection='keyframes', include_images=True):
    if observation:
        from .rap_visual import observation_result
        return observation_result(value, artifact_dir=artifact_dir)
    value = copy.deepcopy(value)
    if artifact_dir is not None and 'full_result_artifact' not in value:
        value['full_result_artifact'] = archive(value, artifact_dir)
    images, frames, error = [], [], ''
    recording = value.get('result', {}).get('recording', {})
    raw_frames = recording.pop('keyframes', [])
    if not include_images:
        value['visual_feedback'] = {'status': 'not_requested', 'source': source,
                                    'recording_id': recording.get('recording_id')}
        value = compact(value)
        return CallToolResult(content=[TextContent(type='text', text=json.dumps(value))], structuredContent=value)
    try:
        if frame_selection == 'last':
            last = {}
            for frame in raw_frames:
                camera = frame['camera']
                if camera not in last or frame.get('frame_index', frame.get('time_s', 0)) >= last[camera].get('frame_index', last[camera].get('time_s', 0)):
                    last[camera] = frame
            raw_frames = list(last.values())
        if observation:
            raw_frames = [dict(camera=s['target']['instance_id'], path=s['path'],
                               timestamp_unix_ns=s.get('timestamp_unix_ns'))
                          for s in value.get('samples', []) if s.get('path') and s.get('encoding') in ('jpeg', 'jpg', 'png')]
        if not raw_frames:
            raise ValueError(recording.get('keyframe_error') or 'No image pixels available.')
        if len(raw_frames) > 12:
            raise ValueError('Too many visual frames')
        for item in raw_frames:
            frame = dict(item)
            encoded = frame.pop('data_base64', None)
            data = base64.b64decode(encoded, validate=True) if encoded else Path(frame['path']).read_bytes()
            if len(data) > 2_000_000:
                raise ValueError('Image exceeds 2 MB')
            if frame.get('sha256') and hashlib.sha256(data).hexdigest() != frame['sha256']:
                raise ValueError('Keyframe checksum mismatch')
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                native_size = (frame.get('native_width', image.width),
                               frame.get('native_height', image.height))
                image = image.convert('RGB')
                image.thumbnail((640, 480))
                buffer = io.BytesIO()
                image.save(buffer, format='JPEG', quality=80)
            pixels = buffer.getvalue()
            frame['sha256'] = hashlib.sha256(pixels).hexdigest()
            frame['mime_type'] = 'image/jpeg'
            frame['width'], frame['height'] = image.size
            frame['native_width'], frame['native_height'] = native_size
            sx, sy = image.width / native_size[0], image.height / native_size[1]
            frame['native_to_display'] = [[sx, 0, (sx-1)/2], [0, sy, (sy-1)/2], [0, 0, 1]]
            frames.append(frame)
            images.extend([TextContent(type='text', text=json.dumps({k: frame[k] for k in
                               ('camera', 'time_s', 'frame_index', 'width', 'height') if k in frame})),
                           ImageContent(type='image', mimeType='image/jpeg', data=base64.b64encode(pixels).decode())])
        if not observation:
            expected = {f['camera'] for f in recording.get('files', [])}
            if recording.get('status') != 'saved' or not expected or {f['camera'] for f in frames} != expected:
                raise ValueError('Action recording is incomplete')
    except Exception as exc:
        images, frames, error = [], [], str(exc)
    episodes = {s.get('values', {}).get('episode_id') for s in value.get('samples', []) if s.get('values', {}).get('episode_id')}
    observation_episode = next(iter(episodes)) if len(episodes) == 1 else None
    value['visual_feedback'] = dict(id=uuid.uuid4().hex if frames else '',
        status='ready' if frames else 'unavailable', source='observation' if observation else source,
        recording_id=recording.get('recording_id'), episode_id=observation_episode if observation else recording.get('episode_id'),
        frames=frames, error=error)
    value = compact(value)
    content = [TextContent(type='text', text=json.dumps(value, ensure_ascii=False))] + images
    # A returned robot outcome is data, even when status=failed. DSH discards image
    # blocks on MCP isError; reserve that flag for invocation/transport failures.
    return CallToolResult(content=content, structuredContent=value)
