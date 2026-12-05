<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { computed, getCurrentInstance, onMounted, onUnmounted, ref, watch } from 'vue';
import type { CerebellumClient, RapDoCapability, System0Input, System0Machine } from '../api';
import { usePoller } from '../polling';
import { cacheState, startCacheStream } from '../cacheStream';
import { system0DiagnosticText } from '../system0Text';
import RapConsole from './RapConsole.vue';
import NativeReadonlyPanel from './NativeReadonlyPanel.vue';
import PlatformDialog from './PlatformDialog.vue';

/** RAP 机详情弹窗（2026-10 用户定稿）：注册了什么就显示什么。
 *  能力声明取 /system0 的 machines[].rap_capabilities —— Adapter Describe
 *  的原样清单（action / state / observation 全量），不按「可读流」过滤；
 *  流状态与单次读取另走 /system0/inputs。打开期间 1s 轮询，关闭即停。 */
const props = defineProps<{
  client: CerebellumClient;
  machine: System0Machine | null;
  primarySystem0?: string;
  busy?: boolean;
  bound?: boolean;
}>();
const emit = defineEmits<{ close: []; changed: [] }>();

const input = ref<System0Input | null>(null);
const once = ref<Record<string, unknown> | null>(null);
const reading = ref(false);
const error = ref('');

const fullMachine = ref<System0Machine | null>(null);
const detailMachine = computed(() => fullMachine.value?.id === props.machine?.id
  ? fullMachine.value : props.machine);
const capabilities = computed(() => detailMachine.value?.rap_capabilities ?? []);
const machineFeatures = computed(() => detailMachine.value?.features ?? []);
let detailRequest = 0;
async function loadMachineDetail(): Promise<void> {
  const machine = props.machine;
  const request = ++detailRequest;
  if (!machine) { fullMachine.value = null; return; }
  const reply = await props.client.system0Machine(machine.id);
  if (request === detailRequest) fullMachine.value = reply.machine ?? null;
}
watch(() => [props.machine?.id, props.machine?.declaration_revision, props.machine?.capabilities_count], () => {
  void loadMachineDetail().catch(() => { /* Keep the last successful declaration. */ });
}, { immediate: true });

const refreshing = ref(false);
const removing = ref(false);
const confirming = ref(false);
const actionError = ref('');
const refreshed = ref(false);
const removeBlocked = computed(() => props.bound || isPrimary.value);
watch(() => props.machine?.id, () => {
  confirming.value = false;
  actionError.value = '';
  refreshed.value = false;
});

async function refreshDeclaration(): Promise<void> {
  const machine = props.machine;
  if (!machine || props.busy || refreshing.value || removing.value) return;
  refreshing.value = true;
  refreshed.value = false;
  actionError.value = '';
  try {
    await props.client.refreshSystem0(machine.id);
    emit('changed');
    await loadMachineDetail();
    if (props.machine?.id === machine.id) refreshed.value = true;
  } catch (err) {
    if (props.machine?.id === machine.id) actionError.value = err instanceof Error ? err.message : String(err);
  } finally {
    refreshing.value = false;
  }
}

async function removeRegistration(): Promise<void> {
  const machine = props.machine;
  if (!machine || removeBlocked.value || props.busy || removing.value || refreshing.value) return;
  removing.value = true;
  actionError.value = '';
  try {
    await props.client.removeSystem0Input(machine.id);
    emit('changed');
    emit('close');
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err);
  } finally {
    removing.value = false;
    confirming.value = false;
  }
}

/** 抓夹零点校准（2026-10-27 从「平台设置」挪到每台机详情）：
 *  夹爪零点漂移是**这台机自己**的硬件事实（2026-09-19 右夹爪零点漂移事故的
 *  修复入口），不是平台能力——所以在机器自己的详情弹窗里按机器做。 */
