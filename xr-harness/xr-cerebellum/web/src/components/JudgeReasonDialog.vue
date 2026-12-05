<script setup lang="ts">
import { t as tr } from '../i18n';
/**
 * 判定理由弹窗（纠偏指令 / 失败原因 / 完成原因 / 接管理由）的一份实现——
 * HumanJudgePanel 原来三个近 200 行、逐字雷同的弹窗块折叠成这一个组件，差异
 * 全部按 kind 查表；TakeoverReasonPane 的接管弹窗也复用本组件（原来整页的
 * takereason-* 样式与 dlg-* 逐字雷同，已整链删除）：
 *
 *   kind="correction" 黄：mistake 确认后悬停等纠偏指令（发送并执行 / 取消纠偏）
 *   kind="error"      红：error 确认后悬停等失败原因（确认判定失败 / 不判定）
 *   kind="complete"   绿：complete 确认后等完成原因（确认判定完成 / 不判定）
 *   kind="takeover"   青：接管扣门悬停等接管理由（提交并正式接管 / 取消接管）
 *
 * 两种壳层（人工 Watcher 面板「静默吐司浮窗」开关驱动）：
 *   - toast=true  → FlyToast 右上角静默浮窗（不占整页，皮按 kind 着色）；
 *   - toast=false → 整页暗化弹窗（居中 modal，与旧行为一致）。
 * × 收起、ESC、「取消」按钮同义——统一 emit('cancel')（释放悬停、恢复运动的
 * 语义在宿主）。手柄 SW2/SW1 边沿事件也由宿主映射到 confirm/cancel。
 *
 * ASR 语音输入与纠偏/接管弹窗同款（useVoiceInput 实例由宿主持有并按需传入）：
 * 开框自动开工与否（judgeVoiceAutoBegin）、识别完成自动发送与否
 * （judgeVoiceAutoSend）都是宿主侧的判定偏好，本组件只渲染语音行。
 *
 * client（可选）：弹窗里的按钮/麦克风点击也记进系统事件流（POST /events，
 * best-effort，见 uiEvents.ts）——后端只看得见提交结果，看不见「谁点开了哪个
 * 弹窗、按了哪一键、开了语音」。宿主不传时静默跳过，不影响任何行为。
 */
import { computed } from 'vue';
import type { CerebellumClient } from '../api';
import { reportUiButton, reportVoice } from '../uiEvents';
import FlyToast from './FlyToast.vue';
import MicWaveform from './MicWaveform.vue';
import type { VoiceInput } from '../voiceInput';

type JudgeDialogKind = 'correction' | 'error' | 'complete' | 'takeover';

const props = withDefaults(defineProps<{
  kind: JudgeDialogKind;
  /** true = 静默吐司浮窗（右上角）；false = 整页暗化弹窗。 */
  toast: boolean;
  /** 理由/指令必填（矩阵行）：true 时空文本禁止提交。 */
  required: boolean;
  /** 统一停机权：error/complete 的「机械臂已临时悬停…提交=终局」安全提示。 */
  enforced: boolean;
  /** 提交中（禁用提交/取消与输入框）。 */
  sending: boolean;
  /** 上一次提交失败的错误行。 */
  error?: string | null;
  /** 结果提示行（ok 绿 / err 红）；与 error 同存时优先展示（接管的
   *  「已提交，正在交权…」同款）。 */
  note?: { ok: boolean; text: string } | null;
  /** 提交完成态一闪：toast 壳标题旁 doneText 徽标、dialog 壳绿描边。 */
  done?: boolean;
  /** 完成徽标文本。 */
  doneText?: string;
  /** 文案覆盖（接管 modal 扣门与 parallel 并行补录共用 kind="takeover"，
   *  按宿主的语义换皮；未传则用 meta 查表值）。hardwareHint 传 '' 隐藏
   *  （如并行补录——手柄归遥操，面板不接管按键）。 */
  title?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  mainHint?: string;
  hardwareHint?: string;
  /** 宿主持有的语音输入内核（active=false 时整块语音行不出现）。 */
  voice: VoiceInput;
  /** 系统事件流上报口（可选）：不传 = 不记录控制台交互，其余行为不变。 */
  client?: CerebellumClient | null;
}>(), { error: null, note: null, done: false, doneText: '✓ 完成', client: null });

