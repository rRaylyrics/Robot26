<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref, watch } from 'vue';
import {
  HttpError, type CerebellumClient, type RapTarget, type System0DuplicateDevice,
  type System0MatchReport, type System0ProbeCapability, type System0ProbeResult,
} from '../api';

/** 注册 RAP 机弹窗（用户 2026-10 定稿的三步流）：
 *  1. 输入 URL →「测试连接」握手（POST /system0/probe，无端口自动试 50055/50054）
 *  2. 握手成功展示机器声明的名字（runtime_id）与全部能力，主/从/跟随/夹爪徽标
 *  3. 「保存」才真正注册进 System0 列表（POST /system0/configure） */
const props = withDefaults(defineProps<{ client: CerebellumClient; visible: boolean; busy?: boolean; title?: string }>(), { title: '注册 RAP 机' });
const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'registered', state: import('../api').System0StatePayload): void;
}>();

const promptArea = ref<HTMLTextAreaElement | null>(null);
const copying = ref(false);
const copyState = ref<'idle' | 'copied' | 'manual'>('idle');
const rapPrompt = computed(() => [
  tr('请将我当前的真机或仿真环境接入 XR Harness，最终提供可在「添加设备」中填写的 RAP 服务地址。'),
  'https://github.com/X-Square-Robot/xr-harness',
  '',
  tr('1. 检查当前环境、设备或仿真、SDK、已有服务与网络条件。先阅读仓库 AGENTS.md、SKILL.md 和 rap-runtime/docs/onboarding/ 下的接入文档；只在缺少关键信息时向我提问。'),
  tr('2. 根据实际环境完成 RAP 接入：优先复用适配器，缺少支持时在 rap-runtime 中补齐适配，按真实能力声明控制、状态和相机接口。'),
  tr('3. 准备依赖并启动 RAP 实例，设置明确的 runtime_id，确认服务地址可以从 XR Harness 平台所在主机访问。'),
  tr('4. 使用 Describe / Read 验证设备身份、能力和实际状态；有相机时验证图像。先完成只读验证，真机动作按我明确授权的范围执行。'),
  tr('5. 最后给我：可填写的 IP:端口、runtime_id、已验证能力与尚未满足的条件，以及服务的启动、停止方式和日志位置。'),
].join('\n'));

async function copyRapPrompt(): Promise<void> {
  if (copying.value) return;
  copying.value = true;
  try {
    await navigator.clipboard.writeText(rapPrompt.value);
    copyState.value = 'copied';
  } catch (error) {
    // HTTP deployments may not expose the Clipboard API; keep manual copy usable.
    const area = promptArea.value;
    area?.focus();
    area?.select();
    try {
      copyState.value = document.execCommand('copy') ? 'copied' : 'manual';
    } catch (fallbackError) {
      copyState.value = 'manual';
    }
  } finally {
    copying.value = false;
  }
}

const url = ref('');
const probing = ref(false);
const probeError = ref<string | null>(null);
const probe = ref<System0ProbeResult | null>(null);
const saving = ref(false);
const saveError = ref<string | null>(null);
const inputKeys = ref<string[]>([]);
const inputRateHz = ref(2);

watch(url, () => { probeError.value = null; });

function registrationError(error: unknown): string {
  if (error instanceof HttpError && error.status === 409) {
    try {
      const { duplicate_device: device } = JSON.parse(error.body) as { duplicate_device?: System0DuplicateDevice };
      if (device) return tr('此 RAP 设备已添加：{0}（{1}）', { 0: device.label, 1: device.address });
    } catch { /* Use the HTTP error if the response was not structured. */ }
  }
  return error instanceof Error ? error.message : String(error);
}

const readable = computed<System0ProbeCapability[]>(() =>
  (probe.value?.capabilities ?? []).filter(cap => cap.kind === 'state' || cap.kind === 'observation'));
const inputOnly = computed(() => !!probe.value
  && !probe.value.master_match?.ok && !probe.value.slave_match?.ok
  && readable.value.length > 0);
const maxInputRate = computed(() => {
  const rates = readable.value.map(cap => Number(cap.max_rate_hz) || 5);
  return Math.max(1, Math.min(100, ...rates));
});
const inputTargets = computed<RapTarget[]>(() => readable.value
  .filter(cap => inputKeys.value.includes(capKey(cap)))
  .map(cap => ({ instance_id: cap.instance_id, capability: cap.capability })));

function capKey(cap: { instance_id: string; capability: string }): string {
  return `${cap.instance_id}.${cap.capability}`;
}

