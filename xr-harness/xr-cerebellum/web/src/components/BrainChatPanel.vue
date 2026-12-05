<script setup lang="ts">
import { platformPalette } from '../platformTheme';
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import { migrateHarnessUrl } from '../harnessEndpoint';
import { addTraffic } from '../netStats';
import PanelLayoutButton from './PanelLayoutButton.vue';
import {
  EMBEDDED_PAGE_URL_KEY,
  embeddedPageBlockReason,
  normalizeEmbeddedPageUrl,
  resolveEmbeddedPageUrlNow,
} from '../embeddedPage';

/**
 * The right rail is intentionally a dumb web surface.  It does not know how
 * XR-Harness talks to the robot, does not probe a health endpoint, and does
 * not call a session API.  The document loaded by the iframe owns all of
 * those concerns. The default page is the managed Harness through /xxrh;
 * an operator can replace it with another HTTP(S) page.
 */

/* ── Rail geometry ─────────────────────────────────────────────────────── */
const COLLAPSED_KEY = 'xr.brainChat.collapsed';
const EXPANDED_MIN_VIEWPORT = 1500;
const WIDTH_KEY = 'xr.brainChat.width';
const WIDTH_DEFAULT = 380;
const WIDTH_MIN = 320;
const WIDTH_MAX = 900;

function loadCollapsed(): boolean | null {
  try {
    const raw = window.localStorage.getItem(COLLAPSED_KEY);
    return raw === null ? null : raw === '1';
  } catch {
    return null;
  }
}

function loadWidth(): number {
  try {
    const raw = Number(window.localStorage.getItem(WIDTH_KEY));
    return Number.isFinite(raw) && raw > 0
      ? Math.min(WIDTH_MAX, Math.max(WIDTH_MIN, Math.round(raw)))
      : WIDTH_DEFAULT;
  } catch {
    return WIDTH_DEFAULT;
  }
}

function clampWidth(px: number): number {
  return Math.min(WIDTH_MAX, Math.max(WIDTH_MIN, Math.round(px)));
}

const storedCollapsed = loadCollapsed();
const expanded = ref(
  storedCollapsed !== null ? !storedCollapsed : window.innerWidth >= EXPANDED_MIN_VIEWPORT,
);
const width = ref(loadWidth());
const resizing = ref(false);

type FloatRect = { x: number; y: number; width: number; height: number };
const FLOAT_KEY = 'xr.brainChat.float';
const FLOAT_DEFAULT: FloatRect = { x: 420, y: 86, width: 620, height: 620 };
const FLOAT_MIN_W = 320;
const FLOAT_MIN_H = 260;

function loadFloatRect(): FloatRect {
  try {
    const raw = window.localStorage.getItem(FLOAT_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<FloatRect>;
      if ([parsed.x, parsed.y, parsed.width, parsed.height].every((v) => typeof v === 'number' && Number.isFinite(v))) {
        return { ...FLOAT_DEFAULT, ...parsed } as FloatRect;
      }
    }
  } catch { /* storage unavailable or stale data */ }
  return { ...FLOAT_DEFAULT };
}

const floating = ref(false);
const floatRect = reactive<FloatRect>(loadFloatRect());
let floatDragCleanup: (() => void) | null = null;
let floatResizeCleanup: (() => void) | null = null;

function clampFloatRect(): void {
  const viewportW = Math.max(320, window.innerWidth);
  const viewportH = Math.max(240, window.innerHeight);
  floatRect.width = Math.min(Math.max(FLOAT_MIN_W, floatRect.width), Math.max(FLOAT_MIN_W, viewportW - 16));
  floatRect.height = Math.min(Math.max(FLOAT_MIN_H, floatRect.height), Math.max(FLOAT_MIN_H, viewportH - 16));
  floatRect.x = Math.min(Math.max(8, floatRect.x), Math.max(8, viewportW - floatRect.width - 8));
  floatRect.y = Math.min(Math.max(8, floatRect.y), Math.max(8, viewportH - floatRect.height - 8));
}

watch(floatRect, (rect) => {
  try { window.localStorage.setItem(FLOAT_KEY, JSON.stringify(rect)); } catch { /* best effort */ }
}, { deep: true });

function endFloatInteraction(cleanup: (() => void) | null): void {
  cleanup?.();
}

