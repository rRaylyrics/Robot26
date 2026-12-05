<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { currentLocale, t as tr } from '../i18n';
import { computed, ref, watch } from 'vue';
import {
  canonicalCardForExport,
  normalizeCardTags,
  type TaskCardsApi,
  type TaskCardSummary,
} from '../taskCard';
import TaskCardVisual from './TaskCardVisual.vue';

const props = defineProps<{
  cards: TaskCardSummary[];
  /** 管理模式（仅专业模式开）：卡片行多出「编辑 / 删除」；执行模式只选卡。 */
  manage?: boolean;
  /** 传入即开出「导入卡片」面板（专业模式）：直接粘贴别人发来的卡片全文，
   *  服务端整卡校验 + 判定任务/VLA 后端一键安装，导入成功即选中该卡。 */
  cardsApi?: TaskCardsApi;
}>();
const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'select', cardId: string): void;
  (e: 'edit', cardId: string): void;
  (e: 'delete', cardId: string): void;
}>();

type SortKey = 'updated' | 'created' | 'title';
const query = ref('');
const tagsText = ref('');
const selectedTags = ref<string[]>([]);

const sortBy = ref<SortKey>('updated');
const descending = ref(true);

const availableTags = computed(() => {
  const counts = new Map<string, { label: string; count: number }>();
  for (const card of props.cards) {
    for (const raw of normalizeCardTags(card.tags)) {
      const key = raw.toLocaleLowerCase();
      const item = counts.get(key);
      if (item) item.count += 1;
      else counts.set(key, { label: raw, count: 1 });
    }
  }
  return [...counts.values()]
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label, currentLocale.value))
    .slice(0, 12)
    .map((item) => item.label);
});

const inputTags = computed(() => normalizeCardTags(tagsText.value));
const activeTags = computed(() => normalizeCardTags(selectedTags.value));
const filterTags = computed(() => normalizeCardTags([...selectedTags.value, ...inputTags.value]));

function toggleTag(tag: string): void {
  const key = tag.toLocaleLowerCase();
  const index = selectedTags.value.findIndex((item) => item.toLocaleLowerCase() === key);
  if (index >= 0) selectedTags.value.splice(index, 1);
  else selectedTags.value.push(tag);
}

function removeTag(tag: string): void {
  const key = tag.toLocaleLowerCase();
  selectedTags.value = selectedTags.value.filter((item) => item.toLocaleLowerCase() !== key);
}

function commitInputTags(): void {
  if (!inputTags.value.length) return;
  selectedTags.value = normalizeCardTags([...selectedTags.value, ...inputTags.value]);
  tagsText.value = '';
}

function cardSearchText(card: TaskCardSummary): string {
  // The list endpoint intentionally exposes only safe summary metadata. Keep
  // the client search broad as well, so old servers and newly added registry
  // fields remain searchable without another request.
  return [
    card.card_id, card.title, card.summary, card.created_by,
    ...(card.tags ?? []), card.card_type, card.purpose,
    card.instruction_mode, card.instruction_preview?.join(' '),
    card.watcher_scheme, card.execution_scheme,
    card.vla_backend_id, card.vla_backend_label, card.vla_backend_uri,
    card.vla_backend_notes, card.vla_backend_description, card.vla_backend_version,
    ...(Array.isArray(card.vla_backend_capabilities) ? card.vla_backend_capabilities : []),
  ].filter(Boolean).join(' ').toLocaleLowerCase();
}

const visibleCards = computed(() => {
  const needle = query.value.trim().toLocaleLowerCase();
  const list = props.cards.filter((card) => {
    const wantedTags = filterTags.value;
    if (wantedTags.length && !wantedTags.every((tag) => (card.tags ?? []).some((item) => item.toLocaleLowerCase() === tag.toLocaleLowerCase()))) return false;
    if (!needle) return true;
    // Space-separated terms are ANDed for useful fuzzy/global lookup; a
    // phrase without spaces (including Chinese) remains a substring search.
    return needle.split(/\s+/).filter(Boolean).every((term) => cardSearchText(card).includes(term));
  }).slice();
  list.sort((a, b) => {
    let left: string | number = '';
    let right: string | number = '';
    if (sortBy.value === 'title') { left = a.title; right = b.title; }
    else if (sortBy.value === 'created') {
      left = a.created_at_unix_ms ?? 0; right = b.created_at_unix_ms ?? 0;
    } else {
      left = a.updated_at_unix_ms ?? a.created_at_unix_ms ?? 0;
      right = b.updated_at_unix_ms ?? b.created_at_unix_ms ?? 0;
    }
    const result = typeof left === 'number' && typeof right === 'number'
      ? left - right : String(left).localeCompare(String(right), currentLocale.value);
    return descending.value ? -result : result;
  });
  return list;
});

