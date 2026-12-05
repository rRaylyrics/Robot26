import type { System0MediaSource, GroundingCamera, ObservationPayload } from './api';
import { system0ExecutionId } from './system0Execution';

const CAMERA_ROLE_ORDER: Record<string, number> = { left_wrist: 0, head: 1, right_wrist: 2 };
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

function hostKey(host: string): string {
  return host.trim().replace(/^\[|\]$/g, '').toLowerCase();
}

function isLoopbackHost(host: string): boolean {
  return LOOPBACK_HOSTS.has(host.toLowerCase()) || LOOPBACK_HOSTS.has(hostKey(host));
}

function urlHost(host: string): string {
  const bare = host.trim().replace(/^\[|\]$/g, '');
  return bare.includes(':') ? `[${bare}]` : bare;
}

/**
 * Adapter loopback URLs refer to the adapter host, not the browser. Use the
 * motion endpoint's host for a remote adapter, or the platform page's host
 * when motion itself uses loopback. Explicit non-loopback URLs stay intact.
 */
export function browserWhepUrl(rawUrl: string, motionAddr?: string): string {
  const raw = String(rawUrl || '').trim();
  if (!raw) return '';
  // The platform relay advertises a same-origin relative signaling path. That
  // path belongs to the page's own host; treating it as an adapter loopback URL
  // would silently redirect the browser to the robot host (or infer an external
  // Host). Only absolute/protocol-relative adapter URLs need host rewriting.
  if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw) && !raw.startsWith('//')) return raw;
  try {
    const parsed = new URL(raw, globalThis.location?.href);
    if (!isLoopbackHost(parsed.hostname)) return raw;
    const motion = String(motionAddr || '').trim();
    const motionHost = motion ? new URL(`http://${motion}`).hostname : '';
    const targetHost = motionHost && !isLoopbackHost(motionHost)
      ? motionHost
      : String(globalThis.location?.hostname || '').trim();
    if (!targetHost || isLoopbackHost(targetHost)) return raw;
    parsed.hostname = urlHost(targetHost);
    return parsed.toString();
  } catch {
    return raw;
  }
}

/** Camera slots belong to the observation protocol; stream URLs belong to adapters. */
export function system0Cameras(system0?: System0MediaSource | null) {
  const fallback: Array<{ id: GroundingCamera; stream_id: string; label: string; role: string; whep_url: string; mjpeg_url?: string }> = [
    { id: 'camera_left', stream_id: 'left_wrist_rgb', label: '左臂', role: 'left_wrist', whep_url: '' },
    { id: 'camera_front', stream_id: 'front_rgb', label: '正前方', role: 'head', whep_url: '' },
    { id: 'camera_right', stream_id: 'right_wrist_rgb', label: '右臂', role: 'right_wrist', whep_url: '' },
  ];
  // Adapter enumeration order is not the console layout. Keep the head camera
  // in the wider middle slot without changing any camera-to-stream mapping.
  const cameras = [...(system0?.camera_streams ?? fallback)].sort((a, b) =>
    (CAMERA_ROLE_ORDER[a.role] ?? 3) - (CAMERA_ROLE_ORDER[b.role] ?? 3),
  );
  return cameras.map((camera, channel) => ({
    id: camera.id, label: camera.label,
    displayLabel: 'display_label' in camera && typeof camera.display_label === 'string'
      ? camera.display_label : undefined,
    role: camera.role, channel,
    // Browser same-origin proxy: direct adapter MJPEG URLs often fail CORS /
    // mixed-content / remote-host fetch, causing "TypeError: Failed to fetch".
    // 场景 reset 期间不要清空流地址：MediaMTX 的 WHEP 会话还在，清空会让
    // CameraWall 直接显示「当前 System0 未提供实时视频流地址」并黑屏；
    // 保留旧 URL；场景／操作状态变化不代表媒体地址变化，不主动重建健康流。
    // A native v3 adapter may expose a direct MJPEG URL that the platform
    // frame pool cannot source; use it directly when absolute.
    mjpegUrl: camera.mjpeg_url
      ? (camera.mjpeg_url.startsWith('http') ? camera.mjpeg_url
        : `/media/mjpeg/${encodeURIComponent(camera.id)}`)
      : '',
    streamId: camera.stream_id, whepUrl: browserWhepUrl(camera.whep_url, system0?.motion_addr),
  }));
}

export function mediaSelectionKey(system0?: System0MediaSource | null): string {
  return JSON.stringify([system0ExecutionId(system0), system0?.motion_addr,
    system0Cameras(system0).map(({ id, streamId, whepUrl, mjpegUrl }) =>
      [id, streamId, whepUrl, mjpegUrl])]);
}

/** Keep a delayed observation from painting a newly selected RAP instance. */
export function rpcCameraFrames(observation: ObservationPayload, system0: System0MediaSource): Record<string, string> {
  if (observation.state === 'loading' && observation.code === 'environment_reset') return {};
  if (observation.error) throw new Error(observation.error);
  if (observation.cache?.stale) throw new Error('RAP 观测已过期');
  const key = observation.cache?.source_key;
  if (!key || key[0] !== system0ExecutionId(system0) || key[1] !== system0.motion_addr || key[2] !== system0.updated_at) return {};
  return Object.fromEntries(system0Cameras(system0).flatMap(camera => {
    const image = observation.images.find(item => item.stream_id === camera.streamId);
    return image && ['image/jpeg', 'image/png'].includes(image.media_type) && image.base64
      ? [[camera.id, `data:${image.media_type};base64,${image.base64}`]] : [];
  }));
}
