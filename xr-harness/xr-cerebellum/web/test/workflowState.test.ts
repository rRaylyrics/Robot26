import { describe, expect, it } from 'vitest';
import type { Snapshot } from '../src/api';
import { executionStatus, runAdmissionBlocked } from '../src/workflowState';
const snapshot = (extra: Partial<Snapshot> = {}) => ({ busy: false, ...extra }) as Snapshot;
describe('workspace admission uses authoritative control state', () => {
  it.each([
    { busy: true }, { run_slot_busy: true }, { active_recording: true },
    { zeroing: { active: true } }, { teleop: { active: true } },
    { scene_change: { scene_state: 'loading' } },
  ] as Partial<Snapshot>[])('does not treat execution exit as readiness: %j', state => {
    expect(runAdmissionBlocked(snapshot(state))).toBe(true);
  });
  it('blocks when disconnected and permits a confirmed idle device', () => {
    expect(runAdmissionBlocked(null)).toBe(true);
    expect(runAdmissionBlocked(snapshot())).toBe(false);
    expect(executionStatus(snapshot({ run_slot_busy: true }))).toContain('收尾');
  });
  it('does not report a paused execution as a finished task', () => {
    expect(executionStatus(snapshot({ busy: true, paused: true }))).toBe('执行已暂停');
  });
});
