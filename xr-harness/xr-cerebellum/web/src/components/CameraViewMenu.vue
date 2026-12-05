<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId } from 'vue';
import { useAnchoredPopover } from '../anchoredPopover';
import { cameraViewLabel, swapCameraViews, visibleCameraViews, type CameraView, type CameraViewPreferences } from '../cameraViews';
import { t } from '../i18n';

const props = defineProps<{ views: CameraView[]; preferences: CameraViewPreferences }>();
const emit = defineEmits<{ 'update:preferences': [value: CameraViewPreferences] }>();
const id = useId();
const open = ref(false);
const trigger = ref<HTMLButtonElement | null>(null);
const panel = ref<HTMLElement | null>(null);
const position = useAnchoredPopover(trigger, panel, open);
const visible = computed(() => visibleCameraViews(props.views, props.preferences.hidden));
const visibleIds = computed(() => visible.value.map(camera => camera.id));

function update(patch: Partial<CameraViewPreferences>): void {
  emit('update:preferences', { ...props.preferences, ...patch });
}

function toggleView(id: string): void {
  const hidden = new Set(props.preferences.hidden);
  for (const visibleId of visibleIds.value) hidden.delete(visibleId);
  if (visibleIds.value.includes(id)) {
    if (visibleIds.value.length === 1) return;
    hidden.add(id);
  } else hidden.delete(id);
  update({ hidden: [...hidden] });
}

function moveView(id: string, offset: number): void {
  const neighbor = visibleIds.value[visibleIds.value.indexOf(id) + offset];
  if (!neighbor || !visibleIds.value.includes(id)) return;
  update({ order: swapCameraViews(props.views, props.preferences.order, id, neighbor) });
}

async function toggle(): Promise<void> {
  open.value = !open.value;
  if (!open.value) return;
  await nextTick();
  panel.value?.querySelector<HTMLElement>('input:not(:disabled)')?.focus({ preventScroll: true });
}

function closeOnEscape(event: KeyboardEvent): void {
  if (!open.value || event.key !== 'Escape') return;
  event.preventDefault();
  event.stopPropagation();
  open.value = false;
  trigger.value?.focus({ preventScroll: true });
}

function closeOnOutside(event: PointerEvent): void {
  if (!open.value || !(event.target instanceof Node)) return;
  if (!trigger.value?.contains(event.target) && !panel.value?.contains(event.target)) open.value = false;
}

function close(): void { open.value = false; }

onMounted(() => {
  document.addEventListener('pointerdown', closeOnOutside, true);
  document.addEventListener('keydown', closeOnEscape, true);
  window.addEventListener('blur', close);
});
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', closeOnOutside, true);
  document.removeEventListener('keydown', closeOnEscape, true);
  window.removeEventListener('blur', close);
});
</script>

<template>
  <button ref="trigger" type="button" class="camera-control camera-view-trigger" :aria-label="t('相机视角')"
    aria-haspopup="dialog" :aria-controls="open ? id : undefined" :aria-expanded="open" @click="toggle">
    {{ t('视角') }} {{ visible.length }}/{{ views.length }}
  </button>
  <Teleport to="body">
    <section v-if="open" :id="id" ref="panel" class="camera-view-menu" :style="position" role="dialog" :aria-label="t('相机视角')">
      <header>
        <strong>{{ t('相机视角') }}</strong>
        <button type="button" :disabled="visible.length === views.length" @click="update({ hidden: [] })">{{ t('显示全部') }}</button>
      </header>
      <ul>
        <li v-for="camera in views" :key="camera.id">
          <label>
            <input type="checkbox" :checked="visibleIds.includes(camera.id)"
              :disabled="visibleIds.length === 1 && visibleIds.includes(camera.id)" @change="toggleView(camera.id)" />
            <span>{{ cameraViewLabel(camera) }}</span>
          </label>
          <div v-if="visibleIds.includes(camera.id) && visibleIds.length > 1" class="view-order">
            <button type="button" :aria-label="t('上移 {0}', { 0: cameraViewLabel(camera) })"
              :disabled="visibleIds[0] === camera.id" @click="moveView(camera.id, -1)">↑</button>
            <button type="button" :aria-label="t('下移 {0}', { 0: cameraViewLabel(camera) })"
              :disabled="visibleIds.at(-1) === camera.id" @click="moveView(camera.id, 1)">↓</button>
          </div>
        </li>
      </ul>
      <fieldset :aria-label="t('画面信息')">
        <label><input type="checkbox" :checked="preferences.showNames" @change="update({ showNames: !preferences.showNames })" />{{ t('相机名称') }}</label>
        <label><input type="checkbox" :checked="preferences.showFps" @change="update({ showFps: !preferences.showFps })" />{{ t('帧率') }}</label>
        <label><input type="checkbox" :checked="preferences.showAnnotationButton"
          @change="update({ showAnnotationButton: !preferences.showAnnotationButton })" />{{ t('标注按钮') }}</label>
      </fieldset>
    </section>
  </Teleport>
</template>

<style scoped>
.camera-view-menu {
  position: fixed;
  z-index: 105;
  box-sizing: border-box;
  width: min(280px, calc(100vw - 16px));
  max-height: calc(100dvh - 16px);
  overflow: auto;
  padding: 8px;
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-menu-radius);
  box-shadow: var(--xr-menu-shadow);
  background: var(--xr-surface);
  color: var(--xr-text);
  font-size: 12px;
}
.camera-view-menu :is(header, li, fieldset) { display: flex; align-items: center; gap: 8px; }
.camera-view-menu header { justify-content: space-between; padding: 2px 4px 6px; }
.camera-view-menu header strong { font-weight: 500; }
.camera-view-menu ul { list-style: none; margin: 0; padding: 0; }
.camera-view-menu li { justify-content: space-between; min-height: 32px; padding: 0 4px; border-radius: var(--xr-radius-xs); }
.camera-view-menu li:hover { background: var(--xr-hover-bg); }
.camera-view-menu label { display: flex; align-items: center; gap: 6px; min-width: 0; cursor: pointer; overflow-wrap: anywhere; }
.camera-view-menu input { flex: none; accent-color: var(--xr-action); margin: 0; }
.camera-view-menu fieldset { flex-wrap: wrap; border: 0; border-top: 1px solid var(--xr-line-soft); margin: 6px 0 0; padding: 8px 4px 4px; }
.view-order { flex: none; display: flex; gap: 2px; }
.camera-view-menu button {
  min-width: 24px;
  min-height: 24px;
  border: 0;
  border-radius: var(--xr-radius-xs);
  background: transparent;
  color: var(--xr-action-strong);
  font: inherit;
  cursor: pointer;
}
.camera-view-menu button:hover:not(:disabled) { background: var(--xr-selected-bg); }
.camera-view-menu button:disabled { color: var(--xr-muted); opacity: .5; cursor: default; }
</style>