watch(() => props.visible, (open) => {
  if (open) return;
  // 关闭即复位；重新打开总回到输入步骤。
  url.value = '';
  copyState.value = 'idle';
  probe.value = null;
  probeError.value = null;
  saveError.value = null;
  inputKeys.value = [];
  inputRateHz.value = 2;
});

watch(probe, (value) => {
  // 无臂但可读的机器（例如 Mac）默认订阅全部 state/observation。
  if (!value) {
    inputKeys.value = [];
    return;
  }
  const caps = (value.capabilities ?? []).filter(cap => cap.kind === 'state' || cap.kind === 'observation');
  inputKeys.value = caps.map(capKey);
  inputRateHz.value = Math.max(1, Math.min(2, ...caps.map(cap => Number(cap.max_rate_hz) || 5)));
});

async function runProbe(): Promise<void> {
  if (probing.value || props.busy || !url.value.trim()) return;
  probing.value = true;
  probeError.value = null;
  probe.value = null;
  try {
    const reply = await props.client.probeSystem0(url.value.trim(), true);
    if (!reply.ok) throw new Error(reply.error || tr('握手失败'));
    probe.value = reply;
  } catch (err) {
    probeError.value = registrationError(err);
  } finally {
    probing.value = false;
  }
}

async function register(): Promise<void> {
  if (saving.value || props.busy || !probe.value?.address) return;
  saving.value = true;
  saveError.value = null;
  try {
    if (inputOnly.value) {
      if (!inputTargets.value.length) throw new Error(tr('至少选择一个可读的 state/observation 目标'));
      const next = await props.client.configureSystem0Input(
        undefined, probe.value.address, inputTargets.value, inputRateHz.value, true);
      if (!next.ok) throw new Error(next.error || tr('注册失败'));
      emit('registered', next);
      return;
    }
    const next = await props.client.connectSystem0(probe.value.address, true);
    if (!next.ok) throw new Error(next.error || tr('注册失败'));
    emit('registered', next);
  } catch (err) {
    saveError.value = registrationError(err);
  } finally {
    saving.value = false;
  }
}

function close(): void {
  if (!probing.value && !saving.value) emit('close');
}

function sideSummary(report?: System0MatchReport): string {
  if (!report) return '';
  return report.ok ? tr('满足') : tr('缺 {0} 项', { '0': report.missing.length });
}
</script>