const gzBusy = ref(false);
const gzNote = ref<{ ok: boolean; text: string } | null>(null);
/** A gripper does not imply that the runtime can calibrate its encoder. */
const canCalibrate = computed(() => capabilities.value.some(cap => cap.capability === 'calibrate_gripper_zero'));

async function calibrateGripperZero(): Promise<void> {
  const machine = props.machine;
  if (!machine || gzBusy.value) return;
  const yes = window.confirm(
    tr('在这台机器上做抓夹零点校准？\n\n')
    + `${machine.label}（${machine.address}）\n\n`
    + tr('厂商 auto-zero 例程会把【双侧夹爪压上硬止点】重设编码器零点（约 20-30 秒）。\n\n')
    + tr('触发前请确认：\n1. 两侧夹爪内都没有物体；\n2. 没有任务/采集在跑（运行中平台会拒绝）。'),
  );
  if (!yes) return;
  gzBusy.value = true;
  gzNote.value = null;
  try {
    const resp = await props.client.calibrateGripperZero(machine.id);
    gzNote.value = resp.ok
      ? { ok: true, text: resp.detail || tr('校准完成。') }
      : { ok: false, text: tr('校准失败：{0}', { '0': resp.error || resp.detail || tr('服务端未返回原因') }) };
  } catch (err) {
    gzNote.value = {
      ok: false,
      text: tr('校准请求失败: {0}', { '0': err instanceof Error ? err.message : String(err) }),
    };
  } finally {
    gzBusy.value = false;
  }
}

// 换机器时把上一台的校准结果清掉（否则会串到别的机上）。
watch(() => props.machine?.id, () => {
  gzNote.value = null;
  gzBusy.value = false;
});

const open = computed(() => !!props.machine);
const dialogEl = ref<HTMLElement | null>(null);
/** 本实例的代理：全局 keydown 里用它认出「是我自己」，只让最上层那一份响应。 */
const self = getCurrentInstance()?.proxy as unknown;
/** 滚起来才给标题条加分隔线：静止时一条多余的横线只会切碎卡片。 */
function onScroll(): void {
  const el = dialogEl.value;
  if (!el) return;
  el.dataset.scrolled = String(el.scrollTop > 2);
}
const isPrimary = computed(() => props.machine?.id === props.primarySystem0);
/** 有真实原生描述（设备树/能力声明）就开放；不看 native_only，也不看主从角色。 */
const nativeDeclared = computed(() => {
  const machine = detailMachine.value;
  if (!machine) return false;
  return Boolean(machine.native_only
    || (machine.rap_devices?.length ?? 0) > 0
    || (machine.rap_capabilities?.length ?? 0) > 0
    || (machine.capabilities_count ?? 0) > 0);
});
const targets = computed(() => input.value?.targets ?? []);
const onceImages = computed(() => {
  const frames = once.value as Record<string, { samples?: Array<{
    target?: { instance_id?: string; capability?: string };
    data?: string; encoding?: string;
  }> }> | null;
  if (!frames) return [];
  return Object.values(frames).flatMap(frame => (frame.samples ?? []).flatMap(sample => {
    if (!sample.data) return [];
    const encoding = String(sample.encoding || 'jpeg').toLowerCase();
    return [{
      key: `${sample.target?.instance_id}.${sample.target?.capability}`,
      src: `data:${encoding === 'png' ? 'image/png' : 'image/jpeg'};base64,${sample.data}`,
      name: `${sample.target?.instance_id}.${sample.target?.capability}`,
    }];
  }));
});

/** 声明清单：kind 分组后，同实例内按「同一份契约」合并成一枚 chip
 *  （例如 slave_left 的 follow_trajectory + calibrate_gripper_zero 都是
 *  arm-ee-trajectory/v1，合并显示省掉重复的实例名与 URI）。契约或速率
 *  不同就不合并——注册了什么就显示什么。 */
const KIND_ORDER = ['action', 'state', 'observation'];
const KIND_LABEL: Record<string, string> = { action: '动作', state: '状态', observation: '观测' };