/** 输入文本（纠偏指令 / 原因说明），v-model:text。 */
const text = defineModel<string>('text', { default: '' });

const emit = defineEmits<{
  /** 点「确认/发送」、回车或手柄 SW2——提交语义在宿主。 */
  (e: 'confirm'): void;
  /** 点「取消」、ESC、× 收起或手柄 SW1——取消语义在宿主。 */
  (e: 'cancel'): void;
}>();

/* ── 三种弹窗的查表差异 ─────────────────────────────────────────────────── */
const KIND_META = {
  correction: {
    tone: 'warn' as const,
    title: '🛠 输入纠偏指令',
    multiline: false,
    maxlength: 200,
    placeholder: '例如：把苹果放回桌上',
    confirmLabel: '发送并执行',
    cancelLabel: '取消（不纠偏了）',
    micIdleLabel: '🎤 语音输入',
    streamTip: '流式模式：识别文本边说边滚进输入框',
    idleTip: '用说的更快：识别文本会自动填入输入框',
    focusColor: '#f59e0b',
    mainHint: '机械臂已悬停（当前动作段已取消、就地保持）。下发一条短临时指令；执行后回到这里，用「完成 / 失败 / 纠偏」判断这条临时指令。',
    optionalHint: '纠偏指令不强制已开启：mistake 确认后本不会弹此框；留空点「发送并执行」= 记一条空纠偏（继续判定原步，无绕行）。',
    holdHint: '',
    hardwareHint: '手柄：SW2 确认发送，SW1 取消',
  },
  error: {
    tone: 'err' as const,
    title: '✗ 判定失败 — 原因',
    multiline: true,
    maxlength: 200,
    placeholder: '例如：抓错了对象，把苹果放进了红色盘子里',
    confirmLabel: '确认判定失败',
    cancelLabel: '取消（不判定）',
    micIdleLabel: '🎤 用语音说原因',
    streamTip: '流式模式：识别文本边说边滚进原因框',
    idleTip: '原因也可以直接说：识别文本会自动填入',
    focusColor: '#ef4444',
    mainHint: '原因会写进任务日志（系统事件 / 动作日志）与终局邮件的逐步台账，和 Link 自动判定的记录同款，便于复盘。',
    optionalHint: '失败理由不强制已开启：留空直接「确认判定失败」，原因按空记录。',
    holdHint: '机械臂已临时悬停（在飞动作段已取消、原地保持）——提交 = 判定失败并结束任务；「取消」= 放弃判定、恢复运动。',
    hardwareHint: '手柄：SW2 确认发送，SW1 取消',
  },
  complete: {
    tone: 'ok' as const,
    title: '✓ 判定完成 — 原因',
    multiline: true,
    maxlength: 200,
    placeholder: '例如：苹果已放进红色盘子，位置正确',
    confirmLabel: '确认判定完成',
    cancelLabel: '取消（不判定）',
    micIdleLabel: '🎤 用语音说原因',
    streamTip: '流式模式：识别文本边说边滚进原因框',
    idleTip: '原因也可以直接说：识别文本会自动填入',
    focusColor: '#16803a',
    mainHint: '原因会写进任务日志（系统事件 / 动作日志）与终局邮件的逐步台账，和 Link 自动判定的记录同款，便于复盘。',
    optionalHint: '完成理由不强制已开启：留空直接「确认判定完成」，原因按空记录。',
    holdHint: '机械臂已临时悬停（在飞动作段已取消、原地保持）——提交 = 判定完成并结束任务；「取消」= 放弃判定、恢复运动。',
    hardwareHint: '手柄：SW2 确认发送，SW1 取消',
  },
  takeover: {
    tone: 'info' as const,
    title: '🕹 接管 — 输入接管理由',
    multiline: true,
    maxlength: 500,
    placeholder: '例如：模型把苹果抓向错误的盘子',
    confirmLabel: '提交并正式接管',
    cancelLabel: '取消接管',
    micIdleLabel: '🎤 用语音说理由',
    streamTip: '流式模式：识别文本边说边滚进输入框',
    idleTip: '理由也可以直接说：识别文本会自动填入',
    focusColor: '#14b8a6',
    // 中性默认（「接管等效判定」关 / 老服务器无键时）：接管 = 人工接管确认，
    // 不声称等效任何判定。等效开且目标已知时由 TakeoverReasonPane 传入
    // 「等效『完成/纠错/错误』的人工覆盖」版本覆盖本行。
    mainHint: '接管 = 人工接管确认（「理由必填」已开启，弹窗 = 必填触发）：机械臂已原地悬停等待，理由随任务存档。点「提交并正式接管」把机械臂交给人工遥操；点「取消接管」立即恢复模型驱动。',
    optionalHint: '（此弹窗只在「理由必填」开启时出现——非必填接管不弹窗、直接交权。）',
    holdHint: '',
    hardwareHint: '手柄：SW2 确认（提交接管），SW1 取消接管。弹窗期间物理接管键与回放搓动轴暂停（与 mistake 弹窗同款，仅 SW2/SW1 生效）',
  },
} as const;