function startFloatDrag(event: PointerEvent): void {
  if (!floating.value || (event.target as HTMLElement).closest('button, input, a')) return;
  endFloatInteraction(floatDragCleanup);
  const target = event.currentTarget as HTMLElement;
  const startX = event.clientX;
  const startY = event.clientY;
  const originX = floatRect.x;
  const originY = floatRect.y;
  target.setPointerCapture?.(event.pointerId);
  const onMove = (ev: PointerEvent) => {
    floatRect.x = originX + ev.clientX - startX;
    floatRect.y = originY + ev.clientY - startY;
    clampFloatRect();
  };
  const finish = () => {
    target.releasePointerCapture?.(event.pointerId);
    target.removeEventListener('pointermove', onMove);
    target.removeEventListener('pointerup', finish);
    target.removeEventListener('pointercancel', finish);
    floatDragCleanup = null;
  };
  target.addEventListener('pointermove', onMove);
  target.addEventListener('pointerup', finish);
  target.addEventListener('pointercancel', finish);
  floatDragCleanup = finish;
  event.preventDefault();
}

/** 浮窗可缩放的边/角：顶边不做缩放——顶部整条页头是按住拖动的区域。 */
const RESIZE_DIRS = [
  { key: 's', label: '下边' },
  { key: 'e', label: '右边' },
  { key: 'w', label: '左边' },
  { key: 'nw', label: '左上角' },
  { key: 'ne', label: '右上角' },
  { key: 'sw', label: '左下角' },
  { key: 'se', label: '右下角' },
] as const;

function startFloatResize(event: PointerEvent): void {
  if (!floating.value) return;
  endFloatInteraction(floatResizeCleanup);
  const target = event.currentTarget as HTMLElement;
  const dir = target.dataset.dir ?? 'se';
  const startX = event.clientX;
  const startY = event.clientY;
  const originX = floatRect.x;
  const originY = floatRect.y;
  const originW = floatRect.width;
  const originH = floatRect.height;
  target.setPointerCapture?.(event.pointerId);
  const onMove = (ev: PointerEvent) => {
    const dx = ev.clientX - startX;
    const dy = ev.clientY - startY;
    let x = originX;
    let y = originY;
    let w = originW;
    let h = originH;
    if (dir.includes('e')) w = originW + dx;
    if (dir.includes('s')) h = originH + dy;
    if (dir.includes('w')) { w = originW - dx; x = originX + dx; }
    if (dir.includes('n')) { h = originH - dy; y = originY + dy; }
    // 缩到最小尺寸时，抓住的那条边停住，对边不动。
    if (w < FLOAT_MIN_W) { if (dir.includes('w')) x += w - FLOAT_MIN_W; w = FLOAT_MIN_W; }
    if (h < FLOAT_MIN_H) { if (dir.includes('n')) y += h - FLOAT_MIN_H; h = FLOAT_MIN_H; }
    floatRect.x = x;
    floatRect.y = y;
    floatRect.width = w;
    floatRect.height = h;
    clampFloatRect();
  };
  const finish = () => {
    target.releasePointerCapture?.(event.pointerId);
    target.removeEventListener('pointermove', onMove);
    target.removeEventListener('pointerup', finish);
    target.removeEventListener('pointercancel', finish);
    floatResizeCleanup = null;
  };
  target.addEventListener('pointermove', onMove);
  target.addEventListener('pointerup', finish);
  target.addEventListener('pointercancel', finish);
  floatResizeCleanup = finish;
  event.preventDefault();
}

function enterFloating(): void {
  expanded.value = true;
  floating.value = true;
  clampFloatRect();
}

function fixToSidebar(): void {
  floating.value = false;
  expanded.value = true;
}

function collapseToRail(): void {
  floating.value = false;
  expanded.value = false;
}

function restoreSidebar(): void {
  floating.value = false;
  expanded.value = true;
}

function handleViewportResize(): void {
  if (floating.value) clampFloatRect();
}

watch(expanded, (open) => {
  try { window.localStorage.setItem(COLLAPSED_KEY, open ? '0' : '1'); } catch { /* best effort */ }
});
watch(width, (px) => {
  try { window.localStorage.setItem(WIDTH_KEY, String(px)); } catch { /* best effort */ }
});

