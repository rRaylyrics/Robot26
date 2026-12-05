import type { Snapshot } from './api';

/** Direct Home/stop operations own a motion slot, but have no VLA run logs. */
export function activeRunTaskId(snapshot: Snapshot | null | undefined): string | null {
  return snapshot?.active_execution_scheme || snapshot?.active_run_mode
    ? snapshot.active_task_id ?? null : null;
}
