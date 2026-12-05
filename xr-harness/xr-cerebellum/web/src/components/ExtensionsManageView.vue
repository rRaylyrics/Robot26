<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { computed, onScopeDispose, ref } from 'vue';
import {
  HttpError,
  type CerebellumClient,
  type ExtensionProfile,
  type ExtensionsManagePayload,
} from '../api';
import { useDocumentVisible, usePoller } from '../polling';
import CollapsiblePanel from './CollapsiblePanel.vue';
import {
  buildGroups,
  cloneProfile,
  kindModeLabel,
  profileEquals,
  setDraftState,
  statusLabel,
  type CandidateDraftState,
  type ManageKindGroup,
  type ManageRow,
} from '../extensionsManage';

const props = withDefaults(defineProps<{
  client: CerebellumClient;
  /** 只在本页签可见时轮询（离开停、回来即刷；缺省恒轮询）。 */
  active?: boolean;
}>(), { active: true });
const emit = defineEmits<{ applied: [] }>();

const payload = ref<ExtensionsManagePayload | null>(null);
const draft = ref<ExtensionProfile | null>(null);
/** 本地草稿的 diff 基准（服务端最新草稿）。dirty 刷新只更新它，不动本地草稿。 */
const baseline = ref<ExtensionProfile | null>(null);
/** 采样间隔输入（秒，空 = 未配置）。与草稿分开放：数字输入的中间态可以暂时无效。 */
const sampleText = ref('');
const saving = ref(false);
const category = ref('');
const query = ref('');
const onlyIssues = ref(false);
const confirmRestart = ref(false);
const restartState = ref<'idle' | 'requesting' | 'waiting'>('idle');
const restartNote = ref<{ ok: boolean; text: string } | null>(null);
const restarting = computed(() => restartState.value !== 'idle');
const saveNote = ref<{ ok: boolean; text: string } | null>(null);
const expandedIds = ref<Set<string>>(new Set());

const management = computed(() => payload.value?.management ?? null);
/** env 管理 / 服务端声明不可写 → 全页只读展示（保存入口关闭）。 */
const readOnly = computed(() => management.value == null || !management.value.writable);
/** 有最后一次有效盘点、但最近一次刷新失败 → 数据过期（保存禁用）。 */
const stale = computed(() => payload.value != null && poller.lastError.value != null);
const loadError = computed(() => payload.value == null && poller.lastError.value != null);
const loading = computed(() => payload.value == null && poller.lastError.value == null);

const sampleParse = computed<{ kind: 'unset' } | { kind: 'ok'; value: number } | { kind: 'bad' }>(() => {
  const text = sampleText.value.trim();
  if (!text) return { kind: 'unset' };
  const value = Number(text);
  if (!Number.isFinite(value) || value < 5 || value > 300) return { kind: 'bad' };
  return { kind: 'ok', value };
});
const sampleInvalid = computed(() => sampleParse.value.kind === 'bad');

/** 上送体：草稿 + 采样输入（无效采样不进 body，由 sampleInvalid 单独挡保存）。 */
const editedProfile = computed<ExtensionProfile | null>(() => {
  if (!draft.value) return null;
  const next: ExtensionProfile = { schema: 1, extensions: draft.value.extensions };
  if (sampleParse.value.kind === 'ok') next.sample_interval_s = sampleParse.value.value;
  return next;
});

/** 本地草稿（含采样输入）与服务端基准的语义差异——保存按钮与「刷新是否覆盖
 *  草稿」共用这一个判定；无改动时保存禁用。 */
const draftDirty = computed(() =>
  editedProfile.value != null && baseline.value != null
  && !profileEquals(editedProfile.value, baseline.value));

const recoveryDraft = computed(() => Boolean(draft.value && management.value?.error
  && !management.value.saved_profile));
const canSave = computed(() =>
  management.value?.writable === true
  && (draftDirty.value || recoveryDraft.value) && !sampleInvalid.value && !stale.value && !saving.value && !restarting.value);

const groups = computed<ManageKindGroup[]>(() =>
  payload.value && draft.value ? buildGroups(payload.value, draft.value) : []);

const missingIds = computed(() => new Set((management.value?.missing_extensions ?? [])
  .map(row => `${row.kind}/${row.id}`)));