interface DeclItem {
  key: string;
  names: string[];
  profile: string;
  summaries: string[];
  maxRateHz: number | null;
}
interface DeclInstance { instanceId: string; items: DeclItem[] }
interface DeclGroup { kind: string; label: string; count: number; instances: DeclInstance[] }

function groupInstances(caps: RapDoCapability[]): DeclInstance[] {
  const byInstance = new Map<string, Map<string, DeclItem>>();
  for (const cap of caps) {
    const profile = cap.definition?.profile ?? '';
    const items = byInstance.get(cap.instance_id) ?? new Map<string, DeclItem>();
    byInstance.set(cap.instance_id, items);
    const current = items.get(profile);
    const mergeable = current
      && current.maxRateHz === (cap.max_rate_hz ?? null)
      && current.names.length === 1
      && !current.names.includes(cap.capability);
    if (current && mergeable) {
      current.names.push(cap.capability);
      current.key += `+${cap.capability}`;
      if (cap.definition?.summary) current.summaries.push(cap.definition.summary);
      continue;
    }
    items.set(profile, {
      key: `${cap.instance_id}.${cap.capability}`,
      names: [cap.capability],
      profile,
      summaries: cap.definition?.summary ? [cap.definition.summary] : [],
      maxRateHz: cap.max_rate_hz ?? null,
    });
  }
  return [...byInstance].map(([instanceId, items]) => ({ instanceId, items: [...items.values()] }));
}

const declared = computed<DeclGroup[]>(() => {
  const caps = capabilities.value;
  return KIND_ORDER
    .map(kind => ({
      kind,
      label: tr(KIND_LABEL[kind] ?? kind),
      caps: caps.filter(cap => (cap.definition?.kind ?? 'other') === kind),
    }))
    .concat([{
      kind: 'other',
      label: tr('其他'),
      caps: caps.filter(cap => !KIND_ORDER.includes(cap.definition?.kind ?? 'other')),
    }])
    .filter(group => group.caps.length)
    .map(group => ({
      kind: group.kind,
      label: group.label,
      count: group.caps.length,
      instances: groupInstances(group.caps),
    }));
});
const declaredCount = computed(() => capabilities.value.length);

/** 契约 URI 拆成 scheme + 短名：rap://motion/arm-ee-trajectory/v1
 *  → (rap://) arm-ee-trajectory · v1。看不懂的形态原样返回。 */
function contract(profile: string): { scheme: string; name: string } {
  const parts = /^(rap:\/\/)(.+?)\/(v\d+)$/.exec(profile);
  const path = parts?.[2];
  const version = parts?.[3];
  if (!path || !version) return { scheme: '', name: profile };
  return { scheme: parts![1]!, name: `${path.slice(path.lastIndexOf('/') + 1)} · ${version}` };
}

async function refresh(): Promise<void> {
  if (!props.machine) return;
  const reply = await props.client.system0Inputs();
  input.value = reply.inputs.find(item => item.system0_id === props.machine?.id) ?? null;
}
// 缓存池 SSE 可用时从共享快照取输入流状态（不再 2s 轮询 /system0/inputs）。
function applyCachedInputs(): void {
  if (!props.machine) return;
  const items = (cacheState.snapshot?.inputs as { inputs?: System0Input[] } | undefined)?.inputs;
  if (items) input.value = items.find(item => item.system0_id === props.machine!.id) ?? null;
}
onMounted(() => {
  startCacheStream(props.client);
  applyCachedInputs();
});
watch(() => cacheState.snapshot?.inputs, () => applyCachedInputs());
const poller = usePoller(refresh, 2000, {
  active: computed(() => !cacheState.active),
});

watch(() => props.machine?.id, (id) => {
  input.value = null;
  once.value = null;
  error.value = '';
  if (id) void refresh().catch(err => { error.value = err instanceof Error ? err.message : String(err); });
}, { immediate: true });

