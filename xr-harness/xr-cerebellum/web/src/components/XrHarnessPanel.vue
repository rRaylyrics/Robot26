<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onMounted, ref } from 'vue';
import { setXrHarnessEnabled } from '../agentRun';
import type { CerebellumClient } from '../api';
import { probeXrhHealth, resolveXrhChatBaseNow } from '../brainChat';
import { xrHarnessReloadStatusText } from '../xrHarnessStatus';
import CollapsiblePanel from './CollapsiblePanel.vue';

/** 「XR-Harness 配置」区:Agent 执行通道的基座模型接入(URL/模型名/API Key)+
 *  「Agent 联动」开关。这个开关只管具身联调平台运行模式 Agent 的通讯:
 *  打开 = 保存配置 → 联通性自检(GET {url}/models)→ 确认 v2 在线,
 *  此后 Agent 档可与大脑联动；探不通自动回落并报原因,避免打开一个
 *  空转开关。关闭 = Agent 档不可选、不再自动重试；右侧网页嵌入栏仍可单独使用。
 *  Platform 侧账本是 xr_harness.json,保存时同步拉起器 env(三个 XR_MODEL_*
 *  键),保存时同时增量同步 XR-Harness v2 settings——新参数在线进程即时生效;
 *  API Key 服务端永不回明文,这里空着=保持,输入=替换,
 *  保存空=清除。开关关闭不会杀已在跑的大脑(那归侧栏/拉起器管)。 */
const props = defineProps<{ client: CerebellumClient }>();
const emit = defineEmits<{
  /** Agent 模式首次配置并完成模型 + Harness 健康检查后通知表单。 */
  (e: 'ready'): void;
  /** 用户在 Agent 模式中关闭联动后，父表单应回到普通模式。 */
  (e: 'disabled'): void;
}>();

const enabled = ref(false);
const baseUrl = ref('');
const modelName = ref('');
const apiKey = ref('');
const savedKeyTail = ref('');
const busy = ref(false);
const statusMsg = ref<{ kind: 'ok' | 'err' | 'warn'; text: string } | null>(null);
let currentAutoLaunch = false; // 服务端实值:保存时原样回传,编辑字段不翻开关

const summary = computed(() => {
  if (!enabled.value) return tr('关:Agent 联动停用(嵌入对话仍可查看)');
  const name = modelName.value ? ` ${modelName.value}` : '';
  const tail = savedKeyTail.value ? tr('(Key 尾号 {0})', { '0': savedKeyTail.value }) : '';
  return tr('Agent 联动{0} @ {1} {2}', { '0': name, '1': baseUrl.value || tr('未配置 URL'), '2': tail });
});

function say(kind: 'ok' | 'err' | 'warn', text: string): void {
  statusMsg.value = { kind, text };
}

function configBody(): Record<string, unknown> {
  const body: Record<string, unknown> = {
    auto_launch: enabled.value,
    model_base_url: baseUrl.value.trim(),
    model_name: modelName.value.trim(),
  };
  // Key:留空=保持服务端现值;trim 后非空=替换。清除走「清除 Key」按钮显式传空串。
  const key = apiKey.value.trim();
  if (key) body.model_api_key = key;
  return body;
}

async function save(extra: Record<string, unknown> = {}): Promise<boolean> {
  const reply = await props.client.saveXrHarnessConfig({ ...configBody(), ...extra });
  if (!reply.ok) {
    say('err', reply.error || tr('保存失败'));
    return false;
  }
  if (reply.config) {
    currentAutoLaunch = reply.config.auto_launch;
    setXrHarnessEnabled(reply.config.auto_launch);
    savedKeyTail.value = reply.config.api_key_set ? reply.config.api_key_tail : '';
    if (reply.config.api_key_set) apiKey.value = ''; // 已入帐,输入框回落「保持」占位
  }
  // 保存即生效回执:auto_launch=开时服务端已把配置同步到 v2，三态文案在
  // save 里统一给。onToggle 后续探测消息会覆盖它,不冲突;onSave 只在无
  // runtime 回执时补常规「已保存」。
  const reloadMsg = xrHarnessReloadStatusText(reply.reload);
  if (reloadMsg) say(reloadMsg.kind, reloadMsg.text);
  return true;
}

async function onToggle(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  statusMsg.value = null;
  try {
    if (enabled.value) {
      // 打开:保存 → 探测模型端点 → 探测 v2;任一不通都回落开关。
      if (!(await save())) {
        enabled.value = false;
        return;
      }
      say('ok', tr('配置已保存,正在探测基座模型…'));
      const probe = await props.client.probeXrHarness();
      if (!probe.ok) {
        say('err', tr('联通性自检未通过:{0}。开关已回落，未启用 Agent 联动。', { '0': probe.error || tr('未知失败') }));
        enabled.value = false;
        await save({ auto_launch: false });
        return;
      }
      if (probe.model_listed === false) {
        say('warn', tr('已连通,但端点列表里没有「{0}」({1}…),请核对模型名。', { '0': modelName.value, '1': probe.models?.slice(0, 5).join(' / ') }));
      }
      const xrh = await probeXrhHealth(resolveXrhChatBaseNow());
      if (!xrh.ok) {
        say('err', tr('基座模型可达，但 XR-Harness v2 尚未在线；开关已回落，请先启动主机上的 xr-web。'));
        enabled.value = false;
        await save({ auto_launch: false });
        return;
      }
      say('ok', probe.model_listed === false
        ? tr('模型端点与 XR-Harness v2 均在线(模型名与列表不符,见上方提示)')
        : tr('联通性自检通过,XR-Harness v2 已在线'));
      emit('ready');
    } else {
      if (await save({ auto_launch: false })) {
        say('ok', tr('已关闭：Agent 模式不再联动，嵌入对话仍可查看'));
        emit('disabled');
      }
    }
  } catch (err) {
    say('err', err instanceof Error ? err.message : String(err));
  } finally {
    busy.value = false;
  }
}