function missing(row: ManageRow) {
  return missingIds.value.has(`${row.kind}/${row.id}`) && row.state !== 'unconfigured';
}
function hasIssue(row: ManageRow) {
  return missing(row) || row.draftOnly || ['error', 'rejected', 'blocked', 'unavailable'].includes(row.observed?.status ?? '');
}
const unresolved = computed(() => groups.value.flatMap(group => group.rows).filter(missing));
const matchingGroups = computed(() => {
  const term = query.value.trim().toLowerCase();
  return groups.value.filter(group => !category.value || group.kind === category.value)
    .map(group => ({
      ...group,
      rows: group.rows.filter(row => (!onlyIssues.value || hasIssue(row))
        && (!term || [row.id, row.kind, tr(group.label), row.detail]
          .some(value => value?.toLowerCase().includes(term)))),
    }))
    .filter(group => group.rows.length || (!term && !onlyIssues.value));
});
const totalEnabled = computed(() => draft.value?.extensions.filter(item => item.enabled !== false).length ?? 0);
const canRestart = computed(() => management.value?.restart_available === true && !readOnly.value
  && !management.value.error && !stale.value && !draftDirty.value && !sampleInvalid.value
  && !saving.value && !restarting.value);

function dropMissing() {
  if (!draft.value || readOnly.value || restarting.value) return;
  draft.value = { ...draft.value, extensions: draft.value.extensions
    .filter(entry => !missingIds.value.has(`${entry.kind}/${entry.id}`)) };
  saveNote.value = null;
}

const AUTHORITY_LABELS: Record<string, string> = {
  legacy: '内置默认配置',
  managed: '本机配置',
  env: '外部配置',
};
const authorityLabel = computed(() =>
  tr(AUTHORITY_LABELS[management.value?.authority ?? ''] ?? '来源未知'));

const STATE_LABELS: Record<CandidateDraftState, string> = {
  unconfigured: '未配置',
  enabled: '启用',
  disabled: '禁用',
};

async function refreshOnce(): Promise<void> {
  let data: ExtensionsManagePayload;
  try {
    data = await props.client.extensionsManage();
  } catch (err) {
    if (err instanceof HttpError && err.status === 404) {
      throw new Error(tr('平台未提供插件管理接口（GET /api/v1/extensions/manage 未登记——服务端镜像早于本页或后端尚未升级）'));
    }
    throw err;
  }
  const mgmt = data?.management;
  if (!data || data.ok !== true || data.source === 'unavailable' || !mgmt) {
    // 后端自身降级（ok=false / source=unavailable / 缺管理面）与网络失败同路：
    // 保留最后一次有效盘点并标记过期，绝不把一次空错误当成「全部关闭」。
    throw new Error(tr('插件管理盘点不可用（ok=false / source=unavailable / 缺 management）'));
  }
  payload.value = data;
  const serverDraft = mgmt.draft_profile;
  if (draftDirty.value || sampleInvalid.value) {
    // 草稿有未保存改动：刷新不可静默覆盖——保留本地草稿与采样输入，只换基准
    //（若外部保存恰好与本地一致，dirty 自然解除）。
    baseline.value = serverDraft;
  } else {
    draft.value = serverDraft ? cloneProfile(serverDraft) : null;
    baseline.value = serverDraft;
    sampleText.value = serverDraft?.sample_interval_s != null
      ? String(serverDraft.sample_interval_s) : '';
  }
}

let pending: Promise<void> | null = null;
/** 共享 in-flight 的刷新（轮询 / 手动重试 / 保存后取新盘点共用一次请求）——
 *  同一时刻最多一个 manage GET。 */
function refresh(): Promise<void> {
  if (pending) return pending;
  pending = refreshOnce().finally(() => {
    pending = null;
  });
  return pending;
}

const pageVisible = useDocumentVisible();
const poller = usePoller(
  refresh,
  // 管理页节奏：前台 15s（运行观测与外部保存的可见性），后台标签页 60s。
  computed(() => (pageVisible.value ? 15000 : 60000)),
  { immediate: true, active: computed(() => props.active) },
);

function setRow(row: ManageRow, state: CandidateDraftState): void {
  if (readOnly.value || restarting.value || !draft.value || row.state === state) return;
  draft.value = setDraftState(
    draft.value, groups.value.flatMap((group) => group.rows), row.kind, row.id, state);
  // 状态变了，上一条保存回执不再适用。
  saveNote.value = null;
}

function onSampleInput(event: Event): void {
  sampleText.value = (event.target as HTMLInputElement).value;
  // 与 setRow 同理：输入变了，上一条保存回执不再适用。
  saveNote.value = null;
}