async function readOnce(): Promise<void> {
  if (!props.machine || reading.value || props.busy || !targets.value.length) return;
  reading.value = true;
  error.value = '';
  try {
    const reply = await props.client.readSystem0Input(props.machine.id, targets.value);
    once.value = reply.frames;
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
  } finally {
    reading.value = false;
  }
}

/** Esc 关闭，空格吞掉：弹窗开着时这些键属于弹窗，不该改回看页的播放状态。
 *  全局 keydown 会发给每个挂着的实例：按键会被好几个弹窗同时消费，Esc 一次关
 *  掉一串。只把按键交给最后打开的那一份（同一时刻真正可见的弹窗只有一个）。 */
const activeDialog = ref<unknown>(null);
function onKeydown(event: KeyboardEvent): void {
  if (!open.value || confirming.value) return;
  if (activeDialog.value !== self) return;
  const el = event.target instanceof HTMLElement ? event.target : null;
  const typing = !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  if (typing) return;
  if (event.key === 'Escape') {
    event.stopImmediatePropagation();
    emit('close');
  } else if (event.code === 'Space' || event.key === ' ') {
    event.stopImmediatePropagation();
    if (!el?.closest('button, summary, a')) event.preventDefault();
  }
}
onMounted(() => window.addEventListener('keydown', onKeydown, { capture: true }));
/** 打开即认领（immediate：首屏就可能是打开态，等下一次翻转就太晚了）。 */
watch(open, (value) => {
  if (!value) return;
  activeDialog.value = self;
  if (dialogEl.value) dialogEl.value.dataset.scrolled = 'false';
}, { immediate: true, flush: 'sync' });
onUnmounted(() => window.removeEventListener('keydown', onKeydown, { capture: true }));

function preview(value: unknown): string {
  return JSON.stringify(value, (key, data) => key === 'data' && typeof data === 'string'
    ? `[${Math.floor(data.length * 3 / 4)} bytes]` : data, 2);
}
</script>