function startResize(event: PointerEvent): void {
  const handle = event.currentTarget as HTMLElement;
  event.preventDefault();
  handle.setPointerCapture(event.pointerId);
  const startX = event.clientX;
  const startWidth = width.value;
  resizing.value = true;
  const finish = (ev: PointerEvent) => {
    if (handle.hasPointerCapture(ev.pointerId)) handle.releasePointerCapture(ev.pointerId);
    handle.removeEventListener('pointermove', onMove);
    handle.removeEventListener('pointerup', finish);
    handle.removeEventListener('pointercancel', finish);
    resizing.value = false;
  };
  const onMove = (ev: PointerEvent) => {
    if (handle.hasPointerCapture(ev.pointerId)) {
      // The handle is on the left edge: dragging left makes the rail wider.
      width.value = clampWidth(startWidth + startX - ev.clientX);
    }
  };
  handle.addEventListener('pointermove', onMove);
  handle.addEventListener('pointerup', finish);
  handle.addEventListener('pointercancel', finish);
}

/* ── Generic embedded page ─────────────────────────────────────────────── */
type FrameState = 'empty' | 'loading' | 'ready' | 'timeout' | 'blocked' | 'error';

// Keep the managed Harness on the console origin for cookies and embedding.
const draftUrl = ref(migrateHarnessUrl(
  resolveEmbeddedPageUrlNow(new URL('/xxrh/', window.location.origin).toString()),
  window.location.origin,
));
const activeUrl = ref(draftUrl.value);
const managedTheme = computed(() => {
  if (!activeUrl.value) return undefined;
  const url = new URL(activeUrl.value);
  if (url.origin === window.location.origin && /^\/xxrh(?:\/|$)/.test(url.pathname)) return platformPalette.value;
  return undefined;
});
const frameKey = ref(0);
const frameEl = ref<HTMLIFrameElement | null>(null);
const pendingSessionId = ref<string | null>(null);
const initialBlockReason = activeUrl.value
  ? embeddedPageBlockReason(activeUrl.value)
  : null;
const frameState = ref<FrameState>(initialBlockReason ? 'blocked' : activeUrl.value ? 'loading' : 'empty');
const errorText = ref(initialBlockReason === 'mixed-content'
  ? '当前控制台使用 HTTPS，浏览器会拦截 HTTP 子页面。请改用 HTTPS 地址，或点右上角在新窗口打开。'
  : initialBlockReason === 'self-embed'
    ? '不能把当前控制台再次嵌入自己；请填写其他目标网页地址。'
    : '');
const urlError = ref('');
let loadTimer: number | null = null;

function clearLoadTimer(): void {
  if (loadTimer !== null) window.clearTimeout(loadTimer);
  loadTimer = null;
}

function saveUrl(url: string): void {
  try { window.localStorage.setItem(EMBEDDED_PAGE_URL_KEY, url); } catch { /* best effort */ }
}

function rememberEmptyUrl(): void {
  try { window.localStorage.setItem(EMBEDDED_PAGE_URL_KEY, ''); } catch { /* best effort */ }
}

function blockMessage(reason: ReturnType<typeof embeddedPageBlockReason>): string {
  if (reason === 'mixed-content') {
    return tr('当前控制台使用 HTTPS，浏览器会拦截 HTTP 子页面。HTTP 服务可在独立窗口打开；嵌入时请改用 HTTPS 或同源入口。');
  }
  if (reason === 'self-embed') {
    return tr('不能把当前控制台再次嵌入自己；请填写其他目标网页地址。');
  }
  return '';
}

function armLoadTimer(): void {
  clearLoadTimer();
  // Some cross-origin pages do not expose useful error details.  After a
  // generous grace period, keep the frame interactive and show the browser
  // restriction hint instead of declaring a healthy page from a fetch probe.
  loadTimer = window.setTimeout(() => {
    loadTimer = null;
    if (frameState.value === 'loading') {
      frameState.value = 'timeout';
      errorText.value = tr('浏览器在 12 秒内没有确认页面显示；目标站点可能禁止 iframe，或网络仍在等待。可以重新加载，或点右上角在新窗口打开。');
    }
  }, 12_000);
}

