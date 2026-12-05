import type { Snapshot } from './api';

export function explicitPlanGoal(snapshot: Snapshot | null): string {
  const plan = snapshot?.active_plan;
  if (plan?.overall_goal !== undefined) return plan.overall_goal?.trim() ?? '';
  const goal = (plan ? plan.task : snapshot?.active_task)?.trim() ?? '';
  const instruction = plan?.active_instruction ?? snapshot?.active_instruction;
  return goal !== instruction?.trim() ? goal : '';
}

/** Admission is separate from execution completion and recording availability. */
export function runAdmissionBlocked(snapshot: Snapshot | null): boolean {
  return !snapshot || !!(snapshot.busy || snapshot.run_slot_busy
    || snapshot.zeroing?.active || snapshot.teleop?.active || snapshot.active_recording
    || snapshot.scene_change?.scene_state === 'loading');
}

export function executionStatus(snapshot: Snapshot | null): string {
  if (!snapshot) return '连接状态待确认';
  if (snapshot.zeroing?.active) return '设备回位中';
  if (snapshot.scene_change?.scene_state === 'loading') return '场景切换中';
  if (snapshot.busy) {
    if (snapshot.paused) return '执行已暂停';
    if (snapshot.startup_state === 'starting') return '执行启动中';
    return '执行进行中';
  }
  if (runAdmissionBlocked(snapshot)) return '收尾中 · 等待释放';
  return '设备空闲';
}
