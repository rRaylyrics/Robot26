<script setup lang="ts">
import { t as tr } from '../i18n';
import { useDockHistoryWindow } from '../dockHistoryWindow';
/** 判定、发件和收件沿用同一套列表与滚动逻辑。工作区为每张卡片指定固定栏。 */
import { computed, inject, nextTick, reactive, ref, toRef, watch } from 'vue';
import type { CerebellumClient } from '../api';
import {
  coalesceSheds,
  describeEvent,
  type FeedEntry,
  type JudgeDisplayRow,
  type WatcherEvent,
} from '../events';
import type { ReplayMailNode } from '../replayTimeline';
import { taskMailboxesKey, useTaskMailboxes } from '../taskMailboxes';
import { watchLogFeedKey } from '../watchLog';
import { seqFrameName } from '../systemStream';
import MailCard from './MailCard.vue';

const props = defineProps<{
  /** Task this view is pinned to (usually the task started from the form, or one
   *  picked from the history). Null = nothing to tail yet. */
  taskId: string | null;
  active?: boolean;
  lane?: LaneId;
  /** Authoritative scheme for this task; never the form's next-run default. */
  watcherScheme?: string | null;
  /** 邮件两栏要直连 /mails（判定栏走共享 feed，不直连 API）。 */
  client: CerebellumClient;
}>();

// App.vue provide 的共享 feed:本视图(判定栏)inject 它,与 feed 同挂
// viewedTaskId —— 同一日志文件不再被重复拉取与解析(props.taskId 与 feed 绑定的
// 任务恒等)。「系统事件流」(WatcherStream) 已改读 GET /events、不再共享这份 feed。
const { feed, version, terminal, poller } = inject(watchLogFeedKey)!;

type LaneId = 'judge' | 'out' | 'in';

/** 邮件两栏的定义：标题 = 栏名，副题 = 这一栏到底是谁的邮件（消除歧义）。 */
const lanes = [
  { id: 'judge', title: '任务判定' },
  { id: 'out', title: '发件箱' },
  { id: 'in', title: '收件箱' },
] as const;
const selectedLane = ref<LaneId>('judge');
const activeLane = computed(() => props.lane ?? selectedLane.value);
const displayedLanes = computed(() => props.lane ? lanes.filter(({ id }) => id === props.lane) : lanes);
const tabList = ref<HTMLElement | null>(null);

function navigateTabs(event: KeyboardEvent): void {
  const index = lanes.findIndex(({ id }) => id === activeLane.value);
  const next = {
    ArrowLeft: (index + lanes.length - 1) % lanes.length,
    ArrowRight: (index + 1) % lanes.length,
    Home: 0,
    End: lanes.length - 1,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  selectLane(lanes[next]!.id);
  tabList.value?.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next]?.focus();
}

const detailMode = ref(false);

const judgmentLabels: Record<string, string> = {
  watcher_candidate: '待确认',
  watcher_step_advance: '已进入下一步',
  watcher_mistake: '需要纠偏',
  watcher_correction_start: '开始纠偏',
  watcher_correction_apply: '已下发纠偏指令',
  watcher_correction_done: '纠偏结束',
  watcher_correction_skipped: '暂不纠偏',
  watcher_correction_failed: '纠偏失败',
  watcher_correction_error: '纠偏失败',
  watcher_takeover: '人工接管',
  watcher_review_requested: '已提交复核',
  watcher_review_receipt: '等待复核',
  watcher_diagnostic: '判定异常',
  watcher_judge_unhealthy: '判定异常',
  capture_error: '采集失败',
  guard_error: '判定异常',
};

const diagnosticLabels: Record<string, string> = {
  judge_shed: '跳过采样',
  home_judge_probe: '回位检测',
  watcher_step_stale: '旧步骤判定已丢弃',
  watcher_judge_stale: '过期判定已丢弃',
};

const judgeEntries = computed<FeedEntry[]>(() => {
  void version.value;
  return feed.entries.filter(({ event }) => {
    if (event.type === 'watcher_judge') return event.reason !== 'run_ended_in_flight';
    return event.type === 'guard_decision' || event.type === 'watcher_stop'
      || Object.hasOwn(judgmentLabels, event.type)
      || (detailMode.value && Object.hasOwn(diagnosticLabels, event.type));
  });
});

