<script setup lang="ts">
import { t as tr } from '../i18n';
import type { CerebellumClient, TaskEntry, TaskPageRow, TaskGroup, UploadQueueItem, TaskFilters, TasksPagePayload } from '../api';
import { computed, onBeforeUnmount, reactive, ref, watch, useId, nextTick } from 'vue';
import WorkspaceSidebar from './WorkspaceSidebar.vue';
import { useDocumentVisible, usePoller } from '../polling';
import { dropTaskHistoryCache, loadTaskHistoryCache, storeTaskHistoryCache, type TaskHistoryCacheKey } from '../taskHistoryCache';

const props = defineProps<{
  client: CerebellumClient;
  /** The task the stream views are currently pinned to. */
  currentTaskId: string | null;
  /** 本页签是否是当前可见页签（2026-09-17）：不可见时不轮询。
   *
   *  组件用 `v-show` 挂载（保持在树上），此前**不管用户在哪个页签**都每 4 s 拉一次
   *  `/tasks` + `/upload_queue`——一个开着不动的控制台也在给平台打请求，点开
   *  「任务历史」那一次交互就排在这些轮询后面（现场实测"卡着好久"）。 */
  active?: boolean;
  replaying?: boolean;
}>();
const paneActive = computed(() => props.active !== false);

const emit = defineEmits<{
  /** 打开专用回看界面：单任务（tasks 长度 1）或长程任务组接续回放（name 供标题）。 */
  (e: 'replay', payload: { tasks: TaskEntry[]; name?: string }): void;
  (e: 'action-log', taskId: string): void;
  (e: 'back'): void;
}>();

/** 每页条数选项；默认 30。顶层行计（组行算 1 条，组员不占页额）。 */
const PAGE_SIZE_OPTIONS = [10, 20, 30, 50];
const pageSize = ref(30);
const page = ref(1);
type SortKey = 'task_id' | 'verdict' | 'vla' | 'watch' | 'package' | 'updated';
const sortKey = ref<SortKey | null>(null);
const sortDir = ref<'asc' | 'desc'>('desc');



/**
 * 新服务端（/tasks?offset=&limit=）的行级分页结果：本页顶层行，组行成员尽收；
 * null = 服务端过旧（忽略查询参数回了旧契约）→ 回落本地拼组 + 本地切片（上限 50 行）。
 */
const serverRows = ref<TopRow[] | null>(null);
/** 顶层行总数（新服务端权威）；回落路径下恒 null。 */
const totalRows = ref<number | null>(null);
// 回落路径的原始数据（本地拼组的输入；新服务端模式下不再拉取）。
const tasks = ref<TaskEntry[]>([]);
const groupsMeta = ref<TaskGroup[]>([]);
/** 磁盘上的任务历史总数（拍平组员）；老服务端无此键时 null → 回落 tasks.length。 */
const historyTotal = ref<number | null>(null);
const selectedIds = ref<Set<string>>(new Set());
const deleting = ref(false);
const tableWrap = ref<HTMLElement | null>(null);
const mobileFilters = ref(false);
const filterId = useId();
const replayBack = ref<HTMLButtonElement>();
const replayBackMobile = ref<HTMLButtonElement>();
let focusedTaskButton: HTMLElement | null = null;
watch(() => props.replaying, async (replaying, previous) => {
  if (replaying) {
    const focused = document.activeElement;
    focusedTaskButton = focused instanceof HTMLElement && tableWrap.value?.contains(focused) ? focused : null;
    await nextTick();
    const back = replayBack.value?.getClientRects().length ? replayBack.value : replayBackMobile.value;
    if (props.replaying) back?.focus({ preventScroll: true });
  } else if (previous && focusedTaskButton) {
    await nextTick();
    focusedTaskButton.focus({ preventScroll: true });
    focusedTaskButton = null;
  }
});
const visibleColumns = ref(12);

// Match the group row to the visible header columns so fixed layout doesn't
// allocate space for columns hidden by the container queries.
watch(tableWrap, (el, _previous, onCleanup) => {
  if (!el || typeof ResizeObserver === 'undefined') return;
  const observer = new ResizeObserver(() => {
    const visible = [...el.querySelectorAll('thead th')].filter((cell) => cell.getClientRects().length > 0).length;
    if (visible > 0) visibleColumns.value = visible;
  });
  observer.observe(el);
  onCleanup(() => observer.disconnect());
});

// ── 历史筛选（2026-09-16 用户定调：筛出「所有已上传的」→ 全选 → 一键删）──
// 服务端全库过滤（upload/watcher/卡片/执行人）；老服务端静默忽略这些查询
// 参数（表现为不筛选），软降级不报错。
const filterUpload = ref<TaskFilters['upload']>('');
const filterWatcher = ref('');
const filterCard = ref('');
const searchDraft = ref('');
const search = ref('');
function applySearch(): void { search.value = searchDraft.value.trim(); }
watch(searchDraft, (draft, _previous, cleanup) => {
  if (!draft.trim()) { applySearch(); return; }
  const timer = window.setTimeout(applySearch, 260);
  cleanup(() => window.clearTimeout(timer));
});
const cardOptions = ref<{ card_id: string; title: string }[]>([]);
const selectingAll = ref(false);

const activeFilters = computed<TaskFilters>(() => ({
  upload: filterUpload.value,
  watcher: filterWatcher.value,
  card_id: filterCard.value,
  ...(search.value ? { query: search.value } : {}),
}));
const hasFilters = computed(
  () => !!(filterUpload.value || filterWatcher.value || filterCard.value || search.value));

const uploadFilterOptions = [
  { value: '', label: '全部' },
  { value: 'done', label: '已上传' },
  { value: 'none', label: '未上传' },
  { value: 'pending', label: '排队中' },
  { value: 'uploading', label: '上传中' },
  { value: 'failed', label: '失败' },
  { value: 'held', label: '已暂停' },
] as const;
const watcherFilterOptions = [
  { value: '', label: '全部' },
  { value: 'human', label: '人工' },
  { value: 'vlm', label: '模型' },
  { value: 'rules', label: '规则' },
] as const;

// 卡片下拉选项（卡片库标题）：建页拉一次即可，新卡片下次进页面可见。
void props.client.list()
  .then((list) => {
    cardOptions.value = list.map((c) => ({ card_id: c.card_id, title: c.title }));
  })
  .catch(() => { /* 老服务端无 /cards：下拉只剩「全部/无卡片」 */ });

function clearFilters(): void {
  filterUpload.value = '';
  filterWatcher.value = '';
  filterCard.value = '';
  searchDraft.value = '';
  applySearch();
}

async function selectAllFiltered(): Promise<void> {
  // 「全选当前筛选」：不依赖翻页可见集——服务端回全部命中 id（排除 active，
  // 服务端拒绝删除的任务仍会被 deleteTasks 收尾护栏拦下）。
  if (selectingAll.value || searchDraft.value.trim() !== search.value) return;
  selectingAll.value = true;
  try {
    const filters = activeFilters.value;
    const { ids, matched, truncated } = await props.client.tasksFilteredIds(filters);
    if (filters !== activeFilters.value) return;
    const next = new Set(selectedIds.value);
    for (const id of ids) next.add(id);
    selectedIds.value = next;
    if (truncated) {
      window.alert(tr('命中 {0} 条，已选前 {1} 条（单次全选封顶 5000，删除后可再选一轮）。', { '0': matched, '1': ids.length }));
    }
  } catch (err) {
    window.alert(tr('全选失败：{0}', { '0': err instanceof Error ? err.message : String(err) }));
  } finally {
    selectingAll.value = false;
  }
}

// 数据包上传状态（自研标准 bag 队列）：行级「已上传/上传中%/排队/失败」徽标
// 的数据源。随任务列表 4s 轮询一并拉；老服务端无此端点时整列静默不显示。
const uploadByTask = ref<Map<string, UploadQueueItem>>(new Map());

// 页面后台时任务页降到 15s（2026-09-16 流量优化：40KB/4s 的页数据在后台
// 标签页纯属浪费；回前台立即由下一拍恢复）。
const pageVisible = useDocumentVisible();
const pollInterval = computed(() => (pageVisible.value ? 4000 : 15000));

const listRequest = computed(() => ({
  page: page.value, size: pageSize.value, sort: sortKey.value, order: sortDir.value, filters: activeFilters.value,
}));
const poller = usePoller(
  async () => {
    void refreshUploadMap();
    // A search can change while the poller is busy. Skip stale results and
    // immediately fetch the latest page, without overlapping history requests.
    do {
      const request = listRequest.value;
      try {
        const resp = await props.client.tasksPage(
          (request.page - 1) * request.size, request.size,
          request.sort ?? undefined, request.sort ? request.order : undefined, request.filters,
        );
        if (listRequest.value !== request) continue;
        if (resp.rows !== undefined) {
          serverRows.value = resp.rows.map(mapServerRow);
          totalRows.value = resp.total_rows ?? resp.rows.length;
          historyTotal.value = resp.total_tasks ?? null;
          storeDefaultViewCache(resp);
        } else {
          const groups = await props.client.groups()
            .then(result => result.groups).catch(() => [] as TaskGroup[]);
          if (listRequest.value !== request) continue;
          serverRows.value = null;
          totalRows.value = null;
          tasks.value = resp.tasks ?? [];
          historyTotal.value = resp.total ?? null;
          groupsMeta.value = groups;
        }
        return;
      } catch (error) {
        if (listRequest.value === request) throw error;
      }
    } while (paneActive.value);
  },
  pollInterval,
  // 只在「任务历史」页签可见时轮询；切回本页签会立刻补一拍（watch → start 里
  // immediate:true 的语义），所以列表不会显示陈旧数据。
  { immediate: true, active: paneActive },
);

// 筛选维度任一变化：回到第 1 页并立即重查（否则停在高页码的过滤结果可能空页）。
watch([filterUpload, filterWatcher, filterCard, search], () => {
  page.value = 1;
  void poller.tick();
});

// ── 行级上传状态（哪些包已传过 / 正在传的进度%）────────────────────────────
// 展示形态（用户 2026-09-16 定调）：颜色区分状态 + 固定标准宽度的进度条包裹
// task_id（不随 id 长度伸缩，超长 id 省略号截断），不另占列；上传中填充按
// 百分比平滑过渡（数据 ≥500ms 一跳，CSS transition 补间成连续动画）。
function uploadWrap(taskId: string): { cls: string; pct: number; title: string } | null {
  const it = uploadByTask.value.get(taskId);
  if (!it) return null;
  const pct = it.size_bytes
    ? Math.min(100, Math.round(((it.progress_bytes || 0) / it.size_bytes) * 100))
    : (it.state === 'done' ? 100 : 0);
  const size = it.size_bytes ? `${(it.size_bytes / 1048576).toFixed(0)}MB` : '';
  const title = ({
    done: tr('✓ 已上传{0}{1}', { '0': size ? `（${size}）` : '', '1': it.remote ? ` → ${it.remote}` : '' }),
    uploading: tr('上传中 {0}%{1}', { '0': pct, '1': size ? `（${size}）` : '' }),
    pending: tr('排队中{0}', { '0': it.attempts ? tr('（第 {0} 次尝试）', { '0': it.attempts + 1 }) : '' }),
    failed: tr('上传失败：{0}', { '0': it.last_error || tr('未知错误') }),
  } as Record<string, string>)[it.state] ?? '';
  return { cls: it.state, pct, title };
}

async function refreshUploadMap(): Promise<void> {
  try {
    const q = await props.client.uploadQueueStatus();
    const map = new Map<string, UploadQueueItem>();
    for (const it of q.items ?? []) {
      if (it.task_id) map.set(it.task_id, it);
    }
    uploadByTask.value = map;
    uploadPaused.value = !!q.paused;
    trackUploadRate();
  } catch { /* 老服务端：保持旧图 */ }
}