/* ── 粘贴导入（仅专业模式：父组件传 cards-api 才出现）─────────────────────────
 * 把别人（生成卡片后）复制来的卡片全文直接粘进来：服务端整卡校验并落库，
 * 判定任务/VLA 后端随卡一键安装；成功即 emit('select') 交父组件选中回填，
 * 弹窗随之关闭——错只留在面板里红字提示。 */
const importOpen = ref(false);
const importArea = ref('');
const importBusy = ref(false);
const importNote = ref<string | null>(null);

/* ── 单卡复制（仅专业模式：父组件传 cards-api 才出现）─────────────────────────
 * 摘要不带配置全文——按 card_id 拉全卡，剥 runtime（服务端的随卡安装段不
 * 外发），与 TaskCardDialog「复制卡片文本」同一格式（2 空格缩进、中文不转
 * 义），复制即可粘贴发给他人经「导入卡片」复现。 */
const copyBusyId = ref('');
const copiedId = ref('');
const copyNote = ref<string | null>(null);

async function writeClipboard(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    return;
  } catch {
    // http 直开/非安全上下文回落：临时 textarea + execCommand。
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  const ok = document.execCommand('copy');
  document.body.removeChild(area);
  if (!ok) throw new Error(tr('复制失败：浏览器拦截了剪贴板——可经「生成卡片」重开该卡复制全文。'));
}

async function copyCard(cardId: string): Promise<void> {
  if (!props.cardsApi || copyBusyId.value) return;
  copyBusyId.value = cardId;
  copyNote.value = null;
  try {
    const card = await props.cardsApi.get(cardId);
    if (!card) {
      copyNote.value = tr('卡片不存在（可能刚被删除）——请刷新列表后重试。');
      return;
    }
    await writeClipboard(JSON.stringify(canonicalCardForExport(card), null, 2));
    copiedId.value = cardId;
    window.setTimeout(() => { if (copiedId.value === cardId) copiedId.value = ''; }, 2000);
  } catch (err) {
    copyNote.value = err instanceof Error ? err.message : String(err);
  } finally {
    copyBusyId.value = '';
  }
}

async function doImport(): Promise<void> {
  if (!props.cardsApi || importBusy.value || !importArea.value.trim()) return;
  importBusy.value = true;
  importNote.value = null;
  try {
    const { card } = await props.cardsApi.importText(importArea.value);
    importArea.value = '';
    emit('select', card.card_id);
  } catch (err) {
    importNote.value = err instanceof Error ? err.message : String(err);
  } finally {
    importBusy.value = false;
  }
}

function formatTime(value?: number): string {
  if (!value) return tr('时间未知');
  return new Date(value).toLocaleString(currentLocale.value, {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  });
}
watch(() => props.cards.length, (count) => { if (!count) query.value = ''; });
</script>