function loadPage(raw = draftUrl.value): boolean {
  clearLoadTimer();
  errorText.value = '';
  urlError.value = '';
  const normalized = normalizeEmbeddedPageUrl(raw);
  if (!normalized) {
    // Keep the currently displayed page intact while the operator corrects a
    // typo; an invalid draft must not silently erase a working embed.
    if (!activeUrl.value) frameState.value = 'empty';
    urlError.value = tr('请输入完整的网页地址（支持 http:// 或 https://）。');
    return false;
  }

  draftUrl.value = normalized;
  activeUrl.value = normalized;
  saveUrl(normalized);
  const reason = embeddedPageBlockReason(normalized);
  if (reason) {
    frameState.value = 'blocked';
    errorText.value = blockMessage(reason);
    return false;
  }
  frameState.value = 'loading';
  frameKey.value += 1;
  armLoadTimer();
  return true;
}

function clearPage(): void {
  clearLoadTimer();
  draftUrl.value = '';
  activeUrl.value = '';
  frameState.value = 'empty';
  errorText.value = '';
  urlError.value = '';
  rememberEmptyUrl();
}

function onFrameLoad(): void {
  clearLoadTimer();
  frameState.value = 'ready';
  errorText.value = '';
  postPendingSession();
}

function onFrameError(): void {
  clearLoadTimer();
  frameState.value = 'error';
  errorText.value = tr('目标网页无法加载，或目标站点禁止被 iframe 嵌入。可以点右上角在新窗口打开。');
}

/**
 * The platform console and a directly-entered Harness URL normally have
 * different origins (5006 vs 5008), so localStorage cannot select the new
 * session inside the iframe.  Use a narrowly-scoped postMessage instead;
 * the Harness validates the message shape and opens only an existing session.
 */
function postPendingSession(): void {
  const id = pendingSessionId.value;
  const frame = frameEl.value;
  if (!id || !frame?.contentWindow || !activeUrl.value) return;
  try {
    frame.contentWindow.postMessage(
      { type: 'xr-agent-session', sessionId: id },
      new URL(activeUrl.value).origin,
    );
    // If the iframe is still loading, keep the id so onFrameLoad() can retry
    // after the Harness has installed its message listener.  Clearing here
    // would lose the externally-created session during that startup race.
    if (frameState.value === 'ready') pendingSessionId.value = null;
  } catch {
    // Invalid/blocked frame URLs are handled by the normal frame state.
  }
}

const statusLabel = computed(() => {
  switch (frameState.value) {
    case 'loading': return tr('正在加载');
    case 'ready': return tr('页面已载入');
    case 'timeout': return tr('未确认显示');
    case 'blocked': return tr('浏览器已拦截');
    case 'error': return tr('加载失败');
    default: return tr('等待网页地址');
  }
});
const statusClass = computed(() => `state-${frameState.value}`);
const hasFrame = computed(() => !!activeUrl.value && frameState.value !== 'blocked');

function onStorage(event: StorageEvent): void {
  if (event.key !== EMBEDDED_PAGE_URL_KEY || event.newValue === draftUrl.value) return;
  const next = normalizeEmbeddedPageUrl(event.newValue ?? '');
  if (next) loadPage(next);
  else clearPage();
}

function receiveFrameTraffic(event: MessageEvent): void {
  if (event.origin !== window.location.origin || event.source !== frameEl.value?.contentWindow) return;
  if (!activeUrl.value || !/^\/xxrh(?:\/|$)/.test(new URL(activeUrl.value).pathname)) return;
  const data = event.data;
  if (data?.type !== 'xr-visit-harness-traffic' || typeof data.down !== 'number'
      || typeof data.up !== 'number') return;
  addTraffic('harness', data.down, data.up);
}

onMounted(() => {
  window.addEventListener('message', receiveFrameTraffic);
  window.addEventListener('storage', onStorage);
  window.addEventListener('resize', handleViewportResize);
  if (frameState.value === 'loading') armLoadTimer();
});
onUnmounted(() => {
  window.removeEventListener('message', receiveFrameTraffic);
  clearLoadTimer();
  window.removeEventListener('storage', onStorage);
  window.removeEventListener('resize', handleViewportResize);
  endFloatInteraction(floatDragCleanup);
  endFloatInteraction(floatResizeCleanup);
});
</script>

