<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import PanelLayoutButton from './PanelLayoutButton.vue';

defineProps<{ title?: string; externalControls?: boolean; dockAvailable?: boolean }>();
const emit = defineEmits<{
  'float-move': [x: number, y: number];
  'float-drop': [x: number, y: number];
  'float-cancel': [];
  'dock-float': [];
}>();

function read(key: string): unknown {
  try { return JSON.parse(localStorage.getItem(`xr.leftRail.${key}`) ?? 'null'); }
  catch { return null; }
}
function savedWidth(key: string, fallback: number, min: number, max: number): number {
  const value = read(key);
  return typeof value === 'number' && Number.isFinite(value) && value >= min && value <= max ? value : fallback;
}
const width = ref(savedWidth('width', 360, 280, 640));
const collapsed = ref(read('collapsed') === 1);
const navigationOpen = defineModel<boolean>('navigationOpen', { default: true });
defineExpose({ collapsed, restore: () => { collapsed.value = false; } });
const floatWidth = ref(savedWidth('floatW', 340, 260, 560));
const saved = read('floatPos') as { x?: unknown; y?: unknown } | null;
const position = ref({
  x: typeof saved?.x === 'number' && Number.isFinite(saved.x) ? saved.x : 24,
  y: typeof saved?.y === 'number' && Number.isFinite(saved.y) ? saved.y : 64,
});
const floating = ref<HTMLElement | null>(null);
const railEl = ref<HTMLElement | null>(null);
/** 拖动条的 fixed 定位矩形：贴着 rail 的上下边、右缘内收 2px。rail 的上下边
 *  只在窗口缩放/折叠态切换时变，滚动不参与——这就是「贯穿整栏、不随内容
 *  滚动」的实现方式（absolute 会被 overflow 滚走）。 */
const gripStyle = ref<Record<string, string>>({});
function placeGrip(): void {
  const box = railEl.value?.getBoundingClientRect();
  if (!box) return;
  gripStyle.value = {
    top: `${Math.round(box.top)}px`,
    left: `${Math.round(box.right - 5)}px`,
    height: `${Math.round(box.height)}px`,
  };
}
const dragging = ref(false);
const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, Math.round(value)));

watch([width, collapsed, floatWidth, position], () => {
  try {
    for (const [key, value] of Object.entries({ width: width.value, collapsed: Number(collapsed.value),
      floatW: floatWidth.value, floatPos: position.value })) {
      localStorage.setItem(`xr.leftRail.${key}`, JSON.stringify(value));
    }
  } catch { /* Storage may be disabled; layout still works for this session. */ }
});

function keepVisible(): void {
  if (!collapsed.value) return;
  const box = floating.value?.getBoundingClientRect();
  position.value = {
    x: clamp(position.value.x, 8, Math.max(8, innerWidth - (box?.width || floatWidth.value) - 8)),
    y: clamp(position.value.y, 8, Math.max(8, innerHeight - (box?.height || 220) - 8)),
  };
}
function onViewportChange(): void {
  keepVisible();
  placeGrip();
}
watch([collapsed, width], async () => { await nextTick(); placeGrip(); });
watch(collapsed, async () => { await nextTick(); keepVisible(); });
onMounted(() => {
  keepVisible();
  placeGrip();
  window.addEventListener('resize', onViewportChange);
  // 顶栏高度/左栏上下边会随窗口与模式变化；矮几像素不影响拖动，所以只
  // 观察 rail 自身的尺寸变化，不做逐帧测量。
  if (typeof ResizeObserver !== 'undefined' && railEl.value) {
    railObserver = new ResizeObserver(placeGrip);
    railObserver.observe(railEl.value);
  }
});
let finishDrag: (() => void) | undefined;
let railObserver: ResizeObserver | undefined;
onUnmounted(() => {
  finishDrag?.();
  railObserver?.disconnect();
  window.removeEventListener('resize', onViewportChange);
});

