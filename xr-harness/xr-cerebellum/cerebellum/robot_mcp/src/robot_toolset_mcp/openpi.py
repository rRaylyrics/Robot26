"""OpenPI ndarray wire format; inference only, no robot control."""
import numpy as np
import msgpack
from PIL import Image
from websockets.sync.client import connect


def pack_array(value):
    if isinstance(value, np.ndarray):
        return {b'__ndarray__': True, b'data': value.tobytes(),
                b'dtype': value.dtype.str, b'shape': value.shape}
    raise TypeError(type(value).__name__)


def unpack_array(value):
    if b'__ndarray__' in value:
        return np.frombuffer(value[b'data'], dtype=np.dtype(value[b'dtype'])).reshape(value[b'shape'])
    if b'__npgeneric__' in value:
        return np.dtype(value[b'dtype']).type(value[b'data'])
    return value


def infer(uri, instruction, views, state, timeout_s):
    images = {}
    for name, path in views.items():
        with Image.open(path) as image:
            images[name] = np.asarray(image.convert('RGB')).transpose(2, 0, 1)
    with connect(uri, compression=None, max_size=16 * 1024 * 1024,
                 ping_interval=None, open_timeout=timeout_s, close_timeout=3) as ws:
        metadata = msgpack.unpackb(ws.recv(timeout=timeout_s), object_hook=unpack_array)
        if (metadata.get('state_dim'), metadata.get('action_dim'), metadata.get('action_horizon')) != (14, 14, 50):
            raise ValueError('OpenPI metadata must advertise state_dim=14, action_dim=14, action_horizon=50')
        ws.send(msgpack.packb({'images': images, 'state': np.asarray(state, dtype=np.float32),
                              'prompt': instruction}, default=pack_array))
        raw = ws.recv(timeout=timeout_s)
        if isinstance(raw, str):
            raise RuntimeError(raw)
        result = msgpack.unpackb(raw, object_hook=unpack_array)
    actions = np.asarray(result['actions'], dtype=float)
    if actions.shape != (50, 14) or not np.isfinite(actions).all():
        raise ValueError('OpenPI must return a finite 50x14 chunk')
    return {'actions': actions.tolist(), 'metadata': metadata}
