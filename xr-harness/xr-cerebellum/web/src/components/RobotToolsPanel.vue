<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import type {
  CerebellumClient, AgentToolEntry, AgentToolProfile, AgentToolSelection,
  AgentToolProfilesPayload, AgentToolConnectionInfo, System0StatePayload,
} from '../api';
import { system0ExecutionId, system0ExecutionProfile } from '../system0Execution';
import CollapsiblePanel from './CollapsiblePanel.vue';

const props = defineProps<{ client: CerebellumClient; system0?: unknown; refreshKey?: number }>();
const data = ref<AgentToolProfilesPayload | null>(null);
const loading = ref(false);
const preparing = ref(false);
const error = ref('');
const notice = ref('');
const query = ref('');
const group = ref('全部');
// '' = ordinary no-header /mcp; a named baseline; or a local custom draft.
const profile = ref('');
const draft = ref<string[]>([]);
const connection = ref<AgentToolConnectionInfo | null>(null);
let generation = 0;
let prepareGeneration = 0;
let disposed = false;
let edited = false;
onBeforeUnmount(() => { disposed = true; generation++; });

function applySelection(value: AgentToolSelection | null) {
  profile.value = value?.profile ?? '';
  draft.value = value?.profile === 'custom' ? [...(value.tools ?? [])].sort() : [];
}
function publicOrigin() {
  return typeof window !== 'undefined' ? window.location.origin : '';
}

async function load(refresh = false) {
  const current = ++generation;
  // A directory reload also invalidates any prepare result still in flight.
  prepareGeneration++;
  preparing.value = false;
  loading.value = true; error.value = ''; notice.value = '';
  connection.value = null;
  try {
    const result = await props.client.agentToolProfiles(refresh);
    if (!disposed && current === generation) {
      data.value = result;
      if (!edited) applySelection(result.selection);
      connection.value = null;
    }
  } catch (err) {
    if (!disposed && current === generation) {
      data.value = null; error.value = err instanceof Error ? err.message : String(err);
    }
  } finally { if (!disposed && current === generation) loading.value = false; }
}
onMounted(() => { void load(); });
// Polls replace the state object; only an execution source/binding change
// invalidates the catalog and prepared connection.
watch(() => {
  const state = props.system0 as System0StatePayload | undefined;
  const execution = state ? system0ExecutionProfile(state) : null;
  const description = execution?.robot_description;
  const raw = description?.rap_capabilities ?? description?.capabilities;
  const bindings = Array.isArray(raw) ? (raw as Array<Record<string, unknown>>)
    .map(cap => [cap.instance_id, cap.capability, cap.binding_digest]).sort() : [];
  return JSON.stringify([system0ExecutionId(state), state?.motion_addr,
    description?.runtime_id, bindings, props.refreshKey]);
}, () => {
  data.value = null; connection.value = null; void load();
});

// The panel only ever renders platform-owned System1 tools.  Harness/DSH
// natives are System2 and are never shown, even if an old server regresses.
const catalogTools = computed(() => (data.value?.tools ?? []).filter(t =>
  t.source === 'robot' || t.source === 'platform'));
const choices = computed(() => {
  const profiles = data.value?.profiles ?? [];
  const named = profiles.filter(item => item.id !== 'custom');
  const custom = profiles.find(item => item.id === 'custom')
    ?? { id: 'custom', label: tr('自定义 · 勾选工具'), tools: [] };
  return [...named, custom];
});
const chosen = computed(() => profile.value === 'custom' ? null
  : data.value?.profiles.find(item => item.id === profile.value) ?? null);