// The judge lane renders shed runs collapsed (judge 跳过 ×N) — see coalesceSheds.
// 信息流倒序（最新在最上方、往下翻看更早）：先反转再折叠——相邻 shed 跑在倒序下
// 仍然相邻，而折叠锚点自然落在该跑的「最新一跳」上（时刻列自上而下单调递减）。
const judgeRows = computed<JudgeDisplayRow[]>(() => coalesceSheds(judgeEntries.value.slice().reverse()));

/** 判定行事件的宽松形状（FeedEntry.event 与 WatcherEvent 的并集里我们只看这几个键）。 */
type JudgeRowEvent = {
  type?: string;
  seq?: unknown;
};

/** 判定帧缩略图：判定类事件（有 seq）→ 服务端落盘的 seqNNNN_front.jpg。 */
function rowFrame(event: JudgeRowEvent): string | null {
  if (!detailMode.value || !props.taskId) return null;
  if (event.type !== 'watcher_judge' && event.type !== 'watcher_candidate') return null;
  const seq = event.seq;
  if (typeof seq !== 'number') return null;
  return props.client.judgeFrameUrl(props.taskId, seqFrameName(seq, 'front'));
}

function judgmentState(event: WatcherEvent): 'complete' | 'ongoing' | 'mistake' | 'error' | 'neutral' {
  const state = event.effective_pred ?? event.pred ?? event.state;
  if (event.type === 'watcher_step_advance' || state === 'complete' || state === 'successful') return 'complete';
  if (event.type === 'watcher_mistake' || state === 'mistake') return 'mistake';
  if (event.type.endsWith('_error') || event.type.endsWith('_failed')
      || state === 'error' || state === 'failed') return 'error';
  if (state === 'ongoing' || state === 'on-going' || state === 'incomplete') return 'ongoing';
  return 'neutral';
}

function verdictLabel(event: WatcherEvent): string {
  const labels = {
    complete: '判为完成', ongoing: '尚未完成', mistake: '需要纠偏',
    error: '判为失败', neutral: '判定结果',
  };
  return tr(labels[judgmentState(event)]);
}

function confirmedState(event: WatcherEvent) {
  if (event.type !== 'watcher_stop' || event.takeover || event.enforced === false) return null;
  const state = judgmentState(event);
  return state === 'complete' || state === 'error' ? state : null;
}

function judgeStatusText(event: WatcherEvent): string {
  if (event.type === 'watcher_stop') {
    if (event.takeover) return tr('等待人工接管');
    if (event.enforced === false) return verdictLabel(event);
    const state = confirmedState(event);
    if (state === 'complete') return tr('确认完成');
    if (state === 'error') return tr('确认失败');
    return tr('判定结束');
  }
  const label = judgmentLabels[event.type] ?? diagnosticLabels[event.type];
  return label ? tr(label) : verdictLabel(event);
}

/** 人工判定行识别：人工辅助覆盖（Link 头 judge=human_assist）与人工判定头
 *  （judge=human）都给「◆人工」菱形标记；模型判定（judge=model 或
 *  老日志无此键）不加——模型是默认背景，菱形只标出「这一条是人判的」。 */
function isHumanJudge(event: WatcherEvent): boolean {
  return event.judge === 'human_assist' || event.judge === 'human';
}

const cameraLabels: Record<string, string> = {
  FRONT: '正前方', LEFT: '左腕相机', 'LEFT WRIST': '左腕相机',
  RIGHT: '右腕相机', 'RIGHT WRIST': '右腕相机',
};

function observationReason(event: WatcherEvent): { source: string; text: string } {
  const reason = event.reason?.trim() ?? '';
  const match = reason.match(/^CURRENT\s+([^:：]+)[:：]\s*/i);
  const views = match?.[1]?.toUpperCase().split(/\s*[/+,]\s*/).map((view) => cameraLabels[view.replace(/^CURRENT\s+/, '')]);
  if (!match || !views?.length || views.some((view) => !view)) return { source: '', text: reason };
  return { source: views.map((view) => tr(view!)).join(' / '), text: reason.slice(match[0].length) };
}

