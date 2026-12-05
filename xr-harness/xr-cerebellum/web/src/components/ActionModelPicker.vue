<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, ref, watch } from 'vue';
import type { VlaBackendOption, VlaCompatibility } from '../api';
import { actionConnectionLabel, actionModelSources, adaptedConnectionVariant, type ActionModelSource, type ActionConnection } from '../actionModelCatalog';
import ActionModelDialog from './ActionModelDialog.vue';

const props = defineProps<{ options: VlaBackendOption[]; selected: string; matches: VlaCompatibility[]; initialSource?: string; initialSelection?: string; compatibilityCheck?: 'checking' | 'failed' }>();
const emit = defineEmits<{ close: []; select: [id: string]; edit: [id: string]; create: [source: string]; navigate: [source: string]; retry: [] }>();
const pending = ref(props.initialSelection ?? props.selected);
const query = ref('');
const sourceId = ref(props.initialSource || '');
const sources = computed(() => actionModelSources(props.options));
const visible = computed(() => sources.value.filter(model => model.label.toLowerCase().includes(query.value.trim().toLowerCase())));
const activeSource = computed(() => sources.value.find(model => model.id === sourceId.value));
const currentSource = computed(() => sources.value.find(model => model.variants.some(option => option.id === props.selected)));
const picked = computed(() => props.options.find(option => option.id === pending.value));
const pickedMatch = computed(() => props.matches.find(match => match.backend_id === pending.value));
const pickedSource = computed(() => sources.value.find(model => model.variants.some(option => option.id === pending.value)));
const pickedConnection = computed(() => pickedSource.value?.connections.find(connection => connection.variants.some(option => option.id === pending.value)));

function connectionVariant(connection: ActionConnection) {
  return connection.id === pickedConnection.value?.id && picked.value
    ? picked.value
    : adaptedConnectionVariant(connection, props.matches);
}

function chooseConnection(connection: ActionConnection) {
  pending.value = adaptedConnectionVariant(connection, props.matches, pending.value).id;
}
watch(() => props.matches, () => {
  if (pickedConnection.value) chooseConnection(pickedConnection.value);
});
function openSource(model: ActionModelSource) {
  const current = model.connections.find(connection => connection.variants.some(option => option.id === pending.value));
  const usable = model.connections.find(connection => connection.variants.some(option => props.matches.some(match => match.backend_id === option.id && match.compatible)));
  const preferred = current?.variants.some(option => props.matches.some(match =>
    match.backend_id === option.id && match.compatible));
  chooseConnection((preferred ? current : usable) || current || model.connections[0]!);
  sourceId.value = model.id;
  emit('navigate', model.id);
}
function backToSources() {
  sourceId.value = '';
  emit('navigate', '');
}
function editConnection(connection: ActionConnection) {
  chooseConnection(connection);
  emit('edit', pending.value);
}
function description(model: ActionModelSource) {
  return model.id === 'wall-x'
    ? tr('统一接入 WALL X 自有部署与云端 API，平台自动完成 RAP 适配。')
    : tr('通过统一 Action 接口使用 {0}，服务与设备适配由平台管理。', { '0': model.label });
}
</script>