function toggleDetail(row: ManageRow): void {
  const key = `${row.kind}/${row.id}`;
  const next = new Set(expandedIds.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  expandedIds.value = next;
}

function detailOpen(row: ManageRow): boolean {
  return expandedIds.value.has(`${row.kind}/${row.id}`);
}

/** 观测状态的语义色；未知状态走 muted 原样显示。 */
function pillTone(row: ManageRow): string {
  const status = row.observed?.status ?? '';
  if (status === 'running') return 'ok';
  if (status === 'starting' || status === 'unavailable' || status === 'idle') return 'warn';
  if (status === 'error' || status === 'rejected' || status === 'blocked') return 'err';
  if (status === 'selected') return 'sel';
  if (status === 'disabled') return 'off';
  return 'muted';
}

function pillTitle(row: ManageRow): string {
  const status = row.observed?.status ?? '';
  if (row.observed?.status_scope === 'runtime') return tr('运行态观测：{0}', { '0': status });
  if (status === 'selected') return tr('已选择——可供任务选择，不是运行中');
  return tr('选择态：{0}', { '0': status || tr('无观测') });
}

function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

async function save(): Promise<void> {
  if (!canSave.value || !editedProfile.value) return;
  saving.value = true;
  saveNote.value = null;
  try {
    const reply = await props.client.saveExtensionProfile(editedProfile.value);
    // 是否提示重启只看服务端保存后的 management.pending_restart；application
    // 仅表达本次保存与 boot 选择是否等价，不另推一套结论。
    saveNote.value = { ok: true, text: reply.management.pending_restart ? tr('已保存，等待重启') : tr('已保存') };
    // 契约：保存后重新 GET（管理面 / 候选 / 运行观测回到服务端真值）。先等在途
    // 的旧盘点结束（它不带保存结果，失败也不阻断——慢 GET 只延长保存等待，不
    // 影响 POST 已落盘），再发新盘点；pending 的 finally 先于这里清空，refresh
    // 不会复用旧请求。
    if (pending) await pending.catch(() => undefined);
    await refresh().catch(() => undefined);
  } catch (err) {
    // 400 = 服务端校验诊断（未写文件）/ 409 = 外部 env / 500 = 写盘失败——
    // HttpError 已带服务端 error 文本，原样展示，不编造原因。
    saveNote.value = { ok: false, text: tr('保存失败：{0}', { '0': errMsg(err) }) };
  } finally {
    saving.value = false;
  }
}
let restartTimer: ReturnType<typeof setTimeout> | undefined;
let disposed = false;
onScopeDispose(() => {
  disposed = true;
  clearTimeout(restartTimer);
});

function watchRestart(bootId: string, deadline: number): void {
  if (disposed) return;
  if (Date.now() >= deadline) {
    restartState.value = 'idle';
    restartNote.value = { ok: false, text: tr('平台尚未重新连通，请重试读取状态。') };
    return;
  }
  restartTimer = setTimeout(async () => {
    await refresh().catch(() => undefined);
    const current = management.value;
    if (current?.boot_id && current.boot_id !== bootId) {
      restartState.value = 'idle';
      poller.lastError.value = null;
      const applied = !current.pending_restart && !current.error;
      restartNote.value = { ok: applied, text: tr(applied ? '平台已重启，配置已生效' : '平台已重连，请检查待处理配置') };
      emit('applied');
    } else {
      watchRestart(bootId, deadline);
    }
  }, 1500);
}

async function restart() {
  if (!canRestart.value) return;
  confirmRestart.value = false;
  restartNote.value = null;
  restartState.value = 'requesting';
  const previousBoot = management.value?.boot_id;
  try {
    const reply = await props.client.restartExtensionPlatform();
    restartState.value = 'waiting';
    watchRestart(reply.boot_id, Date.now() + 60_000);
  } catch (error) {
    // The connection may drop after acceptance and before the response arrives.
    if (!(error instanceof HttpError) && previousBoot) {
      restartState.value = 'waiting';
      watchRestart(previousBoot, Date.now() + 60_000);
      return;
    }
    restartState.value = 'idle';
    const reason = errMsg(error).replace(/^HTTP \d+: /, '');
    const messages: Record<string, string> = {
      'A task, teleoperation or homing is active': '请等任务、遥操或归零结束后重试',
      'An independent recording is active': '请等独立录制结束后重试',
      'A recording or bag is being finalized': '请等录制收尾或 Bag 导出结束后重试',
      'RAP has active or unconfirmed operations': 'RAP 仍有活动或未确认的操作',
      'Platform is handling another operation': '平台正处理另一项操作，请稍后重试',
      'Repair the saved plugin configuration before restarting': '请先修复并保存插件配置',
      'Restart requires a local, supervised console': '请从本机受管理的控制台重启',
    };
    restartNote.value = { ok: false, text: tr('重启未开始 · {0}', { 0: tr(messages[reason] ?? reason) }) };
  }
}
</script>

<template>
  <section class="ext-manage" :aria-label="tr('平台扩展')">
    <header class="head">
      <div>
        <h3>{{ tr('平台扩展') }}</h3>
        <p class="head-meta">
          <span>{{ authorityLabel }}</span>
          <span v-if="draft">{{ tr('{0} 项已启用', { 0: totalEnabled }) }}</span>
          <span v-if="readOnly">{{ tr('只读') }}</span>
        </p>
      </div>
      <span v-if="draftDirty" class="chip dirty">{{ tr('草稿有未保存改动') }}</span>
      <span v-if="stale" class="chip warn" :title="poller.lastError.value ?? ''">{{ tr('数据过期') }}</span>
      <span v-else-if="management?.pending_restart" class="chip warn">{{ tr('待重启') }}</span>
      <span v-else-if="management && !management.error" class="chip">{{ tr('当前有效') }}</span>
      <button v-if="stale || loadError" type="button" class="retry-btn" @click="poller.tick()">{{ tr('重试') }}</button>
    </header>

    <div v-if="loadError" class="state err" role="alert">
      {{ tr('插件管理读取失败：') }}{{ poller.lastError.value }}
    </div>
    <div v-else-if="loading" class="state">{{ tr('读取中…') }}</div>

    <template v-else>
      <footer v-if="!readOnly" class="savebar">
        <div class="save-actions">
          <button type="button" class="save-btn" :disabled="!canSave" @click="save">
            {{ saving ? tr('保存中…') : recoveryDraft ? tr('保存恢复草稿') : tr('保存管理配置') }}
          </button>
          <button v-if="management?.restart_available" type="button" class="restart-btn"
            :disabled="!canRestart" @click="confirmRestart = true">
            {{ restarting ? tr('等待平台重新连接…') : tr('重启平台') }}
          </button>
        </div>
        <span v-if="sampleInvalid" class="s-err">{{ tr('采样间隔须在 5–300 秒之间') }}</span>
        <span v-else-if="stale" class="s-err">{{ tr('数据过期——保存已禁用，点「重试」恢复') }}</span>
        <span v-else-if="restartNote || saveNote" class="note" role="status" :class="(restartNote ?? saveNote)?.ok ? 'ok' : 'err'">
          {{ (restartNote ?? saveNote)?.text }}
        </span>
        <span v-else-if="management?.pending_restart && !management.error" class="note">
          {{ management.restart_available ? tr('重启后应用已保存配置') : tr('请从宿主重启平台以应用配置') }}
        </span>
      </footer>
      <p v-else-if="management?.authority === 'env'" class="read-only">{{ tr('配置由外部环境变量管理') }}</p>
      <div v-if="confirmRestart" class="banner warn confirmation" role="group" :aria-label="tr('确认重启平台')">
        <span>{{ tr('平台会短暂断开并自动重连，忙碌时会拒绝重启。') }}</span>
        <button type="button" class="retry-btn" @click="confirmRestart = false">{{ tr('取消') }}</button>
        <button type="button" class="restart-btn" :disabled="!canRestart" @click="restart">{{ tr('确认重启平台') }}</button>
      </div>
      <div v-if="management?.error" class="banner err" role="alert">
        <strong>{{ tr(unresolved.length ? '有插件引用无法加载' : '插件配置需要处理') }}</strong>
        <p v-if="unresolved.length">{{ tr('{0} 项未找到安装清单。恢复对应清单，或移除失效引用后保存。', { 0: unresolved.length }) }}</p>
        <p v-else-if="missingIds.size">{{ tr('失效引用已从草稿移除，保存后重新校验。') }}</p>
        <p v-else-if="recoveryDraft">{{ tr('保存文件无法读取，已准备恢复草稿。核对后保存。') }}</p>
        <details><summary>{{ tr('查看详细诊断') }}</summary><code>{{ management.error }}</code></details>
        <button v-if="unresolved.length && !readOnly" type="button" class="retry-btn"
          :disabled="restarting || saving || stale" @click="dropMissing">{{ tr('从草稿移除失效引用') }}</button>
      </div>

      <div class="catalogue">
        <nav class="categories" :aria-label="tr('插件分类')">
          <button type="button" :aria-pressed="category === ''" @click="category = ''">
            <span>{{ tr('全部分类') }}</span><b>{{ groups.reduce((sum, group) => sum + group.rows.length, 0) }}</b>
          </button>
          <button v-for="group in groups" :key="group.kind" type="button"
            :aria-pressed="category === group.kind" @click="category = group.kind">
            <span>{{ tr(group.label) }}</span><b>{{ group.rows.length }}</b>
          </button>
        </nav>
        <div class="catalogue-content">
          <div class="filters">
            <input v-model="query" type="search" :placeholder="tr('搜索插件名称或 ID')" :aria-label="tr('搜索插件名称或 ID')" />
            <button type="button" :aria-pressed="onlyIssues" @click="onlyIssues = !onlyIssues">{{ tr('仅看异常') }}</button>
          </div>
          <p v-if="!matchingGroups.length" class="state">{{ tr('没有符合条件的插件') }}</p>
      <section v-for="group in matchingGroups" :key="group.kind" class="group" :data-kind="group.kind">
        <header class="g-head">
          <h4>{{ tr(group.label) }}</h4>
          <span class="mode" :title="tr(group.hint)">{{ kindModeLabel(group.mode) }}</span>
          <span class="count">{{ group.rows.length === 1 ? tr('1 个扩展项') : group.rows.length ? tr('{0} 个扩展项', { 0: group.rows.length }) : tr('无候选') }}</span>
        </header>
        <details class="hint"><summary>{{ tr('配置规则') }}</summary>{{ tr(group.hint) }}</details>

        <label v-if="group.kind === 'shadow-watcher'" class="sample">
          <span class="s-label">{{ tr('采样间隔（秒，服务端范围 5–300；留空 = 未配置）') }}</span>
          <input
            type="number" min="5" max="300" step="1"
            :value="sampleText"
            :disabled="readOnly || saving || restarting || stale"
            :aria-label="tr('影子采样间隔秒数')"
            @input="onSampleInput"
          />
          <span v-if="sampleInvalid" class="s-err">{{ tr('采样间隔须在 5–300 秒之间') }}</span>
          <span v-else-if="payload?.sample_interval_s != null" class="s-cur">
            {{ tr('当前生效') }} {{ payload.sample_interval_s }}s
          </span>
        </label>

        <div v-if="group.rows.length" class="rows">
          <div
            v-for="row in group.rows"
            :key="row.id"
            class="row"
            :class="{ 'is-none': row.isNone, 'draft-only': missing(row) || row.draftOnly }"
          >
            <button
              type="button" class="disclose" :aria-expanded="detailOpen(row)"
              :aria-label="tr('展开 {0} 详情', { '0': row.id })" @click="toggleDetail(row)"
            ><UiTooltip parent-trigger :label="tr('展开 {0} 详情', { '0': row.id })">▸</UiTooltip></button>
            <span class="name" :title="row.id">{{ row.id }}</span>
            <span v-if="row.isNone" class="tag none">{{ tr('内置 · 无操作（不是插件包）') }}</span>
            <span v-else-if="row.base !== row.id" class="tag" :title="tr('同 base（{0}）变体只启用一个', { '0': row.base })">
              {{ tr('变体 · base') }} {{ row.base }}
            </span>
            <span v-if="missing(row)" class="tag warn">{{ tr('缺少清单') }}</span>
            <span v-else-if="row.draftOnly" class="tag warn" :title="tr('候选与盘点中都没有此条目——保留可见可编辑，服务端做最终校验')">{{ tr('仅草稿') }}</span>
            <span v-if="row.version !== '—'" class="ver">{{ row.version }}</span>
            <span
              class="pill" :class="pillTone(row)" :title="pillTitle(row)"
            >{{ statusLabel(row.observed?.status) }}</span>
            <div class="tri" role="group" :aria-label="tr('{0} 的选择', { '0': row.id })">
              <button
                v-for="state in (['unconfigured', 'enabled', 'disabled'] as const)"
                :key="state"
                type="button"
                class="tri-btn"
                :class="{ on: row.state === state }" :aria-pressed="row.state === state"
                :disabled="readOnly || saving || restarting || stale || (missing(row) && state !== 'unconfigured')"
                @click="setRow(row, state)"
              >{{ tr(STATE_LABELS[state]) }}</button>
            </div>
            <div v-if="detailOpen(row)" class="detail">
              <dl>
                <dt>id</dt><dd><code>{{ row.id }}</code></dd>
                <dt>kind</dt><dd><code>{{ row.kind }}</code></dd>
                <template v-if="row.version !== '—'"><dt>version</dt><dd>{{ row.version }}</dd></template>
                <template v-if="row.protocol !== '—'"><dt>protocol</dt><dd><code>{{ row.protocol }}</code></dd></template>
                <dt>source</dt><dd><code>{{ row.source }}</code></dd>
                <template v-if="row.base !== row.id"><dt>base</dt><dd><code>{{ row.base }}</code></dd></template>
                <template v-if="row.channel"><dt>channel</dt><dd><code>{{ row.channel }}</code></dd></template>
                <dt>status_scope</dt><dd>{{ row.observed?.status_scope ?? '—' }}</dd>
                <template v-if="row.detail"><dt>{{ tr('说明') }}</dt><dd>{{ row.detail }}</dd></template>
                <template v-if="row.observed?.detail"><dt>{{ tr('观测详情') }}</dt><dd>{{ row.observed.detail }}</dd></template>
              </dl>
            </div>
          </div>
        </div>
        <p v-else class="empty">{{ tr('暂无已安装候选，草稿也未配置本类——未配置时按上面的默认语义运行。') }}</p>
      </section>

          <CollapsiblePanel
            v-if="(payload?.diagnostics ?? []).length || management?.legacy_shadow_override"
            class="diag"
            :title="tr('服务端诊断')"
            :summary="tr('{0} 条', { '0': (payload?.diagnostics ?? []).length + Number(Boolean(management?.legacy_shadow_override)) })"
          >
            <ul class="diag-list">
              <li v-if="management?.legacy_shadow_override">{{ tr('旧版影子环境变量已被统一配置覆盖') }}</li>
              <li v-for="item in payload?.diagnostics ?? []" :key="item">{{ item }}</li>
            </ul>
          </CollapsiblePanel>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.ext-manage {
  container-type: inline-size;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: var(--xr-surface-soft);
  border: 1px solid var(--xr-line-strong);
  border-radius: 8px;
  padding: 12px 14px;
}
.head {
  display: flex; align-items: center; flex-wrap: wrap; gap: 10px;
  padding: 19px 22px; border-radius: 14px; color: #f4f8ff;
  background: linear-gradient(120deg, #14213d, #234765);
}
.head > div:first-child { margin-right: auto; }
.head h3 { margin: 0; font-size: 25px; letter-spacing: -.025em; }
.head-meta { display: flex; gap: 14px; margin: 5px 0 0; color: #c9d8ec; font-size: 12px; }
.chip { padding: 4px 9px; border-radius: 8px; background: #ffffff1a; color: #daecff; font-size: 12px; }
.chip.warn { color: var(--xr-warn); }
.chip.dirty { color: var(--xr-info); }
.catalogue { display: grid; grid-template-columns: minmax(140px, 195px) minmax(0, 1fr); gap: 14px; }
.categories {
  position: sticky; top: 53px; align-self: start; display: grid; gap: 3px; padding: 7px; border-radius: 12px;
  background: var(--xr-surface-soft); border: 1px solid var(--xr-line-soft);
}
.categories button, .filters button {
  display: flex; justify-content: space-between; align-items: center; gap: 8px;
  width: 100%; text-align: left; background: transparent; border: 1px solid transparent;
  border-radius: 7px; color: var(--xr-text-2b); padding: 8px; cursor: pointer; font: inherit;
}
.categories button[aria-pressed='true'], .filters button[aria-pressed='true'] {
  color: var(--xr-info); background: var(--xr-surface-2); border-color: var(--xr-info-line);
}
.categories b { font-size: 11px; font-variant-numeric: tabular-nums; color: var(--xr-text-3); }
.catalogue-content { min-width: 0; display: grid; gap: 11px; align-content: start; }
.filters, .confirmation { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.filters input {
  flex: 1; min-width: 130px; font: inherit; padding: 8px 10px; color: var(--xr-text-strong);
  border: 1px solid var(--xr-line-strong); border-radius: 8px; background: var(--xr-control-bg);
}
.filters button { width: auto; background: var(--xr-surface-soft); border-color: var(--xr-line-soft); white-space: nowrap; }
.read-only { margin: 0; color: var(--xr-text-2); }
.save-actions { display: flex; flex-wrap: wrap; gap: 7px; }
.restart-btn {
  border: 1px solid var(--xr-info-line); border-radius: 8px; background: var(--xr-surface-soft); color: var(--xr-info);
  padding: 5px 12px; font: inherit; font-weight: 650; cursor: pointer;
}
.restart-btn:disabled { opacity: .55; cursor: default; }
.banner p { margin: 4px 0; }
.banner details { margin: 4px 0; }
.banner summary, .hint summary { cursor: pointer; width: fit-content; }
@container (max-width: 680px) {
  .catalogue { grid-template-columns: minmax(0, 1fr); }
  .categories { position: static; display: flex; overflow-x: auto; }
  .categories button { white-space: nowrap; width: auto; flex: none; }
}
.retry-btn {
  border: 1px solid var(--xr-line-strong);
  border-radius: 6px;
  background: var(--xr-surface-2);
  padding: 3px 12px;
  font-size: var(--xr-fs-caption);
  font-weight: 700;
  color: var(--xr-text-2b);
  cursor: pointer;
}
.retry-btn:hover:not(:disabled) { background: var(--xr-surface-3); }
.state {
  padding: 14px 8px;
  text-align: center;
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-body);
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.state.err { color: var(--xr-danger); }
.banner {
  padding: 7px 10px;
  border-radius: 6px;
  font-size: var(--xr-fs-body);
  line-height: 1.55;
}
.banner.warn {
  background: var(--xr-warn-surface);
  border: 1px solid var(--xr-warn-line);
  color: var(--xr-warn);
}
.banner.note {
  background: var(--xr-blue-050);
  border: 1px solid var(--xr-blue-100);
  color: var(--xr-text-2b);
}
.banner.err {
  background: var(--xr-danger-surface);
  border: 1px solid var(--xr-danger-line);
  color: var(--xr-danger);
  overflow-wrap: anywhere;
}
.group {
  border: 1px solid var(--xr-line-soft);
  border-radius: 12px;
  background: var(--xr-surface);
  padding: 12px;
}
.g-head {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
}
.g-head h4 {
  margin: 0;
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  font-weight: 700;
}
.mode {
  font-size: var(--xr-fs-caption);
  color: var(--xr-accent-teal);
  border: 1px solid var(--xr-teal-line);
  background: var(--xr-surface-soft);
  border-radius: 999px;
  padding: 1px 8px;
  white-space: nowrap;
}
.count {
  margin-left: auto;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-3);
  font-family: var(--xr-font-mono);
  white-space: nowrap;
}
.hint {
  margin: 4px 0 6px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-3);
  line-height: 1.55;
}
.sample {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin: 2px 0 8px;
}
.s-label { font-size: var(--xr-fs-caption); color: var(--xr-text-2); }
.sample input {
  width: 90px;
  padding: 4px 8px;
  border: 1px solid var(--xr-line-strong);
  border-radius: 6px;
  font-size: var(--xr-fs-title);
  font-family: inherit;
}
.sample input:disabled { opacity: 0.6; }
.s-err { color: var(--xr-danger); font-size: var(--xr-fs-caption); }
.s-cur { color: var(--xr-text-3); font-size: var(--xr-fs-caption); font-family: var(--xr-font-mono); }
.rows {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 8px;
  border: 1px solid var(--xr-line-soft);
  border-left-width: 3px;
  border-radius: var(--xr-radius-xs);
  background: var(--xr-surface);
  padding: 7px 8px;
}
.row.is-none { border-left-color: var(--xr-line-control); }
.row.draft-only { border-left-color: var(--xr-warn-line); }
.disclose {
  flex: none;
  border: none;
  background: none;
  color: var(--xr-action);
  font-size: 10px;
  cursor: pointer;
  padding: 2px 4px;
  transition: transform 0.12s ease;
}
.disclose[aria-expanded='true'] { transform: rotate(90deg); }
.name {
  font-family: var(--xr-font-mono);
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: min(100%, 340px);
}
.tag {
  flex: none;
  max-width: 100%;
  overflow-wrap: anywhere;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  border: 1px dashed var(--xr-line-control);
  border-radius: 999px;
  padding: 0 7px;
  line-height: 16px;
}
.tag.none { color: var(--xr-text-2); border-style: solid; }
.tag.warn { color: var(--xr-warn); border-color: var(--xr-warn-line); }
.ver {
  flex: none;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  font-family: var(--xr-font-mono);
}
.pill {
  flex: none;
  border-radius: 999px;
  padding: 1px 8px;
  font-size: var(--xr-fs-caption);
  line-height: 17px;
  font-weight: 700;
  cursor: default;
  white-space: nowrap;
}
.pill.ok { color: var(--xr-ok-strong); background: var(--xr-surface-soft); }
.pill.warn { color: var(--xr-warn); background: var(--xr-warn-surface); }
.pill.err { color: var(--xr-danger); background: var(--xr-surface-soft); }
.pill.sel { color: var(--xr-accent-teal); background: var(--xr-surface-soft); }
.pill.off { color: var(--xr-text-2); background: var(--xr-surface-3); }
.pill.muted { color: var(--xr-text-3); background: var(--xr-surface-2); }
.tri {
  display: inline-flex;
  padding: 2px;
  border: 1px solid var(--xr-line-strong);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-2);
  margin-left: auto;
  max-width: 100%;
}
.tri-btn {
  padding: 3px 10px;
  border: none;
  border-radius: calc(var(--xr-radius-sm) - 2px);
  background: transparent;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
  font-weight: 700;
  cursor: pointer;
  min-width: 0;
  overflow-wrap: anywhere;
}
.tri-btn:hover:not(:disabled) { color: var(--xr-text-strong); }
.tri-btn.on { background: var(--xr-teal-fill); color: #fff; }
.tri-btn:disabled { opacity: 0.6; cursor: default; }
.detail {
  flex-basis: 100%;
  border-top: 1px dashed var(--xr-line-soft);
  margin-top: 3px;
  padding-top: 5px;
}
.detail dl {
  margin: 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 200px), 1fr));
  gap: 2px 14px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
}
.detail dt {
  color: var(--xr-text-3);
  font-size: var(--xr-fs-micro);
  margin-top: 2px;
}
.detail dd { margin: 0; overflow-wrap: anywhere; }
.detail code {
  font-family: var(--xr-font-mono);
  font-size: var(--xr-fs-caption);
  background: var(--xr-surface-3);
  border-radius: var(--xr-radius-xs);
  padding: 0 4px;
}
.empty {
  margin: 2px 0 0;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-placeholder);
}
.diag { flex: none; }
.diag-list {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
  line-height: 1.6;
}
.diag-list li { overflow-wrap: anywhere; }
.savebar {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  padding: 8px 0 2px;
  background: linear-gradient(to top, var(--xr-surface) 70%, transparent);
}
.save-btn {
  background: var(--xr-teal-fill);
  color: #fff;
  border: none;
  border-radius: 6px;
  padding: 8px 16px;
  font-size: var(--xr-fs-title);
  font-weight: 700;
  cursor: pointer;
}
.save-btn:hover:not(:disabled) { filter: brightness(0.93); }
.save-btn:disabled { opacity: 0.6; cursor: default; }
.note { font-size: var(--xr-fs-body); line-height: 1.5; overflow-wrap: anywhere; flex: 1 1 240px; }
.note.ok { color: var(--xr-ok-strong); }
.note.err { color: var(--xr-danger); }
.ro-note { font-size: var(--xr-fs-body); color: var(--xr-text-3); }

/* 窄屏：名称与三态控件换行排布，不出现横向滚动。 */
@media (max-width: 720px) {
  .name { max-width: 100%; }
  .tri { margin-left: 0; }
}

.ext-manage { background: var(--xr-surface); border: 0; padding: 0; }
.head { background: transparent; color: var(--xr-text); padding: 0 0 12px; border-radius: 0; }
.head h3 { font-size: 16px; font-weight: 500; }
.head-meta { color: var(--xr-muted); }
.chip { background: var(--xr-surface-2); color: var(--xr-muted); }
.categories { background: var(--xr-surface-2); border: 0; }
.categories button[aria-pressed='true'], .filters button[aria-pressed='true'] { background: var(--xr-selected-bg); color: var(--xr-action-strong); border-color: transparent; }
.categories button:hover, .filters button:hover { background: var(--xr-hover-bg); }
.restart-btn { border: 0; background: var(--xr-selected-bg); color: var(--xr-action-strong); font-weight: 500; }
</style>