<template>
  <div class="picker-mask" role="dialog" aria-modal="true" :aria-label="tr('选择本地任务卡片')" @click.self="emit('close')">
    <section class="picker-card">
      <header class="picker-head">
        <div>
          <h3>{{ tr('选择任务卡') }}</h3>
          <p>{{ tr('{0} 张可用', { 0: visibleCards.length }) }} · {{ tr('选择后载入任务配置，确认后再运行。') }}</p>
        </div>
        <button class="icon-btn" :aria-label="tr('关闭')" @click="emit('close')"><UiTooltip parent-trigger :label="tr('关闭')">×</UiTooltip></button>
      </header>
      <!-- 导入卡片（仅专业模式）：不用退出弹窗，直接把别人复制来的卡片全文
           粘贴导入——入库 + 随卡依赖安装，成功后当即选中回填。 -->
      <div v-if="props.cardsApi" class="import-zone">
        <button
          class="import-toggle"
          type="button"
          :class="{ on: importOpen }"
          @click="importOpen = !importOpen"
        >{{ tr('导入任务卡') }}</button>
        <span v-if="!importOpen" class="import-hint">{{ tr('粘贴同事发来的卡片文本，导入后就能继续用') }}</span>
        <div v-if="importOpen" class="import-panel">
          <textarea
            v-model="importArea"
            rows="4"
            placeholder='{"kind": "xr-cerebellum-task-card", …}'
            class="import-area"
            spellcheck="false"
          />
          <div class="import-row">
            <button
              class="import-run"
              type="button"
              :disabled="importBusy || !importArea.trim()"
              @click="doImport"
            >{{ importBusy ? tr('正在导入…') : tr('导入并使用') }}</button>
            <span class="import-hint">{{ tr('导入即配置：判定任务、VLA 动作模型、System 0 与全部参数组按卡安装/回填；重复导入不会多出一张') }}</span>
          </div>
          <p v-if="importNote" class="import-note">{{ importNote }}</p>
        </div>
      </div>
      <div class="filters">
        <label class="search"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5" /><path d="m16 16 5 5" /></svg><input v-model="query" :aria-label="tr('搜索任务卡')" :placeholder="tr('搜索标题、简介、指令、模型、标签…')" /></label>
        <div class="tag-filter" :aria-label="tr('按标签筛选')">
          <span v-for="tag in activeTags" :key="tag" class="active-tag">
            #{{ tag }} <button type="button" :aria-label="tr('移除标签 {0}', { '0': tag })" @click="removeTag(tag)"><UiTooltip parent-trigger :label="tr('移除标签 {0}', { '0': tag })">×</UiTooltip></button>
          </span>
          <input v-model="tagsText" :placeholder="tr('输入标签，回车确认')" :aria-label="tr('输入标签')" @keydown.enter.prevent="commitInputTags" />
        </div>
        <select v-model="sortBy" :aria-label="tr('排序字段')">
          <option value="updated">{{ tr('最近更新') }}</option><option value="created">{{ tr('创建时间') }}</option><option value="title">{{ tr('名称') }}</option>
        </select>
        <button class="sort-btn" :aria-label="descending ? tr('当前降序') : tr('当前升序')" @click="descending = !descending"><UiTooltip parent-trigger :label="descending ? tr('当前降序') : tr('当前升序')">{{ descending ? '↓' : '↑' }}</UiTooltip></button>
      </div>
      <div v-if="availableTags.length" class="quick-tags" :aria-label="tr('常用标签')">
        <span class="quick-label">{{ tr('快速筛选') }}</span>
        <button
          v-for="tag in availableTags"
          :key="tag"
          type="button"
          class="quick-tag"
          :class="{ selected: activeTags.some((item) => item.toLocaleLowerCase() === tag.toLocaleLowerCase()) }"
          @click="toggleTag(tag)"
        >#{{ tag }}</button>
      </div>
      <p v-if="copyNote" class="import-note">{{ copyNote }}</p>
      <div v-if="visibleCards.length" class="cards-grid">
        <article v-for="card in visibleCards" :key="card.card_id" class="library-card" @click="emit('select', card.card_id)">
          <TaskCardVisual
            :card="card"
            :status="formatTime(card.updated_at_unix_ms ?? card.created_at_unix_ms)"
          >
            <template #actions>
              <div class="card-actions" @click.stop>
                <button class="use-btn" type="button" @click="emit('select', card.card_id)">{{ tr('使用这张卡') }}</button>
                <button
                  v-if="props.cardsApi"
                  class="copy-btn"
                  type="button"
                  :disabled="copyBusyId === card.card_id"
                  :title="tr('复制卡片全文（不含运行时安装段）——可直接粘贴发给他人，经「导入卡片」复现')"
                  @click="copyCard(card.card_id)"
                >{{ copyBusyId === card.card_id ? tr('复制中…') : copiedId === card.card_id ? tr('已复制 ✓') : tr('复制') }}</button>
                <template v-if="props.manage">
                  <button class="edit-btn" type="button" @click="emit('edit', card.card_id)">{{ tr('编辑') }}</button>
                  <button class="del-btn" type="button" :title="tr('从本机卡片库删除（不可恢复）')" @click="emit('delete', card.card_id)">{{ tr('删除') }}</button>
                </template>
              </div>
            </template>
          </TaskCardVisual>
        </article>
      </div>
      <div v-else class="empty">{{ cards.length ? tr('没有匹配的任务卡，试试其他关键词或标签。') : tr('暂无任务卡。可在调试页保存，或导入已有卡片。') }}</div>
    </section>
  </div>