const isDefault = computed(() => !profile.value);
const isCustom = computed(() => profile.value === 'custom');
const profileDraft = computed(() => !!profile.value && profile.value !== 'custom');
const platformTools = computed(() => catalogTools.value.filter(t => t.source === 'platform'));
// The no-selection /mcp surface is the wire tools the server reports as
// unprofiled.  New servers send compact wire names plus exact permission IDs;
// older servers send the flat platform permission names themselves.
const defaultWireNames = computed(() => {
  const names = data.value?.unprofiled_tools ?? data.value?.wire_tools;
  if (Array.isArray(names)) return [...new Set(names)];
  return [...new Set(platformTools.value.map(t => t.name))];
});
const defaultToolCount = computed(() => defaultWireNames.value.length);
const defaultSelectedIds = computed(() => {
  const ids = data.value?.unprofiled_tool_ids;
  if (Array.isArray(ids)) {
    // Servers may send catalog IDs (platform:read) or the historical bare
    // permission names; resolve both against the catalog instead of keeping a
    // second name table in the panel.
    const byId = new Set(catalogTools.value.map(t => t.id));
    const platformByName = new Map(platformTools.value.map(t => [t.name, t.id]));
    return [...new Set(ids
      .map(id => byId.has(id) ? id : platformByName.get(id))
      .filter((id): id is string => !!id))];
  }
  const names = data.value?.unprofiled_tools ?? data.value?.wire_tools;
  if (!Array.isArray(names)) return platformTools.value.map(t => t.id);
  const wireNames = new Set(names);
  // Compact catalog rows carry wire_name for the grouped wire tool; prefer it
  // over the operation name so no second name mapping is invented here.
  const grouped = platformTools.value.filter(t => t.wire_name && wireNames.has(t.wire_name));
  if (grouped.length) return grouped.map(t => t.id);
  // Old flat catalog: unprofiled_tools are the permission names themselves.
  return platformTools.value.filter(t => wireNames.has(t.name)).map(t => t.id);
});
function profileWireCount(item: AgentToolProfile): number | null {
  return Array.isArray(item.wire_tools) ? item.wire_tools.length : null;
}
function profileLabel(item: AgentToolProfile): string {
  const wireCount = profileWireCount(item);
  if (wireCount === null) return item.label;
  const base = item.label.replace(/\s*·\s*\d+\s*个?\s*工具\s*$/u, '').trim() || item.label;
  return tr('{0} · {1} 个工具 · {2} 项权限', { '0': base, '1': wireCount, '2': item.tools.length });
}
const selected = computed(() => {
  if (isDefault.value) return new Set(defaultSelectedIds.value);
  if (isCustom.value) return new Set(draft.value);
  return new Set(chosen.value?.tools ?? []);
});
// Env-only reads are optional in a named baseline, but a custom draft that
// names one requires it.  The server catalog supplies both scopes so the panel
// never duplicates the tool lists.
function optionalInDraft(tool: AgentToolEntry) {
  return !!tool.optional_always || (profileDraft.value && !!tool.optional_profile);
}
const unavailable = computed(() => catalogTools.value.filter(t =>
  selected.value.has(t.id) && !optionalInDraft(t)
  && !['ready', 'preflight'].includes(t.status)));
const availableSelectedIds = computed(() => catalogTools.value
  .filter(t => selected.value.has(t.id) && ['ready', 'preflight'].includes(t.status))
  .map(t => t.id));
const availableSelected = computed(() => availableSelectedIds.value.length);
const omitted = computed(() => {
  const known = new Map((data.value?.omitted ?? []).map(item => [item.id, item]));
  return catalogTools.value.filter(t => selected.value.has(t.id) && optionalInDraft(t)
    && !['ready', 'preflight'].includes(t.status))
    .map(t => known.get(t.id) ?? { id: t.id, name: t.name, reason: t.reason || tr('当前执行端未提供') });
});
const canPrepare = computed(() => {
  if (preparing.value || !!unavailable.value.length) return false;
  return !isCustom.value || draft.value.length > 0;
});
const selection = computed<AgentToolSelection | null>(() => {
  if (isDefault.value) return null;
  if (isCustom.value) return { profile: 'custom', tools: [...draft.value].sort() };
  return { profile: profile.value };
});
const summary = computed(() => {
  if (loading.value) return tr('读取工具目录…');
  if (!data.value) return tr('未读取');
  if (isDefault.value) {
    return tr('未绑定 · 默认 {0} 个工具 · {1} 项权限已选', { '0': defaultToolCount.value, '1': selected.value.size });
  }
  const wireCount = chosen.value ? profileWireCount(chosen.value) : null;
  return `${wireCount === null ? '' : tr('{0} 个工具 · ', { '0': wireCount })}`
    + tr('{0} 项权限已选 · {1} 可用', { '0': selected.value.size, '1': availableSelected.value });
});
const groups = computed(() => [tr('全部'), ...new Set(catalogTools.value.map(t => t.group))]);
const visible = computed(() => catalogTools.value.filter(t =>
  (group.value === '全部' || t.group === group.value)
  && `${t.name} ${t.label} ${t.description}`.toLowerCase().includes(query.value.trim().toLowerCase())));