<template>
  <div v-if="visible" class="dlg-modal" data-testid="system0-register-modal" @click.self="close" @keydown.esc.stop="close">
    <div class="dlg-dialog" role="dialog" :aria-label="tr(title)">
      <header class="dlg-heading">
        <button type="button" class="close-btn" :aria-label="tr('关闭')" :disabled="probing || saving" @click="close">
          <span aria-hidden="true">×</span>
        </button>
        <h3 class="dlg-title">{{ tr(title) }}</h3>
      </header>

      <!-- 第 1 步：输入地址并握手 -->
      <div v-if="!probe" class="step">
        <section class="rap-prompt" :aria-label="tr('用 AI 接入设备')">
          <div class="prompt-head">
            <h4>{{ tr('用 AI 接入设备') }}</h4>
            <button type="button" class="copy-prompt" :disabled="copying" @click="copyRapPrompt">
              <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h4"/></svg>
              {{ copyState === 'copied' ? tr('已复制') : tr('复制接入 Prompt') }}
            </button>
          </div>
          <p class="prompt-hint">{{ tr('复制给运行在真机或仿真环境中的 AI 助手，完成后将它返回的 RAP 地址填到下方。') }}</p>
          <textarea ref="promptArea" class="prompt-text" :value="rapPrompt" :aria-label="tr('RAP 接入 Prompt')" readonly spellcheck="false" />
          <p v-if="copyState !== 'idle'" class="copy-feedback" role="status">{{ copyState === 'copied' ? tr('已复制，可粘贴给 AI 助手。') : tr('请手动复制已选中的 Prompt。') }}</p>
        </section>
        <label class="address-label" for="system0-probe-address">{{ tr('RAP 服务地址') }}</label>
        <form class="probe-form" @submit.prevent="runProbe">
          <input id="system0-probe-address" v-model="url" class="url-input" data-testid="system0-probe-url"
            :placeholder="tr('例如 10.0.0.8 或 10.0.0.8:50055')" autocomplete="off"
            :disabled="probing || busy" />
          <button type="button" class="btn primary" data-testid="system0-probe"
            :disabled="probing || busy || !url.trim()" @click="runProbe">
            {{ probing ? tr('握手中…') : tr('测试连接') }}
          </button>
        </form>
        <p class="address-hint">{{ tr('已有 RAP 服务可直接连接。只输 IP 时，会自动尝试端口 50055 / 50054。') }}</p>
        <p v-if="probeError" class="error" role="alert">{{ probeError }}</p>
      </div>

      <!-- 第 2/3 步：能力清单 → 保存 -->
      <div v-else class="step">
        <div class="machine-head">
          <span class="machine-name">{{ probe.runtime_id }}</span>
          <span class="machine-addr">{{ probe.address }}</span>
        </div>
        <div class="role-badges">
          <template v-if="inputOnly">
            <span class="badge ok">{{ tr('输入端 ·') }} {{ readable.length }} {{ tr('个可读目标') }}</span>
            <span class="badge">{{ tr('无机械臂，平台按输入设备接入') }}</span>
          </template>
          <template v-else>
            <span class="badge" :class="probe.master_match?.ok ? 'ok' : 'no'">{{ tr('主端 ·') }} {{ sideSummary(probe.master_match) }}</span>
            <span class="badge" :class="probe.slave_match?.ok ? 'ok' : 'no'">{{ tr('从端 ·') }} {{ sideSummary(probe.slave_match) }}</span>
            <span class="badge" :class="probe.master_follow_match?.ok ? 'ok' : 'no'">{{ tr('主从跟随 ·') }} {{ sideSummary(probe.master_follow_match) }}</span>
            <span class="badge" :class="probe.gripper_supported ? 'ok' : 'no'">{{ tr('夹爪反转 ·') }} {{ probe.gripper_supported ? tr('支持') : tr('不支持') }}</span>
          </template>
        </div>
        <p v-if="inputOnly" class="hint">{{ tr('勾选要订阅的 state/observation；平台只读取，不会向这台机器发运动指令。') }}</p>
        <div class="cap-table" role="table">
          <div v-for="cap in probe.capabilities" :key="`${cap.instance_id}.${cap.capability}`"
            class="cap-row" role="row" data-testid="probe-capability">
            <span class="cap-id">
              <input v-if="inputOnly && (cap.kind === 'state' || cap.kind === 'observation')"
                type="checkbox" :value="capKey(cap)" v-model="inputKeys" />
              {{ cap.instance_id }}.{{ cap.capability }}
            </span>
            <span class="cap-kind">{{ cap.kind }}</span>
            <span class="cap-profile">{{ cap.profile }}</span>
            <span v-if="cap.max_rate_hz" class="cap-rate">{{ cap.max_rate_hz }} Hz</span>
          </div>
        </div>
        <label v-if="inputOnly" class="rate-row">
          {{ tr('输入采样率') }}
          <input v-model.number="inputRateHz" type="number" min="1" :max="maxInputRate" />
          Hz
          <span>{{ tr('上限') }} {{ maxInputRate }} {{ tr('Hz（取所选能力的最小值）') }}</span>
        </label>
        <p v-if="saveError" class="error" role="alert">{{ saveError }}</p>
        <div class="actions">
          <button type="button" class="btn" :disabled="saving || busy" @click="probe = null">{{ tr('返回') }}</button>
          <button type="button" class="btn primary" data-testid="system0-register"
            :disabled="saving || busy || (inputOnly && !inputTargets.length)" @click="register">
            {{ saving ? tr('保存中…') : (inputOnly ? tr('注册为输入设备') : tr('保存注册')) }}
          </button>
        </div>
      </div>

    </div>
  </div>
</template>