<template>
  <aside
    class="brain-panel"
    data-testid="embedded-web-panel"
    :class="{ collapsed: !expanded && !floating, floating, resizing }"
    :style="floating
      ? { left: `${floatRect.x}px`, top: `${floatRect.y}px`, width: `${floatRect.width}px`, height: `${floatRect.height}px` }
      : expanded ? { width: `min(${width}px, 42vw)` } : undefined"
  >
    <div v-show="expanded || floating" class="brain-open">
      <button
        v-if="!floating"
        class="resize-handle"
        type="button"
        :title="tr('拖拽调整面板宽度')"
        :aria-label="tr('拖拽调整面板宽度')"
        @pointerdown="startResize"
      />

      <div class="brain-head" :class="{ draggable: floating }" @pointerdown="startFloatDrag">
        <form class="embed-address-bar" data-testid="embedded-url-bar" novalidate @submit.prevent="loadPage()">
          <span class="url-label">URL</span>
          <input
            v-model="draftUrl"
            type="url"
            inputmode="url"
            autocomplete="off"
            spellcheck="false"
            :placeholder="tr('输入目标网页地址')"
            :aria-label="tr('嵌入网页 URL')"
          />
          <button type="submit" class="load-btn" :title="tr('加载地址')">{{ tr('加载') }}</button>
          <button
            v-if="activeUrl"
            type="button"
            class="address-clear-btn"
            :aria-label="tr('清除当前网页地址')"
            @click="clearPage"
          ><UiTooltip parent-trigger :label="tr('清除当前网页地址')">×</UiTooltip></button>
        </form>
        <div class="window-actions" @pointerdown.stop>
          <PanelLayoutButton
            class="window-float"
            :action="floating ? 'dock' : 'float'"
            :label="floating ? tr('收回右侧栏') : tr('浮窗（可拖动）')"
            @click.stop="floating ? fixToSidebar() : enterFloating()"
          />
          <PanelLayoutButton
            class="window-collapse"
            :action="floating ? 'close' : 'collapse'"
            :label="tr('收起到侧边栏')"
            @click.stop="collapseToRail"
          />
        </div>
      </div>

      <p v-if="urlError" class="url-error" role="alert">{{ urlError }}</p>

      <div class="frame-shell">
        <iframe
          v-if="hasFrame"
          :key="frameKey"
          ref="frameEl"
          class="brain-frame"
          :src="activeUrl"
          :data-xr-platform-theme="managedTheme"
          :title="tr('嵌入网页')"
          loading="eager"
          referrerpolicy="no-referrer"
          allow="camera; microphone; autoplay; clipboard-read; clipboard-write; fullscreen"
          allowfullscreen
          @load="onFrameLoad"
          @error="onFrameError"
        />
        <div v-if="frameState === 'empty'" class="frame-empty">
          <span class="empty-mark">↗</span>
          <strong>{{ tr('把大脑或任意网页放进来') }}</strong>
          <span>{{ tr('输入 URL 后点击“加载”。页面在独立 iframe 中运行，平台不会读取或改写它。') }}</span>
        </div>
        <div v-else-if="frameState === 'blocked' || frameState === 'timeout' || frameState === 'error'" class="frame-message">
          <strong>{{ frameState === 'blocked' ? tr('暂时不能嵌入') : frameState === 'timeout' ? tr('暂未确认显示') : tr('网页没有显示') }}</strong>
          <span>{{ errorText }}</span>
          <a v-if="activeUrl" :href="activeUrl" target="_blank" rel="noopener noreferrer">{{ tr('在新窗口打开 ↗') }}</a>
        </div>
        <div v-else-if="frameState === 'loading'" class="frame-loading" aria-live="polite">
          {{ tr('正在载入网页…') }}
        </div>
      </div>

      <template v-if="floating">
        <div v-for="dir in RESIZE_DIRS" :key="dir.key" class="float-size" :class="`fs-${dir.key}`" :data-dir="dir.key"
          role="separator" :aria-label="tr('拖动调整浮窗大小（{0}）', { '0': dir.label })" :title="tr('拖动调整浮窗大小')"
          @pointerdown.stop="startFloatResize" />
      </template>
    </div>

    <div v-show="!expanded && !floating" class="brain-rail" :title="tr('归位到右侧栏')"
      role="button" tabindex="0" @click="restoreSidebar" @keydown.enter="restoreSidebar" @keydown.space.prevent="restoreSidebar">
      <span class="rail-fold" aria-hidden="true">›</span>
      <span class="rail-title">{{ tr('网页嵌入') }}</span>
      <span class="dot" :class="statusClass" :title="statusLabel" />
    </div>
  </aside>
</template>

