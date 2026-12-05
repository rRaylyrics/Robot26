export function resolveStartupConfig(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new TypeError('startup config required');
  if (!['off', 'low'].includes(raw.reasoningEffort)) throw new TypeError('startup.reasoningEffort must be off or low');
  return structuredClone(raw);
}

export function snapshotFresh(snapshot, config, now = Date.now()) {
  const recent = (stamp, limit) => Number.isFinite(stamp)
    && now-stamp >= -config.captureMaxSkewMs && now-stamp <= limit;
  return snapshot.bundle.issues.length === 0
    && recent(snapshot.bundle.robot.timestamp_unix_ms, config.stateMaxAgeMs)
    && snapshot.frames.length > 0
    && snapshot.frames.every(frame => recent(frame.timestamp_unix_ms, config.imageMaxAgeMs));
}

export async function readCurrent(config, path, signal) {
  const response = await fetch(config.cerebellumUrl + path, {
    method: 'GET', redirect: 'error', signal: AbortSignal.any([signal, AbortSignal.timeout(config.timeoutMs)]),
  });
  if (!response.ok) { await response.body?.cancel(); throw new Error(`HTTP ${response.status}`); }
  const reader = response.body.getReader(), chunks = []; let bytes = 0;
  try {
    for (;;) {
      const part = await reader.read(); if (part.done) break;
      bytes += part.value.length;
      if (bytes > config.maxResponseBytes) { await reader.cancel(); throw new Error('response exceeds byte limit'); }
      chunks.push(part.value);
    }
  } finally { reader.releaseLock(); }
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

export function startupDenial(state, device, expectedDevice, config, now = Date.now()) {
  const age = now - state?.robot?.timestamp_unix_ms;
  if (!Number.isFinite(age) || age < -config.captureMaxSkewMs || age > config.stateMaxAgeMs) return 'fresh robot state unavailable';
  if (state.robot.error || state.busy !== false || state.paused !== false
    || state.human_hold !== false || state.zeroing?.active !== false) return 'robot busy, held, paused or unavailable';
  if (!expectedDevice || executionDeviceId(device) !== expectedDevice
    || (device.execution_profile ?? device.selected_profile)?.discovery_error || device.slave?.selected_profile?.available !== true
    || (state.robot.device_id && state.robot.device_id !== expectedDevice)) return 'device changed or unavailable';
}

export function executionDeviceId(device) {
  if (Object.hasOwn(device ?? {}, 'execution')) return device.execution;
  if (Object.hasOwn(device?.slave ?? {}, 'system0')) return device.slave.system0;
  return device?.selected;
}