<style scoped>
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
  box-sizing: border-box;
  width: min(560px, 92vw);
  max-height: 86vh;
  overflow: auto;
  padding: 22px 24px 18px;
  border-radius: var(--xr-radius-md);
  background: var(--xr-surface);
  box-shadow: 0 18px 48px rgba(15, 23, 42, .25);
}
.dlg-heading { display: flex; align-items: center; gap: 8px; }
.close-btn {
  display: grid; place-items: center; flex: none; width: 28px; height: 28px;
  padding: 0; border: 0; border-radius: 5px; background: transparent;
  color: var(--xr-text-2); font: inherit; font-size: 22px; line-height: 1; cursor: pointer;
}
.close-btn:hover:enabled { background: var(--xr-hover-bg); color: var(--xr-text-strong); }
.close-btn:disabled { opacity: .45; cursor: default; }
.dlg-title { margin: 0; font-size: 18px; font-weight: 800; color: var(--xr-text-strong); }
.step { margin-top: 12px; display: grid; gap: 10px; }
.rap-prompt { padding: 14px; border: 1px solid var(--xr-line-soft); border-radius: 8px; background: var(--xr-surface-2); margin-bottom: 6px; }
.prompt-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
.prompt-head h4 { margin: 0; font-size: 12px; font-weight: 500; color: var(--xr-text-strong); }
.prompt-hint { margin: 9px 0 12px; color: var(--xr-text-2); font-size: 12px; line-height: 1.65; }
.copy-prompt { display: inline-flex; align-items: center; gap: 5px; border: 1px solid var(--xr-selected-line); border-radius: 5px; padding: 5px 8px; background: var(--xr-selected-bg); color: var(--xr-selected-text); cursor: pointer; font: inherit; font-size: 11px; }
.copy-prompt svg { width: 13px; height: 13px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
.copy-prompt:hover { filter: brightness(.97); }
.copy-prompt:focus-visible { outline: 2px solid var(--xr-action); outline-offset: 2px; }
.prompt-text { display: block; box-sizing: border-box; width: 100%; height: 170px; min-height: 100px; max-height: 260px; padding: 10px; border: 1px solid var(--xr-line-soft); border-radius: 5px; background: var(--xr-surface); color: var(--xr-text-2); font: inherit; font-size: 11px; line-height: 1.75; resize: vertical; scrollbar-width: thin; }
.prompt-text:focus { outline: 2px solid var(--xr-action); outline-offset: 1px; }
.copy-feedback { margin: 8px 0 0; color: var(--xr-text-3); font-size: 11px; }
.address-label { font-size: 12px; font-weight: 500; color: var(--xr-text-strong); }
.address-hint { margin: 0; font-size: 11px; line-height: 1.6; color: var(--xr-text-3); }
.hint { margin: 0; color: var(--xr-text-2); font-size: 13px; line-height: 1.6; }
.probe-form { display: flex; gap: 8px; }
.url-input {
  flex: 1;
  min-width: 0;
  padding: 8px 10px;
  border: 1px solid var(--xr-line-control);
  border-radius: 6px;
  font-size: 13px;
  color: var(--xr-text-strong);
}
.machine-head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.machine-name { font-size: 15px; font-weight: 700; color: var(--xr-text-strong); }
.machine-addr { font-size: 12px; color: var(--xr-text-2); font-family: ui-monospace, monospace; }
.role-badges { display: flex; flex-wrap: wrap; gap: 6px; }
.badge {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  border: 1px solid var(--xr-line-control);
  color: var(--xr-text-soft);
  background: var(--xr-surface-2);
}
.badge.ok { background: var(--xr-surface-soft); color: var(--xr-ok-strong); border-color: var(--xr-ok-line); }
.badge.no { background: var(--xr-danger-surface); color: var(--xr-danger); border-color: var(--xr-danger-line); }
.cap-table { border: 1px solid var(--xr-line-soft); border-radius: 8px; max-height: 260px; overflow: auto; }
.cap-row {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) auto minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
  padding: 5px 10px;
  font-size: 11.5px;
  border-top: 1px solid var(--xr-surface-3);
}
.cap-row:first-child { border-top: none; }
.cap-id { color: var(--xr-text-strong); font-family: ui-monospace, monospace; overflow-wrap: anywhere; display: flex; align-items: center; gap: 6px; }
.cap-id input { margin: 0; }
.rate-row { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--xr-text-2); flex-wrap: wrap; }
.rate-row input { width: 64px; padding: 4px 6px; border: 1px solid var(--xr-line-control); border-radius: 5px; font-size: 12px; }
.rate-row span { color: var(--xr-text-placeholder); }
.cap-kind { color: var(--xr-accent-teal); }
.cap-profile { color: var(--xr-text-3); font-family: ui-monospace, monospace; overflow-wrap: anywhere; }
.cap-rate { color: var(--xr-action); }
.actions { margin-top: 12px; display: flex; gap: 8px; justify-content: flex-end; }
.error { margin: 0; color: var(--xr-danger); font-size: 12px; }
.btn {
  padding: 6px 12px;
  border-radius: 6px;
  border: 1px solid var(--xr-line-control);
  background: var(--xr-surface);
  color: var(--xr-text-strong);
  font-size: 13px;
  cursor: pointer;
}
.btn:disabled { opacity: .5; cursor: default; }
.btn.primary { background: var(--xr-action-fill); border-color: var(--xr-action); color: #fff; }
@media (max-width: 520px) {
  .dlg-dialog { box-sizing: border-box; padding: 18px; }
  .probe-form { flex-direction: column; }
  .probe-form .btn { min-height: 34px; }
}
</style>
