"""Read a worker's saved clips from an explicitly configured read-only mount."""
import base64
import json
import math
from pathlib import Path

from mcp.types import CallToolResult, TextContent

from .visual import visual_result


def _json(value):
    return CallToolResult(content=[TextContent(type='text', text=json.dumps(value))], structuredContent=value)


def _inside(root, path):
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('Recording path leaves the configured directory')
    return resolved


def _manifest(root, directory):
    path = _inside(root, directory / 'recording.json')
    value = json.loads(path.read_text())
    if value.get('recording_id') != directory.name:
        raise ValueError('Recording ID does not match its directory')
    return value


def _summary(value):
    return {k: value.get(k) for k in ('recording_id', 'episode_id', 'action_id',
            'status', 'error', 'fps', 'timebase')} | {
        'cameras': [f['camera'] for f in value.get('files', [])],
        'duration_s': max((f.get('duration_s', 0) for f in value.get('files', [])), default=0)}


def review_recording(root, recording_id='', *, camera='', start_s=0, end_s=None,
                     frame_count=3, offset=0, limit=10):
    if root is None:
        raise ValueError('Configure mcp.rap_recording_dir with a read-only recordings mount')
    root = Path(root).resolve(strict=True)
    if not 1 <= frame_count <= 4 or not 1 <= limit <= 20 or offset < 0:
        raise ValueError('Invalid frame count or pagination')
    if not math.isfinite(start_s) or start_s < 0 or (end_s is not None and
            (not math.isfinite(end_s) or end_s <= start_s)):
        raise ValueError('Require 0 <= start_s < end_s')
    if not recording_id:
        paths = sorted(root.glob('*/recording.json'), key=lambda p: (p.stat().st_mtime_ns, str(p)), reverse=True)
        items = []
        for path in paths[offset:offset + limit]:
            try:
                items.append(_summary(_manifest(root, path.parent)))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                items.append({'recording_id': path.parent.name, 'status': 'unavailable', 'error': str(exc)})
        return _json({'recordings': items, 'total': len(paths),
                      'next_offset': offset + limit if offset + limit < len(paths) else None})
    if Path(recording_id).name != recording_id or recording_id in ('.', '..'):
        raise ValueError('Use a recording_id from the recording list')
    directory = _inside(root, root / recording_id)
    recording = _manifest(root, directory)
    files = [f for f in recording.get('files', []) if not camera or f['camera'] == camera]
    if not files:
        raise ValueError('Recording has no saved video for the selected camera')
    if len(files) * frame_count > 12:
        raise ValueError('Select one camera to return at most 12 frames')
    # Manifest paths are in the RAP container; only their filenames map into this mount.
    recording = {k: v for k, v in recording.items() if k not in ('keyframes', 'keyframe_error')}
    recording['files'] = files
    frames, error = [], ''
    import cv2
    try:
        for video in files:
            path = _inside(directory, directory / Path(video['path']).name)
            if not path.is_file():
                raise ValueError(f'Missing saved video: {path.name}')
            capture = cv2.VideoCapture(str(path))
            try:
                count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
                fps = capture.get(cv2.CAP_PROP_FPS)
                if not capture.isOpened() or count <= 0 or not math.isfinite(fps) or fps <= 0:
                    raise ValueError(f'Cannot decode {video["camera"]}')
                first = math.ceil(start_s * fps)
                last = min(count - 1, math.floor(end_s * fps)) if end_s is not None else count - 1
                if first > last:
                    raise ValueError(f'Time interval contains no frames for {video["camera"]}')
                indices = sorted({round(first + (last - first) * n / max(1, frame_count - 1))
                                  for n in range(frame_count)})
                for index in indices:
                    capture.set(cv2.CAP_PROP_POS_FRAMES, index)
                    ok, image = capture.read()
                    if not ok:
                        raise ValueError(f'Cannot decode {video["camera"]} frame {index}')
                    height, width = image.shape[:2]
                    scale = min(1, 640 / width, 480 / height)
                    if scale < 1:
                        image = cv2.resize(image, (round(width * scale), round(height * scale)))
                    ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    if not ok:
                        raise ValueError('Cannot encode historical frame')
                    frames.append({'camera': video['camera'], 'frame_index': index,
                        'time_s': index / fps, 'data_base64': base64.b64encode(encoded).decode()})
            finally:
                capture.release()
    except (OSError, ValueError, cv2.error) as exc:
        frames, error = [], str(exc)
    recording.update(keyframes=frames, keyframe_error=error)
    return visual_result({'historical': True, 'current_observation': False,
        'interval': {'start_s': start_s, 'end_s': end_s},
        'result': {'recording': recording}}, source='historical_recording')