<template>
  <div v-if="open && machine" class="dlg-modal" data-testid="system0-detail-modal" @click.self="emit('close')">
    <div ref="dialogEl" class="dlg-dialog" role="dialog" aria-modal="true" :aria-label="tr('{0} 详情', { '0': machine.label })"
      data-testid="system0-detail-dialog" @scroll.passive="onScroll">
      <!-- 标题条 sticky：能力声明能滚很长，× 与机器名必须一直挂在卡片顶部，
           滚到哪儿都点得到关闭。 -->
      <header class="dlg-head">
        <div class="heading-identity">
          <h3 class="dlg-title">{{ machine.label }}</h3>
          <div class="machine-head">
            <span class="machine-addr">{{ machine.address }}</span>
            <span class="state" :class="machine.online ? 'on' : 'off'">{{ machine.online ? tr('在线') : tr('离线') }}</span>
            <span v-if="isPrimary" class="badge primary">{{ tr('当前执行端') }}</span>
          </div>
        </div>
        <div class="header-actions">
          <a v-if="detailMachine?.debug_url" class="btn web-link" :href="detailMachine.debug_url"
            target="_blank" rel="noopener noreferrer" data-testid="system0-detail-rap-web">RAP Web ↗</a>
          <button type="button" class="btn" data-testid="system0-detail-refresh"
            :disabled="busy || refreshing || removing" @click="refreshDeclaration">
            {{ refreshing ? tr('刷新中…') : tr('刷新声明') }}
          </button>
          <button type="button" class="btn danger" data-testid="system0-detail-remove"
            :disabled="busy || refreshing || removing || removeBlocked"
            :title="removeBlocked ? tr('请先切换执行设备或解除主从端绑定。') : undefined"
            @click="confirming = true">{{ tr('删除') }}</button>
          <button type="button" class="close-btn" data-testid="system0-detail-close" :aria-label="tr('关闭详情')" @click="emit('close')"><UiTooltip parent-trigger :label="tr('关闭详情')">×</UiTooltip></button>
        </div>
      </header>

      <p v-if="actionError" class="feedback error" role="alert">{{ actionError }}</p>
      <p v-else-if="refreshed" class="feedback" role="status">{{ tr('设备声明已刷新。') }}</p>

      <!-- 每台机独立的功能画像：不合并到主从选择或其它机器上。 -->
      <section v-if="machineFeatures.length" class="block" :aria-label="tr('这台机的功能')">
        <h4 class="block-title">{{ tr('设备能力概览') }}</h4>
        <div class="machine-features">
          <span v-for="feature in machineFeatures" :key="feature.id"
            class="badge" :class="feature.available ? 'ok' : 'no'"
            :title="system0DiagnosticText(feature.reason || '')">
            {{ tr(feature.label) }} · {{ feature.side === 'both' ? tr('主+从') : feature.side === 'master' ? tr('主端') : tr('从端') }}{{ feature.available ? '' : tr('·缺') }}
          </span>
        </div>
      </section>

      <p v-if="error || poller.lastError.value" class="error" role="alert">{{ error || poller.lastError.value }}</p>
      <p v-if="machine.error" class="error" role="alert">{{ machine.error }}</p>

      <section class="block" :aria-label="tr('状态订阅')">
        <h4 class="block-title">{{ tr('状态订阅') }}</h4>
        <p v-if="!input" class="hint">{{ tr('该机器没有可读的 RAP 能力声明。') }}</p>
        <template v-else>
          <p class="hint">
            {{ targets.length ? `${input.rate_hz} Hz：${targets.map(t => `${t.instance_id}.${t.capability}`).join('、')}` : tr('未订阅（订阅随主端选择自动建立）') }}
          </p>
          <div v-for="(stream, kind) in input.streams" :key="kind" class="stream">
            <span class="stream-kind">{{ kind }}</span>
            <span class="stream-state" :class="stream.status">{{ stream.status }}</span>
            <span v-if="stream.age_ms != null" class="stream-age">{{ stream.age_ms }} {{ tr('ms 前收到') }}</span>
            <p v-if="stream.error" class="error">{{ stream.error }}</p>
            <details v-if="stream.frame"><summary>{{ tr('最新帧') }}</summary><pre>{{ preview(stream.frame) }}</pre></details>
          </div>
          <div class="actions">
            <button type="button" class="btn" data-testid="system0-detail-read"
              :disabled="reading || busy || !targets.length" @click="readOnce">
              {{ reading ? tr('读取中…') : tr('读取一次') }}
            </button>
          </div>
          <div v-if="onceImages.length" class="input-images">
            <figure v-for="image in onceImages" :key="image.key">
              <img :src="image.src" :alt="tr('{0} RAP 输入帧', { '0': image.name })" />
              <figcaption>{{ image.name }}</figcaption>
            </figure>
          </div>
          <details v-if="once" open><summary>{{ tr('单次读取') }}</summary><pre>{{ preview(once) }}</pre></details>
        </template>
      </section>

      <details class="advanced">
        <summary>
          {{ tr('能力声明') }}
          <small v-if="declaredCount">{{ declaredCount }} {{ tr('项') }}</small>
          <small v-else>{{ tr('Adapter 未返回能力描述') }}</small>
        </summary>
        <div v-if="!declaredCount" class="hint">{{ tr('Adapter 未返回能力描述，可能是不支持 Describe 的旧版。') }}</div>
        <div v-else class="decl-groups">
          <section v-for="group in declared" :key="group.kind" class="decl-group" :class="group.kind">
            <div class="decl-head">
              <span class="decl-dot" aria-hidden="true" />
              <span class="decl-label">{{ group.label }}</span>
              <span class="decl-count">{{ group.count }}</span>
            </div>
            <div v-for="inst in group.instances" :key="inst.instanceId" class="inst-row">
              <span class="inst-id">{{ inst.instanceId }}</span>
              <div class="inst-caps">
                <div v-for="item in inst.items" :key="item.key" class="cap-chip"
                  data-testid="declared-capability" :title="item.summaries.join('\n')">
                  <span class="cap-name">{{ item.names.join(' · ') }}</span>
                  <span class="cap-sr">{{ item.profile }}</span>
                  <span class="cap-meta" aria-hidden="true">
                    <span class="cap-uri">
                      <span class="cap-scheme">{{ contract(item.profile).scheme }}</span>{{ contract(item.profile).name }}
                    </span>
                    <span v-if="item.maxRateHz" class="cap-rate">{{ item.maxRateHz }} Hz</span>
                  </span>
                </div>
              </div>
            </div>
          </section>
        </div>
      </details>

      <RapConsole v-if="isPrimary" :key="machine.id" class="advanced"
        :client="client" :system0="machine.id" :busy="busy" :machine="detailMachine!" />
      <details v-else-if="nativeDeclared" class="advanced">
        <summary>{{ tr('原生动作与诊断') }}</summary>
        <div class="advanced-body">
          <NativeReadonlyPanel :client="client" :system0="machine.id" :machine="detailMachine!" :busy="busy" />
        </div>
      </details>

      <details v-if="canCalibrate" class="advanced">
        <summary>{{ tr('维护 · 抓夹零点校准') }}</summary>
        <div class="advanced-body">
        <p class="hint">
          {{ tr('夹爪') }}<strong>{{ tr('显示开度与实际开度不一致') }}</strong>{{ tr('（面板显示已闭合、实际却把物体 掉落/张着）时用：厂商 auto-zero 例程把') }}<strong>{{ tr('双侧夹爪压上硬止点') }}</strong>{{ tr('重设 编码器零点，随后自动闭合验证并回读左/右停点位置与电流。全程约 20-30 秒。') }}
          <strong>{{ tr('触发前必须确认两侧夹爪内都没有物体') }}</strong>{{ tr('——压止会夹碎爪内物； 有任务/采集在跑时平台会拒绝。') }}
        </p>
        <div class="actions">
          <button
            type="button"
            class="btn"
            data-testid="machine-gripper-zero"
            :disabled="gzBusy || busy"
            @click="calibrateGripperZero"
          >
            {{ gzBusy ? tr('校准中（约 20-30 秒）…') : tr('开始抓夹零点校准') }}
          </button>
          <span
            v-if="gzNote"
            class="gz-note"
            :class="gzNote.ok ? 'ok' : 'err'"
          >{{ gzNote.text }}</span>
        </div>
        </div>
      </details>



    </div>
  </div>

  <PlatformDialog v-if="confirming && machine" compact :title="tr('删除 RAP 设备')" @close="!removing && (confirming = false)">
    <p class="confirm-text">{{ tr('将 {0} 从已注册设备列表中删除？', { 0: machine.label }) }}</p>
    <p class="hint">{{ tr('设备服务和历史记录会保留，可用原地址重新注册。') }}</p>
    <template #footer>
      <div class="confirm-actions">
        <button type="button" class="btn" :disabled="removing" @click="confirming = false">{{ tr('取消') }}</button>
        <button type="button" class="btn danger" data-testid="system0-confirm-remove"
          :disabled="busy || removing || removeBlocked" @click="removeRegistration">
          {{ removing ? tr('移除中…') : tr('确认删除') }}
        </button>
      </div>
    </template>
  </PlatformDialog>