interface ToolSection { key: string; wireName: string; tools: AgentToolEntry[] }
// Keep the existing flat row layout, but render a compact header when the
// catalog tells us several permission rows share one advertised wire tool.
const visibleSections = computed<ToolSection[]>(() => {
  const sections: ToolSection[] = [];
  const byWire = new Map<string, ToolSection>();
  for (const tool of visible.value) {
    const wireName = (tool.wire_name ?? '').trim();
    if (!wireName) {
      sections.push({ key: `tool:${tool.id}`, wireName: '', tools: [tool] });
      continue;
    }
    const key = `wire:${wireName}`;
    let section = byWire.get(key);
    if (!section) {
      section = { key, wireName, tools: [] };
      byWire.set(key, section);
      sections.push(section);
    }
    section.tools.push(tool);
  }
  return sections;
});

function resetConnection() {
  // Any scheme edit invalidates a prepare that has not resolved yet.
  prepareGeneration++;
  preparing.value = false;
  connection.value = null; notice.value = ''; error.value = '';
}
function customDraftTools() {
  // A non-custom scheme seeds the effective callable selection, so omitted
  // optional tools are not silently promoted into explicit custom requirements.
  return isCustom.value ? [...draft.value] : [...availableSelectedIds.value];
}
function chooseProfile(event: Event) {
  const next = (event.target as HTMLSelectElement).value;
  edited = true;
  draft.value = next === 'custom' ? customDraftTools().sort() : [];
  profile.value = next;
  resetConnection();
}
function toggle(id: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked;
  const tools = new Set(customDraftTools());
  // Apply the direction of this edit, rather than inferring it from the seed:
  // unchecking an omitted-but-configured row must remove it, not add it back.
  if (checked) tools.add(id); else tools.delete(id);
  edited = true;
  profile.value = 'custom';
  draft.value = [...tools].sort();
  resetConnection();
}
async function generate() {
  const current = ++prepareGeneration;
  preparing.value = true; error.value = ''; notice.value = '';
  try {
    const result = await props.client.prepareAgentTools(selection.value, publicOrigin());
    if (disposed || current !== prepareGeneration) return;
    connection.value = result;
    const defaultCount = result.unprofiled_tools?.length ?? defaultToolCount.value;
    notice.value = result.header_value
      ? tr('已冻结该工具配置；把下面的 URL 与 header 填入同一个 MCP 客户端。')
      : tr('未绑定配置：同一个 /mcp URL 不带 header，保持平台默认 {0} 个工具。', { '0': defaultCount });
  } catch (err) {
    if (!disposed && current === prepareGeneration) {
      error.value = err instanceof Error ? err.message : String(err);
    }
  } finally {
    if (!disposed && current === prepareGeneration) preparing.value = false;
  }
}
async function copyConnection() {
  const value = connection.value?.connection;
  if (!value) return;
  const headers = Object.entries(value.headers ?? {}).map(([key, item]) => `${key}: ${item}`);
  const text = [value.url, ...headers].join('\n');
  try {
    await navigator.clipboard.writeText(text);
    notice.value = tr('连接信息已复制。');
  } catch {
    notice.value = tr('浏览器未允许自动复制，请手动选中连接信息。');
  }
}
const statusLabels: Record<string, string> = {
  ready: '可用', preflight: '启动时核验', needs_config: '待配置', disabled: '未启用',
  unsupported: '后端未提供', disconnected: '未连接', unavailable: '连接异常',
};
</script>