// ── 在传速率 + 在传任务号（用户 2026-09-18 要：筛选项最右显示，一眼看见
//    谁在传、传多快——批量入队后「全排队没有一个在传」不再靠猜）。速率 =
//    两次轮询 progress 差分 + EMA 平滑（与 ReplayView 同款算法）；只有一条
//    在传（队列单并发），取那条算。）
const activeUploadItem = computed<UploadQueueItem | null>(() => {
  for (const it of uploadByTask.value.values()) {
    if (it.state === 'uploading') return it;
  }
  return null;
});
const uploadRateLabel = ref('');
let _rateSample: { key: string; bytes: number; at: number } | null = null;
let _rateStallSince: number | null = null;
// 服务端进度按 8MB 分片粒度回调：轮询窗内零增量是常态（分片在传），不是
// 停传——任何一轮 db==0 就把速率清零会让显示在「实值 ↔ 0.00」之间不停闪。
// 零增量窗保留上次的速率；只有持续 RATE_STALL_MS 完全无字节推进（真停滞）
// 才归零。窗口按 8MB 分片 × 低带宽覆盖：45s ≈ 0.18MB/s 仍能稳定出值。
const RATE_STALL_MS = 45000;

function trackUploadRate(): void {
  const it = activeUploadItem.value;
  if (!it) {
    _rateSample = null;
    _rateStallSince = null;
    uploadRateLabel.value = '';
    return;
  }
  const now = performance.now();
  const key = it.id || it.task_id || '';
  const pb = it.progress_bytes ?? 0;
  if (_rateSample && _rateSample.key === key) {
    const dt = (now - _rateSample.at) / 1000;
    const db = pb - _rateSample.bytes;
    if (dt > 0.3 && db > 0) {
      const mbps = db / 1048576 / dt;
      const prev = parseFloat(uploadRateLabel.value);
      const smooth = Number.isFinite(prev) && prev > 0
        ? prev * 0.6 + mbps * 0.4 : mbps;
      uploadRateLabel.value = smooth >= 1 ? smooth.toFixed(1) : smooth.toFixed(2);
      _rateStallSince = null;
    } else if (dt > 0.3 && db === 0) {
      // 零增量窗：保持上次速率；持续无进展超过阈值才显示 0.00（停滞）。
      if (_rateStallSince === null) _rateStallSince = now;
      else if (now - _rateStallSince >= RATE_STALL_MS) uploadRateLabel.value = '0.00';
    }
    // db < 0 = 重排/重传字节回退：沿用上次值，等下一轮样本。
  } else if (!pb) {
    // 刚开传尚无进度：清掉上一条的残留速率，避免新台继承旧值。
    uploadRateLabel.value = '';
    _rateStallSince = null;
  }
  _rateSample = { key, bytes: pb, at: now };
}

/** 筛选行最右的状态条：在传 → 速率 + 任务号；暂停 → 提示；否则统计概览。 */
const uploadLiveLabel = computed(() => {
  let pending = 0;
  let uploading = 0;
  let done = 0;
  let failed = 0;
  for (const it of uploadByTask.value.values()) {
    if (it.state === 'pending') pending += 1;
    else if (it.state === 'uploading') uploading += 1;
    else if (it.state === 'done') done += 1;
    else if (it.state === 'failed') failed += 1;
  }
  if (uploadPaused.value) {
    return tr('⏸ 上传已暂停（排队 {0}）', { '0': pending });
  }
  const act = activeUploadItem.value;
  if (act || uploading > 0) {
    const pct = act?.size_bytes
      ? Math.min(100, Math.round(((act.progress_bytes || 0) / act.size_bytes) * 100))
      : 0;
    return tr('↑ 上传中 {0} {1}%{2}（排队 {3}）', { '0': act?.task_id ?? '—', '1': pct, '2': uploadRateLabel.value ? ` · ${uploadRateLabel.value}MB/s` : '', '3': pending });
  }
  if (pending > 0) return tr('排队 {0} 条', { '0': pending });
  if (failed > 0) return tr('失败 {0} 条', { '0': failed });
  return '';
});

// ── 上传队列下拉面板（用户 2026-09-18 要：不进整页历史就能看队列/取消/
//    暂停）。面板打开时另起 1.2s 快轮询（关闭即停），列 pending/uploading/
//    held/failed 的项（done 折叠成计数——历史行已有徽标）。每项两键：
//    主键（在传=暂停、已暂停=继续、失败=续传/重试）+「取消任务」（彻底从
//    队列删除，不再上传——用户要的「取消上传任务」）。
const uploadPanelOpen = ref(false);
let uploadPanelTimer: number | null = null;

const uploadPanelItems = computed(() => {
  const items = [...uploadByTask.value.values()];
  const active = items.filter((it) => it.state === 'uploading' || it.state === 'pending' || it.state === 'failed');
  active.sort((a, b) => {
    const rank = (s: string) => (s === 'uploading' ? 0 : s === 'pending' ? 1 : 2);
    return rank(a.state) - rank(b.state) || (a.created_ms ?? 0) - (b.created_ms ?? 0);
  });
  return active;
});
const uploadPanelDoneCount = computed(() => {
  let n = 0;
  for (const it of uploadByTask.value.values()) {
    if (it.state === 'done') n += 1;
  }
  return n;
});

function toggleUploadPanel(): void {
  uploadPanelOpen.value = !uploadPanelOpen.value;
  if (uploadPanelOpen.value) {
    void refreshUploadMap();
    schedulePanelPoll();
  } else if (uploadPanelTimer != null) {
    window.clearTimeout(uploadPanelTimer);
    uploadPanelTimer = null;
  }
}

function schedulePanelPoll(): void {
  if (uploadPanelTimer != null) window.clearTimeout(uploadPanelTimer);
  if (!uploadPanelOpen.value) return;
  const active = activeUploadItem.value != null
    || uploadPanelItems.value.some((it) => it.state === 'pending');
  uploadPanelTimer = window.setTimeout(async () => {
    await refreshUploadMap();
    schedulePanelPoll();
  }, active ? 1200 : 4000);
}

// 组件卸载（页签销毁）时收掉面板的快轮询定时器（v-show 挂载下通常不触发，
// 但防御性收尾零成本）。
onBeforeUnmount(() => {
  if (uploadPanelTimer != null) {
    window.clearTimeout(uploadPanelTimer);
    uploadPanelTimer = null;
  }
});

/** 队列面板单项的动作：在传/pending（未扣住）→ hold = 暂停（分片边界停/
 *  扣住，账本保留）；held/failed → 续传（enqueue 解扣 + 催传）。
 *  彻底取消走面板单项的「×」按钮（panelItemDiscard，独立动作）。 */
async function panelItemAction(taskId: string): Promise<void> {
  const it = uploadByTask.value.get(taskId);
  if (!it) return;
  if (it.state === 'uploading' || (it.state === 'pending' && !it.held)) {
    await props.client.uploadQueueHold(taskId).catch(() => undefined);
  } else {
    await props.client.standardBagEnqueue(taskId, it.state === 'done').catch(() => undefined);
    await props.client.uploadQueueDrain().catch(() => undefined);
  }
  await refreshUploadMap();
}

/** 面板单项的彻底取消（用户 2026-09-18 要的「取消上传任务」）：从队列删除
 *  记录（连同进度/账本）；在传项分片边界停后删。与主按钮（暂停/续传）并存。 */
async function panelItemDiscard(taskId: string): Promise<void> {
  if (!window.confirm(tr('确定取消 {0} 的上传吗？\n（进度与续传账本一并清除；想再传可在行内点「上传」重来）', { '0': taskId }))) return;
  await props.client.uploadQueueDiscard(taskId).catch(() => undefined);
  await refreshUploadMap();
}

/** 队列面板单项主按钮文案/动作（暂停/续传/重试）。 */
function panelItemBtn(taskId: string): { label: string; cls: string; disabled: boolean } {
  const it = uploadByTask.value.get(taskId);
  if (!it) return { label: '—', cls: 'gray', disabled: true };
  if (it.state === 'uploading') return { label: tr('暂停'), cls: 'orange', disabled: false };
  if (it.held) return { label: tr('继续'), cls: 'orange', disabled: false };
  if (it.state === 'pending') {
    return uploadPaused.value
      ? { label: tr('已暂停'), cls: 'gray', disabled: true }
      : { label: tr('已排队'), cls: 'gray', disabled: true };
  }
  if (it.state === 'failed') {
    return it.resume?.upload_id
      ? { label: tr('续传'), cls: 'orange', disabled: false }
      : { label: tr('重试'), cls: 'blue', disabled: false };
  }
  return { label: tr('重传'), cls: 'green', disabled: false };
}

/** 面板单项进度%（与行级 uploadWrap 同一算法的独立版）。 */
function uploadPctOf(it: UploadQueueItem | null): number {
  if (!it?.size_bytes) return it?.state === 'done' ? 100 : 0;
  return Math.min(100, Math.round(((it.progress_bytes || 0) / it.size_bytes) * 100));
}

/** 面板单项状态标签。 */
function panelStateLabel(it: UploadQueueItem): string {
  if (it.state === 'uploading') return tr('↑ 在传');
  if (it.held) return tr('⏸ 已暂停');
  if (it.state === 'pending') return uploadPaused.value ? tr('⏸ 队列暂停') : tr('… 排队');
  if (it.state === 'failed') return tr('✗ 失败');
  return tr('✓ 完成');
}

/** 面板单项主按钮的悬浮说明（暂停/继续/重试；彻底取消见「取消任务」按钮）。 */
function panelItemBtnTitle(it: UploadQueueItem): string {
  if (it.state === 'uploading') return tr('暂停：在传项到分片边界停下，已传分片保留（继续只补缺片）');
  if (it.held) return tr('继续：解扣重新排队，带账本续传（只补缺失分片）');
  if (it.state === 'pending') return tr('排队中，还没开始传（彻底不传点右侧「取消任务」）');
  if (it.state === 'failed') {
    return it.resume?.upload_id
      ? tr('续传（带账本）：{0}', { '0': it.last_error.slice(0, 120) })
      : tr('重试（清零退避）：{0}', { '0': it.last_error.slice(0, 120) });
  }
  return tr('重传：清零重走全程');
}

/** 面板底部「催一轮上传」（与批量入队后的催传同款）。 */
async function drainUploadQueue(): Promise<void> {
  await props.client.uploadQueueDrain().catch(() => undefined);
  await refreshUploadMap();
}

/** 全局暂停位（服务端持久化；pause 时在传项到分片边界停并留续传账本）。 */
const uploadPaused = ref(false);

/** 有上传活动（在传/排队/暂停中）才显示「暂停/恢复上传」——没事可停就不占
 * 工具栏（用户 2026-09-16 定调）；「上传所选」同理只在有勾选时出现。 */
const uploadActivity = computed(() =>
  uploadPaused.value
  || [...uploadByTask.value.values()].some(
    (it) => it.state === 'uploading' || it.state === 'pending'));

async function toggleUploadPause(): Promise<void> {
  try {
    if (uploadPaused.value) {
      await props.client.uploadQueueResume();
    } else {
      await props.client.uploadQueuePause();
    }
    await refreshUploadMap();
  } catch { /* 状态以轮询为准 */ }
}

const uploadingBatch = ref(false);

/** 批量入队 + 催传：逐条 enqueue 并行发（用户显式点击 → force=true，done
 * 项清零重走=「重传」；pending/uploading 幂等不受影响），一条失败不影响其余；
 * 队列暂停时先恢复（点了上传就是明确要传）。结果汇总 alert。 */