const meta = computed(() => KIND_META[props.kind]);
/* 宿主文案覆盖（未传回落 meta 查表值）。 */
const viewTitle = computed(() => props.title ?? meta.value.title);
const viewConfirmLabel = computed(() => props.confirmLabel ?? meta.value.confirmLabel);
const viewCancelLabel = computed(() => props.cancelLabel ?? meta.value.cancelLabel);
const viewMainHint = computed(() => props.mainHint ?? meta.value.mainHint);
const viewHardwareHint = computed(() => props.hardwareHint ?? meta.value.hardwareHint);
const busyConfirm = computed(
  () => props.sending || (props.required && !text.value.trim()));

/* 语音内核的模板别名（props 对象里的 ref 不自动解包）。 */
const voiceActive = computed(() => props.voice.active.value);
const recording = computed(() => props.voice.recording.value);
const streamingActive = computed(() => props.voice.streaming.value);
const recognizing = computed(() => props.voice.recognizing.value);
const asrHint = computed(() => props.voice.hint.value);
const liveMic = computed(() => props.voice.liveMic.value);
const asrTip = computed(() => (recognizing.value
  ? (streamingActive.value ? tr('正在收尾流式识别…') : tr('正在把录音送 ASR 服务…'))
  : streamingActive.value
    ? tr('流式识别中——边说边出字；说完点「停止并识别」')
    : recording.value
      ? tr('正在录音…说完点「停止并识别」')
      : meta.value.idleTip));
const micLabel = computed(() => (recognizing.value
  ? tr('识别中…')
  : recording.value ? tr('■ 停止并识别') : meta.value.micIdleLabel));

const inputPlaceholder = computed(() => (streamingActive.value
  ? tr('识别文本边说边出…（说完点「停止并识别」）') : meta.value.placeholder));

/* 控制台交互 → 系统事件流（best-effort）：弹窗两键与麦克风是同一条时间轴上
 * 真实发生的用户动作。键盘提交（Enter/Esc）不在此列——那不是按钮点击。 */
function onConfirm(): void {
  reportUiButton(props.client, viewConfirmLabel.value, {
    context: `judge-dialog:${props.kind}`,
  });
  emit('confirm');
}

function onCancel(): void {
  reportUiButton(props.client, viewCancelLabel.value, {
    context: `judge-dialog:${props.kind}`,
  });
  emit('cancel');
}

function onMicToggle(): void {
  const starting = !recording.value;
  reportVoice(props.client, {
    kind: starting ? 'voice.start' : 'voice.stop',
    text: starting
      ? tr('点击 {0}（开始说话，识别文本自动填入）', { '0': micLabel.value })
      : tr('点击 {0}（停止录音，送去识别）', { '0': micLabel.value }),
    data: { context: `judge-dialog:${props.kind}`, streaming: streamingActive.value },
  });
  props.voice.toggle();
}
</script>