<template>
  <ActionModelDialog :title="activeSource ? tr('{0} · 服务连接', { '0': activeSource.label }) : tr('选择 Action 模型')" wide @close="emit('close')">
    <template v-if="!activeSource">
      <div class="intro"><p>{{ tr('选择模型来源') }}</p><span>{{ tr('平台自动完成 RAP 适配') }}</span></div>
      <div class="toolbar"><span>{{ tr('模型来源 ·') }} {{ sources.length }}</span><input v-model="query" type="search" :aria-label="tr('搜索 Action 模型')" :placeholder="tr('搜索模型来源…')" /></div>
      <div v-if="visible.length" class="model-grid" role="group" :aria-label="tr('Action 模型来源')">
        <button v-for="model in visible" :key="model.id" type="button" class="model-card" :class="{current:currentSource?.id===model.id}" @click="openSource(model)">
          <div class="card-top"><span class="model-icon">◈</span><span v-if="currentSource?.id===model.id" class="current-tag">{{ tr('当前模型') }}</span></div>
          <h3>{{ model.label }}</h3>
          <p>{{ description(model) }}</p>
          <div class="card-bottom"><span>{{ model.connections.length }} {{ tr('个已保存的服务连接') }}</span><strong>{{ tr('查看连接 ›') }}</strong></div>
        </button>
      </div>
      <div v-else class="empty">{{ options.length ? tr('没有匹配的模型来源。') : tr('接入 WALL X，开始使用 Action 模型。') }}<button v-if="!options.length" type="button" @click="emit('create','wall-x')">{{ tr('接入 WALL X') }}</button></div>
    </template>
    <template v-else>
      <button type="button" class="back" @click="backToSources">{{ tr('‹ 返回模型来源') }}</button>
      <div class="connection-heading"><div><h3>{{ tr('选择服务连接') }}</h3><p>{{ tr('使用已保存的连接，或添加新地址。平台自动适配当前 RAP 设备。') }}</p></div><button type="button" class="add-connection secondary" @click="emit('create',activeSource.id)">{{ tr('＋ 添加服务地址') }}</button></div>
      <div class="connection-grid" role="group" :aria-label="tr('{0} 的服务连接', { '0': activeSource.label })">
        <article v-for="connection in activeSource.connections" :key="connection.id" class="service-card" :class="{active:pickedConnection?.id===connection.id}">
          <button type="button" class="connection-option" :aria-pressed="pickedConnection?.id===connection.id" @click="chooseConnection(connection)">
            <div class="connection-top"><strong>{{ actionConnectionLabel(connectionVariant(connection)) }}</strong><span class="radio">{{ pickedConnection?.id===connection.id ? '●' : '○' }}</span></div>
            <span class="endpoint">{{ connection.uri }}</span>
            <small>{{ connection.variants.some(option=>option.api_key_set) ? tr('认证已保存 ·') : '' }}{{ matches.find(match => match.backend_id === connectionVariant(connection).id)?.summary || tr('等待设备兼容性检查') }}</small>
          </button>
          <div class="connection-footer"><span>{{ tr('独立保存的连接配置') }}</span><button type="button" class="edit-connection" :aria-label="tr('编辑 {0} 配置', { '0': actionConnectionLabel(connectionVariant(connection)) })" @click="editConnection(connection)">{{ tr('编辑配置') }}</button></div>
        </article>
      </div>
    </template>
    <template #footer>
      <span v-if="compatibilityCheck" class="selection" role="status">{{ tr(compatibilityCheck === 'checking' ? '等待设备兼容性检查' : '无法检查设备兼容性，请在 Action 方案中重试') }}</span>
      <span v-else class="selection">{{ activeSource ? tr('已预选：{0} · {1}', { '0': activeSource.label, '1': picked ? actionConnectionLabel(picked) : '' }) : (currentSource ? tr('当前模型：{0}', { '0': currentSource.label }) : tr('请选择模型来源')) }}</span>
      <div class="footer-actions"><button v-if="compatibilityCheck === 'failed'" type="button" class="cancel secondary" @click="emit('retry')">{{ tr('重试') }}</button><button type="button" class="cancel secondary" @click="emit('close')">{{ tr('取消') }}</button><button v-if="activeSource" type="button" class="confirm" :disabled="!!compatibilityCheck || !picked || pickedMatch?.compatible === false" @click="emit('select',pending)">{{ tr('使用此连接') }}</button></div>
    </template>
  </ActionModelDialog>
</template>