</template>

<style scoped>
.picker-mask { position: fixed; inset: 0; z-index: 100; display: grid; place-items: center; padding: 18px; background: rgba(25,24,30,.24); backdrop-filter: blur(2px); }
.picker-card { width: min(820px,100%); max-height: min(850px,92vh); overflow: hidden; display: flex; flex-direction: column; gap: 13px; padding: 21px; border: 1px solid var(--xr-line); border-radius: 12px; background: var(--xr-surface); color: var(--xr-text); box-shadow: 0 18px 60px rgba(25,24,30,.14); }
.picker-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 18px; }
h3 { margin: 0 0 6px; color: var(--xr-text-strong); font-size: 17px; font-weight: 600; }
.picker-head p { margin: 0; color: var(--xr-muted); font-size: 11px; }
.icon-btn { width: 30px; height: 30px; border: 1px solid transparent; border-radius: 6px; color: var(--xr-muted); background: transparent; font-size: 20px; cursor: pointer; }
.icon-btn:hover { color: var(--xr-text); background: var(--xr-surface-2); }
/* 导入卡片区：与执行模式粘贴导入同一入口（cardsApi.importText），视觉上是弹窗
 * 内的一块可折叠面板——常态只占一行，展开后出粘贴框。 */
.import-zone { display: flex; flex-direction: row; flex-wrap: wrap; align-items: center; gap: 8px; }
.import-toggle { border: 1px solid var(--xr-info-line); border-radius: var(--xr-radius-sm); padding: 8px 13px; background: var(--xr-surface-soft); color: var(--xr-info); font-size: 12px; font-weight: 700; cursor: pointer; }
.import-toggle.on { background: var(--xr-surface); border-color: var(--xr-pink-100); color: var(--xr-pink-700); }
.import-hint { color: var(--xr-muted); font-size: 10px; }
.import-panel { flex: 1 1 100%; display: flex; flex-direction: column; gap: 8px; padding: 10px 12px; border: 1px dashed var(--xr-info-line); border-radius: var(--xr-radius-md); background: var(--xr-surface); }
.import-area { width: 100%; box-sizing: border-box; border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-sm); padding: 8px 10px; background: var(--xr-surface); color: var(--xr-text); font: 12px/1.5 ui-monospace, monospace; resize: vertical; }
.import-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.import-run { border: 0; border-radius: var(--xr-radius-sm); padding: 8px 15px; background: var(--xr-action-fill); color: #fff; font-size: 12px; font-weight: 700; cursor: pointer; }
.import-run:disabled { opacity: .5; cursor: not-allowed; }
.import-note { margin: 0; color: var(--xr-danger); font-size: 12px; }
.filters { display: flex; align-items: stretch; gap: 7px; flex-wrap: wrap; padding-bottom: 1px; }
.search { flex: 1 1 260px; display: flex; align-items: center; gap: 6px; padding: 0 10px; border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-sm); background: var(--xr-surface); color: var(--xr-muted); }
.search svg { flex: none; }
.search:focus-within, .tag-filter:focus-within { outline: 2px solid var(--xr-focus); outline-offset: 2px; }
.search input { width: 100%; border: 0; outline: 0; padding: 8px 2px; background: transparent; color: var(--xr-text); font-size: 12px; }
.filters select, .sort-btn { border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-sm); padding: 8px 10px; background: var(--xr-surface); color: var(--xr-text-soft); font-size: 12px; }
.tag-filter { flex: 0 1 235px; min-height: 34px; box-sizing: border-box; display: flex; align-items: center; flex-wrap: wrap; gap: 4px; padding: 4px 7px; border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-sm); background: var(--xr-surface); color: var(--xr-text-soft); }
.tag-filter input { min-width: 72px; flex: 1 1 72px; border: 0; outline: 0; padding: 4px 2px; background: transparent; color: var(--xr-text); font-size: 11px; }
.tag-filter input::placeholder { color: var(--xr-muted); }
.active-tag { display: inline-flex; align-items: center; gap: 3px; max-width: 140px; padding: 3px 6px; border-radius: var(--xr-radius-pill); background: var(--xr-surface-soft); color: var(--xr-info); font-size: 10px; white-space: nowrap; }
.active-tag button { padding: 0; border: 0; background: transparent; color: var(--xr-info); cursor: pointer; line-height: 1; }
.quick-tags { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; margin-top: -4px; }
.quick-label { color: var(--xr-muted); font-size: 10px; }
.quick-tag { border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-pill); padding: 4px 8px; background: var(--xr-surface); color: var(--xr-info); font-size: 10px; cursor: pointer; }
.quick-tag:hover { border-color: var(--xr-control-hover-line); background: var(--xr-hover-bg); }
.quick-tag.selected { border-color: var(--xr-selected-line); background: var(--xr-selected-bg); color: var(--xr-selected-text); }
.sort-btn { min-width: 38px; cursor: pointer; }
/* 横向排布、随窗口宽度自动换行：grid auto-fill——窗口宽一行多列，窄了逐列
 * 减到单列；卡片等宽（不再用瀑布流列，列内错位看着乱）。 */
