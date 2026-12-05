import { onScopeDispose, ref, watch, type Ref } from 'vue';
import type { CerebellumClient, System0Machine } from './api';

/** A delayed device response must never replace a more recent selection. */
export function useDevicePreview(client: CerebellumClient,
  machine: Ref<System0Machine | null>, enabled: Ref<boolean>) {
  const detail = ref<System0Machine | null>(null);
  const loading = ref(false);
  const error = ref('');
  let generation = 0;
  async function refresh(): Promise<void> {
    const version = ++generation;
    const selected = machine.value;
    detail.value = null;
    error.value = '';
    loading.value = false;
    if (!enabled.value || !selected?.online) return;
    loading.value = true;
    try {
      const result = await client.system0Machine(selected.id);
      if (version !== generation) return;
      if (!result.ok || result.machine?.id !== selected.id) throw new Error('无法读取这台设备的摄像头');
      detail.value = result.machine;
    } catch (err) {
      if (version === generation) error.value = err instanceof Error ? err.message : String(err);
    } finally {
      if (version === generation) loading.value = false;
    }
  }
  watch(() => [enabled.value, machine.value?.id, machine.value?.address,
    machine.value?.online, machine.value?.capabilities_count], refresh, { immediate: true });
  onScopeDispose(() => { generation += 1; });
  return { detail, loading, error, refresh };
}
