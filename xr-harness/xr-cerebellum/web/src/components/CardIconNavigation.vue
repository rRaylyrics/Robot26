<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { t as tr } from '../i18n';
import UiTooltip from './UiTooltip.vue';

const props = defineProps<{
  items: { id: string; title: string; icon: string }[];
  active?: string;
  dragging?: string;
  expanded: boolean;
}>();
const emit = defineEmits<{
  navigate: [id: string, event: MouseEvent];
  press: [id: string, event: PointerEvent];
  pan: [event: TouchEvent];
  move: [id: string, offset: number];
}>();
const track = ref<HTMLElement>();
const hasStart = ref(false);
const hasEnd = ref(false);
function measure() {
  const el = track.value;
  hasStart.value = !!el && el.scrollLeft > 1;
  hasEnd.value = !!el && el.scrollWidth - el.clientWidth - el.scrollLeft > 1;
}
async function revealActive() {
  await nextTick();
  const el = track.value;
  if (!props.expanded || !el?.clientWidth || !props.active) return;
  const active = [...el.querySelectorAll<HTMLElement>('[data-card-nav]')].find(item => item.dataset.cardNav === props.active);
  if (!active) return;
  const box = active.getBoundingClientRect();
  const left = Math.max(0, Math.min(el.scrollWidth - el.clientWidth,
    el.scrollLeft + box.left - el.getBoundingClientRect().left - (el.clientWidth - box.width) / 2));
  if (Math.abs(left - el.scrollLeft) > 1) el.scrollTo({ left,
    behavior: window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
}
function resize() { measure(); void revealActive(); }
function wheel(event: WheelEvent) {
  const el = track.value;
  if (!el || event.ctrlKey || event.metaKey || Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;
  const step = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? el.clientWidth : 1);
  const next = Math.max(0, Math.min(el.scrollWidth - el.clientWidth, el.scrollLeft + step));
  if (next === el.scrollLeft) return;
  event.preventDefault();
  el.scrollLeft = next;
  measure();
}
let observer: ResizeObserver | undefined;
onMounted(() => {
  measure();
  void revealActive();
  if (track.value && typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(resize);
    observer.observe(track.value);
  }
  window.addEventListener('resize', resize);
});
watch([() => props.expanded, () => props.items.map(item => item.id).join(',')], async () => { await nextTick(); measure(); });
watch([() => props.active, () => props.expanded], revealActive);
onUnmounted(() => {
  observer?.disconnect();
  window.removeEventListener('resize', resize);
});
</script>

<template>
  <nav v-show="expanded" class="card-icon-nav" :class="{ 'has-start': hasStart, 'has-end': hasEnd }" :aria-label="tr('卡片导航')">
    <div ref="track" class="card-nav-track" dir="ltr" @scroll.passive="measure" @wheel="wheel" @touchmove="emit('pan', $event)">
      <button v-for="item in items" :key="item.id" type="button" :data-card-nav="item.id"
        :aria-label="item.title" :class="{ 'drag-source': dragging === item.id }" :aria-current="active === item.id ? 'location' : undefined"
        @pointerdown="emit('press', item.id, $event)" @click="emit('navigate', item.id, $event)"
        @keydown.alt.left.prevent="emit('move', item.id, -1)" @keydown.alt.right.prevent="emit('move', item.id, 1)">
        <UiTooltip parent-trigger :label="item.title">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="item.icon" /></svg>
        </UiTooltip>
      </button>
    </div>
    <span v-if="hasStart" class="card-nav-hint at-start" aria-hidden="true">
      <svg viewBox="0 0 24 24"><circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/></svg>
    </span>
    <span v-if="hasEnd" class="card-nav-hint at-end" aria-hidden="true">
      <svg viewBox="0 0 24 24"><circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/></svg>
    </span>
  </nav>
</template>

<style scoped>
.card-icon-nav { position: relative; min-width: 0; width: 100%; background: var(--xr-surface); border-bottom: 1px solid var(--xr-line-soft); }
.card-nav-track { display: flex; align-items: center; gap: 4px; box-sizing: border-box; padding: 6px 12px;
  overflow-x: auto; overflow-y: hidden; scrollbar-width: none; overscroll-behavior-x: contain; scroll-padding-inline: 12px;
  --fade-start: 0px; --fade-end: 0px; --clear-start: 0px; --clear-end: 0px;
  mask-image: linear-gradient(to right, transparent var(--clear-start), #000 var(--fade-start),
    #000 calc(100% - var(--fade-end)), transparent calc(100% - var(--clear-end))); }
.card-nav-track::-webkit-scrollbar { display: none; }
.has-start .card-nav-track { --fade-start: 44px; --clear-start: 24px; }
.has-end .card-nav-track { --fade-end: 44px; --clear-end: 24px; }
.card-nav-hint { position: absolute; top: 6px; display: grid; place-items: center; width: 24px; height: 32px;
  color: var(--xr-muted); opacity: .55; pointer-events: none; }
.card-nav-hint.at-start { left: 0; }
.card-nav-hint.at-end { right: 0; }
.card-nav-hint svg { width: 16px; height: 16px; fill: currentColor; stroke: none; }
button { display: grid; place-items: center; flex: 0 0 32px; width: 32px; height: 32px; padding: 0;
  border: 0; border-radius: 5px; background: transparent; color: var(--xr-muted); cursor: pointer; }
svg { width: 18px; height: 18px; fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; }
button:hover { background: var(--xr-hover-bg); color: var(--xr-text-strong); }
button[aria-current="location"], button.drag-source { color: var(--xr-selected-text); background: var(--xr-selected-bg); }
button:focus-visible { outline: 2px solid var(--xr-action); outline-offset: -2px; }
</style>