async function enqueueUpload(ids: string[]): Promise<void> {
  if (uploadPaused.value) {
    await props.client.uploadQueueResume().catch(() => undefined);
  }
  const results = await Promise.allSettled(
    ids.map((id) => props.client.standardBagEnqueue(id, true)));
  let queued = 0;
  const skipped: string[] = [];
  results.forEach((r, i) => {
    if (r.status === 'fulfilled' && r.value.ok) {
      queued += 1;
    } else {
      const reason = r.status === 'rejected'
        ? String(r.reason) : (r.value.error || tr('未知原因'));
      skipped.push(`${ids[i]}：${reason.slice(0, 60)}`);
    }
  });
  await props.client.uploadQueueDrain().catch(() => undefined);
  await refreshUploadMap();
  if (skipped.length) {
    window.alert(tr('已入队 {0} 条。以下未入队（多为未勾录制/无标准 bag）：\n{1}', { '0': queued, '1': skipped.join('\n') }));
  }
}

async function uploadSelected(): Promise<void> {
  const ids = [...selectedIds.value];
  if (!ids.length || uploadingBatch.value) return;
  uploadingBatch.value = true;
  try {
    await enqueueUpload(ids);
  } catch (err) {
    window.alert(tr('批量上传失败：{0}', { '0': err instanceof Error ? err.message : String(err) }));
  } finally {
    uploadingBatch.value = false;
  }
}

/** 行内按钮的态（用户 2026-09-16 定调）：
 * 未传=蓝「上传」/ done=绿「重传」/ uploading=橙「取消」/ 中断有账本=橙「续传」/
 * 队列暂停中 pending=灰「已暂停」/ 无账本 pending=灰「排队中」/ failed=「重试」。 */
function uploadBtnState(taskId: string): {
  label: string; cls: 'blue' | 'green' | 'orange' | 'gray'; disabled: boolean;
} {
  const it = uploadByTask.value.get(taskId);
  if (!it) return { label: tr('上传'), cls: 'blue', disabled: false };
  if (it.state === 'done') return { label: tr('重传'), cls: 'green', disabled: false };
  if (it.state === 'uploading') return { label: tr('取消'), cls: 'orange', disabled: false };
  const resumable = !!it.resume?.upload_id;
  if (it.state === 'pending') {
    if (uploadPaused.value) return { label: tr('已暂停'), cls: 'gray', disabled: true };
    return resumable
      ? { label: tr('续传'), cls: 'orange', disabled: false }
      : { label: tr('排队中'), cls: 'gray', disabled: true };
  }
  if (it.state === 'failed') {
    return resumable
      ? { label: tr('续传'), cls: 'orange', disabled: false }
      : { label: tr('重试'), cls: 'blue', disabled: false };
  }
  return { label: tr('上传'), cls: 'blue', disabled: false };
}

/** 行内按钮动作：uploading→取消；其余（含续传/重试/重传）→enqueue+催传，
 * drain 会自动带账本续传。 */
async function rowUploadAction(taskId: string): Promise<void> {
  const it = uploadByTask.value.get(taskId);
  if (it?.state === 'uploading') {
    await props.client.uploadQueueCancel(taskId).catch(() => undefined);
    await refreshUploadMap();
    return;
  }
  await enqueueUpload([taskId]).catch(() => undefined);
}

// ── 列排序（用户 2026-09-16）：点列头切换升/降序，再点同列翻转 ───────────────
// 服务端分页形态下排序作用于当前页（页内全量、4s 轮询保序）；组行按键内
// 聚合值参与（字节列=成员求和，时间列=最新成员，verdict=组内任一终判）。
// Navigation starts at the first result; background polling keeps the reader's position.
watch([page, pageSize, sortKey, sortDir, filterUpload, filterWatcher, filterCard, search], () => {
  if (tableWrap.value) tableWrap.value.scrollTop = 0;
}, { flush: 'post' });

function toggleSort(key: SortKey): void {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc';
  } else {
    sortKey.value = key;
    sortDir.value = key === 'task_id' || key === 'verdict' ? 'asc' : 'desc';
  }
  // 服务端分页模式：排序/翻页由服务端重取（全库序）；回落模式本地排即得。
  if (serverRows.value !== null) {
    page.value = 1;
    void poller.tick();
  }
}

function sortIndicator(key: SortKey): string {
  if (sortKey.value !== key) return '⇅';
  return sortDir.value === 'asc' ? '▲' : '▼';
}

function rowSortValue(row: TopRow, key: SortKey): number | string {
  const members: TaskEntry[] = row.kind === 'group' ? row.tasks : [row.task];
  switch (key) {
    case 'task_id':
      return row.kind === 'group' ? (row.name || row.id) : row.task.task_id;
    case 'verdict':
      return members.some((m) => m.verdict) ? 'has-verdict' : '';
    case 'vla':
      return members.reduce((sum, m) => sum + (m.vla?.size ?? 0), 0);
    case 'watch':
      return members.reduce((sum, m) => sum + (m.watch?.size ?? 0), 0);
    case 'package':
      return members.reduce((sum, m) => sum + (m.recording?.package_bytes ?? 0), 0);
    case 'updated':
      return row.kind === 'group' ? row.updatedAt : (row.task.updated_at ?? 0);
  }
}

// ── 两级视图：长程任务组行（可展开）+ 零散任务行 ────────────────────────────

interface GroupRow {
  kind: 'group';
  id: string;
  name: string;
  closed: boolean;
  createdAt: number | null;
  updatedAt: number;
  /** 成员按时间正序（started_at 升序）——组内是一条接续的故事线。 */
  tasks: TaskEntry[];
}

interface SoloRow {
  kind: 'task';
  updatedAt: number;
  task: TaskEntry;
}

type TopRow = GroupRow | SoloRow;

function mapServerRow(row: TaskPageRow): TopRow {
  if (row.kind === 'task') {
    return { kind: 'task', updatedAt: row.task.updated_at ?? 0, task: row.task };
  }
  return {
    kind: 'group',
    id: row.group_id,
    name: row.name,
    closed: row.closed,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    tasks: row.tasks,
  };
}

// ── 秒出缓存（SWR，2026-09-19 现场反馈：每次点进任务历史都卡、像从头刷一遍）──
// 只缓存/水合「默认视图」（第 1 页、未点列排序、无筛选）：这是"点进页签想看
// 一眼"的绝对主路径；筛选/排序/翻页各自有明确交互语义，照常走服务端（缓存
// 了反而要处理形态不符的闪回）。水合落笔与轮询纠新的间隔就是一次后台往返,
// 与旧版"白屏等这一次往返"相比,用户看到的是瞬时呈数。
function historyCacheKey(): TaskHistoryCacheKey {
  return { pageSize: pageSize.value, sortKey: sortKey.value, sortDir: sortDir.value };
}

function isDefaultHistoryView(): boolean {
  return page.value === 1 && !sortKey.value && !hasFilters.value;
}

/** 默认视图的成功响应落缓存（翻页/筛选/排序态下不写——快照形态永远一致）。 */
function storeDefaultViewCache(resp: TasksPagePayload): void {
  if (!isDefaultHistoryView() || !resp.rows) return;
  storeTaskHistoryCache(historyCacheKey(), {
    rows: resp.rows, total_rows: resp.total_rows, total_tasks: resp.total_tasks,
  });
}

/** 缓存命中即同步落笔（0 ms 先画）；后台轮询拍到新鲜数据后整页替换。 */
function hydrateFromCache(): boolean {
  if (!isDefaultHistoryView()) return false;
  const hit = loadTaskHistoryCache(historyCacheKey());
  if (!hit) return false;
  try {
    // 双保险的第二道（fix F5）：sanitize 已拦畸形行，消费方映射仍失败即按未命中
    // 处理并清掉坏条目——缓存不许成为故障源（畸形行会在渲染期崩坏整会话）。
    serverRows.value = hit.rows.map(mapServerRow);
  } catch {
    dropTaskHistoryCache();
    return false;
  }
  totalRows.value = hit.total_rows;
  historyTotal.value = hit.total_tasks;
  return true;
}

/** 回落路径：旧服务端的平板列表在本机拼成顶层行（语义与服务端行级分页一致）。 */
const legacyRows = computed<TopRow[]>(() => {
  const byGroup = new Map<string, TaskEntry[]>();
  const solo: TaskEntry[] = [];
  const terms = search.value.toLowerCase().split(/\s+/).filter(Boolean);
  const metaById = new Map(groupsMeta.value.map(g => [g.group_id, g]));
  for (const t of tasks.value) {
    const group = t.group_id ? metaById.get(t.group_id)?.name ?? t.group_name : undefined;
    const text = [t.task_id, t.task, t.instruction, group, ...(t.instructions ?? [])].join('\n').toLowerCase();
    if (terms.some(term => !text.includes(term))) continue;
    if (t.group_id) {
      const arr = byGroup.get(t.group_id);
      if (arr) arr.push(t);
      else byGroup.set(t.group_id, [t]);
    } else {
      solo.push(t);
    }
  }
  const out: TopRow[] = [];
  for (const [id, members] of byGroup) {
    members.sort((a, b) => (a.started_at ?? a.updated_at ?? 0) - (b.started_at ?? b.updated_at ?? 0));
    const meta = metaById.get(id);
    out.push({
      kind: 'group',
      id,
      // 注册表名字是 canonical（改名/关闭都认它）；run.json 的 group_name 快照兜底。
      name: meta?.name ?? members[0]?.group_name ?? tr('未命名长程任务'),
      closed: !!meta?.closed_at,
      createdAt: meta?.created_at ?? members[0]?.started_at ?? null,
      updatedAt: Math.max(...members.map((m) => m.updated_at ?? 0)),
      tasks: members,
    });
  }
  for (const t of solo) out.push({ kind: 'task', updatedAt: t.updated_at ?? 0, task: t });
  // 顶层列表保持「最新在前」；组内才是时间正序。
  out.sort((a, b) => b.updatedAt - a.updatedAt);
  return out;
});

const rows = computed<TopRow[]>(() => serverRows.value ?? legacyRows.value);

// 秒出缓存的两个水合点：
//  ① 建组件当下——F5/新开标签后第一拍（快照来自 sessionStorage），或启动
//     预取（App.vue 的 primeTaskHistoryCache）已先一步落地；
//  ② 切回本页签那一刻——预取在建组件之后才完成的场景在此补上；离开期间
//     轮询停着,这里也顺带把「上次看到的样子」先画出来,poller 的激活补拍
//     （immediate）紧跟着在后台纠新。
hydrateFromCache();
watch(paneActive, (visible) => {
  if (visible) hydrateFromCache();
});

// ── 分页：新服务端按 offset 取页（翻页即加载更早历史）；回落路径本地切片 ─────────
const totalRowCount = computed(() => totalRows.value ?? rows.value.length);
const pageCount = computed(() => Math.max(1, Math.ceil(totalRowCount.value / pageSize.value)));
const pagedRows = computed(
  () => {
    const base = serverRows.value !== null
      ? rows.value
      : rows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value);
    // 服务端分页模式：排序已由服务端完成（sort/order 透传），这里不再本地排；
    // 旧服务端回落模式保留本地排序（数据只有截断 50 条）。
    if (serverRows.value !== null || !sortKey.value) return base;
    const dir = sortDir.value === 'asc' ? 1 : -1;
    const key = sortKey.value;
    return [...base].sort((a, b) => {
      const va = rowSortValue(a, key);
      const vb = rowSortValue(b, key);
      if (va === vb) return 0;
      return (va > vb ? 1 : -1) * dir;
    });
  },
);
// 轮询刷新/删除后总数缩水时把页码夹回有效范围；服务端分页下页码变了要立刻
// 重取（否则停留在刚刚被删空的 offset 上）。
watch(pageCount, (n) => {
  if (page.value > n) {
    page.value = n;
    void poller.tick();
  }
});

function goToPage(n: number): void {
  if (n === page.value || n < 1 || n > pageCount.value) return;
  page.value = n;
  void poller.tick();
}

watch(pageSize, () => {
  page.value = 1;
  void poller.tick();
});

/** 展开状态：默认收起，除非组内有正在运行的成员（活跃组自动摊开）。 */
const expanded = reactive<Record<string, boolean>>({});