/** Wall Brain 四类概率（标签内 softmax，未校准）的一行展示。 */
function wallbrainProbabilityText(event: WatcherEvent): string {
  const probs = event.wallbrain?.probabilities ?? event.probabilities;
  if (!probs) return '';
  const order = ['ongoing', 'complete', 'mistake', 'error'];
  const parts: string[] = [];
  for (const state of order) {
    const value = probs[state];
    if (typeof value === 'number') parts.push(`${state}=${(value * 100).toFixed(1)}%`);
  }
  if (!parts.length) return '';
  const error = event.wallbrain?.error;
  const scope = error
    ? tr(' · 服务错误（未产生语义判定）')
    : tr(' · 概率为标签内 softmax，未校准');
  return ` · ${parts.join(' / ')}${scope}`;
}

/** Wall Brain 事件识别（watcher_start/judge 行都带协议或方案 id）。 */
function isWallbrainEvent(event: WatcherEvent): boolean {
  return event.wallbrain != null
    || event.judge_protocol === 'wallbrain_choice'
    || event.watcher_scheme === 'wallbrain_choice';
}

/** Event details without repeating the separately coloured judgment field. */
function judgeDetailText(event: WatcherEvent): string {
  const detailed = detailMode.value;
  switch (event.type) {
    case 'watcher_judge':
      return observationReason(event).text;
    case 'guard_decision': {
      // should_takeover = Guard fail 层的单帧原始信号，非平台接管决定；接管与否
      // 看 pred 驱动的连判（pred_coupled：failed 堆接管、successful 堆成功、
      // on-going 双清零）。x/N 的 N 用事件随带的真实阈值（不写死 /3）。
      const takeover = event.should_takeover == null
        ? tr('接管信号未知')
        : event.should_takeover
          ? tr('单帧信号:需接管')
          : tr('单帧信号:无需接管');
      const streaks = tr('连判 接管 {0}/{1} · 成功 {2}/{3}', { '0': event.takeover_streak ?? 0, '1': event.takeover_need ?? '?', '2': event.success_streak ?? 0, '3': event.success_need ?? '?' });
      if (!detailed) return `${takeover} · ${streaks}`;
      const target = event.instruction ? tr(' · 评「{0}」', { '0': event.instruction }) : '';
      const session = event.reset ? tr(' · 会话重置') : '';
      return `${takeover} · ${streaks}${target}${session}`;
    }
    case 'watcher_candidate':
      return [verdictLabel(event), tr('投票 {0}/{1}', { '0': event.count ?? event.streak ?? '?', '1': event.need ?? '?' })].join(' · ');
    case 'watcher_stop':
      return observationReason(event).text;
    case 'watcher_step_advance':
      return detailed
        ? tr('进入第 {0}/{1} 步：{2}{3}', { '0': event.step ?? '?', '1': event.total ?? '?', '2': event.instruction ?? '?', '3': event.reason ? ` · ${event.reason}` : '' })
        : tr('进入第 {0}/{1}', { '0': event.step ?? '?', '1': event.total ?? '?' });
    case 'watcher_mistake':
      return event.reason || event.mistake_reason || '';
    case 'judge_shed':
      return tr('判定服务正忙，跳过本次采样');
    case 'watcher_takeover':
      return detailed
        ? describeEvent(event)
        : event.judge_suppressed === false
          ? tr('人工接管中 · AI 判定继续')
          : tr('人工接管中 · AI 判定挂起');
    default: {
      if (event.reason) return event.reason;
      const description = describeEvent(event);
      return description === event.type ? '' : description;
    }
  }
}

function technicalDetails(event: WatcherEvent): string {
  if (!detailMode.value || event.type !== 'watcher_judge') return '';
  const parts = [];
  if (event.seq != null) parts.push(tr('第 {0} 次判定', { '0': event.seq }));
  if (event.infer_s != null) parts.push(tr('推理 {0} 秒', { '0': event.infer_s }));
  if (event.elapsed_s != null) parts.push(tr('任务经过 {0} 秒', { '0': event.elapsed_s }));
  if (event.snap_ts != null) parts.push(tr('快照 {0}', { '0': event.snap_ts }));
  if (event.snap_md5) parts.push('MD5 ' + event.snap_md5.slice(0, 8));
  if (event.finish === 'length' && event.judge_protocol !== 'link_p12a' && !isWallbrainEvent(event)) parts.push(tr('模型输出被截断'));
  return parts.join(' · ') + wallbrainProbabilityText(event);
}

// A P12a choice is already represented by the verdict badge. Keep any policy
// explanation appended to the choice, including on replayed and derived events.
function displayReason(reason?: string): string | undefined {
  return reason?.replace(/^\s*Link P12a\s*·\s*[ABCD]\s*(?:[；;]\s*|$)/u, '') || undefined;
}