<template>
  <CollapsiblePanel :title="tr('MCP 工具栏')" :summary="summary" data-setting-section="tools" class="robot-tools-panel">
    <div class="toolbar"><span class="source">{{ tr('System1 MCP · 观测 / 状态 / 执行 / 调试') }}</span>
      <button type="button" :disabled="loading" @click="load(true)">{{ loading ? tr('刷新中…') : tr('刷新目录') }}</button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <template v-if="data">
      <p class="connection" data-testid="robot-tools-runtime">{{ data.runtime ? tr('执行端：{0} · {1}', { '0': data.runtime, '1': data.endpoint }) : tr('在 System 0 中选择 RAP 执行端。') }}</p>
      <p v-if="data.error" class="error">{{ data.error }}</p>
      <label class="profile-label">{{ tr('直连工具配置') }}
        <select :value="profile" :aria-label="tr('直连工具配置')" @change="chooseProfile">
          <option value="">{{ tr('不绑定 · 平台默认') }} {{ defaultToolCount }} {{ tr('个工具') }}</option>
          <option v-for="item in choices" :key="item.id" :value="item.id">{{ profileLabel(item) }}</option>
        </select>
      </label>
      <p v-if="isDefault" class="hint" data-testid="robot-tools-default">{{ tr('当前选择不绑定：同一个 /mcp URL 不带 header，保持平台默认') }} {{ defaultToolCount }} {{ tr('个工具，不会隐式获得机器人工具。已保存配置不会被本次生成修改。') }}</p>
      <p v-else-if="isCustom" class="hint" data-testid="robot-tools-custom">{{ tr('自定义草稿：勾选只影响本次连接信息，不会保存全局设置。未勾选的工具不会提供给模型或允许调用。') }}</p>
      <p v-else class="hint" data-testid="robot-tools-named">{{ tr('命名基线：每次生成都会在当前执行端重新解析并冻结；运行时变化会得到新的不可变 hash。未选工具不会提供给模型或允许调用。') }}</p>
      <p class="hint">{{ tr('同一个 /mcp URL。绑定后客户端带 X-Tool-Profile 即只看到并只能调用冻结名单；目录只列 System1 平台/具身工具，System2 本地工具不进入此目录。') }}</p>
      <div class="connection-box">
        <button type="button" :disabled="!canPrepare" @click="generate">{{ preparing ? tr('生成中…') : tr('生成连接信息') }}</button>
        <button v-if="connection" type="button" @click="copyConnection">{{ tr('复制') }}</button>
        <template v-if="connection">
          <p>MCP：<code>{{ connection.mcp_url }}</code></p>
          <p v-if="connection.header_value">{{ connection.header_name }}：<code>{{ connection.header_value }}</code></p>
          <p v-else>{{ tr('无 X-Tool-Profile · 平台默认') }} {{ connection.unprofiled_tools?.length ?? defaultToolCount }} {{ tr('个工具') }}</p>
        </template>
      </div>
      <p v-if="unavailable.length" class="error" role="alert">{{ tr('当前不可用：') }}{{ unavailable.map(t => t.name).join('、') }}</p>
      <p v-if="omitted.length" class="hint" data-testid="robot-tools-omitted">{{ tr('未提供的可选工具：') }}{{ omitted.map(t => `${t.name}（${t.reason}）`).join('、') }}</p>
      <div class="filters"><input v-model="query" type="search" :placeholder="tr('搜索工具名称或用途')" :aria-label="tr('搜索工具')" />
        <select v-model="group" :aria-label="tr('工具分类')"><option v-for="item in groups" :key="item">{{ item }}</option></select></div>
      <div class="tool-list" data-testid="robot-tools-list">
        <template v-for="section in visibleSections" :key="section.key">
          <div v-if="section.wireName" class="wire-group" :data-testid="`wire-group-${section.wireName}`">
            <span class="wire-name">MCP wire · <code>{{ section.wireName }}</code></span>
            <span class="wire-count">{{ section.tools.length }} {{ tr('项权限') }}</span>
          </div>
          <div v-for="tool in section.tools" :key="tool.id" class="tool-row" :data-wire-name="tool.wire_name || null">
            <label class="tool-toggle"><input type="checkbox" :checked="selected.has(tool.id)" :aria-label="tool.name" @change="toggle(tool.id, $event)" />{{ tr('启用') }}</label>
            <details>
              <summary><span class="tool-title">{{ tool.label }}<code>{{ tool.name }}</code></span>
                <span class="badge" :class="tool.status">{{ statusLabels[tool.status] ?? tool.status }}</span></summary>
              <div class="tool-body"><p>{{ tool.reason }}</p><p class="description">{{ tool.description }}</p>
                <dl><dt>{{ tr('来源') }}</dt><dd>{{ tool.group }}</dd><dt>{{ tr('执行链') }}</dt><dd>{{ tool.route }}</dd></dl>
                <details v-if="tool.inputSchema" class="schema"><summary>{{ tr('输入参数 JSON Schema') }}</summary><pre>{{ JSON.stringify(tool.inputSchema, null, 2) }}</pre></details>
              </div>
            </details>
          </div>
        </template>
        <p v-if="!visible.length" class="hint">{{ tr('没有匹配的工具。') }}</p>
      </div>
      <div class="toolbar"><span class="hint">{{ selected.size }} {{ tr('项权限已选 · 本地草稿不保存') }}</span></div>
      <p v-if="notice" class="hint" role="status">{{ notice }}</p>
      <p class="hint endpoint">MCP：<code>{{ data.mcp_path }}</code> {{ tr('· 动作/观测仍由同一 RAP 网关提供。') }}</p>
    </template>
  </CollapsiblePanel>