<style scoped>
.brain-panel {
  position: relative;
  width: 380px;
  flex: none;
  display: flex;
  flex-direction: column;
  min-height: 0;
  border-left: 1px solid var(--xr-line-strong);
  background: var(--xr-surface);
}
.brain-panel.floating {
  position: fixed;
  z-index: 1100;
  min-width: 320px;
  min-height: 260px;
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-md);
  box-shadow: 0 18px 48px rgba(15, 23, 42, .24), 0 0 0 1px rgba(37, 99, 235, .12);
  overflow: hidden;
}
.resize-handle {
  position: absolute;
  left: -3px;
  top: 0;
  bottom: 0;
  width: 7px;
  padding: 0;
  border: none;
  background: transparent;
  cursor: col-resize;
  touch-action: none;
  z-index: 3;
}
.resize-handle:hover { background: rgba(37, 99, 235, 0.18); }
.brain-panel.resizing .brain-frame { pointer-events: none; }
.brain-open {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.brain-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 38px;
  padding: 6px 8px;
  border-bottom: 1px solid var(--xr-line-soft);
}
.brain-panel.floating .brain-head { cursor: move; user-select: none; }
.window-actions {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.fold-btn,
.rail-fold,
.icon-btn {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: none;
  border: none;
  border-radius: var(--xr-radius-xs);
  padding: 3px 5px;
  color: var(--xr-action);
  font-size: var(--xr-fs-title);
  line-height: 1;
  cursor: pointer;
  text-decoration: none;
}
.fold-btn:hover,
.brain-rail:hover .rail-fold,
.icon-btn:hover:not(:disabled) { background: var(--xr-surface-soft); }
.icon-btn:disabled { opacity: 0.35; cursor: default; }
/* 两侧栏统一：切换按钮始终在自己的栏内，不盖住主内容或浮窗。 */
.fold-btn,
.rail-fold {
  width: 22px;
  height: 22px;
  padding: 0;
  background: var(--xr-control-bg);
  border: 1px solid var(--xr-line-strong);
  border-radius: 6px;
  box-shadow: 0 1px 4px rgba(15, 23, 42, 0.10);
}
.fold-btn:hover,
.brain-rail:hover .rail-fold { background: var(--xr-surface-soft); border-color: var(--xr-info-line); }
.embed-heading {
  min-width: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  line-height: 1.1;
}
.head-title {
  font-size: var(--xr-fs-body);
  font-weight: 700;
  color: var(--xr-text-strong);
  white-space: nowrap;
}
.head-subtitle {
  margin-top: 2px;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  letter-spacing: 0.08em;
  white-space: nowrap;
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--xr-text-3);
  flex: none;
}
.dot.state-loading { background: #f59e0b; animation: embed-pulse 1.2s ease-in-out infinite; }
.dot.state-ready { background: #2f6bff; }
.dot.state-timeout { background: #f59e0b; }
.dot.state-blocked,
.dot.state-error { background: #d63d82; }
.status-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
}
.embed-address-bar {
  min-width: 0;
  flex: 1 1 auto;
  order: 0;
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 0;
  padding: 4px 5px 4px 7px;
  border: 1px solid var(--xr-line);
  border-radius: 8px;
  background: var(--xr-surface);
  box-shadow: inset 0 1px 2px rgba(21, 37, 75, 0.03);
}
.url-label {
  flex: none;
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  color: var(--xr-text-3);
  letter-spacing: 0.08em;
}
.embed-address-bar input {
  min-width: 0;
  flex: 1;
  height: 27px;
  box-sizing: border-box;
  border: none;
  outline: none;
  border-radius: 4px;
  padding: 4px 2px;
  color: var(--xr-info);
  background: var(--xr-control-bg);
  font-size: var(--xr-fs-caption);
}
.embed-address-bar:focus-within { border-color: var(--xr-info-line); box-shadow: 0 0 0 2px rgba(47, 107, 255, 0.12); }
.url-error {
  flex: none;
  margin: -2px 10px 5px;
  color: var(--xr-pink-700);
  font-size: var(--xr-fs-micro);
  line-height: 1.4;
}
.load-btn {
  flex: none;
  height: 27px;
  border: 1px solid #2f6bff;
  border-radius: 6px;
  padding: 0 9px;
  background: #2f6bff;
  color: #fff;
  font-size: var(--xr-fs-caption);
  font-weight: 700;
  cursor: pointer;
}
.load-btn:hover { background: #2458d8; }
.address-clear-btn {
  flex: none;
  width: 21px;
  height: 21px;
  border: none;
  border-radius: 50%;
  padding: 0;
  background: var(--xr-surface-3);
  color: var(--xr-text-2);
  font-size: var(--xr-fs-display);
  line-height: 1;
  cursor: pointer;
}
.address-clear-btn:hover { background: var(--xr-line-soft); color: var(--xr-pink-700); }
.frame-shell {
  position: relative;
  flex: 1;
  min-height: 0;
  margin: 0 7px;
  overflow: hidden;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.brain-frame {
  display: block;
  width: 100%;
  height: 100%;
  min-height: 0;
  border: none;
  background: var(--xr-surface);
}
.frame-empty,
.frame-message,
.frame-loading {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 9px;
  padding: 24px;
  text-align: center;
  color: var(--xr-text-3);
  font-size: var(--xr-fs-caption);
  line-height: 1.7;
}
.frame-empty strong,
.frame-message strong { color: var(--xr-info); font-size: var(--xr-fs-title); }
.frame-empty span:not(.empty-mark),
.frame-message span { max-width: 270px; }
.empty-mark { color: var(--xr-info); font-size: 28px; line-height: 1; }
.frame-message a { color: var(--xr-info); font-weight: 700; text-decoration: none; }
.frame-message a:hover { text-decoration: underline; }
.frame-loading {
  inset: 7px auto auto 7px;
  right: auto;
  bottom: auto;
  padding: 4px 8px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--xr-surface) 92%, transparent);
  color: var(--xr-text-2);
  line-height: 1.2;
  box-shadow: 0 2px 8px rgba(21, 37, 75, 0.08);
}
.embed-hint {
  flex: none;
  margin: 6px 10px 7px;
  color: var(--xr-text-3);
  font-size: var(--xr-fs-micro);
  line-height: 1.5;
}
/* 浮窗缩放：3 条边 + 4 个角；顶边不做缩放（按住页头即拖动）。 */
.float-size {
  position: absolute;
  touch-action: none;
  background: transparent;
}
.brain-panel.floating .fs-s { bottom: 0; left: 10px; right: 10px; height: 8px; cursor: ns-resize; z-index: 6; }
.brain-panel.floating .fs-e { right: 0; top: 10px; bottom: 10px; width: 8px; cursor: ew-resize; z-index: 6; }
.brain-panel.floating .fs-w { left: 0; top: 10px; bottom: 10px; width: 8px; cursor: ew-resize; z-index: 6; }
.brain-panel.floating .fs-nw { top: 0; left: 0; width: 16px; height: 16px; cursor: nwse-resize; z-index: 7; }
.brain-panel.floating .fs-ne { top: 0; right: 0; width: 16px; height: 16px; cursor: nesw-resize; z-index: 7; }
.brain-panel.floating .fs-sw { bottom: 0; left: 0; width: 16px; height: 16px; cursor: nesw-resize; z-index: 7; }
.brain-panel.floating .fs-se { bottom: 0; right: 0; width: 16px; height: 16px; cursor: nwse-resize; z-index: 7; }
.float-size:hover { background: rgba(37, 99, 235, 0.16); }
.brain-panel.collapsed { width: 32px !important; }
.brain-panel.collapsed .resize-handle { display: none; }
.brain-rail {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 8px 0;
  /* 整条细栏都是展开热区（2026-09-24 用户定调：不只是小钮）。 */
  cursor: pointer;
}
.brain-rail:hover { background: var(--xr-surface-soft); }
.rail-title {
  flex: 1;
  min-height: 0;
  writing-mode: vertical-rl;
  font-size: var(--xr-fs-body);
  color: var(--xr-text-2);
  letter-spacing: 0.2em;
  white-space: nowrap;
  overflow: hidden;
}
@keyframes embed-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}
@media (max-width: 900px) {
  .brain-panel {
    width: 100% !important;
    border-left: none;
    border-top: 1px solid var(--xr-line-strong);
  }
  .brain-panel:not(.collapsed) { height: 500px; }
  .resize-handle { display: none; }
  .brain-panel.collapsed {
    width: 100% !important;
    height: 34px;
    padding: 0 8px;
  }
  .brain-rail {
    flex-direction: row;
    align-items: center;
    padding: 0;
    gap: 8px;
  }
  .rail-title {
    writing-mode: horizontal-tb;
    letter-spacing: 0.1em;
  }
}
</style>