const displayedJudgments = computed(() => judgeRows.value.map((row) => {
  const raw = row.entry.event;
  const event = { ...raw, reason: displayReason(raw.reason), mistake_reason: displayReason(raw.mistake_reason) };
  return {
    ...row,
    confirmation: confirmedState(event),
    label: judgeStatusText(event),
    tone: event.type === 'watcher_candidate' ? 'pending' : judgmentState(event),
    source: observationReason(event).source,
    reason: judgeDetailText(event),
    technical: technicalDetails(event),
    frame: rowFrame(event),
  };
}));

// Scheme 识别：watcher_start 事件带 backend（guard=guard_v4 / human=human）→ 顶端
// 字幕按判定方案渲染；Link 内嵌 watcher_start 无此类字段 → type 检测兜底。
// 任何 watcher 方案都看得到统一界面，字幕属于测试者所设判定方案的一项事实。
const schemeLabel = computed(() => {
  void version.value;
  const declared: Record<string, string> = {
    link: tr('模型'), rules: tr('规则'), human: tr('人工'), agent: 'Agent',
    guard_v4: 'Guard V4', wallbrain_choice: 'Wall Brain',
  };
  if (props.watcherScheme && declared[props.watcherScheme]) return declared[props.watcherScheme]!;
  for (const entry of feed.entries) {
    if (entry.event.backend === 'guard_v4') return 'Guard V4';
    if (entry.event.backend === 'human') return tr('人工');
    if (isWallbrainEvent(entry.event)) return 'Wall Brain';
    if (entry.event.type === 'watcher_start' && entry.event.judge_mode === 'rules') return tr('规则');
  }
  // 无 backend 声明的事件流走 type 检测兜底（Link watcher_start 不公开 backend；规则头
  // 判定事件与 Link 同为 watcher_judge，只能靠 watcher_start.judge_mode 区分）。
  for (const entry of feed.entries) {
    if (entry.event.type === 'guard_decision') return 'Guard V4';
    if (isWallbrainEvent(entry.event)) return 'Wall Brain';
    if (entry.event.type === 'watcher_judge') return tr('模型');
  }
  return 'Watcher';
});
const schemeStateText = computed(() => {
  if (props.watcherScheme === 'none') return tr('判定未启用');
  if (!props.active) return tr('{0} · 复盘', { '0': schemeLabel.value });
  if (props.watcherScheme === 'agent' || schemeLabel.value === tr('人工')) {
    return tr('{0} · 等待判定', { '0': schemeLabel.value });
  }
  return `${schemeLabel.value} · ${schemeLabel.value === 'Watcher' ? tr('判定信息') : tr('自动判定中')}`;
});

const { mailScope, mailBoxes, mailUnsupported, mailError, mailLoading, setMailScope } = inject(
  taskMailboxesKey, () => useTaskMailboxes(props.client, toRef(props, 'taskId')), true,
);

function mailNodes(id: 'out' | 'in'): ReplayMailNode[] {
  return (id === 'out' ? mailBoxes.value?.out : mailBoxes.value?.in) ?? [];
}

/** 收件箱「抄送自留」开关：自留件 = Monitor 抄给本机的那一路（cc=self），
 *  与真·外部投递（POST /mail → 节点信箱）混在同一栏里；自留件量大时会把外部件
 *  压到屏幕外。默认开 = 与加开关之前看到的一样，关掉只看外部投递件。 */
const showCcSelf = ref(true);

/** 只靠抄送自留进来的件（没有任何一路节点信箱投递）。 */
function isCcSelfOnly(node: ReplayMailNode): boolean {
  const deliveries = node.deliveries ?? [];
  return deliveries.includes('cc_self') && !deliveries.includes('node_in');
}

/** 该栏**实际列出**的件：收件箱按开关过滤，发件箱原样（投递事实 primary 与自留无关）。
 *  信息流倒序（最新在最上方、往下翻看更早）：服务端按时间升序给出（见 mail_view
 *  _Lane.items），这里统一反转为降序渲染——必须拷一份再 reverse，不能原地翻转
 *  mailBoxes 里的载荷数组。 */