.cards-grid { overflow-y: auto; display: grid; grid-template-columns: repeat(auto-fit, minmax(min(290px, 100%), 1fr)); gap: 15px; align-items: stretch; padding: 2px 2px 8px; }
.library-card { min-width: 0; display: flex; cursor: pointer; }
.library-card :deep(.task-card-visual) { width: 100%; height: 100%; box-sizing: border-box; }


.card-top, .card-meta, .card-actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.purpose { padding: 3px 8px; border-radius: var(--xr-radius-pill); font-size: 10px; font-weight: 700; }
.purpose.collection { color: var(--xr-accent-teal); background: var(--xr-ok-surface); }
.purpose.evaluation { color: var(--xr-warn); background: var(--xr-warn-surface); }
.purpose.demo { color: var(--xr-info); background: var(--xr-surface-2); }
.purpose.debug { color: var(--xr-danger); background: var(--xr-warn-surface); }
.card-time { color: var(--xr-info); font-size: 10px; }
.library-card h4 { margin: 12px 0 6px; color: var(--xr-info); font-size: 15px; line-height: 1.35; }
.library-card p { margin: 0 0 12px; color: var(--xr-info); font-size: 12px; line-height: 1.55; }
.card-meta { justify-content: flex-start; flex-wrap: wrap; color: var(--xr-info); font-size: 10px; }
.card-id { margin-top: 10px; overflow: hidden; color: var(--xr-text-3); font: 10px ui-monospace, monospace; text-overflow: ellipsis; white-space: nowrap; }
.card-actions { display: flex; align-items: center; justify-content: flex-start; flex-wrap: wrap; gap: 7px; margin-top: 5px; padding-top: 8px; border-top: 1px solid var(--xr-line); }
.use-btn, .copy-btn, .edit-btn, .del-btn { border: 0; border-radius: var(--xr-radius-sm); padding: 7px 10px; font-size: 12px; cursor: pointer; }
.use-btn { color: #fff; background: var(--xr-action-fill); box-shadow: none; }
.copy-btn { color: var(--xr-text); background: var(--xr-surface-2); }
.copy-btn:disabled { opacity: .6; cursor: default; }
.edit-btn { color: var(--xr-text); background: var(--xr-surface-2); }
.del-btn { color: var(--xr-danger); background: var(--xr-warn-surface); }
.del-btn:hover { background: var(--xr-warn-surface); }
.empty { display: grid; min-height: 180px; place-items: center; padding: 20px; color: var(--xr-muted); font-size: 12px; text-align: center; }
@media (max-width: 580px) { .picker-mask { padding: 8px; } .picker-card { padding: 16px; border-radius: 14px; } }
</style>
