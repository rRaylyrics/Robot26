import { onUnmounted, ref } from 'vue';
import type { CerebellumClient } from './api';
import { t as tr } from './i18n';
import { reportUiButton } from './uiEvents';

export type DeviceActionPlacement = 'navigation' | 'composer';

export function useSafetyStop(client: CerebellumClient) {
  const stopping = ref(false);
  const note = ref('');
  const source = ref<DeviceActionPlacement>();
  let noteTimer: ReturnType<typeof setTimeout> | undefined;
  onUnmounted(() => clearTimeout(noteTimer));

  async function emergencyStop(placement?: DeviceActionPlacement) {
    if (stopping.value) return;
    source.value = placement;
    stopping.value = true;
    clearTimeout(noteTimer);
    note.value = '';
    reportUiButton(client, '停止', { context: 'device-safety-stop' });
    try {
      const response = await client.stop('web console stop');
      note.value = response.ok || response.pending
        ? tr('停止请求已受理，等待设备确认')
        : tr('停止失败: {0}', { 0: response.error ?? tr('未知') });
    } catch (error) {
      note.value = tr('停止请求失败: {0}', { 0: error instanceof Error ? error.message : String(error) });
    } finally {
      stopping.value = false;
      noteTimer = setTimeout(() => { note.value = ''; }, 4000);
    }
  }
  return { stopping, note, source, emergencyStop };
}