</template>

<style scoped>
.machine-features { display: flex; flex-wrap: wrap; gap: 6px; }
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
  width: min(680px, calc(100vw - 32px));
  max-height: 86vh;
  overflow: auto;
  padding: 0 24px 18px;
  border-radius: 12px;
  color: var(--xr-text-strong);
  background: var(--xr-surface-1, var(--xr-surface));
  scrollbar-width: none;
  overscroll-behavior: contain;
  box-shadow: 0 18px 48px rgba(15, 23, 42, .25);
  display: grid;
  gap: 10px;
  /* 网格行会自动撑满 min-content，sticky 头部才不会被挤扁。 */
  align-content: start;
}
/* sticky 头部：卡片滚动时标题与 × 留在顶部（负 margin 抵消卡片内边距，
 * 背景铺满整条，滚动中的内容不会从缝隙里透出来）。 */
.dlg-head {
  position: sticky;
  top: 0;
  z-index: 2;
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0 -24px 0;
  padding: 14px 24px;
  flex-wrap: wrap;
  background: var(--xr-surface-1, var(--xr-surface));
  border-bottom: 1px solid transparent;
  transition: border-color 150ms ease;
}
.dlg-dialog[data-scrolled='true'] .dlg-head { border-bottom-color: var(--xr-line-soft); }
.heading-identity { flex: 1; min-width: min(200px, 100%); display: grid; gap: 4px; }
.dlg-title { margin: 0; font-size: 16px; font-weight: 650; overflow-wrap: anywhere; }
.header-actions, .confirm-actions { display: flex; gap: 6px; align-items: center; }
.confirm-actions { margin-left: auto; }
.confirm-text { margin: 0 0 6px; font-size: 14px; }
.feedback { margin: 0; font-size: 12px; color: var(--xr-ok-strong); }
.advanced { border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-md); padding: 8px 12px; min-width: 0; }
.advanced > summary { font-weight: 600; font-size: 12px; }
.advanced > summary small { margin-left: 6px; color: var(--xr-text-2); font-weight: 400; }
.advanced[open] > summary { margin-bottom: 8px; }
.advanced-body { display: grid; gap: 8px; min-width: 0; }
.btn.danger { color: var(--xr-danger); border-color: var(--xr-danger-line); background: var(--xr-danger-surface); }
.close-btn { flex: none; width: 28px; height: 28px; border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-xs);
  background: var(--xr-control-bg); color: var(--xr-text-soft); font-size: 18px; line-height: 1; cursor: pointer; }