<style scoped>
.intro,.toolbar,.card-top,.card-bottom,.connection-heading,.connection-top,.connection-footer,.footer-actions{display:flex;align-items:center;justify-content:space-between;gap:14px}
.intro{margin-bottom:20px}.intro p{margin:0;font-size:16px}.intro span,.toolbar,.future-note{font-size:12px;color:var(--xr-muted)}.toolbar{margin-bottom:18px}.toolbar input{min-width:230px;border:1px solid var(--xr-line-control);border-radius:9px;padding:10px 12px;background:var(--xr-control-bg);color:var(--xr-text-strong)}
.model-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;min-height:265px;align-items:start}.model-card{padding:0;background:var(--xr-surface);border:1px solid var(--xr-line);border-radius:14px;color:var(--xr-text-strong);text-align:left;font-family:inherit;overflow:hidden;cursor:pointer;transition:border-color .15s,box-shadow .15s}.model-card:hover,.model-card:focus-visible{border-color:var(--xr-selected-line)}.model-card.current{border-color:var(--xr-selected-line)}.card-top{padding:20px 18px 0}.model-icon{display:grid;place-items:center;width:42px;height:42px;border-radius:12px;background:var(--xr-selected-bg);color:var(--xr-selected-text);font-size:28px}.current-tag{font-size:10px;background:var(--xr-selected-bg);color:var(--xr-selected-text);border-radius:5px;padding:4px 7px}h3{margin:0;font-size:17px}.model-card h3{margin:16px 18px 8px}.model-card p{font-size:12px;line-height:1.7;color:var(--xr-muted);margin:0 18px 20px;min-height:42px}.card-bottom{padding:13px 18px;background:var(--xr-surface-soft);border-top:1px solid var(--xr-line);font-size:10px;color:var(--xr-muted);gap:8px;flex-wrap:wrap}.card-bottom strong{color:var(--xr-action-strong);font-weight:500}
.back{border:0;background:none;color:var(--xr-action-strong);padding:0;font-size:13px;cursor:pointer;margin-bottom:23px}.connection-heading{align-items:flex-start;margin-bottom:20px}.connection-heading p{font-size:12px;line-height:1.7;color:var(--xr-muted);margin:8px 0 0}.add-connection{flex-shrink:0;border:1px solid;border-radius:8px;padding:10px 13px;font-size:12px;cursor:pointer}.connection-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;min-height:185px;align-items:start}.service-card{background:var(--xr-surface);border:1px solid var(--xr-line);border-radius:12px;overflow:hidden}.connection-option{display:flex;flex-direction:column;width:100%;gap:16px;padding:19px 18px;background:none;border:0;text-align:left;cursor:pointer;font-family:inherit;color:var(--xr-text)}.connection-top{width:100%;font-size:14px}.radio{color:var(--xr-muted);font-size:18px}.active .radio{color:var(--xr-selected-text)}.endpoint{font-size:12px;color:var(--xr-muted);overflow-wrap:anywhere}.connection-option small{font-size:11px;color:var(--xr-muted)}.connection-footer{padding:11px 18px;background:var(--xr-surface-soft);border-top:1px solid var(--xr-line)}.connection-footer span{font-size:10px;color:var(--xr-muted)}.edit-connection{border:0;background:none;color:var(--xr-action-strong);padding:0;font-size:12px;cursor:pointer}.future-note{line-height:1.8;margin:22px 0 0}.empty{padding:45px;text-align:center;color:var(--xr-muted);font-size:13px;border:1px dashed var(--xr-line-control);border-radius:12px}.empty button{display:block;margin:15px auto 0;color:var(--xr-action-strong);border:0;background:none;cursor:pointer}.selection{font-size:12px;color:var(--xr-muted)}.footer-actions{gap:8px}.footer-actions button{border-radius:8px;padding:10px 18px;font-size:12px;cursor:pointer}.cancel,.confirm{border:1px solid}
@media(max-width:800px){.model-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:540px){.model-grid,.connection-grid{grid-template-columns:1fr;min-height:0}.intro,.toolbar,.connection-heading{align-items:stretch;flex-direction:column;gap:10px}.intro span{display:none}.toolbar input{min-width:0}.future-note{margin-top:16px}.add-connection{align-self:flex-start}}
</style>
