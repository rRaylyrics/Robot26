import type { System0Profile, System0StatePayload, System0MediaSource } from './api';

/** The settings anchor can differ from the slave that owns execution. */
export function system0ExecutionId(state?: System0MediaSource | null): string {
  if (!state) return '';
  if (state.execution !== undefined) return state.execution;
  if (state.slave !== undefined) return state.slave.system0 ?? '';
  return state.selected ?? '';
}

export function system0ExecutionProfile(state?: System0StatePayload | null): System0Profile | null {
  if (!state) return null;
  if ('execution_profile' in state) return state.execution_profile ?? null;
  const id = system0ExecutionId(state);
  return state.options?.find(p => p.id === id)
    ?? (state.selected_profile?.id === id ? state.selected_profile : null);
}
