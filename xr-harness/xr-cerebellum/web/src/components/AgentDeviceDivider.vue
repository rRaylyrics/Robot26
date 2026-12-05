<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { t as tr } from '../i18n';

const props = withDefaults(defineProps<{ visible?: boolean }>(), { visible: true });
const emit = defineEmits<{ resize: [width: number] }>();
const storageKey = 'xr.agent.devicePanelWidth';
const minimum = 320;
const maximum = 720;
function readWidth(): number | null {
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) ?? 'null');
    return typeof saved === 'number' && Number.isFinite(saved) && saved >= minimum && saved <= maximum ? saved : null;
  } catch { return null; }
}
const preferredWidth = ref(readWidth());
const handle = ref<HTMLElement | null>(null);
const viewportWidth = ref(window.innerWidth);
const containerWidth = ref(window.innerWidth);
const dragging = ref(false);
const available = computed(() => viewportWidth.value > 900);
const defaultWidth = computed(() => viewportWidth.value >= 1800 ? 380 : 340);
// In the narrow overlay layout, leave space to return to the conversation.
const limit = computed(() => Math.max(minimum, Math.min(maximum,
  containerWidth.value - (viewportWidth.value > 1100 ? 480 : 240))));
const clamp = (value: number) => Math.round(Math.max(minimum, Math.min(limit.value, value)));
const width = computed(() => clamp(preferredWidth.value ?? defaultWidth.value));
watch(width, value => emit('resize', value), { immediate: true });

function save(): void {
  try {
    if (preferredWidth.value === null) localStorage.removeItem(storageKey);
    else localStorage.setItem(storageKey, JSON.stringify(preferredWidth.value));
  } catch { /* Resizing still works when browser storage is unavailable. */ }
}
let finishDrag: (() => void) | undefined;
function startDrag(event: PointerEvent): void {
  if (event.button !== 0 || !available.value) return;
  finishDrag?.();
  event.preventDefault();
  const target = event.currentTarget as HTMLElement;
  const startX = event.clientX;
  const startWidth = width.value;
  target.setPointerCapture(event.pointerId);
  dragging.value = true;
  const move = (next: PointerEvent) => {
    if (next.pointerId === event.pointerId) preferredWidth.value = clamp(startWidth + startX - next.clientX);
  };
  const finish = (next: PointerEvent) => {
    if (next.pointerId === event.pointerId) finishDrag?.();
  };
  finishDrag = () => {
    finishDrag = undefined;
    target.removeEventListener('pointermove', move);
    target.removeEventListener('pointerup', finish);
    target.removeEventListener('pointercancel', finish);
    target.removeEventListener('lostpointercapture', finish);
    if (target.hasPointerCapture(event.pointerId)) target.releasePointerCapture(event.pointerId);
    dragging.value = false;
    save();
  };
  target.addEventListener('pointermove', move);
  target.addEventListener('pointerup', finish);
  target.addEventListener('pointercancel', finish);
  target.addEventListener('lostpointercapture', finish);
}
function onKeydown(event: KeyboardEvent): void {
  if (!available.value) return;
  const step = event.shiftKey ? 48 : 16;
  const values: Record<string, number> = {
    ArrowLeft: width.value + step, ArrowRight: width.value - step,
    Home: minimum, End: limit.value,
  };
  const nextWidth = values[event.key];
  if (nextWidth !== undefined) {
    event.preventDefault();
    preferredWidth.value = clamp(nextWidth);
    save();
  }
}
let observer: ResizeObserver | undefined;
function measure(): void {
  viewportWidth.value = window.innerWidth;
  containerWidth.value = handle.value?.parentElement?.getBoundingClientRect().width ?? window.innerWidth;
  if (!available.value) finishDrag?.();
}
watch(() => props.visible, visible => { if (visible !== false) measure(); }, { flush: 'post' });
function onBlur(): void { finishDrag?.(); }
onMounted(() => {
  measure();
  observer = new ResizeObserver(measure);
  if (handle.value?.parentElement) observer.observe(handle.value.parentElement);
  window.addEventListener('resize', measure);
  window.addEventListener('blur', onBlur);
});
onUnmounted(() => {
  finishDrag?.();
  observer?.disconnect();
  window.removeEventListener('resize', measure);
  window.removeEventListener('blur', onBlur);
});
</script>

<template>
  <div ref="handle" v-show="available && visible !== false" class="agent-device-divider" :class="{ dragging }"
    role="separator" tabindex="0" aria-orientation="vertical" aria-controls="device-panel"
    :aria-label="tr('调整设备栏宽度')" :aria-valuemin="minimum" :aria-valuemax="limit" :aria-valuenow="width"
    :title="tr('拖动调整设备栏宽度')"
    @pointerdown="startDrag" @keydown="onKeydown" />
  <!-- Keep iframe content from intercepting the pointer while crossing the split. -->
  <div v-if="dragging" class="agent-resize-shield" aria-hidden="true" />
</template>

<style scoped>
/* Match DSH's frame divider: an invisible 8px hit strip over the existing border. */
.agent-device-divider { position: absolute; top: 0; bottom: 0; right: calc(var(--agent-device-width, 340px) - 4px); width: 8px; z-index: 30; cursor: col-resize; touch-action: none; user-select: none; outline: none; }
/* Keyboard-only focus remains discoverable without selecting the whole boundary. */
.agent-device-divider:focus-visible::after { content: ''; position: absolute; left: 3px; top: 50%; width: 2px; height: 24px; border-radius: 2px; background: #a19daa; transform: translateY(-50%); }
.agent-resize-shield { position: fixed; inset: 0; z-index: 9999; cursor: col-resize; user-select: none; }
</style>
