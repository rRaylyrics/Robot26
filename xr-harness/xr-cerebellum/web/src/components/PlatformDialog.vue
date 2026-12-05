<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { onMounted, onBeforeUnmount, ref } from 'vue';
defineProps<{ title: string; eyebrow?: string; wide?: boolean; compact?: boolean; dialogClass?: string; hideCloseTooltip?: boolean }>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement>();
const previousFocus = document.activeElement as HTMLElement | null;
onMounted(() => dialog.value?.showModal());
onBeforeUnmount(() => { dialog.value?.close(); previousFocus?.focus(); });
</script>

<template>
  <Teleport to="body">
    <dialog ref="dialog" class="platform-dialog" :class="[dialogClass, { wide, compact }]" :aria-label="title"
      @cancel.prevent="emit('close')" @click="(event) => { if (event.target === dialog) emit('close'); }">
      <section>
        <header><div><span v-if="eyebrow" class="eyebrow">{{ eyebrow }}</span><h2>{{ title }}</h2></div>
          <button type="button" class="close" :aria-label="tr('关闭弹窗')" @click="emit('close')">
            <UiTooltip v-if="!hideCloseTooltip" parent-trigger :label="tr('关闭弹窗')">×</UiTooltip>
            <template v-else>×</template>
          </button>
        </header>
        <div class="dialog-content"><slot /></div>
        <footer v-if="$slots.footer"><slot name="footer" /></footer>
      </section>
    </dialog>
  </Teleport>
</template>

<style scoped>
.platform-dialog{border:1px solid var(--xr-line-soft);border-radius:20px;padding:0;width:min(760px,calc(100vw - 32px));max-width:1100px;max-height:calc(100dvh - 48px);color:var(--xr-text);background:var(--xr-surface);box-shadow:var(--xr-shadow-float);font-family:inherit}
.platform-dialog.wide{width:min(1040px,calc(100vw - 32px))}
.platform-dialog.compact{width:min(480px,calc(100vw - 32px))}
.platform-dialog::backdrop{background:var(--xr-dialog-backdrop);backdrop-filter:blur(5px)}
section{display:flex;flex-direction:column;max-height:calc(100dvh - 50px)}
header{display:flex;align-items:center;justify-content:space-between;gap:20px;padding:24px 28px 18px;background:var(--xr-surface);border-bottom:1px solid var(--xr-line-soft);flex-shrink:0}
.eyebrow{font-size:10px;font-weight:700;letter-spacing:2px;color:var(--xr-action-strong)}h2{margin:6px 0 0;font-size:23px;font-weight:650;letter-spacing:-.5px;color:var(--xr-text-strong)}
button.close{flex-shrink:0;background:var(--xr-surface-soft);color:var(--xr-text);border:0;border-radius:50%;width:34px;height:34px;cursor:pointer;font-size:23px;margin:0;padding:0}
.dialog-content{overflow:auto;padding:24px 28px;overscroll-behavior:contain}footer{padding:16px 28px;border-top:1px solid var(--xr-line-soft);background:var(--xr-surface);display:flex;align-items:center;justify-content:space-between;gap:16px;flex-shrink:0}
@media(max-width:600px){header,.dialog-content,footer{padding:18px}h2{font-size:20px}footer{flex-wrap:wrap}}
</style>