async function onSave(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  statusMsg.value = null;
  try {
    // 手动保存不翻开关:回传服务端实值。auto_launch=开时 save() 已给出 v2
    // 同步三态文案,这里只补无 runtime 回执情况下的常规回执。
    if (await save({ auto_launch: currentAutoLaunch }) && !statusMsg.value) say('ok', tr('已保存'));
  } catch (err) {
    say('err', err instanceof Error ? err.message : String(err));
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  try {
    const reply = await props.client.xrHarnessConfig();
    if (reply.ok && reply.config) {
      enabled.value = reply.config.auto_launch;
      setXrHarnessEnabled(reply.config.auto_launch);
      currentAutoLaunch = reply.config.auto_launch;
      baseUrl.value = reply.config.model_base_url;
      modelName.value = reply.config.model_name;
      savedKeyTail.value = reply.config.api_key_set ? reply.config.api_key_tail : '';
    }
  } catch {
    // 读不出配置不挡表单:留空给操作员从头填。
  }
});
</script>

<template>
  <CollapsiblePanel :title="tr('XR-Harness 配置')" :summary="summary" class="panel-gap">
    <div class="xrh">
      <label class="xrh-row xrh-toggle check-row">
        <input id="xrh-enable-chk" v-model="enabled" type="checkbox" :disabled="busy" @change="onToggle" />
        <span>{{ tr('Agent 联动') }}</span>
        <span class="xrh-toggle-hint">{{ tr('只管 Agent 执行通讯；右侧网页嵌入栏可独立加载任意 URL') }}</span>
      </label>
      <label class="xrh-row">
        <span class="xrh-label">{{ tr('基座模型 URL') }}</span>
        <input v-model="baseUrl" type="text" :placeholder="tr('http(s)://host:port/v1 或完整 /chat/completions')" :disabled="busy" />
      </label>
      <label class="xrh-row">
        <span class="xrh-label">{{ tr('模型名') }}</span>
        <input v-model="modelName" type="text" placeholder="kimi-k3" :disabled="busy" />
      </label>
      <label class="xrh-row">
        <span class="xrh-label">API Key</span>
        <input
          v-model="apiKey"
          type="password"
          :placeholder="savedKeyTail ? tr('已存(尾号 {0}):留空保持', { '0': savedKeyTail }) : tr('未配置')"
          :disabled="busy"
        />
      </label>
      <div class="xrh-actions">
        <button type="button" :disabled="busy" @click="onSave">{{ busy ? tr('处理中…') : tr('保存') }}</button>
      </div>
      <p v-if="statusMsg" class="xrh-msg" :class="statusMsg.kind">{{ statusMsg.text }}</p>
    </div>
  </CollapsiblePanel>
</template>

<style scoped>
.xrh {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 4px 2px 8px;
}
.xrh-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
}
/* 开关造型与 RunForm .check-row 全域一致:38x22 药丸,操开=蓝底白点右移。 */
.xrh-toggle input[type='checkbox'] {
  appearance: none;
  -webkit-appearance: none;
  flex: 0 0 38px;
  width: 38px;
  height: 22px;
  margin: 0;
  padding: 0;
  border: none;
  border-radius: 999px;
  background: var(--xr-line-control);
  position: relative;
  cursor: pointer;
  transition: background 0.15s ease;
}
.xrh-toggle input[type='checkbox']::after {
  content: '';
  position: absolute;
  top: 2px;
  left: 2px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--xr-control-bg);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2);
  transition: left 0.15s ease;
}
.xrh-toggle input[type='checkbox']:checked {
  background: var(--xr-action);
}
.xrh-toggle input[type='checkbox']:checked::after {
  left: 18px;
}
.xrh-toggle input[type='checkbox']:disabled {
  cursor: default;
  opacity: 0.6;
}
.xrh-toggle {
  font-weight: 600;
}
.xrh-toggle > span:not(.xrh-toggle-hint) {
  white-space: nowrap;
}
.xrh-toggle-hint {
  font-weight: 400;
  font-size: 11px;
  color: var(--xr-text-3);
}
.xrh-label {
  flex: none;
  width: 86px;
  color: var(--xr-text-2);
}
.xrh-row input[type='text'],
.xrh-row input[type='password'] {
  flex: 1;
  min-width: 0;
  border: 1px solid var(--xr-line-control);
  border-radius: 6px;
  padding: 5px 8px;
  font: inherit;
}
.xrh-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.xrh-actions button {
  border: 1px solid var(--xr-line-control);
  border-radius: 6px;
  background: var(--xr-control-bg);
  color: var(--xr-text-strong);
  padding: 4px 14px;
  font: inherit;
  font-size: 12.5px;
  cursor: pointer;
}
.xrh-actions button:hover:not(:disabled) {
  background: var(--xr-surface-3);
}
.xrh-actions button:disabled {
  opacity: 0.5;
  cursor: default;
}
.xrh-hint {
  font-size: 11px;
  color: var(--xr-text-3);
}
.xrh-msg {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
}
.xrh-msg.ok {
  color: var(--xr-ok-strong);
}
.xrh-msg.warn {
  color: var(--xr-warn);
}
.xrh-msg.err {
  color: var(--xr-danger);
}
</style>
