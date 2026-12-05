import { createServer } from 'node:http';

export const PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAACXBIWXMAAAPoAAAD6AG1e1JrAAAADElEQVQImWNgZGIGAAAOAAeCcsnOAAAAAElFTkSuQmCC';
export const STREAMS = ['camera_front', 'camera_left', 'camera_right'];

export function configuration(url) {
  return { cerebellumUrl: url, presetIds: ['xr-agent'], timeoutMs: 1000,
    maxResponseBytes: 1024 * 1024, maxFrameBytes: 1024 * 64, maxTextBytes: 16384,
    stateMaxAgeMs: 2000, imageMaxAgeMs: 2000, captureMaxSkewMs: 1000,
    requiredStreams: STREAMS, cameraLabels: { camera_front: '正前', camera_left: '左腕', camera_right: '右腕' },
    sceneRules: ['对象和目标从当前图像识别；不保留旧坐标。'] };
}

export function payloads(now = Date.now()) {
  const pose = { end_pose: [0, 0, 0, 0, 0, 0, 1], gripper: 0.3,
    gripper_effort: 0, joints_vel: [0, 0, 0, 0, 0, 0] };
  return {
    '/state': { busy: false, paused: false, human_hold: false, zeroing: { active: false },
      robot: { timestamp_unix_ms: now, backend: 'test', left: pose, right: pose, error: '' },
      secret_token: 'NEVER_INCLUDE_THIS' },
    '/obs': { observation_id: 'obs-test', captured_at_unix_ms: now,
      images: STREAMS.map(stream_id => ({ stream_id, media_type: 'image/png', timestamp_unix_ms: now, base64: PNG })) },
    '/cerebellum/system0': { selected: 'robot-test', vla_backend: 'test-vla',
      slave: { selected_profile: { available: true } },
      selected_profile: { label: 'Test robot', robot_description: { runtime_id: 'test', interfaces: ['GetState'],
        rap_capabilities: [{ instance_id: 'slave_left', capability: 'follow_trajectory', definition: { kind: 'action',
          profile: 'rap://test', input: { required: ['steps', 'control_dt_s'], properties: {
            control_dt_s: { minimum: .005, maximum: .1 }, interpolation: { minimum: 1, maximum: 20 },
          } } } }] } } },
    '/cerebellum/settings': { revision: 3, settings: { watcher_scheme: 'human', vla_backend: 'test-vla',
      vlm_api_key: 'NEVER_INCLUDE_THIS' } },
  };
}

export function aggregatePayload(values) {
  const { settings, revision } = values['/cerebellum/settings'];
  return { ok: true, sections: {
    robot: { state: values['/state'] }, frames: { what: 'current', frames: values['/obs'] },
    registries: { system0: values['/cerebellum/system0'] },
    settings: { revision, values: Object.fromEntries(Object.entries(settings).map(([key, value]) => [key, { value }])) },
  } };
}

export async function fakePlatform(handler) {
  const requests = [];
  const values = payloads();
  const server = createServer(async (req, res) => {
    requests.push({ method: req.method, path: req.url });
    if (handler && await handler(req, res, values, requests)) return;
    if (req.method !== 'GET' || !Object.hasOwn(values, req.url)) {
      res.writeHead(405).end(); return;
    }
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(values[req.url]));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  return { requests, values, url: `http://127.0.0.1:${server.address().port}`,
    close: () => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }) };
}

export function attachmentStore() {
  const saved = [];
  return { saved, async saveImage(value) {
    saved.push(value);
    return { attachmentId: `image-${saved.length}`, mediaType: value.mediaType,
      bytes: value.data.length, width: 1, height: 1, name: value.name };
  } };
}
