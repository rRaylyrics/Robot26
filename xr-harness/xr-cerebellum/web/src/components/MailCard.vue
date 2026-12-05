<script setup lang="ts">
import { t as tr } from '../i18n';
/**
 * 一封邮件的**卡片**（直播收发件箱两栏共用）。
 *
 * 折叠态就是邮件列表里的一行（MailEnvelopeView dense）：等级/类别戳、主题、
 * 一行路由（谁写给谁、抄送谁）、限高三行的摘要——一栏里几十封信能一眼扫过。
 * 点开才是完整邮件（信头 + 正文 + 原始信封），与回放 F12 详情面板同一个组件。
 *
 * 展开态每封各持有，互不影响：看旧信不该把新信的展开状态一起改掉。
 */
import { ref } from 'vue';
import type { ReplayMailNode } from '../replayTimeline';
import MailEnvelopeView from './MailEnvelopeView.vue';

defineProps<{ node: ReplayMailNode }>();

const open = ref(false);

function toggle(): void {
  open.value = !open.value;
}

function onKey(ev: KeyboardEvent): void {
  // role="button" 的元素要自己实现键盘语义（Enter/Space）——原生 button 不能
  // 包块级内容，这里用可聚焦的 div 换合法嵌套，代价是补这两个键。
  if (ev.key === 'Enter' || ev.key === ' ' || ev.key === 'Spacebar') {
    ev.preventDefault();
    toggle();
  }
}
</script>

<template>
  <article class="mail-card" :class="[`cat-${node.category}`, `lv${node.level}`, { open }]">
    <div
      class="card-toggle"
      role="button"
      tabindex="0"
      :aria-expanded="open"
      :title="open ? tr('收起完整邮件') : tr('展开完整邮件')"
      @click="toggle"
      @keydown="onKey"
    >
      <MailEnvelopeView :node="node" dense />
      <span class="toggle-hint">{{ open ? tr('收起邮件') : tr('展开完整邮件') }}</span>
    </div>
    <div v-if="open" class="card-full">
      <MailEnvelopeView :node="node" />
    </div>
  </article>
</template>

<style scoped>
.mail-card {
  margin: 5px 7px;
  border: 1px solid var(--xr-line-soft);
  border-left: 3px solid var(--xr-text-3);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
  overflow: hidden;
}
/* 类别使用平台语义色，等级决定强调程度。 */
.mail-card.cat-progress { border-left-color: var(--xr-accent-teal); }
.mail-card.cat-alert { border-left-color: var(--xr-danger-strong); }
.mail-card.cat-step { border-left-color: var(--xr-warn); }
.mail-card.cat-result { border-left-color: var(--xr-action); }
.mail-card.cat-memory { border-left-color: var(--xr-violet); }
.mail-card.cat-other { border-left-color: var(--xr-text-3); }
.mail-card.lv1 { border-top-color: var(--xr-danger-line); border-right-color: var(--xr-danger-line); border-bottom-color: var(--xr-danger-line); background: var(--xr-surface); }
.mail-card.lv3 { background: var(--xr-surface); }
.mail-card.open {
  border-block-color: var(--xr-selected-line);
  border-inline-end-color: var(--xr-selected-line);
  box-shadow: var(--xr-shadow-card);
}
.card-toggle { display: block; padding: 8px 9px 7px; cursor: pointer; }
.card-toggle:hover { background: var(--xr-surface-soft); }
.card-toggle:focus-visible { outline: 2px solid var(--xr-focus); outline-offset: -2px; }
.toggle-hint { display: inline-block; margin-top: 5px; color: var(--xr-text-2); font-size: var(--xr-fs-micro); }
.toggle-hint::before { content: '▸ '; }
.mail-card.open .toggle-hint::before { content: '▾ '; }
.card-full { padding: 0 9px 10px; border-top: 1px dashed var(--xr-line-soft); margin-top: 2px; padding-top: 9px; }
</style>
