import { expect, it } from 'vitest';
import type { Snapshot } from '../src/api';
import { activeRunTaskId } from '../src/runIdentity';

it('keeps direct motion identities out of VLA run log selection', () => {
  const snapshot = { active_task_id: 'direct-home', active_execution_scheme: null,
    active_run_mode: null } as Snapshot;
  expect(activeRunTaskId(snapshot)).toBeNull();
  expect(activeRunTaskId({ ...snapshot, active_execution_scheme: 'model' })).toBe('direct-home');
  expect(activeRunTaskId({ ...snapshot, active_execution_scheme: 'manual' })).toBe('direct-home');
  expect(activeRunTaskId({ ...snapshot, active_execution_scheme: 'observe' })).toBe('direct-home');
  expect(activeRunTaskId({ ...snapshot, active_run_mode: 'watcher' })).toBe('direct-home');
  expect(activeRunTaskId(null)).toBeNull();
});