function isExpanded(g: GroupRow): boolean {
  return expanded[g.id] ?? g.tasks.some((t) => t.active);
}

function toggleGroup(g: GroupRow): void {
  expanded[g.id] = !isExpanded(g);
}

function groupVerdicts(g: GroupRow): { ok: number; err: number; running: number } {
  let ok = 0;
  let err = 0;
  let running = 0;
  for (const t of g.tasks) {
    if (t.active) running += 1;
    else if (t.verdict === 'complete') ok += 1;
    else if (t.verdict) err += 1;
  }
  return { ok, err, running };
}

const closingGroupId = ref<string | null>(null);

async function closeGroup(g: GroupRow): Promise<void> {
  if (closingGroupId.value) return;
  if (!window.confirm(
    tr('结束长程任务「{0}」？\n结束后它将不再出现在运行表单的下拉里，也不能再追加指令；历史与回放照常保留。', { '0': g.name }),
  )) return;
  closingGroupId.value = g.id;
  try {
    await props.client.closeGroup(g.id);
  } catch (err) {
    window.alert(tr('结束失败：{0}', { '0': err instanceof Error ? err.message : String(err) }));
  } finally {
    closingGroupId.value = null;
    await poller.tick();
  }
}

// ── 行为：直接点击任务行进专用回看界面；组行点击展开/收起，「接续回放」整组连播 ──

function replayTask(task: TaskEntry): void {
  emit('replay', { tasks: [task] });
}

/** 组行「接续回放」：组内成员按时间正序排成播放列表，交给回看界面自动接续。 */
function replayGroup(g: GroupRow): void {
  if (!g.tasks.length) return;
  expanded[g.id] = true;
  emit('replay', { tasks: g.tasks, name: g.name });
}

// ── 展示格式化 ───────────────────────────────────────────────────────────────

