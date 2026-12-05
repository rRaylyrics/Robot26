<script setup lang="ts">
import { currentLocale, isLocale, t as tr } from '../i18n';
import type { CerebellumClient } from '../api';
import { platformPalette } from '../platformTheme';
import { systemLanguage } from '../systemLanguage';
import { onMounted, onUnmounted, ref, watch } from 'vue';
import { XRH_CURRENT_SESSION_KEY } from '../brainChat';
import scrollbarStyles from '../scrollbars.css?inline';
import { trackAgentSession, stopAgentPolling, XR_AGENT_SESSION_EVENT } from '../agentRun';

// The managed same-origin route owns login, session APIs and realtime transport.
// Keep this frame mounted across workspace changes so drafts and streams survive.
const frame = ref<HTMLIFrameElement | null>(null);
const props = defineProps<{ client: CerebellumClient; settingsOpen?: boolean; settingsSection?: string; settingsTitle?: string }>();
const emit = defineEmits<{ 'settings-open': []; 'settings-close': []; 'frame-interaction': []; 'device-seat': [target: HTMLElement | undefined]; 'getting-started-seat': [target: HTMLElement | undefined]; 'model-selected': [id: string] }>();
const loaded = ref(false);
const source = '/xxrh/';
const embeddedSource = `${source}?xrEmbed=platform`;
function selectedSession(raw: string | null): void {
  try {
    const value = JSON.parse(raw ?? '{}') as { sessionId?: unknown };
    trackAgentSession(typeof value.sessionId === 'string' && value.sessionId.trim() ? value.sessionId : null, new URL(source, window.location.origin).href);
  } catch { /* Malformed storage is not an authoritative selection. */ }
}
function onStorage(event: StorageEvent): void {
  if (event.key === XRH_CURRENT_SESSION_KEY && event.url.startsWith(new URL(source, window.location.origin).href)) {
    selectedSession(event.newValue);
  }
}
let deviceSeatObserver: MutationObserver | undefined;
let deviceSeat: HTMLElement | undefined;
let gettingStartedSeat: HTMLElement | undefined;
let selectedModel = '';
let observedDocument: Document | null | undefined;
function onFramePointerDown(): void { emit('frame-interaction'); }
function observeDeviceSeat(): void {
  deviceSeatObserver?.disconnect();
  observedDocument?.removeEventListener('pointerdown', onFramePointerDown, true);
  const doc = observedDocument = frame.value?.contentDocument;
  doc?.addEventListener('pointerdown', onFramePointerDown, true);
  const sync = () => {
    // The Brain owns the seat, while Vue mounts the existing operator controls into it.
    const next = doc?.querySelector<HTMLElement>(
      '[data-content-phase="active"] [data-xr-device-seat="active"]',
    ) ?? undefined;
    const nextGuide = doc?.querySelector<HTMLElement>('[data-xr-getting-started-seat]') ?? undefined;
    const nextModel = doc?.querySelector<HTMLElement>('[data-content-phase="hero"] [data-model-id], [data-content-phase="active"] [data-model-id]')?.dataset.modelId ?? '';
    if (nextModel !== selectedModel) { selectedModel = nextModel; emit('model-selected', nextModel); }
    if (nextGuide !== gettingStartedSeat) {
      gettingStartedSeat = nextGuide;
      emit('getting-started-seat', nextGuide);
    }
    if (next === deviceSeat) return;
    deviceSeat = next;
    emit('device-seat', next);
  };
  sync();
  if (!doc?.body) return;
  deviceSeatObserver = new MutationObserver(sync);
  deviceSeatObserver.observe(doc.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-content-phase', 'data-model-id'] });
}
function onLoad(): void {
  loaded.value = true;
  const doc = frame.value?.contentDocument;
  if (doc?.head && !doc.getElementById('xr-platform-scrollbars')) {
    const style = doc.createElement('style');
    style.id = 'xr-platform-scrollbars';
    style.textContent = scrollbarStyles;
    doc.head.append(style);
  }
  observeDeviceSeat();
  sendLocale();
  try { selectedSession(localStorage.getItem(XRH_CURRENT_SESSION_KEY)); } catch { /* storage disabled */ }
}
function sendLocale(): void {
  frame.value?.contentWindow?.postMessage({ type: 'xr-platform-locale', locale: currentLocale.value }, window.location.origin);
}
function sendSettings(): void {
  frame.value?.contentWindow?.postMessage({ type: 'xr-platform-settings', open: !!props.settingsOpen, ...(props.settingsSection ? { section: props.settingsSection } : {}) }, window.location.origin);
}
watch(() => [props.settingsOpen, props.settingsSection], sendSettings);
function onMessage(event: MessageEvent): void {
  if (event.origin !== window.location.origin || event.source !== frame.value?.contentWindow) return;
  if (event.data?.type === 'xr-platform-ready') sendLocale();
  if (event.data?.type === 'xr-platform-settings-ready') sendSettings();
  if (event.data?.type === 'xr-platform-settings-open') emit('settings-open');
  if (event.data?.type === 'xr-platform-settings-close') emit('settings-close');
  if (event.data?.type === 'xr-platform-locale-request' && isLocale(event.data.locale)) {
    void systemLanguage.select(props.client, event.data.locale).finally(sendLocale);
  }
}
watch(currentLocale, sendLocale);
function onSession(event: Event): void {
  const id = (event as CustomEvent<{ sessionId?: string }>).detail?.sessionId;
  if (id) frame.value?.contentWindow?.postMessage({ type: XR_AGENT_SESSION_EVENT, sessionId: id }, window.location.origin);
}
onMounted(() => {
  window.addEventListener('storage', onStorage);
  window.addEventListener(XR_AGENT_SESSION_EVENT, onSession);
  window.addEventListener('message', onMessage);
});
onUnmounted(() => {
  deviceSeatObserver?.disconnect();
  observedDocument?.removeEventListener('pointerdown', onFramePointerDown, true);
  stopAgentPolling();
  window.removeEventListener('storage', onStorage);
  window.removeEventListener(XR_AGENT_SESSION_EVENT, onSession);
  window.removeEventListener('message', onMessage);
  emit('getting-started-seat', undefined);
});
defineExpose({ focusComposer: () => frame.value?.contentDocument?.querySelector<HTMLElement>('[data-content-phase="hero"] [data-composer-input="true"], [data-content-phase="active"] [data-composer-input="true"]')?.focus() });
</script>

<template>
  <section class="agent-workspace" :class="{ 'agent-settings-workspace': settingsOpen }" :aria-label="tr('Agent 对话工作区')">
    <p v-if="!loaded" class="agent-loading" role="status">{{ tr('正在连接 Agent…') }}</p>
    <header v-if="settingsOpen && settingsTitle" class="agent-settings-heading"><h2>{{ settingsTitle }}</h2></header>
    <iframe ref="frame" :src="embeddedSource" :data-xr-platform-theme="platformPalette" :title="tr('XR Agent 任务对话')" @load="onLoad"
      allow="camera; microphone; autoplay; clipboard-read; clipboard-write; fullscreen" />
  </section>
</template>
