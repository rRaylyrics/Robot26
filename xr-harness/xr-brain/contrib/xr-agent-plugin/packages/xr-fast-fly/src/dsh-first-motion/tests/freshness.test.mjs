import test from 'node:test';
import assert from 'node:assert/strict';
import { snapshotFresh } from '../startup.mjs';

test('child setup latency can expire evidence even when its collection-time issues were empty', () => {
  const limits = { captureMaxSkewMs: 1000, stateMaxAgeMs: 2000, imageMaxAgeMs: 2000 };
  const snapshot = { bundle: { issues: [], robot: { timestamp_unix_ms: 10000 } },
    frames: [{ timestamp_unix_ms: 10000 }, { timestamp_unix_ms: 10000 }] };
  assert.equal(snapshotFresh(snapshot, limits, 10500), true);
  assert.equal(snapshotFresh(snapshot, limits, 12500), false);
  assert.deepEqual(snapshot.bundle.issues, []);
  snapshot.bundle.robot.timestamp_unix_ms = 12500;
  assert.equal(snapshotFresh(snapshot, limits, 12500), false); // new state cannot refresh old pixels
  snapshot.frames.forEach(frame => { frame.timestamp_unix_ms = 12500; });
  assert.equal(snapshotFresh(snapshot, limits, 12500), true);
  snapshot.frames[0].timestamp_unix_ms = 14000;
  assert.equal(snapshotFresh(snapshot, limits, 12500), false);
});