<template>
  <!-- toast 壳：静默浮窗右上角（不占整页），皮按 kind 着色（纠偏黄/失败红/完成绿）。 -->
  <FlyToast
    v-if="toast"
    :tone="meta.tone"
    :title="viewTitle"
    :done="done"
    :done-text="doneText"
    @close="onCancel"
  >
    <div class="tf-hint">{{ viewMainHint }}</div>
    <div v-if="viewHardwareHint" class="tf-hint hardware-hint">{{ viewHardwareHint }}</div>
    <div v-if="kind !== 'correction' && enforced" class="tf-hint hold-hint">{{ meta.holdHint }}</div>
    <div v-if="!required" class="tf-hint optional-hint">{{ meta.optionalHint }}</div>
    <textarea
      v-if="meta.multiline"
      v-model="text"
      class="tf-input"
      :style="{ '--dlg-focus': meta.focusColor }"
      rows="2"
      :maxlength="meta.maxlength"
      :placeholder="inputPlaceholder"
      :disabled="sending"
      :readonly="streamingActive || recognizing"
      @keyup.enter.prevent="emit('confirm')"
      @keyup.esc="emit('cancel')"
    />
    <input
      v-else
      v-model="text"
      class="tf-input"
      :style="{ '--dlg-focus': meta.focusColor }"
      type="text"
      :maxlength="meta.maxlength"
      :placeholder="inputPlaceholder"
      autofocus
      :disabled="sending"
      :readonly="streamingActive || recognizing"
      @keyup.enter="emit('confirm')"
      @keyup.esc="emit('cancel')"
    />
    <div v-if="voiceActive" class="tf-asr">
      <button
        class="tf-micbtn"
        :class="{ recording }"
        :disabled="sending || recognizing"
        @click="onMicToggle"
      >{{ micLabel }}</button>
      <span class="tf-tip">{{ streamingActive && !recording && !recognizing ? meta.streamTip : asrTip }}</span>
    </div>
    <div v-if="recording && liveMic" class="tf-wave">
      <MicWaveform :stream="liveMic" />
    </div>
    <div v-if="asrHint" class="tf-hint">{{ asrHint }}</div>
    <div class="tf-actions">
      <button
        class="tf-confirm"
        :disabled="busyConfirm"
        @click="onConfirm"
      >{{ viewConfirmLabel }}</button>
      <button
        class="tf-cancel"
        :disabled="sending"
        @click="onCancel"
      >{{ viewCancelLabel }}</button>
    </div>
    <div v-if="note" class="tf-note" :class="note.ok ? 'ok' : 'err'">{{ note.text }}</div>
    <div v-else-if="error" class="tf-note err">{{ error }}</div>
  </FlyToast>

  <!-- dialog 壳：整页暗化弹窗（旧形态）。 -->
  <div v-else class="dlg-modal">
    <div class="dlg-dialog" :class="{ done }">
      <div class="dlg-title" :class="`title-${meta.tone}`">{{ viewTitle }}</div>
      <div class="dlg-hint">{{ viewMainHint }}</div>
      <div v-if="viewHardwareHint" class="dlg-hint hardware-hint">{{ viewHardwareHint }}</div>
      <div v-if="kind !== 'correction' && enforced" class="dlg-hint hold-hint">{{ meta.holdHint }}</div>
      <div v-if="!required" class="dlg-hint optional-hint">{{ meta.optionalHint }}</div>
      <textarea
        v-if="meta.multiline"
        v-model="text"
        class="dlg-input"
        :style="{ '--dlg-focus': meta.focusColor }"
        rows="3"
        :maxlength="meta.maxlength"
        :placeholder="inputPlaceholder"
        autofocus
        :disabled="sending"
        :readonly="streamingActive || recognizing"
        @keyup.enter.prevent="emit('confirm')"
        @keyup.esc="emit('cancel')"
      />
      <input
        v-else
        v-model="text"
        class="dlg-input"
        :style="{ '--dlg-focus': meta.focusColor }"
        type="text"
        :maxlength="meta.maxlength"
        :placeholder="inputPlaceholder"
        autofocus
        :disabled="sending"
        :readonly="streamingActive || recognizing"
        @keyup.enter="emit('confirm')"
        @keyup.esc="emit('cancel')"
      />
      <div v-if="voiceActive" class="dlg-asr">
        <button
          class="asr-mic"
          :class="{ recording }"
          :disabled="sending || recognizing"
          @click="onMicToggle"
        >{{ micLabel }}</button>
        <span class="asr-tip">{{ streamingActive && !recording && !recognizing ? meta.streamTip : asrTip }}</span>
      </div>
      <div v-if="recording && liveMic" class="asr-wave-row">
        <MicWaveform :stream="liveMic" />
        <span class="asr-tip">{{ tr('说话时波形起伏才正常——一条直线 = 麦克风没采到声音') }}</span>
      </div>
      <div v-if="asrHint" class="asr-hint">{{ asrHint }}</div>
      <div class="dlg-actions">
        <button
          class="dlg-confirm" :class="`confirm-${meta.tone}`"
          :disabled="busyConfirm"
          @click="onConfirm"
        >{{ viewConfirmLabel }}</button>
        <button
          class="dlg-cancel"
          :disabled="sending"
          @click="onCancel"
        >{{ viewCancelLabel }}</button>
      </div>
      <div v-if="note" class="dlg-note" :class="note.ok ? 'ok' : 'err'">{{ note.text }}</div>
      <div v-else-if="error" class="dlg-note err">{{ error }}</div>
    </div>
  </div>
