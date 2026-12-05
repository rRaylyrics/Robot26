/** Browser-local workspaces. The old execution workspace opens in the unified debug workspace;
 * new users enter Agent. Switching views never changes device execution. */
import { readonly, ref } from 'vue';

export type WorkMode = 'agent' | 'pro';

export const MODE_STORAGE_KEY = 'xr.mode';

const mode = ref<WorkMode>(loadMode());

function loadMode(): WorkMode {
  try {
    const value = localStorage.getItem(MODE_STORAGE_KEY);
    return value === 'collector' || value === 'pro' ? 'pro' : 'agent';
  } catch {
    // 隐私模式/禁用存储：按专业模式起（旧平台形状），本次会话内切换仍有效。
    return 'agent';
  }
}

/** Read-only current workspace. */
export function currentMode() {
  return readonly(mode);
}

/** Persist only the local workspace preference. */
export function setMode(next: WorkMode) {
  mode.value = next === 'pro' ? 'pro' : 'agent';
  try {
    localStorage.setItem(MODE_STORAGE_KEY, mode.value);
  } catch {
    // 保存失败不影响本次会话的切换。
  }
}