function startDrag(event: PointerEvent, kind: 'rail' | 'move' | 'size'): void {
  if (event.button !== 0 || (event.target as HTMLElement).closest('button')) return;
  finishDrag?.();
  event.preventDefault();
  const handle = event.currentTarget as HTMLElement;
  handle.setPointerCapture(event.pointerId);
  const start = { x: event.clientX, y: event.clientY, width: width.value,
    floatWidth: floatWidth.value, position: position.value };
  dragging.value = true;
  const move = (next: PointerEvent) => {
    if (next.pointerId !== event.pointerId) return;
    const dx = next.clientX - start.x;
    if (kind === 'rail') width.value = clamp(start.width + dx, 280, 640);
    else if (kind === 'size') floatWidth.value = clamp(start.floatWidth + dx, 260, 560);
    else {
      position.value = { x: start.position.x + dx, y: start.position.y + next.clientY - start.y };
      if (Math.hypot(dx, next.clientY - start.y) > 4) emit('float-move', next.clientX, next.clientY);
    }
  };
  finishDrag = () => {
    handle.removeEventListener('pointermove', move);
    handle.removeEventListener('pointerup', finish);
    handle.removeEventListener('pointercancel', finish);
    handle.removeEventListener('lostpointercapture', finish);
    if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
    dragging.value = false;
    finishDrag = undefined;
    if (kind === 'move') emit('float-cancel');
    keepVisible();
  };
  const finish = (next: PointerEvent) => {
    if (next.pointerId !== event.pointerId) return;
    if (kind === 'move' && next.type === 'pointerup' && Math.hypot(next.clientX - start.x, next.clientY - start.y) > 4) {
      emit('float-drop', next.clientX, next.clientY);
    }
    finishDrag?.();
  };
  handle.addEventListener('pointermove', move);
  handle.addEventListener('pointerup', finish);
  handle.addEventListener('pointercancel', finish);
  handle.addEventListener('lostpointercapture', finish);
}
</script>

<template>
  <aside ref="railEl" class="console-rail" :aria-label="tr(title ?? '控制台')" :class="{ collapsed, dragging, 'full-console': $slots.controls }" :style="{ '--console-requested-width': width + 'px' }">
    <!-- 拖动条是 rail 的直接子节点、不参与滚动：它必须贯穿整个栏高，并且压在
         栏的右缘。 -->
    <div v-show="!collapsed" class="rail-grip" role="separator" :aria-label="tr('拖动调整左栏宽度')"
      :style="gripStyle" :title="tr('拖动调整左栏宽度')"
      @pointerdown="startDrag($event, 'rail')" />
    <header class="workspace-pane-heading rail-head">
      <h2 class="workspace-pane-title sidebar-expanded-content" :aria-hidden="collapsed">{{ tr(title ?? '控制台') }}</h2>
      <button v-if="$slots.controls && !collapsed" type="button" class="rail-arrow" :aria-label="tr('收起左侧栏，悬浮运行控制')"
        @click="collapsed = true"><UiTooltip parent-trigger :label="tr('收起左侧栏，悬浮运行控制')">↗</UiTooltip></button>
      <PanelLayoutButton v-else :action="collapsed ? 'expand' : 'collapse'"
        :label="tr(collapsed ? '展开卡片库' : '收起卡片库')" :aria-expanded="!collapsed"
        @click="collapsed = !collapsed" />
      <div v-if="$slots.navigation && !collapsed" class="card-navigation-toggle">
        <UiTooltip :label="tr(navigationOpen ? '收起卡片导航' : '展开卡片导航')">
          <button type="button" :aria-label="tr(navigationOpen ? '收起卡片导航' : '展开卡片导航')"
            :aria-expanded="navigationOpen" aria-controls="console-card-navigation" @click="navigationOpen = !navigationOpen">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="navigationOpen ? 'm7 14 5-5 5 5' : 'm7 10 5 5 5-5'" /></svg>
          </button>
        </UiTooltip>
      </div>
    </header>
    <div v-if="$slots.navigation" v-show="!collapsed" class="rail-navigation"><slot name="navigation" /></div>
    <!-- Keep one controls instance mounted so folding cannot interrupt a run or duplicate commands. -->
    <section v-if="$slots.controls" v-show="!externalControls" ref="floating" class="controls" :class="{ floating: collapsed }"
      :style="collapsed ? { left: position.x + 'px', top: position.y + 'px', width: floatWidth + 'px' } : undefined">
      <header v-if="collapsed" class="float-head" @pointerdown="startDrag($event, 'move')">
        <b>{{ tr('运行控制') }}</b>
        <button v-if="dockAvailable" type="button" class="rail-arrow float-snap"
          :aria-label="tr('吸附到三视图下方')" @click="emit('dock-float')"><UiTooltip parent-trigger :label="tr('吸附到三视图下方')">⊞</UiTooltip></button>
        <button type="button" class="rail-arrow rail-dock" :aria-label="tr('归位左侧栏')"
          @click="collapsed = false"><UiTooltip parent-trigger :label="tr('归位左侧栏')"><span aria-hidden="true">↙</span></UiTooltip></button>
      </header>
      <div class="controls-body"><slot name="controls" :collapsed="collapsed" /></div>
      <div v-if="collapsed" class="float-size" role="separator" :aria-label="tr('拖动调整浮窗宽度')"
        @pointerdown="startDrag($event, 'size')" />
    </section>
    <div class="rail-scroll-frame sidebar-expanded-content" :inert="collapsed">
      <div class="rail-body" tabindex="0" role="region" :aria-label="tr(title ?? '控制台')">
        <div class="rail-scroll-content"><slot /></div>
      </div>
    </div>
    <div class="sidebar-rail-content rail-icons" :inert="!collapsed"><slot name="icons" /></div>
  </aside>