</template>

<style scoped>
/* ===== toast 壳内容（壳框架在 FlyToast） ===== */
.tf-hint {
  margin-top: 6px;
  font-size: 11px;
  line-height: 1.5;
  opacity: .92;
}
.tf-hint.hardware-hint { font-weight: 600; }
.tf-hint.hold-hint { font-weight: 600; }
.tf-input {
  margin-top: 8px;
  width: 100%;
  box-sizing: border-box;
  padding: 7px 9px;
  border: 1px solid rgba(255, 255, 255, .35);
  border-radius: var(--xr-radius-sm);
  background: color-mix(in srgb, var(--xr-surface) 94%, transparent);
  color: var(--xr-text-strong);
  font-size: 13px;
  line-height: 1.4;
  resize: vertical;
  font-family: inherit;
}
.tf-input:focus { outline: 2px solid var(--dlg-focus, var(--xr-teal-line)); }
.tf-asr {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}
.tf-micbtn {
  flex: none;
  min-height: 30px;
  padding: 0 12px;
  border-radius: var(--xr-radius-pill);
  border: 1px solid rgba(255, 255, 255, .5);
  background: rgba(255, 255, 255, .12);
  color: #fff;
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
}
.tf-micbtn.recording {
  border-color: var(--xr-danger-line);
  background: rgba(180, 35, 42, .55);
  animation: tf-pulse 1.2s ease-in-out infinite;
}
.tf-micbtn:disabled { opacity: .5; cursor: default; }
@keyframes tf-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: .55; }
}
.tf-tip { font-size: 11px; opacity: .85; }
.tf-wave { margin-top: 6px; }
.tf-actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}
.tf-actions button {
  min-height: 32px;
  border-radius: var(--xr-radius-sm);
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
}
.tf-confirm {
  flex: 1;
  border: 1px solid rgba(255, 255, 255, .8);
  background: var(--xr-surface);
  color: var(--fly-accent, #0f766e);
}
.tf-cancel {
  flex: none;
  padding: 0 12px;
  border: 1px solid rgba(255, 255, 255, .5);
  background: rgba(255, 255, 255, .12);
  color: #fff;
}
.tf-confirm:disabled, .tf-cancel:disabled { opacity: .5; cursor: default; }
.tf-note { margin-top: 6px; font-size: 11.5px; line-height: 1.4; }
.tf-note.ok { color: var(--xr-ok-strong); }
.tf-note.err { color: var(--xr-danger); }

/* ===== dialog 壳：整页暗化弹窗 ===== */
.dlg-modal {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(15, 23, 42, .38);
}
.dlg-dialog {
  width: min(480px, 92vw);
  padding: 22px 24px 18px;
  border-radius: var(--xr-radius-md);
  background: var(--xr-surface);
  box-shadow: 0 18px 48px rgba(15, 23, 42, .25);
}
.dlg-dialog.done { outline: 3px solid rgba(22, 128, 58, .45); }
.dlg-title { font-size: 18px; font-weight: 800; }
.dlg-title.title-warn { color: var(--xr-warn); }
.dlg-title.title-err { color: var(--xr-danger); }
.dlg-title.title-ok { color: var(--xr-ok-strong); }
.dlg-title.title-info { color: var(--xr-accent-teal); }
.dlg-hint { margin-top: 8px; color: var(--xr-text-2); font-size: 13px; line-height: 1.6; }
.dlg-hint.hardware-hint { color: var(--xr-accent-teal); font-weight: 600; }
.dlg-hint.hold-hint { color: var(--xr-accent-teal); }
.dlg-hint.optional-hint { color: var(--xr-accent-teal); }
.dlg-input {
  margin-top: 14px;
  width: 100%;
  box-sizing: border-box;
  padding: 10px 12px;
  border: 1px solid var(--xr-line-strong);
  border-radius: var(--xr-radius-sm);
  font-size: 15px;
  line-height: 1.5;
  resize: vertical;
  font-family: inherit;
}
.dlg-input:focus { outline: 2px solid var(--dlg-focus, var(--xr-teal-line)); border-color: var(--dlg-focus, var(--xr-teal-line)); }
.dlg-actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin-top: 16px;
}
.dlg-actions button {
  min-height: 44px;
  border-radius: var(--xr-radius-sm);
  font-size: 15px;
  font-weight: 700;
  cursor: pointer;
}
.dlg-confirm.confirm-warn { border: 1px solid var(--xr-warn); background: #d97706; color: #fff; }
.dlg-confirm.confirm-err { border: 1px solid var(--xr-danger); background: var(--xr-danger-fill); color: #fff; }
.dlg-confirm.confirm-ok { border: 1px solid var(--xr-ok-strong); background: var(--xr-ok-fill); color: #fff; }
.dlg-confirm.confirm-info { border: 1px solid var(--xr-accent-teal); background: var(--xr-teal-fill); color: #fff; }
.dlg-confirm:hover:not(:disabled) { filter: brightness(.93); }
.dlg-confirm:disabled { opacity: .45; cursor: default; }
.dlg-cancel { border: 1px solid var(--xr-line-control); background: var(--xr-surface-3); color: var(--xr-text-soft); }
.dlg-cancel:hover:not(:disabled) { filter: brightness(.97); }
.dlg-note { margin-top: 12px; padding: 8px 10px; border-radius: var(--xr-radius-sm); font-size: 12px; }
.dlg-note.ok { color: var(--xr-ok-strong); background: var(--xr-surface-soft); border: 1px solid var(--xr-ok-line); }
.dlg-note.err { color: var(--xr-danger); background: var(--xr-danger-surface); border: 1px solid var(--xr-danger-line); }
/* ASR 语音输入（与纠偏/接管理由弹窗同款呼吸指示）。 */
.dlg-asr {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
}
.asr-mic {
  flex: none;
  padding: 8px 16px;
  border-radius: var(--xr-radius-pill);
  border: 1px solid var(--xr-accent-teal);
  background: var(--xr-surface-soft);
  color: var(--xr-accent-teal);
  font-size: 14px;
  font-weight: 700;
  cursor: pointer;
}
.asr-mic:hover:not(:disabled) { filter: brightness(.97); }
.asr-mic:disabled { opacity: .5; cursor: default; }
.asr-mic.recording {
  border-color: var(--xr-danger);
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
  animation: asr-pulse 1.2s ease-in-out infinite;
}
@keyframes asr-pulse {
  0%, 100% { box-shadow: 0 0 0 0 rgba(180, 35, 42, .35); }
  50% { box-shadow: 0 0 0 6px rgba(180, 35, 42, 0); }
}
.asr-tip { color: var(--xr-text-3); font-size: 12px; }
.asr-wave-row {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.asr-hint {
  margin-top: 8px;
  color: var(--xr-text-2);
  font-size: 12px;
  line-height: 1.5;
}
</style>