</template>

<style scoped>
.toolbar, .filters { display:flex; align-items:center; gap:8px; margin:10px 0; }
.toolbar { justify-content:space-between; }
.source { font-size:12px; font-weight:600; color:var(--xr-text-strong); }
.toolbar button, .connection-box button { border:1px solid var(--xr-line-soft); border-radius:5px; padding:4px 8px; color:var(--xr-action); background:var(--xr-control-bg); cursor:pointer; }
.toolbar button:disabled, .connection-box button:disabled { opacity:.5; cursor:wait; }
.connection { font-size:11px; color:var(--xr-text-2); overflow-wrap:anywhere; }
.connection-box { border:1px solid var(--xr-line-soft); border-radius:5px; padding:8px; background:var(--xr-surface); font-size:11px; }
.connection-box p { margin:6px 0 0; overflow-wrap:anywhere; }
.filters input { flex:1; min-width:0; }
.filters input, .filters select { border:1px solid var(--xr-line-soft); border-radius:5px; padding:6px; font-size:11px; background:var(--xr-control-bg); }
.tool-list { max-height:520px; overflow:auto; border:1px solid var(--xr-line-soft); border-radius:5px; }
.tool-row + .tool-row { border-top:1px solid var(--xr-line-soft); }
.wire-group { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:7px 10px; background:var(--xr-surface-soft); border-bottom:1px solid var(--xr-line-soft); font-size:11px; font-weight:600; color:var(--xr-text-strong); }
.wire-group + .tool-row { border-top:0; }
.wire-group .wire-name code { font-size:10px; color:var(--xr-text-2); }
.wire-count { font-weight:400; color:var(--xr-text-3); }
.tool-row { display:flex; align-items:flex-start; gap:4px; }
.tool-row > details { flex:1; min-width:0; }
.tool-row > details > summary { display:flex; align-items:center; gap:8px; padding:9px; cursor:pointer; list-style:none; }
.tool-row > details > summary::before { content:'▸'; color:var(--xr-text-3); }
.tool-row > details[open] > summary::before { content:'▾'; }
.tool-row > details > summary:hover { background:var(--xr-hover-bg); }
.tool-toggle { display:flex; align-items:center; gap:3px; font-size:10px; padding:10px 0 0 6px; }
.tool-title { flex:1; min-width:0; font-size:12px; color:var(--xr-text-strong); }
.tool-title code { display:block; font-size:10px; color:var(--xr-text-3); overflow-wrap:anywhere; margin-top:3px; }
.badge { font-size:10px; white-space:nowrap; padding:2px 5px; border-radius:4px; background:var(--xr-surface-2); color:var(--xr-text-3); }
.badge.ready { color:var(--xr-ok-strong); background:var(--xr-surface-2); }
.badge.needs_config, .badge.unavailable { color:var(--xr-warn); background:var(--xr-warn-surface); }
.tool-body { padding:0 12px 10px 22px; font-size:11px; color:var(--xr-text-2); }
.description { white-space:pre-line; line-height:1.6; }
dl { display:grid; grid-template-columns:60px 1fr; gap:4px; } dd { margin:0; }
.schema summary { cursor:pointer; color:var(--xr-action); padding:5px 0; }
pre { max-height:280px; overflow:auto; background:var(--xr-surface-soft); padding:8px; border-radius:4px; font-size:10px; }
.hint { font-size:11px; line-height:1.5; color:var(--xr-text-3); }
.error { font-size:11px; color:var(--xr-danger); overflow-wrap:anywhere; }
.endpoint { overflow-wrap:anywhere; }
.profile-label { display:flex; flex-direction:column; gap:6px; font-size:12px; }
.profile-label select { max-width:100%; padding:6px; border:1px solid var(--xr-line-soft); border-radius:5px; background:var(--xr-control-bg); }

dl { grid-template-columns: minmax(60px, auto) minmax(0, 1fr); }
dd { overflow-wrap: anywhere; }

</style>