.close-btn:hover { color: var(--xr-text-strong); border-color: var(--xr-text-3); }
.machine-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.machine-addr { font-size: 12px; color: var(--xr-text-2); font-family: ui-monospace, monospace; }
.state { font-size: 10.5px; padding: 0 6px; border-radius: 999px; }
.state.on { background: var(--xr-surface-soft); color: var(--xr-ok-strong); border: 1px solid var(--xr-ok-line); }
.state.off { background: var(--xr-surface-3); color: var(--xr-text-2); border: 1px solid var(--xr-line-control); }
.badge {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  border: 1px solid var(--xr-line-control);
  color: var(--xr-text-2b);
  background: var(--xr-surface-2);
}
.badge.ok { background: var(--xr-surface-soft); color: var(--xr-ok-strong); border-color: var(--xr-ok-line); }
.badge.no { background: var(--xr-danger-surface); color: var(--xr-danger); border-color: var(--xr-danger-line); }
.badge.primary { background: var(--xr-surface-soft); color: var(--xr-action-strong); border-color: var(--xr-info-line); }
.block { border-top: 1px solid var(--xr-line-soft); padding-top: 10px; display: grid; gap: 6px; }
.block-title { margin: 0; font-size: 13px; font-weight: 700; color: var(--xr-text-strong); }
.block-title small { font-weight: 400; color: var(--xr-text-2); font-size: 11.5px; }
.hint { margin: 0; color: var(--xr-text-2); font-size: 12px; line-height: 1.5; }
.stream { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 12px; }
.input-images { display: flex; flex-wrap: wrap; gap: 10px; }
.input-images figure { margin: 0; width: min(100%, 320px); border: 1px solid var(--xr-line-soft); border-radius: 8px; overflow: hidden; background: var(--xr-surface-2); }
.input-images img { display: block; width: 100%; height: auto; }
.input-images figcaption { padding: 4px 8px; font-size: 11px; color: var(--xr-text-2); font-family: ui-monospace, monospace; }
.stream-kind { font-weight: 600; color: var(--xr-text-strong); }
.stream-state { padding: 0 6px; border-radius: 999px; font-size: 10.5px; background: var(--xr-surface-3); color: var(--xr-text-2); }
.stream-state.streaming { background: var(--xr-surface-soft); color: var(--xr-ok-strong); }
.stream-state.stale { background: var(--xr-warn-surface); color: var(--xr-warn); }
.stream-state.disconnected { background: var(--xr-danger-surface); color: var(--xr-danger); }
.stream-age { color: var(--xr-text-3); font-size: 11px; }
.decl-groups { display: grid; gap: 8px; }
.decl-group { display: grid; gap: 6px; padding: 8px 10px 9px; border: 1px solid color-mix(in srgb, var(--xr-line-soft) 60%, var(--xr-line-soft)); border-radius: var(--xr-radius-md); background: var(--xr-surface-2); }
.decl-head { display: flex; align-items: center; gap: 6px; }
.decl-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--xr-text-3); flex: none; }
.decl-group.action .decl-dot { background: var(--xr-action-strong); }
.decl-group.state .decl-dot { background: #0f766e; }
.decl-group.observation .decl-dot { background: var(--xr-warn); }
.decl-label { font-size: 11.5px; font-weight: 700; color: var(--xr-text-strong); }
.decl-count { font-size: 10.5px; font-weight: 600; color: var(--xr-text-2); padding: 0 6px; border-radius: var(--xr-radius-pill); background: var(--xr-surface-3); }
.inst-row { display: grid; grid-template-columns: minmax(74px, 105px) minmax(0, 1fr); gap: 8px; align-items: start; }
.inst-id { font-family: var(--xr-font-mono); font-size: 11.5px; line-height: 22px; color: var(--xr-text-2b); overflow-wrap: anywhere; }
.inst-caps { display: flex; flex-wrap: wrap; gap: 4px; }
.decl-group.action .inst-caps { display: grid; gap: 4px; justify-items: start; }
.cap-chip { display: inline-flex; align-items: center; gap: 6px; min-height: 22px; max-width: 100%; padding: 1px 8px; border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); background: var(--xr-surface); font-size: 11.5px; line-height: 20px; transition: border-color 150ms ease, box-shadow 150ms ease; }
.cap-chip:hover { border-color: var(--xr-line-control); box-shadow: 0 1px 3px rgba(21, 37, 75, .08); }
.cap-name { font-family: var(--xr-font-mono); color: var(--xr-text-strong); overflow-wrap: anywhere; }
.cap-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.cap-meta { display: inline-flex; align-items: center; gap: 6px; min-width: 0; }
.cap-uri { font-family: var(--xr-font-mono); font-size: 10.5px; color: var(--xr-text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cap-scheme { color: var(--xr-text-3); }
.cap-rate { font-size: 10.5px; color: var(--xr-ok-strong); flex: none; }
.actions { display: flex; justify-content: flex-end; align-items: center; gap: 8px; margin-top: 4px; flex-wrap: wrap; }
.gz-note { font-size: 11.5px; line-height: 1.5; margin-right: auto; }
.gz-note.ok { color: var(--xr-ok-strong, #16803a); }
.gz-note.err { color: var(--xr-danger); }
.btn { padding: 6px 14px; border-radius: 6px; border: 1px solid var(--xr-line-control); background: var(--xr-surface); color: var(--xr-text-strong); font-size: 12.5px; cursor: pointer; }
.web-link { text-decoration: none; white-space: nowrap; }
.btn:disabled { opacity: .5; cursor: default; }
.error { margin: 0; color: var(--xr-danger); font-size: 12px; overflow-wrap: anywhere; }
pre { max-height: 180px; overflow: auto; font-size: 11px; margin: 0; }
summary { font-size: 11.5px; color: var(--xr-text-2b); cursor: pointer; }
</style>
