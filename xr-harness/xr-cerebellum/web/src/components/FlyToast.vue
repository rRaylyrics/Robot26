<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
/**
 * 静默吐司浮窗壳——所有「不占整页」弹窗共用的一套右上角浮窗框架
 * （接管并行理由 / 判定三弹窗：纠偏·完成·失败），皮按语义着色：
 *
 *   tone="info"  青（中性信息，如接管并行理由补录）
 *   tone="warn"  黄（mistake / 纠偏——做错但可纠偏）
 *   tone="ok"    绿（完成 / 提交成功一闪）
 *   tone="err"   红（失败 / 错误）
 *
 * 壳层只管：定位（右上角 fixed）、入场动画、标题栏（标题 + 完成徽标 + ×）、
 * 语义底色与 --fly-accent 强调色变量（壳内白色提交按钮的文字色随皮走）。
 * 内容（输入框 / 语音行 / 按钮排）全部由默认插槽提供，样式归宿主组件。
 * × 只发 close 事件——收起语义（取消判定 / 中止录音 / 仅收起）由宿主定。
 */
withDefaults(defineProps<{
  /** 语义皮（缺省 info 青）。 */
  tone?: 'info' | 'warn' | 'ok' | 'err';
  /** 标题栏文本（含前缀 emoji，如「🛠 输入纠偏指令」）。 */
  title: string;
  /** true = 提交完成态：皮转绿、标题旁弹「doneText」徽标（默认 3s 内由宿主收回）。 */
  done?: boolean;
  /** 完成徽标文本。 */
  doneText?: string;
}>(), { tone: 'info', done: false, doneText: '✓ 完成' });

const emit = defineEmits<{
  /** 用户点 × 收起浮窗（语义由宿主决定：取消 / 中止 / 仅收起）。 */
  (e: 'close'): void;
}>();
</script>

<template>
  <div
    class="fly-toast"
    :class="[`tone-${tone}`, { done }]"
    role="status"
  >
    <div class="fly-header">
      <span class="fly-title">{{ title }}</span>
      <span v-if="done" class="fly-check">{{ doneText }}</span>
      <button
        class="fly-close"
        :aria-label="tr('收起')"
        @click="emit('close')"
      ><UiTooltip parent-trigger :label="tr('收起')">×</UiTooltip></button>
    </div>
    <slot />
  </div>
</template>

<style scoped>
/* ===== 静默吐司浮窗壳：右上角，不占整页 ===== */
.fly-toast {
  position: fixed;
  top: 58px;
  right: 14px;
  z-index: 45;
  width: min(340px, 92vw);
  padding: 10px 12px;
  border-radius: var(--xr-radius-md);
  background: var(--fly-bg);
  color: #ecfeff;
  box-shadow: 0 10px 28px rgba(15, 23, 42, .28);
  animation: fly-in .18s ease-out;
}
/* 语义皮：底色 + 强调色（壳内白按钮文字色）。 */
.tone-info { --fly-bg: rgba(15, 118, 110, .96); --fly-accent: #0f766e; }
.tone-warn { --fly-bg: rgba(180, 83, 9, .96); --fly-accent: #b45309; }
.tone-ok   { --fly-bg: rgba(22, 128, 58, .96); --fly-accent: #16803a; }
.tone-err  { --fly-bg: rgba(180, 35, 42, .96); --fly-accent: #b4232a; }
/* 提交完成态一律转绿（覆盖语义皮）。 */
.fly-toast.done { --fly-bg: rgba(22, 128, 58, .96); --fly-accent: #16803a; }
@keyframes fly-in {
  from { opacity: 0; transform: translateY(-8px); }
  to { opacity: 1; transform: translateY(0); }
}
.fly-header {
  display: flex;
  align-items: center;
  gap: 8px;
}
.fly-title { font-size: 13px; font-weight: 700; flex: 1; min-width: 0; }
.fly-check {
  font-size: 12px;
  font-weight: 800;
  animation: fly-pop .4s cubic-bezier(.34, 1.56, .64, 1);
}
@keyframes fly-pop {
  0% { transform: scale(.3); opacity: 0; }
  60% { transform: scale(1.12); opacity: 1; }
  100% { transform: scale(1); }
}
.fly-close {
  flex: none;
  border: none;
  background: transparent;
  color: rgba(255, 255, 255, .75);
  font-size: 15px;
  line-height: 1;
  cursor: pointer;
  padding: 2px 4px;
}
.fly-close:hover { color: #fff; }
</style>