function fmtTime(unixS: number | null): string {
  if (unixS == null) return '—';
  const d = new Date(unixS * 1000);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtSize(info: { size: number } | null): string {
  if (!info) return '—';
  return info.size >= 1024 ? `${(info.size / 1024).toFixed(1)}K` : `${info.size}B`;
}

/** 包大小（录制包目录总字节）：到 G 封顶；无录制/老服务端无此键 → —。 */
function fmtBytes(n: number | null | undefined): string {
  if (n == null) return '—';
  if (n >= 1 << 30) return `${(n / (1 << 30)).toFixed(2)}G`;
  if (n >= 1 << 20) return `${(n / (1 << 20)).toFixed(1)}M`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)}K`;
  return `${n}B`;
}

/** 判定结论中文化；null = 这次 run 没产出终态判定（比如被人工终止前 VLM
 *  判定一直失败），显示「未判定」而不是一个含糊的横杠。 */
function fmtVerdict(verdict: string | null | undefined): string {
  if (verdict === 'complete') return tr('完成');
  if (verdict === 'error') return tr('失败');
  if (verdict === 'incomplete') return tr('未完成');
  return verdict || tr('未判定');
}

/** 视频产物标记（点一行进回看页时，这一列是唯一的先验）：有 mp4 / 未勾录制 /
 *  收尾中 / 编码失败。任务包里数据面（样本 + 标准 bag）与视频独立——12 个样本
 *  也能有包，所以不能只凭「有包」推断「能看视频」。 */
function videoBadge(task: TaskEntry): { text: string; cls: string; title: string } {
  const rec = task.recording;
  if (!rec) return { text: '—', cls: 'muted', title: tr('该任务没有录制包（早于回放包版本）') };
  const ready = rec.videos.filter((cam) => cam !== 'error');
  if (ready.length) {
    return {
      text: tr('✓ {0} 路', { '0': ready.length }),
      cls: 'ok',
      title: tr('已出片：{0}', { '0': ready.join(' / ') }),
    };
  }
  if (rec.videos.includes('error')) {
    // 源帧还在盘上（video_retryable）= 可以就地再编一次：最常见原因是当时
    // 的镜像没带 opencv，换环境之后补编就能出片。
    if (rec.video_retryable) {
      return {
        text: tr('编码失败·可补编'),
        cls: 'err',
        title: tr('视频编码失败，但源帧还在包里——点这里重新补编（不重导 bag）'),
      };
    }
    return { text: tr('编码失败'), cls: 'err', title: tr('视频编码失败——进回看页看 manifest.errors；样本与标准 bag 仍在包里') };
  }
  if (!rec.record_video) return { text: tr('未录制'), cls: 'muted', title: tr('本 run 未勾选「录制视频」（数据面照常有）') };
  if (rec.status === 'recording' || rec.status === 'finalizing') {
    return { text: tr('编码中'), cls: 'pending', title: tr('任务已结束，视频正在编码打包——就绪后自动刷新') };
  }
  return { text: tr('无帧'), cls: 'muted', title: tr('录制包内没有可用帧样本') };
}

/** 补编中／刚补编完的行：按 task_id 记，避免同一时刻重复触发。 */
const videoEncoding = ref<Set<string>>(new Set());
const videoEncodeNote = ref<string>('');

/** 视频补编（编码失败但源帧还在）：同步跑一次编码子进程，成功后就地刷新
 *  当前页，失败把服务端给的原因原样说出来（常见：还是没装 opencv）。 */
async function reencodeVideo(task: TaskEntry): Promise<void> {
  const id = task.task_id;
  if (videoEncoding.value.has(id)) return;
  videoEncoding.value = new Set(videoEncoding.value).add(id);
  videoEncodeNote.value = '';
  try {
    const res = await props.client.recordingVideoEncode(id);
    if (!res?.ok) {
      videoEncodeNote.value = tr('{0} 补编失败：{1}', { '0': id, '1': res?.detail || tr('服务端未给出原因') });
    } else if (!['started', 'encoding'].includes(String(res.state || ''))) {
      // 服务端没有真正起编码（例如状态已不是 pending/retryable）：把状态原样说出来，
      // 避免按钮点下去毫无反馈。
      videoEncodeNote.value = tr('{0} 补编未启动：{1}{2}', { '0': id, '1': res.state || 'unknown', '2': res.detail ? ' · ' + res.detail : '' });
    }
    await poller.tick();
  } catch (err) {
    videoEncodeNote.value = tr('{0} 补编失败：{1}', { '0': id, '1': err instanceof Error ? err.message : String(err) });
  } finally {
    const next = new Set(videoEncoding.value);
    next.delete(id);
    videoEncoding.value = next;
  }
}

function watcherLabel(task: TaskEntry): string {
  // 判定标签先看 backend：wire 上 Guard 方案的 watcher_scheme 复用 'link'
  // （Scheme 注册表的兼容位），只看 scheme 会把所有 Guard 任务标成 Link。
  // human 方案 backend 记录为 kimi（真实事实在 watcher_type），所以 kimi 才落到 scheme。
  const backend = task.watcher_backend;
  if (backend === 'guard_v4') return 'Guard V4';
  if (backend && backend !== 'kimi') return backend;
  const scheme = task.watcher_scheme ?? (task.watcher_type === 'vlm' ? 'link' : task.watcher_type);
  if (scheme === 'link') return 'Link';
  if (scheme === 'human') return tr('人工');
  if (scheme === 'rules') return tr('规则');
  return scheme || '—';
}

function groupSchemes(group: GroupRow): string[] {
  return [...new Set(group.tasks.map(watcherLabel).filter((label) => label !== '—'))];
}

/** §4.2 指令清单：多步序列在指令列前标 [N 步]，tooltip 保留完整序列；
 *  长度截断交给 CSS text-overflow: ellipsis（视觉省略号），这里不动字符串。 */
function fmtInstr(task: TaskEntry): string {
  const n = task.instructions?.length ?? 0;
  const body = (task.instruction ?? '').trim() || '—';
  return n > 1 ? tr('[{0} 步] {1}', { '0': n, '1': body }) : body;
}
function instrTitle(task: TaskEntry): string {
  return (task.instructions && task.instructions.length > 1)
    ? task.instructions.map((s, i) => `${i + 1}. ${s}`).join('\n')
    : (task.instruction ?? task.task ?? '');
}

const empty = computed(() => rows.value.length === 0);

// Running work is intentionally excluded from selection.  The server also
// guards this invariant, but keeping the checkbox disabled makes the destructive
// action impossible to aim at the live robot by accident.
// 全选只覆盖当前页看得见的行：本页顶层行内的全部可选任务 id（组行按成员
// 展开计数——与组行复选框"选整组"的语义一致，收起状态同样成立）。
const pageTaskIds = computed<string[]>(() => {
  const ids: string[] = [];
  for (const row of pagedRows.value) {
    const members = row.kind === 'group' ? row.tasks : [row.task];
    for (const task of members) if (!task.active) ids.push(task.task_id);
  }
  return ids;
});
const pageSelectedCount = computed(() =>
  pageTaskIds.value.reduce((count, id) => count + (selectedIds.value.has(id) ? 1 : 0), 0));
// 选择跨页保留：已选数是勾选集合本身的大小，与"当前加载范围"脱钩——
// 每一张勾都是用户在某一页亲眼打上的。
const selectedCount = computed(() => selectedIds.value.size);
const allSelected = computed(() =>
  pageTaskIds.value.length > 0 && pageSelectedCount.value === pageTaskIds.value.length);
const pagePartiallySelected = computed(() =>
  pageSelectedCount.value > 0 && !allSelected.value);

function setSelected(taskId: string, checked: boolean): void {
  const next = new Set(selectedIds.value);
  if (checked) next.add(taskId);
  else next.delete(taskId);
  selectedIds.value = next;
}

function onTaskCheck(taskId: string, ev: Event): void {
  setSelected(taskId, (ev.target as HTMLInputElement).checked);
}

function toggleAll(ev: Event): void {
  const checked = (ev.target as HTMLInputElement).checked;
  // 只增删当前页的 id；别的页已勾选的不动，翻页回来选择仍在。
  const next = new Set(selectedIds.value);
  for (const id of pageTaskIds.value) {
    if (checked) next.add(id);
    else next.delete(id);
  }
  selectedIds.value = next;
}

function groupFullySelected(group: GroupRow): boolean {
  const finished = group.tasks.filter((task) => !task.active);
  return finished.length > 0 && finished.every((task) => selectedIds.value.has(task.task_id));
}

function groupPartiallySelected(group: GroupRow): boolean {
  const finished = group.tasks.filter((task) => !task.active);
  const count = finished.filter((task) => selectedIds.value.has(task.task_id)).length;
  return count > 0 && count < finished.length;
}

function toggleGroupSelection(group: GroupRow, ev: Event): void {
  const checked = (ev.target as HTMLInputElement).checked;
  const next = new Set(selectedIds.value);
  for (const task of group.tasks.filter((item) => !item.active)) {
    if (checked) next.add(task.task_id);
    else next.delete(task.task_id);
  }
  selectedIds.value = next;
}

async function deleteSelected(): Promise<void> {
  // 勾选集合即删除集合（跨页勾选是他页亲眼打上的勾）；运行中任务复选框禁选，
  // 且服务端权威拒删活跃任务（进 skipped），双护栏不依赖本机状态。
  const ids = [...selectedIds.value];
  if (!ids.length || deleting.value) return;
  const noun = ids.length === 1 ? tr('这条历史记录') : tr('{0} 条历史记录', { '0': ids.length });
  if (!window.confirm(tr('确定删除{0}？\n日志、录像和回放包都会被永久删除。', { '0': noun }))) return;
  deleting.value = true;
  try {
    const result = await props.client.deleteTasks(ids);
    const deleted = new Set(result.deleted);
    const next = new Set(selectedIds.value);
    for (const id of deleted) next.delete(id);
    selectedIds.value = next;
    if (result.skipped.length) {
      const skipped = result.skipped.map((item) => `${item.task_id}：${item.reason}`).join('\n');
      window.alert(tr('已删除 {0} 条。以下记录未删除：\n{1}', { '0': result.deleted.length, '1': skipped }));
    }
    await poller.tick();
  } catch (err) {
    window.alert(tr('删除失败：{0}', { '0': err instanceof Error ? err.message : String(err) }));
  } finally {
    deleting.value = false;
  }
}
</script>

<template>
  <section class="management-page history">
    <WorkspaceSidebar storage-key="history" icon-rail :collapsible="!replaying" :title="tr('任务历史')" class="history-sidebar" :class="{ 'filters-expanded': mobileFilters, 'history-review': replaying }">
      <template #actions>
        <button v-if="replaying" ref="replayBackMobile" type="button" class="history-back-mobile" @click="emit('back')">{{ tr('⟨ 返回') }}</button>
        <button v-else type="button" class="history-filter-toggle"
          :aria-controls="filterId" :aria-expanded="mobileFilters" @click="mobileFilters = !mobileFilters">{{ tr('筛选任务') }}</button>
      </template>
      <button v-if="replaying" ref="replayBack" type="button" class="workspace-sidebar-item history-back" @click="emit('back')"><span aria-hidden="true">‹</span>{{ tr('任务列表') }}</button>
      <template v-else>
        <div :id="filterId" class="history-filters">
          <label class="filter-group" :class="{ 'filter-active': filterUpload }" :title="tr('传输')">
            <svg class="history-rail-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 16V3m-5 5 5-5 5 5M4 14v6h16v-6" /></svg>
            <span class="filter-label">{{ tr('传输') }}</span>
            <select v-model="filterUpload" :aria-label="tr('传输')"><option v-for="opt in uploadFilterOptions" :key="opt.value" :value="opt.value">{{ tr(opt.label) }}</option></select>
          </label>
          <label class="filter-group" :class="{ 'filter-active': filterWatcher }" :title="tr('判定')">
            <svg class="history-rail-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 3h14v18H5zM8 12l3 3 5-6" /></svg>
            <span class="filter-label">{{ tr('判定') }}</span>
            <select v-model="filterWatcher" :aria-label="tr('判定')"><option v-for="opt in watcherFilterOptions" :key="opt.value" :value="opt.value">{{ tr(opt.label) }}</option></select>
          </label>
          <label class="filter-group" :class="{ 'filter-active': filterCard }" :title="tr('卡片')">
            <svg class="history-rail-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v14H4zM8 9h8M8 13h5" /></svg>
            <span class="filter-label">{{ tr('卡片') }}</span>
            <select v-model="filterCard" :aria-label="tr('卡片')">
              <option value="">{{ tr('全部') }}</option>
              <option value="none">{{ tr('无卡片') }}</option>
              <option v-for="card in cardOptions" :key="card.card_id" :value="card.card_id">
                {{ card.title }}（{{ card.card_id.slice(0, 9) }}…）
              </option>
            </select>
          </label>
          <template v-if="hasFilters">
            <button type="button" class="filter-chip select-all-btn" :disabled="selectingAll || searchDraft.trim() !== search"
              :aria-label="tr('全选筛选结果')" :title="tr('全选筛选结果')" @click="selectAllFiltered">
              <svg class="history-rail-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 4h12v12h-3M4 8h12v12H4zM7 14l2 2 4-4" /></svg>
              <span>{{ selectingAll ? tr('选择中…') : tr('全选筛选结果') }}</span>
            </button>
            <button type="button" class="filter-chip" :aria-label="tr('清除筛选')" :title="tr('清除筛选')" @click="clearFilters">
              <svg class="history-rail-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16l-6 7v6l-4 2v-8zM5 19 20 4" /></svg>
              <span>{{ tr('清除筛选') }}</span>
            </button>
            <span class="hint">{{ tr('命中') }} {{ totalRowCount }} {{ tr('行') }}</span>
          </template>
        </div>
        <div class="history-queue workspace-sidebar-icon-nav">
          <button type="button" class="workspace-sidebar-item" :aria-expanded="uploadPanelOpen"
            :aria-label="tr('上传队列')" :title="uploadLiveLabel || tr('上传队列')" @click="toggleUploadPanel">
            <svg class="history-rail-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v14H4zM4 14h4l2 2h4l2-2h4M12 12V7m-2 2 2-2 2 2" /></svg>
            <span class="workspace-sidebar-item-label">{{ tr('上传队列') }}</span>
          </button>
          <p v-if="uploadLiveLabel" class="queue-status">{{ uploadLiveLabel }}</p>
        </div>
      </template>
    </WorkspaceSidebar>

    <div v-if="replaying" class="history-replay">
      <slot name="replay" />
    </div>
    <div v-show="!replaying" class="management-main history-main">
    <div class="stream-head">
      <div class="history-search-row">
        <h3>{{ tr('任务列表') }}</h3>
        <input v-model="searchDraft" class="history-search" type="search" maxlength="160"
          :aria-label="tr('搜索任务历史')" :placeholder="tr('搜索任务 ID、指令或任务组')"
          @keydown.enter.prevent="applySearch" />
      </div>
      <span v-if="poller.lastError.value" class="err-badge"
            :title="tr('列表读取失败：{0}', { '0': poller.lastError.value })">{{ tr('读取失败，重试中') }}</span>
      <div class="history-actions">
        <span v-if="selectedCount" class="selection-count">{{ tr('已选') }} {{ selectedCount }} {{ tr('条') }}</span>
        <button v-if="uploadActivity" class="pause-btn" :class="{ paused: uploadPaused }" :title="uploadPaused ? tr('恢复上传队列（带账本的项自动续传）') : tr('暂停所有上传（在传项到分片边界停下，保留续传账本）')" @click="toggleUploadPause">
          {{ uploadPaused ? tr('恢复上传') : tr('暂停上传') }}
        </button>
        <button v-if="selectedCount" class="upload-btn" :disabled="uploadingBatch || uploadPaused" @click="uploadSelected">
          {{ uploadingBatch ? tr('入队中…') : tr('上传所选') }}
        </button>
        <button v-if="selectedCount" class="delete-btn" :disabled="deleting" @click="deleteSelected">
          {{ deleting ? tr('删除中…') : tr('删除所选') }}
        </button>
      </div>
    </div>

    <!-- 上传队列下拉面板（用户 2026-09-18 要：不进整页历史就能看队列、取消/
         暂停）。在传/排队/取消/失败项全列（done 折叠成计数）；逐项取消/续传/
         重试；底部 = 全局暂停/恢复 + 催传。打开期间 1.2s 快轮询。 -->
    <div v-if="uploadPanelOpen" class="upload-panel">
      <div class="upload-panel-head">
        <strong>{{ tr('上传队列') }}</strong>
        <span class="muted">
          {{ tr('在传') }} {{ uploadPanelItems.filter((it) => it.state === 'uploading').length }} {{ tr('· 排队') }} {{ uploadPanelItems.filter((it) => it.state === 'pending' && !it.held).length }} {{ tr('· 已暂停') }} {{ uploadPanelItems.filter((it) => it.held).length }} {{ tr('· 失败') }} {{ uploadPanelItems.filter((it) => it.state === 'failed').length }} {{ tr('· 已完成') }} {{ uploadPanelDoneCount }}
        </span>
        <button class="ctl" :title="tr('收起面板')" @click="toggleUploadPanel">{{ tr('收起') }}</button>
      </div>
      <div v-if="!uploadPanelItems.length" class="upload-panel-empty">
        {{ tr('队列空闲（没有在传/排队/失败项）——历史行内「上传」按钮可入队，或勾选后「上传所选」批量入队。') }}
      </div>
      <div v-else class="upload-panel-list">
        <div v-for="it in uploadPanelItems" :key="it.id" class="upload-panel-item" :class="`st-${it.state}${it.held ? ' held' : ''}`">
          <span class="st-chip">{{ panelStateLabel(it) }}</span>
          <code class="st-id">{{ it.task_id ?? it.bag_name }}</code>
          <span v-if="it.size_bytes" class="muted">{{ (it.size_bytes / 1048576).toFixed(0) }}MB</span>
          <div class="st-track" :title="it.last_error || ''">
            <div class="st-bar" :style="{ width: `${uploadPctOf(it)}%` }" />
          </div>
          <span class="st-pct">{{ uploadPctOf(it) }}%</span>
          <span v-if="it.state === 'uploading' && it.task_id === activeUploadItem?.task_id && uploadRateLabel" class="st-rate">{{ uploadRateLabel }}MB/s</span>
          <button class="ctl st-btn" :class="`is-${panelItemBtn(it.task_id ?? '').cls}`"
                  :disabled="panelItemBtn(it.task_id ?? '').disabled"
                  :title="panelItemBtnTitle(it)"
                  @click="panelItemAction(it.task_id ?? '')">{{ panelItemBtn(it.task_id ?? '').label }}</button>
          <!-- 彻底取消（从队列删除，连同进度/账本）：与主按钮（暂停/续传）并存。 -->
          <button class="ctl st-btn is-red" :title="tr('取消上传任务：从队列移除，不再上传（想再传点行内「上传」重来）')"
                  @click="panelItemDiscard(it.task_id ?? '')">{{ tr('取消任务') }}</button>
          <!-- 失败原因内联显示（用户 2026-09-18：失败不能只在 hover 里藏原因）：
               失败/已暂停都整行展开显示 last_error；重试/续传前一眼看见为什么。 -->
          <span v-if="it.state === 'failed' && it.last_error" class="st-err" :title="it.last_error">{{ tr('失败原因：') }}{{ it.last_error }}</span>
          <span v-else-if="it.held && it.last_error" class="st-err muted" :title="it.last_error">{{ it.last_error }}</span>
        </div>
      </div>
      <div class="upload-panel-foot">
        <button class="ctl" :class="{ paused: uploadPaused }" @click="toggleUploadPause">
          {{ uploadPaused ? tr('恢复上传队列') : tr('暂停整个上传队列') }}
        </button>
        <button class="ctl" @click="drainUploadQueue">{{ tr('催一轮上传') }}</button>
        <span class="muted">{{ tr('暂停 = 保留进度可继续；取消任务 = 从队列移除不再传；暂停整个队列 = 全局闸（恢复全部回来）') }}</span>
      </div>
    </div>

    <div v-if="empty" class="placeholder">{{ hasFilters ? tr('没有符合筛选条件的任务；可调整或清除筛选。') : tr('还没有任何任务日志。') }}</div>

    <div v-else ref="tableWrap" class="table-wrap">
      <table>
        <thead>
          <tr>
            <th class="select-col">
              <input
                type="checkbox"
                :aria-label="tr('全选本页历史记录')"
                :disabled="!pageTaskIds.length"
                :checked="allSelected"
                :indeterminate="pagePartiallySelected"
                @change="toggleAll"
              />
            </th>
            <th class="sortable" :class="{ active: sortKey === 'task_id' }" @click="toggleSort('task_id')">task_id <span class="sort-ind">{{ sortIndicator('task_id') }}</span></th>
            <th>Watcher</th>
            <th>{{ tr('指令') }}</th>
            <th>{{ tr('来源') }}</th>
            <th>{{ tr('状态') }}</th>
            <th class="sortable" :class="{ active: sortKey === 'verdict' }" @click="toggleSort('verdict')">{{ tr('判定') }} <span class="sort-ind">{{ sortIndicator('verdict') }}</span></th>
            <!-- 显示名动作日志；下载量本身仍是 wire 名 vla（vla.log）。 -->
            <th class="sortable" :class="{ active: sortKey === 'vla' }" @click="toggleSort('vla')">{{ tr('动作日志') }} <span class="sort-ind">{{ sortIndicator('vla') }}</span></th>
            <th class="sortable" :class="{ active: sortKey === 'watch' }" @click="toggleSort('watch')">{{ tr('watcher 日志') }} <span class="sort-ind">{{ sortIndicator('watch') }}</span></th>
            <!-- 录制包目录总字节（含 zip），看每段数据占了多少存储。 -->
            <th class="sortable" :class="{ active: sortKey === 'package' }" @click="toggleSort('package')">{{ tr('包大小') }} <span class="sort-ind">{{ sortIndicator('package') }}</span></th>
            <!-- 视频产物：进回看页之前先知道有没有片子可看（数据面 ≠ 视频面）。 -->
            <th>{{ tr('视频') }}</th>
            <th class="sortable" :class="{ active: sortKey === 'updated' }" @click="toggleSort('updated')">{{ tr('更新时间') }} <span class="sort-ind">{{ sortIndicator('updated') }}</span></th>
          </tr>
        </thead>
        <tbody>
          <template v-for="row in pagedRows" :key="row.kind === 'group' ? row.id : row.task.task_id">
            <!-- 长程任务组行 -->
            <tr v-if="row.kind === 'group'" class="group-row" @click="toggleGroup(row)">
              <td :colspan="visibleColumns">
                <input
                  type="checkbox"
                  class="row-check"
                  :aria-label="tr('选择任务组 {0}', { '0': row.name })"
                  :disabled="!row.tasks.some((task) => !task.active)"
                  :checked="groupFullySelected(row)"
                  :indeterminate="groupPartiallySelected(row)"
                  @click.stop
                  @change.stop="toggleGroupSelection(row, $event)"
                />
                <button type="button" class="group-toggle" :aria-expanded="isExpanded(row)" @click.stop="toggleGroup(row)">
                  <span class="twisty" aria-hidden="true">{{ isExpanded(row) ? '▼' : '▶' }}</span>
                  <strong class="group-name">{{ row.name }}</strong>
                </button>
                <span v-if="row.closed" class="chip">{{ tr('已结束') }}</span>
                <span v-else class="chip group-open">{{ tr('未结束') }}</span>
                <span class="muted">{{ row.tasks.length === 1 ? tr('1 段') : tr('{0} 段', { 0: row.tasks.length }) }}</span>
                <span v-for="scheme in groupSchemes(row)" :key="scheme" class="chip scheme">{{ scheme }}</span>
                <span class="muted">{{ tr('起') }} {{ fmtTime(row.createdAt) }}</span>
                <template v-for="s in [groupVerdicts(row)]" :key="row.id">
                  <span v-if="s.running" class="chip active">{{ tr('运行中 ×') }}{{ s.running }}</span>
                  <span v-if="s.ok" class="chip ok">✓ {{ s.ok }}</span>
                  <span v-if="s.err" class="chip err">✗ {{ s.err }}</span>
                </template>
                <span class="group-actions">
                  <button class="link-btn" @click.stop="replayGroup(row)">{{ tr('接续回放') }}</button>
                  <button
                    v-if="!row.closed"
                    class="link-btn warn"
                    :disabled="closingGroupId === row.id"
                    @click.stop="closeGroup(row)"
                  >{{ closingGroupId === row.id ? tr('结束中…') : tr('结束长程任务') }}</button>
                </span>
              </td>
            </tr>
            <!-- 组成员行（时间正序，缩进） -->
            <template v-if="row.kind === 'group' && isExpanded(row)">
              <tr
                v-for="(t, i) in row.tasks"
                :key="t.task_id"
                class="member-row"
                :class="{ pinned: t.task_id === currentTaskId }"
                @click="replayTask(t)"
              >
                <td class="select-col">
                  <input
                    type="checkbox"
                    class="row-check"
                    :aria-label="tr('选择任务 {0}', { '0': t.task_id })"
                    :disabled="t.active"
                    :checked="selectedIds.has(t.task_id)"
                    @click.stop
                    @change.stop="onTaskCheck(t.task_id, $event)"
                  />
                </td>
                <td>
                  <div class="id-cell">
                    <span class="member-mark">└ {{ i + 1 }}</span>
                    <button v-if="t.recording" class="row-upload-btn" :class="`is-${uploadBtnState(t.task_id).cls}`" :disabled="uploadBtnState(t.task_id).disabled" :title="tr('上传本包（标准 bag → 云端）· {0}', { '0': uploadBtnState(t.task_id).label })" @click.stop="rowUploadAction(t.task_id)">{{ uploadBtnState(t.task_id).label }}</button>
                    <span v-if="uploadWrap(t.task_id)" class="up-wrap" :class="`up-${uploadWrap(t.task_id)!.cls}`" :title="uploadWrap(t.task_id)!.title">
                      <span class="up-fill" :style="{ width: `${uploadWrap(t.task_id)!.pct}%` }" />
                      <code>{{ t.task_id }}</code>
                    </span>
                    <code v-else>{{ t.task_id }}</code>
                    <button class="row-action-log" :aria-label="tr('查看 {0} 的动作日志', { '0': t.task_id })" @click.stop="emit('action-log', t.task_id)">{{ tr('日志') }}</button>
                  </div>
                </td>
                <td><span class="chip scheme">{{ watcherLabel(t) }}</span></td>
                <td class="instr" :title="instrTitle(t)">
                  <button type="button" class="task-replay-link" :aria-label="tr('回看 {0}', { 0: t.task_id })" @click.stop="replayTask(t)">
                    <span class="instr-text">{{ fmtInstr(t) }}</span><span class="replay-mark" aria-hidden="true">{{ tr('回看') }}</span>
                  </button>
                </td>
                <td class="muted">{{ t.source ?? '—' }}</td>
                <td>
                  <span v-if="t.active" class="chip active">{{ tr('运行中') }}</span>
                  <span v-else class="chip">{{ tr('已结束') }}</span>
                </td>
                <td>
                  <span v-if="t.verdict" class="chip" :class="t.verdict === 'complete' ? 'ok' : 'err'">{{ fmtVerdict(t.verdict) }}</span>
                  <span v-else class="muted">{{ tr('未判定') }}</span>
                </td>
                <td class="num">{{ fmtSize(t.vla) }}</td>
                <td class="num">{{ fmtSize(t.watch) }}</td>
                <td class="num">{{ fmtBytes(t.recording?.package_bytes) }}</td>
                <td class="num">
                  <button
                    v-if="t.recording?.video_retryable"
                    class="chip video-badge err retry"
                    :class="{ busy: videoEncoding.has(t.task_id) }"
                    :disabled="videoEncoding.has(t.task_id)"
                    :title="videoBadge(t).title"
                    @click.stop="reencodeVideo(t)"
                  >{{ videoEncoding.has(t.task_id) ? tr('补编中…') : videoBadge(t).text }}</button>
                  <span v-else class="chip video-badge" :class="videoBadge(t).cls" :title="videoBadge(t).title">{{ videoBadge(t).text }}</span>
                </td>
                <td class="num">{{ fmtTime(t.updated_at) }}</td>
              </tr>
            </template>
            <!-- 零散任务行（原平铺行为） -->
            <tr
              v-else-if="row.kind === 'task'"
              :class="{ pinned: row.task.task_id === currentTaskId }"
              @click="replayTask(row.task)"
            >
              <td class="select-col">
                <input
                  type="checkbox"
                  class="row-check"
                  :aria-label="tr('选择任务 {0}', { '0': row.task.task_id })"
                  :disabled="row.task.active"
                  :checked="selectedIds.has(row.task.task_id)"
                  @click.stop
                  @change.stop="onTaskCheck(row.task.task_id, $event)"
                />
              </td>
              <td>
                <div class="id-cell">
                  <button v-if="row.task.recording" class="row-upload-btn" :class="`is-${uploadBtnState(row.task.task_id).cls}`" :disabled="uploadBtnState(row.task.task_id).disabled" :title="tr('上传本包（标准 bag → 云端）· {0}', { '0': uploadBtnState(row.task.task_id).label })" @click.stop="rowUploadAction(row.task.task_id)">{{ uploadBtnState(row.task.task_id).label }}</button>
                  <span v-if="uploadWrap(row.task.task_id)" class="up-wrap" :class="`up-${uploadWrap(row.task.task_id)!.cls}`" :title="uploadWrap(row.task.task_id)!.title">
                    <span class="up-fill" :style="{ width: `${uploadWrap(row.task.task_id)!.pct}%` }" />
                    <code>{{ row.task.task_id }}</code>
                  </span>
                  <code v-else>{{ row.task.task_id }}</code>
                    <button class="row-action-log" :aria-label="tr('查看 {0} 的动作日志', { '0': row.task.task_id })" @click.stop="emit('action-log', row.task.task_id)">{{ tr('日志') }}</button>
                </div>
              </td>
              <td><span class="chip scheme">{{ watcherLabel(row.task) }}</span></td>
              <td class="instr" :title="instrTitle(row.task)">
                <button type="button" class="task-replay-link" :aria-label="tr('回看 {0}', { 0: row.task.task_id })" @click.stop="replayTask(row.task)">
                  <span class="instr-text">{{ fmtInstr(row.task) }}</span><span class="replay-mark" aria-hidden="true">{{ tr('回看') }}</span>
                </button>
              </td>
              <td class="muted">{{ row.task.source ?? '—' }}</td>
              <td>
                <span v-if="row.task.active" class="chip active">{{ tr('运行中') }}</span>
                <span v-else class="chip">{{ tr('已结束') }}</span>
              </td>
              <td>
                <span v-if="row.task.verdict" class="chip" :class="row.task.verdict === 'complete' ? 'ok' : 'err'">{{ fmtVerdict(row.task.verdict) }}</span>
                <span v-else class="muted">{{ tr('未判定') }}</span>
              </td>
              <td class="num">{{ fmtSize(row.task.vla) }}</td>
              <td class="num">{{ fmtSize(row.task.watch) }}</td>
              <td class="num">{{ fmtBytes(row.task.recording?.package_bytes) }}</td>
              <td class="num">
                <button
                  v-if="row.task.recording?.video_retryable"
                  class="chip video-badge err retry"
                  :class="{ busy: videoEncoding.has(row.task.task_id) }"
                  :disabled="videoEncoding.has(row.task.task_id)"
                  :title="videoBadge(row.task).title"
                  @click.stop="reencodeVideo(row.task)"
                >{{ videoEncoding.has(row.task.task_id) ? tr('补编中…') : videoBadge(row.task).text }}</button>
                <span v-else class="chip video-badge" :class="videoBadge(row.task).cls" :title="videoBadge(row.task).title">{{ videoBadge(row.task).text }}</span>
              </td>
              <td class="num">{{ fmtTime(row.task.updated_at) }}</td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>

    <!-- 补编结果（失败才说话；成功由那一行的「✓ N 路」自己交代）。 -->
    <p v-if="videoEncodeNote" class="video-encode-note" role="alert">{{ videoEncodeNote }}</p>

    <div v-if="!empty" class="pager">
      <label class="pager-size">
        {{ tr('每页') }}
        <select v-model.number="pageSize" class="pager-select" :aria-label="tr('每页条数')">
          <option v-for="n in PAGE_SIZE_OPTIONS" :key="n" :value="n">{{ n }}</option>
        </select>
        {{ tr('条') }}
      </label>
      <button class="pager-btn" :disabled="page <= 1" @click="goToPage(page - 1)">{{ tr('‹ 上一页') }}</button>
      <span class="pager-info">
        {{ tr('第 {0} / {1} 页 · 共 {2} 行', { 0: page, 1: pageCount, 2: totalRowCount }) }}<template v-if="historyTotal !== null && historyTotal !== totalRowCount">{{ tr('（拍平') }} {{ historyTotal }} {{ tr('条任务；组行算 1 行）') }}</template>
        <template v-if="serverRows === null && historyTotal !== null && historyTotal > tasks.length">
          {{ tr('（老服务端仅回最新') }} {{ tasks.length }} {{ tr('条，升级镜像后可翻页加载更早历史）') }}
        </template>
      </span>
      <button class="pager-btn" :disabled="page >= pageCount" @click="goToPage(page + 1)">{{ tr('下一页 ›') }}</button>
    </div>
    </div>
  </section>
</template>

<style scoped>
.row-action-log {
  margin-left: 6px;
  padding: 2px 5px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-xs);
  color: var(--xr-action);
  background: var(--xr-surface);
  font-size: var(--xr-fs-micro);
  cursor: pointer;
}
.row-action-log:hover { border-color: var(--xr-action); }

.history-main, .history-replay { display: flex; flex-direction: column; min-height: 0; min-width: 0; }
.history-main { gap: 12px; }
.history-main > :not(.table-wrap) { flex-shrink: 0; }
.history-replay { padding: 12px; }
.history-replay :deep(.replay) { flex: 1; min-height: 0; }
.history-filter-toggle, .history-back-mobile { display: none; }
.stream-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.history-search-row {
  display: grid;
  flex: 0 0 100%;
  grid-template-columns: max-content minmax(0, 265px);
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.history-search {
  box-sizing: border-box;
  width: 100%;
  min-width: 0;
  padding: 6px 9px;
  min-height: 32px;
  font: inherit;
  font-size: 12px;
}
.history-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  flex-basis: 100%; justify-content: flex-end;
}
.history-actions:empty { display: none; }
.selection-count {
  color: var(--xr-text-soft);
  font-size: var(--xr-fs-caption);
  white-space: nowrap;
}
.history-filters { display: grid; gap: 10px; padding: 0 4px; }
.filter-group { display: grid; gap: 4px; min-width: 0; }
.filter-label { color: var(--xr-text-soft); font-size: var(--xr-fs-caption); }
.filter-chip {
  border: 1px solid var(--xr-line);
  border-radius: 6px;
  padding: 7px 10px;
  background: var(--xr-surface);
  color: var(--xr-info);
  font-size: var(--xr-fs-caption);
  cursor: pointer;
}
.filter-chip:hover {
  border-color: var(--xr-info-line);
}
.filter-chip.on {
  background: var(--xr-surface-soft);
  border-color: var(--xr-info-line);
  color: var(--xr-action-strong);
}
.history-filters select {
  font-size: 12px; min-height: 32px; min-width: 0; width: 100%; box-sizing: border-box;
  padding: 5px 8px; border: 1px solid var(--xr-line-control);
}
.history-rail-icon {
  display: none; width: 17px; height: 17px; flex: none;
  fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; pointer-events: none;
}
.history-queue .history-rail-icon { display: block; }
@media (min-width: 701px) {
  .history-sidebar.workspace-sidebar-collapsed .history-filters {
    display: grid; grid-template-columns: 1fr; justify-items: center; gap: 4px; padding: 0;
  }
  .history-sidebar.workspace-sidebar-collapsed :is(.filter-group, .filter-chip) {
    position: relative; display: grid; place-items: center; width: 32px; height: 32px;
    padding: 0; margin: 0; border: 0; border-radius: 7px; background: transparent; color: var(--xr-text);
  }
  .history-sidebar.workspace-sidebar-collapsed :is(.filter-group, .filter-chip):is(:hover, :focus-within) {
    background: var(--xr-hover-bg);
  }
  .history-sidebar.workspace-sidebar-collapsed .filter-group.filter-active {
    color: var(--xr-selected-text); background: var(--xr-selected-bg);
  }
  .history-sidebar.workspace-sidebar-collapsed .filter-chip:disabled { opacity: .45; cursor: not-allowed; }
  .history-sidebar.workspace-sidebar-collapsed .history-rail-icon { display: block; }
  .history-sidebar.workspace-sidebar-collapsed :is(.filter-label, .filter-chip > span, .history-filters > .hint, .queue-status) {
    display: none;
  }
  .history-sidebar.workspace-sidebar-collapsed .filter-group select {
    position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0; cursor: pointer;
  }
  .history-sidebar.workspace-sidebar-collapsed .filter-group:focus-within { outline: 2px solid var(--xr-action); }
  .history-sidebar.workspace-sidebar-collapsed .history-queue { margin: 6px 5px 0; padding: 6px 0 0; }
}
.history-queue { margin-top: 14px; padding: 8px 4px 0; border-top: 1px solid var(--xr-sidebar-divider); }
.queue-status { margin: 3px 8px; overflow-wrap: anywhere; font-size: var(--xr-fs-caption); color: var(--xr-text-soft); }
.upload-panel .ctl {
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-xs);
  background: var(--xr-surface);
  color: var(--xr-info);
  font-size: var(--xr-fs-caption);
  padding: 2px 10px;
  cursor: pointer;
}
.upload-panel .ctl:hover { border-color: var(--xr-info-line); }
.upload-panel .ctl:disabled {
  color: var(--xr-text-3);
  cursor: not-allowed;
}
.upload-panel {
  border: 1px solid var(--xr-line);
  border-radius: 8px;
  background: var(--xr-surface);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.upload-panel-head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.upload-panel-head strong { font-size: var(--xr-fs-body); }
.upload-panel-head .muted { font-size: var(--xr-fs-caption); }
.upload-panel-head .ctl { margin-left: auto; }
.upload-panel-empty {
  color: var(--xr-text-soft);
  font-size: var(--xr-fs-caption);
  padding: 6px 2px;
}
.upload-panel-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 260px;
  overflow-y: auto;
}
.upload-panel-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: var(--xr-fs-caption);
  padding: 3px 6px;
  border-radius: var(--xr-radius-xs);
}
.upload-panel-item.st-uploading { background: var(--xr-warn-surface); }
.upload-panel-item.st-failed { background: var(--xr-surface-soft); }
.upload-panel-item.held { background: var(--xr-surface-soft); }
.st-err {
  flex-basis: 100%;
  color: var(--xr-danger);
  font-size: var(--xr-fs-caption);
  line-height: 1.4;
  word-break: break-all;
}
.st-err.muted { color: var(--xr-text-soft); }
.st-chip {
  flex: none;
  width: 52px;
  color: var(--xr-text-soft);
}
.st-uploading .st-chip { color: var(--xr-warn); }
.st-failed .st-chip { color: var(--xr-danger); }
.held .st-chip { color: var(--xr-text-soft); }
.st-id {
  flex: none;
  max-width: 210px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.st-track {
  flex: 1 1 auto;
  min-width: 80px;
  height: 8px;
  border-radius: 4px;
  background: var(--xr-surface-2);
  overflow: hidden;
}
.st-bar {
  height: 100%;
  background: #7aa2f7;
  transition: width 0.4s ease;
}
.st-uploading .st-bar { background: #f3b53f; }
.st-failed .st-bar { background: #d9776f; }
.st-pct { flex: none; width: 34px; text-align: right; color: var(--xr-text-soft); }
.st-rate { flex: none; color: var(--xr-warn); white-space: nowrap; }
.st-btn { flex: none; }
.st-btn.is-orange { border-color: var(--xr-warn-line); color: var(--xr-warn); background: var(--xr-warn-surface); }
.st-btn.is-blue { border-color: var(--xr-info-line); color: var(--xr-action-strong); background: var(--xr-surface-soft); }
.st-btn.is-green { border-color: var(--xr-ok-line); color: var(--xr-ok-strong); background: var(--xr-surface-soft); }
.st-btn.is-red { border-color: var(--xr-danger-line); color: var(--xr-danger); background: var(--xr-surface-soft); }
.upload-panel-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.upload-panel-foot .ctl.paused {
  border-color: var(--xr-warn-line);
  background: var(--xr-warn-surface);
}
.upload-panel-foot .muted { font-size: var(--xr-fs-caption); }
.select-all-btn {
  border-color: var(--xr-info-line);
  background: var(--xr-surface-soft);
  color: var(--xr-action-strong);
  font-weight: 600;
}
.delete-btn {
  border: 1px solid var(--xr-danger-line);
  border-radius: var(--xr-radius-xs);
  padding: 4px 10px;
  color: var(--xr-danger);
  background: var(--xr-control-bg);
  font-size: var(--xr-fs-caption);
  cursor: pointer;
}
.delete-btn:hover:not(:disabled) {
  background: var(--xr-danger-surface);
}
.delete-btn:disabled {
  color: var(--xr-text-3);
  border-color: var(--xr-line);
  cursor: default;
  opacity: 0.7;
}
.stream-head h3 { margin: 0; font-size: 18px; color: var(--xr-text-strong); font-weight: 600; }
.task-replay-link {
  display: flex; align-items: center; justify-content: space-between; gap: 5px; width: 100%; min-width: 0;
  padding: 0; border: 0; background: transparent; color: inherit; font: inherit; text-align: start; cursor: pointer;
}
.task-replay-link .instr-text { flex: 1; min-width: 0; }
.group-toggle { padding: 0; border: 0; background: transparent; color: inherit; font: inherit; cursor: pointer; }
.task-replay-link:hover, .replay-mark { color: var(--xr-selected-text); }
.replay-mark { flex: none; font-size: var(--xr-fs-caption); }
.hint {
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-placeholder);
}
.err-badge {
  color: var(--xr-danger-strong);
  font-size: var(--xr-fs-caption);
}
.placeholder {
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-body);
  padding: 24px 0;
  text-align: center;
}
.table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
  overscroll-behavior: contain;
  scroll-padding-top: 48px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--xr-fs-body);
}
th {
  position: sticky;
  top: 0;
  z-index: 1;
  text-align: left;
  color: var(--xr-text-placeholder);
  font-weight: 600;
  padding: 12px 10px;
  background: var(--xr-surface-2);
  border-bottom: 1px solid var(--xr-line-soft);
  white-space: nowrap;
}
.select-col {
  width: 30px;
  padding-left: 8px !important;
  padding-right: 3px !important;
  text-align: center;
}
.row-check {
  width: 14px;
  height: 14px;
  margin: 0;
  accent-color: var(--xr-action);
  cursor: pointer;
}
.row-check:disabled {
  cursor: not-allowed;
  opacity: 0.45;
}
td {
  padding: 11px 10px;
  border-bottom: 1px solid var(--xr-line-soft);
  color: var(--xr-text-soft);
  white-space: nowrap;
}
tbody tr {
  cursor: pointer;
}
tbody tr:hover td {
  background: var(--xr-surface-3);
}
tbody tr.pinned td {
  background: var(--xr-surface-soft);
}
tr:last-child td {
  border-bottom: none;
}
code {
  color: var(--xr-text);
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-caption);
}
.chip {
  font-size: var(--xr-fs-micro);
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--xr-line-strong);
  color: var(--xr-text-soft);
}
.chip.active {
  color: var(--xr-warn);
  border-color: var(--xr-warn-line);
  background: var(--xr-warn-surface);
}
.chip.ok {
  color: var(--xr-ok-strong);
  border-color: var(--xr-ok-line);
  background: var(--xr-surface-soft);
}
.chip.err {
  color: var(--xr-danger);
  border-color: var(--xr-danger-line);
  background: var(--xr-danger-surface);
}
/* 视频列：muted = 本来就没有（未录制/无帧），不用告警色；pending = 编码中，
 * 和「运行中」同一档琥珀色，因为它是「再等一会儿就好」的状态。 */
.chip.video-badge {
  white-space: nowrap;
}
.chip.video-badge.muted {
  color: var(--xr-text-soft);
  border-color: var(--xr-line);
  background: transparent;
  font-weight: 400;
}
.chip.video-badge.pending {
  color: var(--xr-warn);
  border-color: var(--xr-warn-line);
  background: var(--xr-warn-surface);
}
/* 可补编：形状是徽章、行为是按钮——保留视频列的视觉重量，但给出可点的
 * 悬停/焦点反馈（键盘可达），补编中禁用并把文案换成进度。 */
.chip.video-badge.retry {
  font: inherit;
  font-size: var(--xr-fs-micro);
  cursor: pointer;
}
.chip.video-badge.retry:hover {
  border-color: var(--xr-danger);
  background: var(--xr-danger-fill);
  color: #fff;
}
.chip.video-badge.retry:focus-visible {
  outline: 2px solid var(--xr-action);
  outline-offset: 1px;
}
.chip.video-badge.retry.busy,
.chip.video-badge.retry:disabled {
  cursor: progress;
  opacity: 0.7;
}
.video-encode-note {
  font-size: var(--xr-fs-caption);
  color: var(--xr-danger);
  padding: 6px 10px;
}
.chip.group-open {
  color: var(--xr-action-strong);
  border-color: var(--xr-info-line);
  background: var(--xr-surface-soft);
}
.chip.mode.joint {
  color: var(--xr-action-strong);
  border-color: var(--xr-info-line);
  background: var(--xr-surface-soft);
}
.chip.mode.vla {
  color: var(--xr-warn);
  border-color: var(--xr-warn-line);
  background: var(--xr-warn-surface);
}
.chip.mode.watcher {
  color: var(--xr-violet);
  border-color: var(--xr-violet-line);
  background: var(--xr-surface-soft);
}
.chip.scheme {
  color: var(--xr-accent-teal);
  border-color: var(--xr-teal-line);
  background: var(--xr-surface-soft);
}
.instr {
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-strong);
}
/* 表格 auto 布局下 table-cell 的 overflow/省略号不可靠——截断放在内部块级盒上：
 * 内容再长也顶到 max-width 后以 … 收尾，完整文本看 tooltip。 */
.instr-text {
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.muted {
  color: var(--xr-text-placeholder);
}
.num {
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-caption);
}
/* ── 长程任务组行 ── */
.group-row td {
  background: var(--xr-surface-2);
  border-bottom: 1px solid var(--xr-line);
}
.group-row:hover td {
  background: var(--xr-surface-soft) !important;
}
.twisty {
  display: inline-block;
  width: 16px;
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-micro);
}
.group-name {
  color: var(--xr-text-strong);
  margin-right: 8px;
}
.group-row .chip,
.group-row .muted {
  margin-right: 8px;
}
.group-actions {
  float: right;
}
.link-btn {
  background: none;
  border: none;
  color: var(--xr-action);
  font-size: var(--xr-fs-caption);
  cursor: pointer;
  padding: 2px 6px;
}
.link-btn:hover {
  text-decoration: underline;
}
.link-btn:disabled {
  color: var(--xr-text-3);
  cursor: default;
  text-decoration: none;
}
.link-btn.warn {
  color: var(--xr-danger);
}
.member-row td:first-child {
  padding-left: 22px;
}
.member-mark {
  color: var(--xr-text-3);
  font-size: var(--xr-fs-micro);
  margin-right: 6px;
}
/* ── 分页栏 ── */
.pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 6px 10px;
}
.pager-btn {
  border: 1px solid var(--xr-line-strong);
  border-radius: var(--xr-radius-xs);
  padding: 3px 10px;
  background: var(--xr-control-bg);
  color: var(--xr-action);
  font-size: var(--xr-fs-caption);
  cursor: pointer;
}
.pager-btn:hover:not(:disabled) {
  background: var(--xr-surface-soft);
  border-color: var(--xr-info-line);
}
.pager-btn:disabled {
  color: var(--xr-text-3);
  cursor: default;
}
.pager-info {
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-caption);
}
.pager-size {
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-caption);
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-right: auto;
}
.pager-select {
  border: 1px solid var(--xr-line-strong);
  border-radius: var(--xr-radius-xs);
  padding: 2px 4px;
  background: var(--xr-surface);
  color: var(--xr-text-strong);
  font-size: var(--xr-fs-caption);
}

/* ── 上传状态包裹 task_id：进度条铺满整列剩余宽度 + 左色条 + 背景进度填充 ──
 * 填充宽=百分比，数据 ≥500ms 一跳、transition 补间成连续动画；超长 id 省
 * 略号截断。颜色语义：绿=已上传 / 蓝=上传中（条纹滚动）/ 琥珀=排队 / 红=失败。
 * 未入队的任务不包裹（保持原样，零噪音）。 */
.id-cell { display: flex; align-items: center; gap: 4px; }
.id-cell > code { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.up-wrap {
  position: relative;
  display: block;
  flex: 1;
  min-width: 0;
  padding: 1px 6px 1px 8px;
  border-radius: 4px;
  overflow: hidden;
  border-left: 3px solid var(--xr-text-3);
  box-sizing: border-box;
}
.up-wrap code {
  position: relative;
  z-index: 1;
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.up-fill { position: absolute; left: 0; top: 0; bottom: 0; z-index: 0; transition: width 0.8s ease; }
.up-done      { border-left-color: var(--xr-ok); }
.up-done .up-fill      { background: rgba(22, 163, 74, 0.16); }
.up-uploading  { border-left-color: var(--xr-action); }
.up-uploading .up-fill  { background: repeating-linear-gradient(45deg, rgba(37, 99, 235, 0.22) 0 6px, rgba(37, 99, 235, 0.10) 6px 12px); }
.up-pending    { border-left-color: #d97706; }
.up-pending .up-fill    { background: rgba(217, 119, 6, 0.12); }
.up-failed     { border-left-color: var(--xr-danger-strong); }
.up-failed .up-fill     { background: rgba(220, 38, 38, 0.10); }

/* Row actions stay secondary; upload progress and warnings carry state colors. */
.row-upload-btn {
  flex: none;
  padding: 1px 8px;
  border: 1px solid var(--xr-line-control);
  border-radius: 4px;
  background: var(--xr-surface);
  color: var(--xr-text);
  font-size: var(--xr-fs-caption);
  line-height: 18px;
  cursor: pointer;
}
.row-upload-btn:hover:not(:disabled) { background: var(--xr-surface-3); border-color: var(--xr-muted); }
.row-upload-btn.is-green { color: var(--xr-ok-strong); }
.row-upload-btn.is-orange { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-surface-soft); }
.row-upload-btn.is-gray { color: var(--xr-muted); }
.row-upload-btn:disabled { opacity: 0.55; cursor: default; }

/* 工具栏「暂停/恢复上传」：琥珀暂停态、绿色恢复态。 */
.pause-btn {
  padding: 3px 10px;
  border: 1px solid #d97706;
  border-radius: var(--xr-radius-xs);
  background: var(--xr-control-bg);
  color: var(--xr-warn);
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.pause-btn:hover { background: var(--xr-warn-surface); }
.pause-btn.paused { border-color: var(--xr-ok); color: var(--xr-ok); }
.pause-btn.paused:hover { background: var(--xr-ok-surface); }

/* 列头排序（用户 2026-09-16）：点列头切换升降序；当前排序列高亮 + ▲▼。 */
th.sortable { cursor: pointer; user-select: none; white-space: nowrap; }
th.sortable:hover { color: var(--xr-action); }
th.sortable.active { color: var(--xr-action); }
.sort-ind { font-size: var(--xr-fs-micro); opacity: 0.6; margin-left: 2px; }
th.sortable.active .sort-ind { opacity: 1; }

/* 工具栏「上传所选」。 */
.upload-btn {
  padding: 3px 10px;
  border: 1px solid var(--xr-action);
  border-radius: var(--xr-radius-xs);
  background: var(--xr-action-fill);
  color: #fff;
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.upload-btn:disabled { opacity: 0.5; cursor: default; }
.upload-btn:hover:not(:disabled) { background: var(--xr-action-fill-hover); }

/* 任务历史表格：固定列宽 + 按内容区宽度自动收列，尽量不出横向滚动条。
   常驻：task_id / 指令 / 状态 / 判定 / 包大小；依次收起：两份日志大小 →
   来源、Watcher → 视频 → 更新时间 → 状态；更窄时压缩列宽。 */
.table-wrap { container-type: inline-size; }
.table-wrap table { table-layout: fixed; }
.table-wrap th:nth-child(1) { width: 30px; }
.table-wrap th:nth-child(2) { width: 200px; }
.table-wrap th:nth-child(3) { width: 84px; }
.table-wrap th:nth-child(4) { width: auto; }
.table-wrap th:nth-child(5) { width: 104px; }
.table-wrap th:nth-child(6) { width: 74px; }
.table-wrap th:nth-child(7) { width: 80px; }
.table-wrap th:nth-child(8) { width: 84px; }
.table-wrap th:nth-child(9) { width: 84px; }
.table-wrap th:nth-child(10) { width: 76px; }
.table-wrap th:nth-child(11) { width: 70px; }
.table-wrap th:nth-child(12) { width: 112px; }
.table-wrap th, .table-wrap td { overflow: hidden; text-overflow: ellipsis; }
.table-wrap .instr-text { max-width: 100%; }
@container (max-width: 1400px) {
  .table-wrap th:nth-child(8), .table-wrap td:nth-child(8),
  .table-wrap th:nth-child(9), .table-wrap td:nth-child(9) { display: none; }
}
@container (max-width: 1150px) {
  .table-wrap th:nth-child(5), .table-wrap td:nth-child(5),
  .table-wrap th:nth-child(3), .table-wrap td:nth-child(3) { display: none; }
}
@container (max-width: 860px) {
  .table-wrap th:nth-child(11), .table-wrap td:nth-child(11) { display: none; }
}
@container (max-width: 760px) {
  .table-wrap th:nth-child(12), .table-wrap td:nth-child(12) { display: none; }
}
@container (max-width: 640px) {
  .table-wrap th:nth-child(6), .table-wrap td:nth-child(6) { display: none; }
  .table-wrap th:nth-child(1) { width: 28px; }
  .table-wrap th:nth-child(2) { width: 160px; }
  .table-wrap th:nth-child(7) { width: 70px; }
  .table-wrap th:nth-child(10) { width: 66px; }
}
@container (max-width: 520px) {
  .table-wrap th:nth-child(2) { width: 118px; }
  .table-wrap th:nth-child(7) { width: 62px; }
  .table-wrap th:nth-child(10) { width: 58px; }
}
@container (max-width: 380px) {
  .table-wrap th:nth-child(1) { width: 26px; }
  .table-wrap th:nth-child(2) { width: 96px; }
  .table-wrap th:nth-child(7) { width: 56px; }
  .table-wrap th:nth-child(10) { width: 52px; }
}
@container (max-width: 280px) {
  .table-wrap th:nth-child(7), .table-wrap td:nth-child(7) { display: none; }
  .table-wrap th:nth-child(2) { width: 80px; }
}

.table-wrap th { box-sizing: border-box; white-space: normal; overflow-wrap: anywhere; }

@media (max-width: 700px) {
  .history-sidebar:not(.filters-expanded) :deep(.workspace-sidebar-body),
  .history-sidebar.history-review :deep(.workspace-sidebar-body) {
    max-height: 0; padding-block: 0; opacity: 0; visibility: hidden;
    transition-delay: 0s, 0s, 0s, var(--xr-sidebar-fade);
  }
  .history-filter-toggle, .history-back-mobile {
    display: inline-flex; align-items: center; min-height: 26px; padding: 2px 8px;
    border: 1px solid var(--xr-line-control); border-radius: 6px; background: var(--xr-surface);
    color: var(--xr-text); font: inherit; font-size: 12px; cursor: pointer;
  }
  .history-filter-toggle[aria-expanded='true'] { background: var(--xr-selected-bg); color: var(--xr-selected-text); }
  .history-sidebar :deep(.workspace-sidebar-body) {
    max-height: 36dvh;
    transition: max-height var(--xr-sidebar-slide) var(--xr-sidebar-easing),
      padding-block var(--xr-sidebar-slide) var(--xr-sidebar-easing),
      opacity var(--xr-sidebar-fade) var(--xr-sidebar-easing), visibility 0s;
  }
  .history-filters { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 7px 12px; padding: 0; }
  .history-queue { margin-top: 6px; }
  .history-replay { padding: 6px; }
}
</style>
