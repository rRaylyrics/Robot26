import { t as tr } from './i18n';
import { ref, type Ref } from 'vue';
import type { CerebellumClient, System0Machine, System0StatePayload } from './api';
import { system0ExecutionId } from './system0Execution';
import type { TaskCardSystem0Config } from './taskCard';

/** Apply confirmed card settings against the actual executor, preserving the input device. */
export async function applyCardDeviceSelection(client: CerebellumClient, config: TaskCardSystem0Config): Promise<System0StatePayload> {
  let current = await client.system0();
  if (!current.ok) throw new Error(current.error || tr('无法读取当前执行设备'));
  const target = config.selected ?? system0ExecutionId(current);
  if (config.gripper_reverse !== undefined && config.gripper_reverse !== current.gripper_reverse) {
    current = await client.saveSystem0(current.selected, config.gripper_reverse);
    if (!current.ok) throw new Error(current.error || tr('设备配置未完成'));
  }
  if (target !== system0ExecutionId(current)) {
    current = await client.saveSystem0(current.selected, undefined, undefined, { slave: { system0: target } });
  }
  if (!current.ok || system0ExecutionId(current) !== target) throw new Error(current.error || tr('执行设备未切换，请重试。'));
  return current;
}

/** One server-owned selection shared by Agent, debugging and collection. */
export function useExecutionDeviceSelection(client: CerebellumClient,
  state: Ref<System0StatePayload | null>, machines: Ref<System0Machine[]>, blocked: Ref<boolean>) {
  const pendingId = ref('');
  const error = ref('');
  let revision = 0;
  function apply(next: System0StatePayload): void {
    revision += 1;
    state.value = next;
  }
  async function refresh(): Promise<void> {
    if (pendingId.value) return;
    const version = ++revision;
    const next = await client.system0();
    if (!next.ok) throw new Error(next.error || tr('无法读取当前执行设备'));
    if (version === revision && !pendingId.value) state.value = next;
  }
  async function select(id: string): Promise<boolean> {
    if (pendingId.value) return false;
    error.value = '';
    if (id === system0ExecutionId(state.value)) return true;
    if (blocked.value) { error.value = tr('设备正在执行或收尾，暂时不能切换。'); return false; }
    const machine = machines.value.find(item => item.id === id);
    if (!machine?.online || !machine.slave_ok) {
      error.value = !machine?.online ? tr('设备离线，无法切换。') : tr('这台设备不支持任务执行。');
      return false;
    }
    pendingId.value = id;
    revision += 1; // Retire any earlier background read before saving.
    try {
      // A fresh settings anchor prevents an old page from overwriting another
      // operator's changes. Only patch the executor; preserve input bindings.
      const current = await client.system0();
      if (!current.ok) throw new Error(current.error || tr('无法读取当前执行设备'));
      if (blocked.value) throw new Error(tr('设备正在执行或收尾，暂时不能切换。'));
      const next = system0ExecutionId(current) === id ? current
        : await client.saveSystem0(current.selected, undefined, undefined, { slave: { system0: id } });
      if (!next.ok) throw new Error(next.error || tr('切换失败'));
      apply(next);
      if (system0ExecutionId(next) !== id) throw new Error(tr('执行设备未切换，请重试。'));
      return true;
    } catch (err) {
      // A failed response can follow a successful save. Re-read before claiming
      // failure or success; never paint the requested target optimistically.
      try {
        const current = await client.system0();
        if (current.ok) {
          apply(current);
          if (system0ExecutionId(current) === id) return true;
        }
      } catch { /* Preserve the last confirmed state and expose the failure. */ }
      error.value = err instanceof Error ? err.message : String(err);
      return false;
    } finally {
      pendingId.value = '';
    }
  }
  return { pendingId, error, select, refresh, apply };
}