function laneNodes(id: 'out' | 'in'): ReplayMailNode[] {
  const nodes = mailNodes(id);
  const listed = id !== 'in' || showCcSelf.value ? nodes : nodes.filter((node) => !isCcSelfOnly(node));
  return listed.slice().reverse();
}

/** 被开关藏起来的自留件数（发件箱恒 0）。 */
function hiddenCcSelfCount(id: 'out' | 'in'): number {
  return id === 'in' ? mailNodes('in').filter(isCcSelfOnly).length : 0;
}

/** 徽标数字 = 这一栏屏幕上的件数（藏了谁，标题里说清楚）。 */
function mailCount(id: 'out' | 'in'): number {
  return id === 'in' ? laneNodes('in').length : mailMatched(id);
}

function mailCountTitle(id: 'out' | 'in'): string {
  let title = tr('范围内共 {0} 封', { '0': mailMatched(id) });
  const hidden = hiddenCcSelfCount(id);
  if (id === 'in' && !showCcSelf.value && hidden > 0) {
    title += tr('；抄送自留 {0} 封已按开关隐藏', { '0': hidden });
  }
  return title;
}

function mailMatched(id: 'out' | 'in'): number {
  const source = id === 'out' ? mailBoxes.value?.sources?.out : mailBoxes.value?.sources?.in;
  return source?.matched ?? mailNodes(id).length;
}

function mailOmitted(id: 'out' | 'in'): number {
  const source = id === 'out' ? mailBoxes.value?.sources?.out : mailBoxes.value?.sources?.in;
  return source?.omitted ?? 0;
}

function mailEmptyText(id: 'out' | 'in'): string {
  if (mailScope.value === 'all') return tr(id === 'out' ? '暂无发件' : '暂无收件');
  return tr(id === 'out' ? '本任务暂无发件' : '本任务暂无收件');
}

// All tabs share this scroll viewport. Keep each tab's reading position.
const listEl = ref<HTMLElement | null>(null);
useDockHistoryWindow(listEl, () => {
  const id = activeLane.value;
  if (id === 'judge') {
    return displayedJudgments.value.length ? { limit: 10, item: '.judge-row' } : undefined;
  }
  return laneNodes(id).length
    ? { limit: 4, item: '.mail-list:not([hidden]) .mail-card', expanded: '.card-full' }
    : undefined;
});

const scrollTops = reactive<Record<LaneId, number>>({ judge: 0, out: 0, in: 0 });
const stick = reactive<Record<LaneId, boolean>>({ judge: true, out: true, in: true });

function selectLane(id: LaneId): void {
  if (activeLane.value === id) return;
  if (listEl.value) scrollTops[activeLane.value] = listEl.value.scrollTop;
  selectedLane.value = id;
  void nextTick(() => {
    if (activeLane.value === id && listEl.value) {
      listEl.value.scrollTop = stick[id] ? 0 : scrollTops[id];
    }
  });
}

function onLaneScroll(): void {
  if (!listEl.value) return;
  const top = listEl.value.scrollTop;
  scrollTops[activeLane.value] = top;
  stick[activeLane.value] = top <= 24;
}

function followLatest(): void {
  const list = listEl.value;
  if (!list) return;
  const lane = activeLane.value;
  const top = list.scrollTop;
  const height = list.scrollHeight;
  void nextTick(() => {
    if (activeLane.value !== lane || listEl.value !== list) return;
    list.scrollTop = stick[lane] ? 0 : top + Math.max(0, list.scrollHeight - height);
  });
}

watch(version, () => {
  if (activeLane.value === 'judge') followLatest();
});
watch(mailBoxes, () => {
  if (activeLane.value !== 'judge') followLatest();
});

watch(
  () => props.taskId,
  () => {
    stick.judge = stick.out = stick.in = true;
    scrollTops.judge = scrollTops.out = scrollTops.in = 0;
    if (listEl.value) listEl.value.scrollTop = 0;
  },
);

watch(mailScope, () => {
  stick.out = stick.in = true;
  scrollTops.out = scrollTops.in = 0;
  if (activeLane.value !== 'judge' && listEl.value) listEl.value.scrollTop = 0;
});

function returnToLatestJudgment(): void {
  stick.judge = true;
  if (listEl.value) listEl.value.scrollTop = 0;
}

const terminalText = computed(() => {
  if (!terminal.value) return '';
  return terminal.value.type === 'watcher_stop' ? judgeStatusText(terminal.value) : tr('判定已结束');
});