</template>

<style scoped>
.console-rail {
  --console-expanded-width: min(var(--console-requested-width), 36vw, 540px);
  position: relative; min-height: 0; width: var(--console-expanded-width);
  display: flex; flex-direction: column; overflow: hidden; border-right: 1px solid var(--xr-sidebar-divider); box-sizing: border-box;
  transition: width var(--xr-sidebar-slide) var(--xr-sidebar-easing);
}
.console-rail.collapsed { width: var(--xr-sidebar-rail-width); }
.console-rail.dragging { transition: none; }
.console-rail.full-console:not(.collapsed) {
  overflow-x: hidden;
  overflow-y: auto;
}
.full-console :is(.rail-scroll-frame, .rail-body) { flex: none; overflow: visible; }

.float-head { display: flex; flex: none; align-items: center; gap: 8px; min-height: 44px; padding: 8px 12px; box-sizing: border-box; color: var(--xr-text-soft); font-size: 12px; }
.rail-head { position: relative; justify-content: end; padding-inline: 7px; }
.rail-head .workspace-pane-title { position: absolute; inset-inline-start: var(--xr-card-library-inset); white-space: nowrap; }
.rail-head > button { z-index: 1; }
.rail-head .card-navigation-toggle { margin-inline-start: 4px; }
.rail-navigation { flex: none; min-width: 0; }
.collapsed .rail-head { justify-content: center; }
.rail-arrow { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; flex: none; padding: 0; border: 1px solid var(--xr-ok-line); border-radius: 50%; background: var(--xr-surface-soft); color: var(--xr-ok-strong); font-size: 13px; font-weight: 700; cursor: pointer; }
.rail-arrow:hover { background: var(--xr-ok-surface); border-color: #4ade80; }
.rail-scroll-frame { position: relative; display: flex; flex-direction: column; flex: 1; min-height: 0; width: var(--console-expanded-width); }
.rail-icons { position: absolute; inset: var(--xr-sidebar-heading-height) 0 0; }
.rail-body { flex: 1; min-height: 0; overflow: auto; overscroll-behavior: contain; padding-bottom: 16px; }
.console-rail.full-console:not(.collapsed), .rail-body { scrollbar-width: none; scrollbar-gutter: auto; }
.rail-scroll-content { display: flow-root; }
.rail-grip {
  position: fixed;
  width: 9px;
  cursor: col-resize;
  touch-action: none;
  z-index: 6;
  /* Leave the nearby card edge available for resizing. */
  transform: translateX(-4px);
}
.dragging { user-select: none; }
.floating { position: fixed; z-index: 40; display: flex; flex-direction: column; max-width: calc(100vw - 16px);
  max-height: calc(100vh - 16px); border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-md); background: var(--xr-surface);
  box-shadow: 0 12px 36px #0f172a26; overflow: hidden; }
.float-head { flex: none; justify-content: space-between; background: var(--xr-surface-3); cursor: move; touch-action: none; }
.float-snap { margin-left: auto; }
.floating .controls-body { overflow-y: auto; min-height: 0; padding-bottom: 10px; }
.float-size { position: absolute; right: 0; bottom: 0; width: 16px; height: 16px; cursor: ew-resize; touch-action: none;
  background: linear-gradient(135deg, transparent 60%, var(--xr-text-3) 61%, var(--xr-text-3) 68%, transparent 69%); }
@media (max-width: 900px) {
  .console-rail { --console-expanded-width: min(var(--console-requested-width), 36vw, 320px); }
}
</style>