function fmtTime(at: number): string {
  const d = new Date(at);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
</script>

<template>
  <section class="lanes-view" :class="{ 'mail-lanes-view': activeLane !== 'judge' }">
    <div class="stream-panel">
      <div class="panel-header">
        <div v-if="!lane" ref="tabList" class="lane-tabs" role="tablist" :aria-label="tr('信息流')" @keydown="navigateTabs">
          <button
            v-for="lane in lanes"
            :id="'stream-tab-' + lane.id"
            :key="lane.id"
            type="button"
            role="tab"
            aria-controls="information-stream-window"
            :aria-selected="activeLane === lane.id"
            :tabindex="taskId && activeLane === lane.id ? 0 : -1"
            :disabled="!taskId"
            @click="selectLane(lane.id)"
          >
            {{ tr(lane.title) }}
            <span v-if="lane.id !== 'judge' && mailCount(lane.id) > 0" class="count" :title="mailCountTitle(lane.id)">{{ mailCount(lane.id) }}</span>
          </button>
        </div>

        <div v-if="activeLane === 'judge'" class="panel-actions">
          <button v-if="taskId && !stick.judge" type="button" class="lane-action" @click="returnToLatestJudgment">
            {{ tr('回到最新') }}
          </button>
          <button type="button" class="lane-action" :disabled="!taskId" :aria-pressed="detailMode" @click="detailMode = !detailMode">
            {{ tr('技术详情') }}
          </button>
        </div>
        <div v-else class="panel-actions mail-toolbar">
          <div class="scope-switch xr-segmented" role="group" :aria-label="tr('邮件范围')">
            <button type="button" :disabled="!taskId" :aria-pressed="mailScope === 'run'" @click="setMailScope('run')">{{ tr('本任务') }}</button>
            <button type="button" :disabled="!taskId" :aria-pressed="mailScope === 'all'" @click="setMailScope('all')">{{ tr('全部') }}</button>
          </div>
          <span v-if="lane && mailCount(activeLane) > 0" class="count" :title="mailCountTitle(activeLane)">{{ mailCount(activeLane) }}</span>
          <label v-if="activeLane === 'in'" class="detail-toggle">
            <input v-model="showCcSelf" class="xr-switch-input compact" type="checkbox" :disabled="!taskId" />
            {{ tr('抄送自留') }}
          </label>
        </div>
      </div>

      <section
        :id="lane ? undefined : 'information-stream-window'"
        class="stream-content"
        :role="lane ? undefined : 'tabpanel'"
        :aria-labelledby="lane ? undefined : 'stream-tab-' + activeLane"
      >
        <div v-if="activeLane === 'judge'" class="judgment-meta">
          <span class="scheme" :class="{ active }">{{ taskId ? schemeStateText : '—' }}</span>
          <code v-if="taskId" class="task" :title="taskId">{{ taskId }}</code>
          <span v-if="taskId && terminalText">{{ terminalText }}</span>
          <span v-if="taskId && poller.lastError.value" class="err-badge" :title="poller.lastError.value">{{ tr('判定异常') }}</span>
        </div>
        <div ref="listEl" class="lane-list dock-history-window" tabindex="0" @scroll="onLaneScroll">
          <div v-if="!taskId" class="lane-empty">{{ tr('尚未选定任务') }}</div>
          <div v-else-if="!lane || lane === 'judge'" id="stream-panel-judge" :hidden="activeLane !== 'judge'">
            <div v-if="displayedJudgments.length === 0" class="lane-empty">
              {{ watcherScheme === 'none' ? tr('本任务未启用判定') : tr('等待首个判定…') }}
            </div>
            <ol v-else class="judgment-rows">
              <li
                v-for="row in displayedJudgments"
                :key="row.entry.id"
                class="judge-row"
                :class="{ terminal: row.entry.event.type === 'watcher_stop' }"
              >
                <span class="judge-status" :class="[row.tone, { confirmed: row.confirmation }]" :title="row.label">
                  <span v-if="row.confirmation" aria-hidden="true">{{ row.confirmation === 'complete' ? '✓' : '×' }}</span>
                  <span class="judge-label">{{ row.label }}</span>
                </span>
                <div class="row-copy">
                  <p v-if="row.reason" class="judgment-reason">{{ row.reason }}</p>
                  <p v-if="row.technical" class="technical-note">{{ row.technical }}</p>
                  <div v-if="isHumanJudge(row.entry.event) || row.source || row.count > 1" class="judgment-labels">
                    <span v-if="isHumanJudge(row.entry.event)" class="human-tag">{{ tr('人工') }}</span>
                    <span v-else-if="row.source" class="judgment-source">{{ row.source }}</span>
                    <span v-if="row.count > 1" class="judgment-source">×{{ row.count }}</span>
                  </div>
                  <img
                    v-if="row.frame"
                    class="row-frame"
                    :src="row.frame"
                    :alt="tr('判定帧')"
                    loading="lazy"
                    @load="($event.target as HTMLImageElement).classList.add('loaded')"
                  />
                </div>
                <time class="time" :datetime="fmtTime(row.entry.at)">{{ fmtTime(row.entry.at) }}</time>
              </li>
            </ol>
          </div>
          <template v-for="lane in displayedLanes" :key="lane.id">
            <div
              v-if="taskId && lane.id !== 'judge'"
              :id="'stream-panel-' + lane.id"
              :hidden="activeLane !== lane.id"
              class="mail-list"
            >
              <div v-if="mailUnsupported" class="lane-empty">{{ tr('邮件服务不可用') }}</div>
              <div v-else-if="mailError" class="lane-empty">{{ tr('邮件读取失败：') }}{{ mailError }}</div>
              <div v-else-if="mailLoading" class="lane-empty">{{ tr('正在读取邮件…') }}</div>
              <div
                v-else-if="laneNodes(lane.id).length === 0 && hiddenCcSelfCount(lane.id) > 0"
                class="lane-empty"
              >
                {{ tr('已隐藏 {0} 封抄送自留邮件。开启「抄送自留」后可查看。', { '0': hiddenCcSelfCount(lane.id) }) }}
              </div>
              <div v-else-if="laneNodes(lane.id).length === 0" class="lane-empty">{{ mailEmptyText(lane.id) }}</div>
              <template v-else>
                <div
                  v-if="lane.id === 'in' && !showCcSelf && hiddenCcSelfCount(lane.id) > 0"
                  class="lane-note"
                >
                  {{ tr('已按开关隐藏 {0} 封抄送自留件', { '0': hiddenCcSelfCount(lane.id) }) }}
                </div>
                <MailCard v-for="node in laneNodes(lane.id)" :key="node.message_id" :node="node" />
                <!-- 倒序：更早的件在列表下方——「更早 N 封未加载」的说明钉在底部，
                     用户往下刷到底正好看到。 -->
                <div v-if="mailOmitted(lane.id) > 0" class="lane-note">
                  {{ tr('仅列最近 {0} 封，更早 {1} 封未加载', { '0': laneNodes(lane.id).length, '1': mailOmitted(lane.id) }) }}
                </div>
              </template>
            </div>
          </template>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.lanes-view {
  display: flex;
  flex-direction: column;
  height: 640px;
  min-width: 0;
  overflow: hidden;
}
.judgment-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.task,
.time,
.count {
  font-variant-numeric: tabular-nums;
}
.task {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--xr-text-3);
  font-size: var(--xr-fs-caption);
}
.lane-empty {
  padding: 28px 16px;
  color: var(--xr-text-3);
  text-align: center;
  font-size: var(--xr-fs-body);
}
.mail-lanes-view .lane-empty {
  padding: 22px 12px;
  color: var(--xr-muted);
  line-height: 1.5;
}
.stream-panel {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}
.panel-header { flex: none; min-width: 0; }
.panel-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}
.lane-tabs {
  display: flex;
  gap: 4px;
  padding: 5px 8px;
  overflow-x: auto;
  scrollbar-width: thin;
  border-bottom: 1px solid var(--xr-line-soft);
}
.panel-actions {
  gap: 8px;
  min-height: 34px;
  padding: 0 var(--dock-content-padding, 12px);
  border-bottom: 1px solid var(--xr-line-soft);
  background: var(--xr-surface-2);
}
.mail-toolbar {
  min-height: 0;
  padding-block: 6px;
  background: var(--xr-surface);
}
.scope-switch > button { padding-block: 4px; }
.lane-tabs button,
.lane-action {
  cursor: pointer;
  color: var(--xr-text-2);
  background: transparent;
  border: 1px solid transparent;
  border-radius: 6px;
  font-size: var(--xr-fs-body);
  line-height: 1.25;
  padding: 7px 10px;
}
.lane-tabs button {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
}
.lane-tabs button[aria-selected="true"],
.lane-action[aria-pressed="true"] {
  background: color-mix(in srgb, var(--xr-action) 9%, var(--xr-surface-2));
  border-color: color-mix(in srgb, var(--xr-action) 24%, var(--xr-line-soft));
  color: var(--xr-action);
}
.lane-tabs button:disabled, .lane-action:disabled { opacity: .55; cursor: default; }
.lane-tabs button:hover:not(:disabled),
.lane-action:hover:not(:disabled) {
  border-color: var(--xr-line-control);
}
.lane-tabs button:focus-visible,
.panel-actions:not(.mail-toolbar) button:focus-visible,
.lane-list:focus-visible {
  outline: 2px solid var(--xr-action);
  outline-offset: -2px;
}
.count,
.judgment-meta,
.judgment-source,
.technical-note,
.time,
.detail-toggle,
.lane-note {
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
}
.count {
  padding: 1px 5px;
  border-radius: 5px;
  background: var(--xr-surface-3);
}
.detail-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-inline-start: auto;
  min-height: 26px;
  cursor: pointer;
}
.detail-toggle:has(input:disabled) {
  color: var(--xr-disabled-text);
  cursor: default;
}
.stream-content {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}
.judgment-meta {
  padding: 7px 10px;
  gap: 4px 8px;
  border-bottom: 1px solid var(--xr-line-soft);
}
.scheme.active {
  color: var(--xr-accent-teal);
}
.err-badge {
  color: var(--xr-danger-strong);
}
.lane-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  scrollbar-gutter: stable;
  overflow-anchor: none;
}
.mail-list {
  padding: 6px 10px;
}
.lane-note {
  padding: 8px;
  text-align: center;
}
.judgment-rows {
  margin: 0;
  padding: 0;
  list-style: none;
}
.judge-row {
  display: grid;
  grid-template-columns: 76px minmax(0, 1fr) auto;
  align-items: start;
  gap: 8px;
  padding: 11px 16px 12px;
}
.judge-row + .judge-row {
  border-top: 1px solid var(--xr-line-soft);
}
.judge-row.terminal {
  background: var(--xr-surface-3);
}
.judge-status {
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-width: 0;
  padding: 3px 5px;
  border-radius: 5px;
  font-size: var(--xr-fs-caption);
  font-weight: 650;
  line-height: 1.25;
}
.judge-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.judge-status.ongoing { color: var(--xr-action); background: color-mix(in srgb, var(--xr-action) 9%, var(--xr-surface-2)); }
.judge-status.complete { color: var(--xr-ok-strong); background: color-mix(in srgb, var(--xr-ok-strong) 10%, var(--xr-surface-2)); }
.judge-status.mistake { color: var(--xr-warn); background: var(--xr-warn-surface); }
.judge-status.pending { color: var(--xr-warn); background: var(--xr-warn-surface); }
.judge-status.error { color: var(--xr-danger-strong); background: color-mix(in srgb, var(--xr-danger-strong) 9%, var(--xr-surface-2)); }
.judge-status.neutral { color: var(--xr-text-2); background: var(--xr-surface-3); }
.judge-status.confirmed {
  border-radius: 999px;
  color: white;
  font-weight: 700;
}
.judge-status.confirmed.complete { background: var(--xr-ok-strong); }
.judge-status.confirmed.error { background: var(--xr-danger-strong); }
.human-tag {
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
  font-weight: 600;
}
.time {
  padding-top: 3px;
  white-space: nowrap;
}
.judgment-labels { display: flex; flex-wrap: wrap; gap: 4px 6px; }
.row-copy {
  padding-top: 2px;
  min-width: 0;
  overflow-wrap: anywhere;
}
.judgment-reason {
  margin: 0;
  color: var(--xr-text-strong);
  font-size: var(--xr-fs-body);
  line-height: 1.55;
}
.technical-note {
  margin: 0;
  line-height: 1.45;
}
.judgment-reason + .technical-note { margin-top: 3px; }
.row-frame {
  display: none;
  width: 80px;
  max-width: 100%;
  margin-top: 5px;
  aspect-ratio: 4 / 3;
  object-fit: cover;
  border-radius: 6px;
}
.row-frame.loaded {
  display: block;
}
</style>
