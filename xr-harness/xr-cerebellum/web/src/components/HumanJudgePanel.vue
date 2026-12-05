<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import type { CerebellumClient, Snapshot, VerdictReply } from '../api';
import JudgeReasonDialog from './JudgeReasonDialog.vue';
import { useVoiceInput } from '../voiceInput';
import { reportUiButton } from '../uiEvents';
import { pressAck, pressBegin } from '../pressFeedback';
import {
  useReasonDialogFlow,
  type ReasonDialogSubmitResult,
} from '../reasonDialogFlow';
import {
  judgeDialogToast,
  judgeVoiceAutoBegin,
  judgeVoiceAutoSend,
} from '../judgeDialogPrefs';
import {
  HUMAN_ACTIONS,
  dialogCommand,
  reasonRequired,
  type DialogButtonAction,
  type HumanJudgeAction,
} from '../humanInteraction';

const props = defineProps<{
  client: CerebellumClient;
  snapshot: Snapshot | null;
  humanMode: boolean;
  /** AI run with the optional operator override surface enabled. */
  humanAssist?: boolean;
}>();

const active = computed(
  () => !!props.snapshot?.busy && (props.snapshot.active_watcher_type === 'human' || !!props.humanAssist),
);
const assistMode = computed(() => !!props.humanAssist
  || (props.humanMode && props.snapshot?.active_human_assist === true));
const humanActions = HUMAN_ACTIONS;

// 影子模式（统一停机权关）：点击只记录判定，不结束指令。null = 链路默认开。
const enforced = computed(() => props.snapshot?.active_enforce_stop !== false);
const judged = ref<'complete' | 'error' | null>(null);
const sending = ref(false);
const note = ref<{ ok: boolean; text: string } | null>(null);
// 当前按钮的同向连击进度。服务端负责记账，前端只展示最近一次响应。
const completeStreak = ref(0);
const completeNeed = ref(1);
const correctionStreak = ref(0);
const correctionNeed = ref(1);
const streakTimers = new Map<string, ReturnType<typeof setTimeout>>();
// A click is reflected locally before its HTTP response returns.  This keeps
// rapid 1/N -> 2/N feedback responsive; the server response is still used to
// reconcile the newest request and older responses cannot regress the display.
let localStreakAction: HumanJudgeAction | null = null;
let localStreakExpiresAt = 0;
let localStreakSeq = 0;

function clearStreakTimer(action: string): void {
  const timer = streakTimers.get(action);
  if (timer != null) clearTimeout(timer);
  streakTimers.delete(action);
}

function resetStreak(action: 'complete' | 'error' | 'mistake'): void {
  clearStreakTimer(action);
  if (action === 'complete') completeStreak.value = 0;
  else if (action === 'error') errStreak.value = 0;
  else correctionStreak.value = 0;
}

function updateStreak(action: 'complete' | 'error' | 'mistake', streak: number, need: number, expiresAt?: number | null): void {
  for (const other of ['complete', 'error', 'mistake'] as const) {
    if (other !== action) resetStreak(other);
  }
  if (action === 'complete') {
    completeStreak.value = Math.max(0, streak);
    completeNeed.value = Math.max(1, need);
  } else if (action === 'error') {
    errStreak.value = Math.max(0, streak);
    errNeed.value = Math.max(1, need);
  } else {
    correctionStreak.value = Math.max(0, streak);
    correctionNeed.value = Math.max(1, need);
  }
  clearStreakTimer(action);
  const deadline = expiresAt ?? Date.now() + 1000;
  const delay = Math.max(0, deadline - Date.now());
  streakTimers.set(action, setTimeout(() => resetStreak(action), delay));
}

function resetAllStreaks(): void {
  resetStreak('complete');
  resetStreak('error');
  resetStreak('mistake');
  localStreakAction = null;
  localStreakExpiresAt = 0;
  localStreakSeq += 1;
}

function beginLocalStreak(action: HumanJudgeAction): number {
  const now = Date.now();
  const same = localStreakAction === action && now <= localStreakExpiresAt;
  const next = same ? streakFor(action) + 1 : 1;
  localStreakAction = action;
  localStreakExpiresAt = now + 1000;
  localStreakSeq += 1;
  updateStreak(action, next, needFor(action), localStreakExpiresAt);
  return localStreakSeq;
}

function acceptServerStreak(action: HumanJudgeAction, requestSeq?: number): boolean {
  return requestSeq == null
    || (requestSeq === localStreakSeq && localStreakAction === action);
}

/* 人工纠偏操作台（§4.2 指令清单）：纠偏 → 悬停待指令（弹框）→ 执行 → 恢复。 */
const overlay = computed(() => props.snapshot?.active_plan?.correction ?? null);
const isPlanRun = computed(() => props.snapshot?.active_plan != null);
/** overlay 存在即纠偏进行中（pending=悬停待指令；填入指令后=执行中）。 */
const corrActive = computed(() => overlay.value != null);
const corrPending = computed(() => corrActive.value && !(overlay.value?.instruction ?? '').trim());
const dialogOpen = ref(false);
const correctionInput = ref('');
const corrSending = ref(false);
const corrError = ref<string | null>(null);

watch(
  () => props.snapshot?.active_task_id,
  () => {
    judged.value = null;
    note.value = null;
    dialogOpen.value = false;
    correctionInput.value = '';
    corrError.value = null;
    errDialogOpen.value = false;
    errReason.value = '';
    errStreak.value = 0;
    errNeed.value = 1;
    completeDialogOpen.value = false;
    completeReason.value = '';
    completeStreak.value = 0;
    completeNeed.value = 1;
    correctionStreak.value = 0;
    correctionNeed.value = 1;
    seenDialogButtonSeq = 0;
    resetAllStreaks();
    resetDoublePress();
  },
);

function streakFor(action: HumanJudgeAction): number {
  if (action === 'complete') return completeStreak.value;
  if (action === 'error') return errStreak.value;
  return correctionStreak.value;
}

function needFor(action: HumanJudgeAction): number {
  if (action === 'complete') return completeNeed.value;
  if (action === 'error') return errNeed.value;
  return correctionNeed.value;
}

// 双击即判（2026-10 用户定稿）：500ms 内同一判定键的第二击 = 显式确认手势——
// confirm=true 随请求下发，服务端一击达成（页面/手柄/接管三路同口径；不用
// 等 confirm_n 连击窗口攒满）。模型/规则/人工三种判定方式本身按 watcher_type
// 完全解耦，本手势只属于人工侧的确认语义，不碰模型/规则链路。
const DOUBLE_PRESS_MS = 500;
const gesturePressMs: Record<string, number> = {};

function detectDoublePress(action: HumanJudgeAction): boolean {
  const now = performance.now();
  const previous = gesturePressMs[action] ?? Number.NEGATIVE_INFINITY;
  gesturePressMs[action] = now;
  return now - previous <= DOUBLE_PRESS_MS;
}

function resetDoublePress(): void {
  for (const key of Object.keys(gesturePressMs)) delete gesturePressMs[key];
}

/* 判定状态圈选（/run watcher_states）：null/缺省 = 能力全量；本次未启用的状态
 *  对应按键关闭（服务端同口径 409，UI 侧先行置灰）。 */
const enabledStates = computed<Set<string> | null>(() => {
  const states = props.snapshot?.active_watcher_states;
  return states ? new Set(states) : null;
});
// 'mistake' 之外的终局按键与状态同名；纠偏(再次纠偏)按键复用 mistake 的门。
const disabledStateLabels = computed<string>(() => {
  if (!enabledStates.value) return '';
  const labels: Record<string, string> = { complete: tr('完成'), error: tr('失败'), mistake: tr('纠错') };
  return Object.entries(labels)
    .filter(([id]) => !enabledStates.value!.has(id))
    .map(([, label]) => label)
    .join('、');
});

function stateDisabled(action: HumanJudgeAction): boolean {
  return enabledStates.value !== null && !enabledStates.value.has(action);
}

function actionDisabled(action: HumanJudgeAction): boolean {
  if (!active.value || stateDisabled(action)) return true;
  if (action === 'mistake') {
    return !!judged.value
      || (!isPlanRun.value && !assistMode.value);
  }
  // A normal judgment click is deliberately not blocked by another request:
  // operators must be able to produce a fast 1/N -> 2/N streak.  The backend
  // serializes streak writes; `sending` is reserved for modal submissions.
  return !!judged.value || corrPending.value;
}

/** 按钮的显示名（与模板同款口径）：纠偏键在悬停/执行相位是「取消纠偏 / 再次纠偏」。 */
function judgeButtonName(action: HumanJudgeAction): string {
  if (action === 'complete') return tr('判定完成');
  if (action === 'error') return tr('判定失败');
  return corrActive.value ? (corrPending.value ? tr('取消纠偏') : tr('再次纠偏')) : tr('纠偏');
}

function handleAction(action: HumanJudgeAction): void {
  if (actionDisabled(action)) return;
  // 判定按钮是控制台最核心的用户入口：谁在什么时候判了什么，记进系统事件流
  // （best-effort，见 uiEvents.ts）——后端只看得见提交结果，看不见这一击。
  const label = judgeButtonName(action);
  reportUiButton(props.client, label, {
    context: 'human-judge-panel',
    action,
    assist: assistMode.value,
    step: props.snapshot?.active_plan?.active ?? null,
  });
  // 按下即反馈（2026-10 「按完成也卡卡的」排障面）：顶栏/账本立刻可见「已按下」，
  // 回执补齐按下→受理耗时；判定按钮有意不加在飞锁（连击 1/N→2/N 要紧跟）。
  // 双击即判：500ms 内同键第二击落 confirm=true——本击直接确认，不再等连击。
  const doublePress = detectDoublePress(action);
  const pressId = pressBegin(label);
  const track = (request: Promise<unknown> | void): Promise<unknown> =>
    Promise.resolve(request).then(
      (response) => {
        const record = response as { ok?: boolean; error?: string } | null;
        pressAck(pressId, record == null || record.ok !== false, record?.error ?? null);
        return response;
      },
      (err: unknown) => {
        pressAck(pressId, false, err instanceof Error ? err.message : String(err));
        return null;
      },
    );
  if (action === 'complete') {
    const seq = beginLocalStreak(action);
    // 本地乐观显示也走「双击=已确认」：第二击当场满格，服务端回执追认。
    if (doublePress) {
      updateStreak('complete', needFor('complete'), needFor('complete'), Date.now() + 1000);
    }
    const request = assistMode.value
      ? assist('complete', '', seq, false, doublePress)
      : judge('complete', '', seq, doublePress);
    // 矩阵开（complete_reason_required）：确认击进 pending 等说明——与 error
    // 同款开完成原因框（judge/assist 响应都带 pending_reason）。
    void track(request).then((response) => {
      const record = response as { ok?: boolean; confirmed?: boolean; pending_reason?: boolean } | null;
      if (record?.ok && record.confirmed && record.pending_reason) {
        completeReason.value = '';
        completeDialogOpen.value = true;
      }
    });
  }
  else if (action === 'error') void track(requestError(doublePress));
  else void track(onCorrectionToggle(doublePress));
}

watch(
  () => props.snapshot?.active_human_interaction,
  (state) => {
    if (!state) return;
    const need = Math.max(1, Number(state.need ?? props.snapshot?.active_confirm_n ?? 1));
    completeNeed.value = need;
    errNeed.value = need;
    correctionNeed.value = need;
    const action = state.action;
    if (action === 'complete' || action === 'error' || action === 'mistake') {
      updateStreak(action, Number(state.streak ?? 0), need,
        state.streak_expires_at != null ? Number(state.streak_expires_at) * 1000 : null);
    }
  },
  { immediate: true },
);

// 手柄（或其他窗口/来源）的判定连击达确认次数后等服务端理由：按最后一次动作
// 分流到失败原因框 / 完成原因框（同一份 pending drop，action 字段区分）。
// 网页点击靠 /human/assist、/verdict 响应里的 pending_reason 开框，手柄按键
// 没有响应回流，只能靠快照轮询。提交/取消走 errorDialogFlow /
// completeDialogFlow（共享流程：成功 ✓ 停一拍自动收窗，失败留窗）——服务端
// 同一份 pending drop 被 finalize/cancel 后快照转 false，本框也直接合上。
// immediate: 页面刷新/重进时已处于 pending（已武装等理由），没有 pending
// 变化沿就不会触发普通 watch——挂载即按 action 重新开框并回绑弹窗哨兵，
// 否则武装状态会被永久卡在「哪都提交不了」的死锁里。
watch(
  () => props.snapshot?.active_human_interaction?.pending_reason,
  (pending, prev) => {
    if (pending) {
      if (!active.value || judged.value || dialogOpen.value) return;
      if (props.snapshot?.active_human_interaction?.action === 'complete') {
        if (completeDialogOpen.value) return;
        completeReason.value = '';
        completeDialogOpen.value = true;
      } else {
        if (errDialogOpen.value) return;
        errReason.value = '';
        errDialogOpen.value = true;
      }
    } else if (prev) {
      errDialogOpen.value = false;
      completeDialogOpen.value = false;
    }
  },
  { immediate: true },
);

// overlay 消失（恢复/取消已被服务端确认）即收起弹框并清错；pending 出现（含页面
// 刷新后回到悬停中的 run）自动重新打开输入弹框。
watch(overlay, (corr) => {
  if (corr == null) {
    dialogOpen.value = false;
    correctionInput.value = '';
    corrError.value = null;
  } else if (active.value && (corr as { pending?: boolean }).pending !== false
    && !(corr.instruction ?? '').trim()) {
    // 只认仍 pending 的空 overlay（矩阵开、等指令）；已显式提交的空纠偏
    // （pending=False + empty 标记）是「无绕行、继续判定原步」的收口，不开框。
    dialogOpen.value = true;
  }
});

// 指令清单（§4.2）：人工「成功」确认推进到下一子步时 task_id 不变——上面的 watch
// 不会触发，按钮会一直锁在「已判定」状态。监听活动子步 id：step 前进即解锁，
// 让操作员对下一步重新判定（末步终局后 run 结束，重置无害）。
watch(
  () => props.snapshot?.active_plan?.active,
  (step, prev) => {
    if (step != null && prev != null && step !== prev) {
      judged.value = null;
      note.value = null;
      // 子步推进后服务端连击清零，本端同步。
      resetAllStreaks();
      errDialogOpen.value = false;
      completeDialogOpen.value = false;
    }
  },
);

const instruction = computed(() => {
  // §4.2：纠偏 overlay 是当前实际判定目标。纠偏中的 complete 只结束这条
  // 临时指令并恢复原步，不能把父步骤误推进/收尾。
  const correctionStep = overlay.value?.instruction?.trim();
  if (correctionStep) {
    const total = props.snapshot?.active_plan?.total ?? '?';
    const act = props.snapshot?.active_plan?.active ?? '?';
    return tr('【纠偏 · 第 {0}/{1} 步】{2}', { '0': act, '1': total, '2': correctionStep });
  }
  // 指令清单：人工点击判的是「当前子步」而非整段序列——直播 active_plan。
  const planStep = props.snapshot?.active_plan?.active_instruction?.trim();
  if (planStep) {
    const total = props.snapshot?.active_plan?.total ?? '?';
    const act = props.snapshot?.active_plan?.active ?? '?';
    return tr('【第 {0}/{1} 步】{2}', { '0': act, '1': total, '2': planStep });
  }
  // 单指令 detail 空时不回退到 active_instruction（与 task 同文）——避免同一句显示两遍。
  const task = props.snapshot?.active_task?.trim();
  const detail = props.snapshot?.active_detail?.trim();
  if (task && detail) return `${task}\n${detail}`;
  return detail || task || props.snapshot?.active_instruction?.trim()
      || props.snapshot?.active_vla_prompt?.trim() || tr('等待下一条指令');
});

/* ===== 失败/完成原因弹窗：判定确认次数 > 1 时只有「最终确认那次」点击要求写
 * 原因（矩阵开时必填）——中途连击只是计数、不产生日志内容；reason 跟随最终
 * 确认进系统事件流 / Action 日志（vla.log）/ 逐步台账 / 终局邮件，与 Link 判定记录同构。
 * 连击进度以服务端 /verdict 响应的 streak/need 为准（前端不自己数，换向/换子步
 * 清零语义由服务端记账）——只有当前连击下一次点击会确认时才弹框。 */
const errDialogOpen = ref(false);
const errReason = ref('');
const errStreak = ref(0); // 服务端已记账的连续 error 点击数（本步内）
const errNeed = ref(1);   // 服务端要求的确认次数（active_confirm_n；未跑run时1）
// 完成原因框（矩阵第四路）：complete 确认后 pending 等说明，与失败框同构。
const completeDialogOpen = ref(false);
const completeReason = ref('');
const dialogKind = computed<'correction' | 'error' | 'complete_reason' | null>(() =>
  errDialogOpen.value ? 'error'
    : completeDialogOpen.value ? 'complete_reason'
      : dialogOpen.value ? 'correction' : null,
);
let seenDialogButtonSeq = 0;

// 把弹窗类型同步给服务端；服务端据此把实体 SW2/SW1 边沿转成一次性的
// confirm/cancel 事件，下面的 watcher 再调用与网页按钮完全相同的处理函数。
watch(
  [dialogKind, () => props.snapshot?.active_task_id],
  ([kind, taskId]) => {
    void props.client.humanDialog(Boolean(kind), kind, taskId ?? null).catch(() => undefined);
  },
  { immediate: true },
);

watch(
  () => props.snapshot?.active_human_dialog?.button_seq,
  (seq) => {
    if (typeof seq !== 'number' || seq <= seenDialogButtonSeq) return;
    seenDialogButtonSeq = seq;
    const event = props.snapshot?.active_human_dialog;
    if (!event?.open || !dialogKind.value || !event.button_action) return;
    const command = dialogCommand(
      dialogKind.value,
      event.button_action as DialogButtonAction,
    );
    if (command === 'confirmError') errorDialogFlow.confirm();
    else if (command === 'cancelError') cancelErrorDialog();
    else if (command === 'confirmComplete') completeDialogFlow.confirm();
    else if (command === 'cancelComplete') cancelCompleteDialog();
    else if (command === 'confirmCorrection') correctionDialogFlow.confirm();
    else void clearCorrection();
  },
);
// 需求次数直接跟随快照的 active_confirm_n——还没点过第一击时也要知道 N 是几，
// 否则 confirm_n=3 的第一击会被误当「最终确认」弹原因框。
watch(
  () => props.snapshot?.active_confirm_n,
  (n) => {
    if (typeof n === 'number' && n >= 1) {
      const need = Math.round(n);
      completeNeed.value = need;
      errNeed.value = need;
      correctionNeed.value = need;
    }
  },
  { immediate: true },
);

async function requestError(force = false): Promise<void> {
  if (!active.value || judged.value) return;
  const requestSeq = beginLocalStreak('error');
  if (force) {
    updateStreak('error', needFor('error'), needFor('error'), Date.now() + 1000);
  }
  // Error follows the same semantic controller as mistake for both human and
  // AI-assist runs: the click is a streak candidate, then a confirmed click
  // opens the reason dialog while motion is held.
  const response = await assist('error', '', requestSeq, false, force);
  if (response?.ok && response.confirmed && response.pending_reason) {
    errReason.value = '';
    errDialogOpen.value = true;
  }
}

/** 失败原因框「取消（不判定）」：放弃本次 error 判定 → 解除临时悬停、恢复运动
 * （悬停是「点击→确认」期间的临时状态；确认提交则任务终结，谈不上恢复）。 */
function cancelErrorDialog(): void {
  errDialogOpen.value = false;
  resetStreak('error');
  // Use the same semantic cancel action for human and AI-assist runs; the
  // server clears both possible candidate drops and releases the error hold.
  void props.client.humanAssist('cancel').catch(() => undefined);
  if (enforced.value) void props.client.hold('resume').catch(() => undefined);
}

// 「覆盖理由必填」矩阵中本面板消费的三行（快照落地值，缺省与后端
// REASON_DEFAULTS 同步：只有纠偏默认必填；takeover 行归 TakeoverReasonPane）。
// 关 = 不弹窗、空理由/空指令直接生效；开 = 弹窗且非空必填。
const errorReasonRequired = computed(() => reasonRequired(props.snapshot, 'error'));
const completeReasonRequired = computed(() => reasonRequired(props.snapshot, 'complete'));
const correctionReasonRequired = computed(() => reasonRequired(props.snapshot, 'correction'));

// 失败原因弹窗的提交载荷（reasonDialogFlow 的 submit 回调——完成态/自动收窗
// 统一走共享流程，与纠偏/完成/接管弹窗同款）。此处只管载荷：非空理由 = 带
// reason 终局 error；留空提交（矩阵关）带 finalizeReason 标记——服务端以此
// 区分「弹窗的空理由提交」与「判定点按」（后者仍是 pending 候选等理由）。
async function submitErrorReason(): Promise<ReasonDialogSubmitResult> {
  const reason = errReason.value.trim();
  const response = await assist('error', reason, undefined, !reason);
  if (!response) {
    return { ok: false, error: note.value?.ok === false ? note.value.text : tr('操作失败，请重试。') };
  }
  return response.ok
    ? { ok: true }
    : { ok: false, error: response.error ?? tr('人工辅助操作失败，请重试。') };
}

/** 完成原因框「取消（不判定）」：放弃本次 complete 判定 → 解除临时悬停、恢复
 * 运动（与失败框同款语义：悬停是「点击→确认」期间的临时状态）。 */
function cancelCompleteDialog(): void {
  completeDialogOpen.value = false;
  resetStreak('complete');
  void props.client.humanAssist('cancel').catch(() => undefined);
  if (enforced.value) void props.client.hold('resume').catch(() => undefined);
}

// 完成原因弹窗的提交载荷（与失败框同构）：assist 模式（AI run 人工辅助）带
// finalizeReason 空提交终局；人工头走 /verdict（非空 reason 直接终局；矩阵
// 关时空也终局——服务端同语义）。
async function submitCompleteReason(): Promise<ReasonDialogSubmitResult> {
  const reason = completeReason.value.trim();
  const response = assistMode.value
    ? await assist('complete', reason, undefined, !reason)
    : await judge('complete', reason);
  if (!response) {
    return { ok: false, error: note.value?.ok === false ? note.value.text : tr('操作失败，请重试。') };
  }
  return response.ok
    ? { ok: true }
    : { ok: false, error: response.error ?? tr('判定提交失败，请重试。') };
}

async function assist(action: 'complete' | 'mistake' | 'error' | 'correction' | 'cancel', reason = '', requestSeq?: number, finalizeReason = false, force = false): Promise<{ ok: boolean; action?: string; streak?: number; need?: number; confirmed?: boolean; pending_reason?: boolean; correction_resolved?: boolean; stale_correction?: boolean; stale_step?: boolean; active_step?: number; streak_expires_at_unix_ms?: number; note?: string; error?: string } | null> {
  if (!active.value) return null;
  const completingCorrection = action === 'complete' && corrActive.value && !corrPending.value;
  // 判定目标盖章：纠偏 overlay 是当前判定目标时随请求带上它的 episode——
  // 服务端拿它与 plan 文件的权威读数比对（TOCTOU 护栏）；「点击 → 处理」窗口
  // 内纠偏被先行收口的点击回 stale_correction=409 幂等丢弃（同步捕获，等
  // await 回来再读 overlay 可能已是新农合）。
  const stampedEpisode = (action === 'complete' || action === 'error') && corrActive.value
    ? (overlay.value?.episode ?? null)
    : null;
  // Stamp the base plan step at click time.  If a rapid double-click's first
  // request advances the plan before the delayed second request is handled,
  // the server can discard that stale second click instead of counting it for
  // the next step.  Correction overlay clicks use their episode stamp instead.
  const stampedStep = !corrActive.value && (action === 'complete' || action === 'error' || action === 'mistake')
    ? (props.snapshot?.active_plan?.active ?? null)
    : null;
  sending.value = true;
  try {
    const response = await props.client.humanAssist(
      action, reason || undefined, {
        ...(finalizeReason ? { finalizeReason: true } : {}),
        ...(stampedEpisode != null ? { correctionEpisode: stampedEpisode } : {}),
        ...(stampedStep != null ? { step: stampedStep } : {}),
        ...(force ? { confirm: true } : {}),
      });
    if (!response.ok && response.stale_correction) {
      // 纠偏目标已先行收口：本次点击未记账——计数清零、解锁，操作员对恢复
      // 的原始步骤从 1/N 重新判定（与纠偏正常收口后的计数语义一致）。
      resetAllStreaks();
      note.value = { ok: true, text: response.error ?? tr('该临时纠偏已先行收口——本次点击未生效；请对恢复的原始步骤重新判定。') };
      return response;
    }
    if (!response.ok && response.stale_step) {
      // A delayed duplicate click belongs to the already completed step.  Do
      // not carry its optimistic local streak into the new step.
      resetAllStreaks();
      note.value = { ok: true, text: response.error ?? tr('该子步已由上一次点击推进，本次点击已忽略。') };
      return response;
    }
    if (action === 'complete' && acceptServerStreak(action, requestSeq)) {
      updateStreak('complete', response.streak ?? 0, response.need ?? completeNeed.value,
        response.streak_expires_at_unix_ms);
    } else if (action === 'mistake' && acceptServerStreak(action, requestSeq)) {
      updateStreak('mistake', response.streak ?? 0, response.need ?? correctionNeed.value,
        response.streak_expires_at_unix_ms);
    } else if (action === 'error' && acceptServerStreak(action, requestSeq)) {
      updateStreak('error', response.streak ?? 0, response.need ?? errNeed.value,
        response.streak_expires_at_unix_ms);
    } else if (action === 'correction' || action === 'cancel') {
      resetStreak('mistake');
    }
    note.value = response.ok
      ? { ok: true, text: action === 'complete'
          ? (completingCorrection || response.correction_resolved
            ? tr('已确认临时纠偏指令完成，已恢复原始指令；请继续判定原步。')
            : tr('人工辅助已覆盖为完成。'))
          : action === 'mistake' ? (response.confirmed ? tr('已确认 mistake，动作已暂停，等待纠偏指令。') : (response.note ?? tr('mistake 连击 {0}/{1}', { '0': response.streak ?? '?', '1': response.need ?? '?' }))) : action === 'correction' ? tr('纠偏指令已发送，动作继续。') : action === 'cancel' ? tr('已取消当前纠偏，已恢复原始指令。') : response.pending_reason ? tr('已达到 error 连击次数，请输入失败原因。') : (response.note ?? tr('已记录 error 候选。')) }
      : { ok: false, text: response.error ?? tr('人工辅助操作失败，请重试。') };
    return response;
  } catch (error) {
    note.value = { ok: false, text: error instanceof Error ? error.message : String(error) };
    return null;
  } finally { sending.value = false; }
}

async function judge(verdict: 'complete' | 'error', reason = '', requestSeq?: number, force = false): Promise<VerdictReply | null> {
  if (!active.value || judged.value) return null;
  sending.value = true;
  try {
    // 快速连击防复计：发起时页面上看到的活动子步序号随请求——服务端已把
    // 中间步同步推进后，本次点击按 stale 幂等丢弃、不再重复记账。
    // 判定目标就是基础子步时才随点击报子步序号——纠偏 overlay 期间
    // complete 只收纠偏不推父步，不发送 step 以免触发误判/复计检查；
    // 取而代之的是纠偏 episode 盖章（TOCTOU 陈旧门：窗口内纠偏被先行
    // 收口的点击回 stale_correction=409 幂等丢弃，不错位判回原步）。
    const planStep = corrActive.value ? null
      : props.snapshot?.active_plan?.active ?? null;
    const stampedEpisode = corrActive.value ? (overlay.value?.episode ?? null) : null;
    const response = await props.client.verdict(verdict, reason || undefined, planStep, stampedEpisode, force);
    if (response.stale_correction) {
      // 纠偏目标已先行收口：本次点击未记账——计数清零、解锁，操作员对恢复
      // 的原始步骤从 1/N 重新判定。
      resetAllStreaks();
      note.value = { ok: true, text: response.error ?? tr('该临时纠偏已先行收口——本次点击未生效；请对恢复的原始步骤重新判定。') };
      return response;
    }
    if (response.stale_step) {
      // 本击幂等丢弃：判定对象已被上一次点击同步推进；快照随后追认。
      note.value = { ok: true, text: tr('该子步已由上一次点击推进，本次点击已忽略。') };
      return response;
    }
    if (response.ok) {
      // error 连击进度以服务端记账为准（换向 server 清零，本端同步清）。
      if ((response.verdict ?? verdict) === 'error' && acceptServerStreak('error', requestSeq)) {
        updateStreak('error', response.streak ?? 0, response.need ?? 1,
          response.streak_expires_at_unix_ms);
      } else if ((response.verdict ?? verdict) === 'complete' && acceptServerStreak('complete', requestSeq)) {
        resetStreak('error');
        updateStreak('complete', response.streak ?? 0, response.need ?? completeNeed.value,
          response.streak_expires_at_unix_ms);
      }
      // 纠偏目标的 complete 只结束临时 episode，服务端不会推进父步骤。
      // 清掉本地判定锁，让操作员马上继续判断恢复后的原始步骤。
      if (response.correction_resolved) {
        judged.value = null;
        dialogOpen.value = false;
        correctionInput.value = '';
        resetAllStreaks();
        note.value = {
          ok: true,
          text: tr('已确认临时纠偏指令完成，已恢复原始指令；请继续判定原步。'),
        };
        return response;
      }
      // 连击确认：须连续 confirm_n 次同向点击（默认 1 次）；不足时显示进度不锁定，
      // 已确认（或升级前的服务器无 confirmed 字段）一次点击即锁定。pending（矩阵
      // 开、等理由）的 error/complete 都不锁定——弹窗提交后才形成终局。
      const confirmed = response.confirmed ?? true;
      if (confirmed && !(response.pending_reason && !reason)) {
        judged.value = response.verdict ?? verdict;
        // 快速切步：服务端已就地同步推进到下一子步（响应带 advanced_to），
        // 立刻解锁按钮、本地翻页——快照轮询只是追认；这样操作员能马上连击
        // 下一子步而不用等快照追上。
        if (response.advanced_to != null) {
          judged.value = null;
        }
        const success = (response.verdict ?? verdict) === 'complete';
        // 指令清单非末步的「成功」= 推进到下一子步而非结束 run——文案与「结束本次
        // 指令」区分开，否则操作员会把正常的推进间等待当成卡死。
        const plan = props.snapshot?.active_plan;
        const midStep = success
          && plan?.active != null && plan?.total != null && plan.active < plan.total;
        note.value = {
          ok: true,
          text: tr('已确认判定为{0}{1}{2}', { '0': success ? tr('成功') : tr('失败'), '1': !success && reason ? tr('（原因：{0}）已记录', { '0': reason }) : '', '2': !enforced.value ? tr('（影子模式只记录，任务继续运行）')
              : response.advanced_to != null
                ? tr('，已推进到第 {0} 步——可继续连击', { '0': response.advanced_to })
                : midStep ? tr('，正在推进到下一步…') : tr('，正在结束本次指令…') }),
        };
      } else {
        note.value = {
          ok: true,
          text: response.note
            ?? tr('已记录同向点击 {0}/{1}，继续点击同一判定以确认（换向会清零重计）。', { '0': response.streak ?? '?', '1': response.need ?? '?' }),
        };
      }
      if (confirmed && response.pending_reason && !reason) {
        if (verdict === 'error') {
          errReason.value = '';
          errDialogOpen.value = true;
        } else {
          completeReason.value = '';
          completeDialogOpen.value = true;
        }
      }
    } else {
      note.value = { ok: false, text: response.error ?? tr('判定失败，请重试。') };
    }
    return response;
  } catch (error) {
    note.value = { ok: false, text: error instanceof Error ? error.message : String(error) };
    return null;
  } finally {
    sending.value = false;
  }
}

/* ===== 纠偏（人工触发 mistake → 悬停 → 人工指令 → 恢复）===== */

async function startCorrection(force = false): Promise<void> {
  if (!active.value) return;
  corrError.value = null;
  const requestSeq = beginLocalStreak('mistake');
  if (force) {
    updateStreak('mistake', needFor('mistake'), needFor('mistake'), Date.now() + 1000);
  }
  try {
    if (assistMode.value) {
      const r = await assist('mistake', '', requestSeq, false, force);
      if (r?.ok && r.confirmed) { dialogOpen.value = true; correctionInput.value = ''; }
      return;
    }
    const r = force
      ? await props.client.humanAssist('mistake', undefined, { confirm: true })
      : await props.client.humanAssist('mistake');
    if (acceptServerStreak('mistake', requestSeq)) {
      updateStreak('mistake', r.streak ?? 0, r.need ?? correctionNeed.value,
        r.streak_expires_at_unix_ms);
    }
    if (r.ok && r.confirmed) {
      dialogOpen.value = true;
      correctionInput.value = '';
      note.value = { ok: true, text: tr('已确认 mistake：机械臂保持不动，请输入纠偏指令。') };
    } else if (r.ok) {
      note.value = { ok: true, text: r.note ?? tr('mistake 连击 {0}/{1}', { '0': r.streak ?? '?', '1': r.need ?? '?' }) };
    } else {
      note.value = { ok: false, text: r.error ?? tr('进入纠偏失败，请重试。') };
    }
  } catch (error) {
    note.value = { ok: false, text: error instanceof Error ? error.message : String(error) };
  }
}

// 纠偏弹窗的提交载荷（reasonDialogFlow 的 submit 回调）：矩阵统一语义——
// 纠偏必填（缺省开）时空文本不发（共享流程已拦，此处兜底也省）；必填关时
// 空指令照发——服务端记空纠偏（无绕行、继续判定原步），不再折抵成「取消」。
async function submitCorrection(): Promise<ReasonDialogSubmitResult> {
  const text = correctionInput.value.trim();
  corrSending.value = true;
  corrError.value = null;
  try {
    // Correction input is the same semantic action for Human Watcher and
    // AI Watcher assist; /correction remains a legacy compatibility endpoint.
    const r = await props.client.humanAssist('correction', text);
    if (r.ok) {
      correctionStreak.value = 0;
      note.value = { ok: true, text: text
        ? tr('临时纠偏指令已发送：「{0}」——执行后用「完成 / 失败 / 纠偏」判断当前指令。', { '0': text })
        : tr('空纠偏已提交（理由不强制）：继续判定原步，无绕行执行。') };
      return { ok: true };
    }
    return { ok: false, error: r.error ?? tr('发送失败，请重试。') };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  } finally {
    corrSending.value = false;
  }
}

/** 取消纠偏是显式放弃临时指令的安全操作；正常收口应点击「完成」，由
 * 同一套 watcher 判定状态机清除 overlay 并恢复原始步骤。 */
async function clearCorrection(): Promise<void> {
  if (corrSending.value) return;
  corrSending.value = true;
  corrError.value = null;
  try {
    // Dialog cancellation is also shared: it clears the temporary target and
    // releases the dialog/hold owners for either watcher type.
    const r = await props.client.humanAssist('cancel');
    if (r.ok) {
      dialogOpen.value = false;
      correctionStreak.value = 0;
      note.value = { ok: true, text: tr('已恢复原步执行。') };
    } else {
      // overlay 可能已被另一通道清除（状态机 409）——视同已恢复。
      dialogOpen.value = false;
      note.value = { ok: false, text: r.error ?? tr('取消纠偏失败，请重试。') };
    }
  } catch (error) {
    note.value = { ok: false, text: error instanceof Error ? error.message : String(error) };
  } finally {
    corrSending.value = false;
  }
}

function onCorrectionToggle(force = false): void {
  // pending 阶段取消输入；临时指令已经执行时再次点击代表 mistake，
  // 进入下一轮临时纠偏并原地替换 overlay（不建立父子栈）。
  if (corrActive.value && corrPending.value) void clearCorrection();
  else void startCorrection(force);
}

/* ===== ASR 语音纠偏：RunForm 开启且卡片/本机/部署默认提供有效实例地址时，
 * 纠偏弹窗出现 🎤 语音输入——录一段话 → 浏览器转 16k
 * 单声道 PCM → POST /asr/stream/*（地址经 X-Cerebellum-ASR-URL 头带给平台，
 * 由 FunASRNano SDK + FSMN VAD 识别）→ 文本自动填入，人工确认后发送执行。
 * 录音/流式两条路径的状态机统一走 useVoiceInput（voiceInput.ts，与接管理由弹窗
 * 同一份内核；ASR 地址向 API 客户端的同步、卸载清理也都在内核里），本面板只负责
 * 「识别文本写进哪个弹窗」的路由和完成提示里的按钮文案。 */
const asrTarget = ref<'correction' | 'error' | 'complete'>('correction');

function asrFilledHint(language?: string): string {
  const cta = asrTarget.value === 'error' ? tr('「确认判定失败」')
    : asrTarget.value === 'complete' ? tr('「确认判定完成」')
      : tr('「发送并执行」');
  return tr('识别文本已填入输入框{0}——可修改后点{1}。', { '0': language ? `（${language}）` : '', '1': cta });
}

const voice = useVoiceInput(props.client, (text, meta) => {
  // 几个弹窗在流程上互斥（纠偏进行中服务端 409 拒绝判定，反之亦然）：哪个弹窗
  // 开着，识别文本（含流式部分识别的滚动文本）就写进哪个输入框；写纠偏框时
  // 顺带清掉上一次的发送错误提示。
  if (asrTarget.value === 'error') {
    errReason.value = text;
  } else if (asrTarget.value === 'complete') {
    completeReason.value = text;
  } else {
    correctionInput.value = text;
    corrError.value = null;
  }
  // 返回的完成提示只有整段识别/流式终稿会被内核采用（部分识别的返回值被忽略）。
  return asrFilledHint(meta.language);
}, () => props.snapshot?.active_task_id ?? null);

/* ===== 三个弹窗的统一交互流程（reasonDialogFlow）——与接管弹窗同一份实现：
 * 开窗按 judgeVoiceAutoBegin 自动开工识别（ASR 未开/地址未配时内核自己不开工）、
 * 识别完工沿 + judgeVoiceAutoSend 自动提交（空识别绝不自动终局）、发送成功
 * 绿底「✓ 已记录」停一拍自动收窗、失败留窗；机械臂悬停等判定，三弹窗一律
 * 不闲时自收（闲时规则只有接管并行补录开启）。
 * 注册顺序不可换：纠偏 → 失败 → 完成——同一 tick 一关一开时按注册顺序先把
 * 旧弹窗的语音会话 cancel 掉、再 begin 新弹窗的；ownsVoice 防止共享 voice
 * 实例的弹窗互抢关闭新会话。 */
const correctionDialogFlow = useReasonDialogFlow({
  open: dialogOpen,
  text: correctionInput,
  required: () => correctionReasonRequired.value,
  toast: () => judgeDialogToast.value,
  autoBegin: () => judgeVoiceAutoBegin.value,
  autoSend: () => judgeVoiceAutoSend.value,
  voice,
  ownsVoice: () => asrTarget.value === 'correction',
  onOpen: () => { asrTarget.value = 'correction'; },
  submit: submitCorrection,
  close: () => { dialogOpen.value = false; },
  cancel: () => { void clearCorrection(); },
});

const errorDialogFlow = useReasonDialogFlow({
  open: errDialogOpen,
  text: errReason,
  required: () => errorReasonRequired.value,
  toast: () => judgeDialogToast.value,
  autoBegin: () => judgeVoiceAutoBegin.value,
  autoSend: () => judgeVoiceAutoSend.value,
  voice,
  ownsVoice: () => asrTarget.value === 'error',
  onOpen: () => { asrTarget.value = 'error'; },
  onClose: () => { if (asrTarget.value === 'error') asrTarget.value = 'correction'; },
  submit: submitErrorReason,
  close: () => { errDialogOpen.value = false; },
  cancel: () => cancelErrorDialog(),
});

const completeDialogFlow = useReasonDialogFlow({
  open: completeDialogOpen,
  text: completeReason,
  required: () => completeReasonRequired.value,
  toast: () => judgeDialogToast.value,
  autoBegin: () => judgeVoiceAutoBegin.value,
  autoSend: () => judgeVoiceAutoSend.value,
  voice,
  ownsVoice: () => asrTarget.value === 'complete',
  onOpen: () => { asrTarget.value = 'complete'; },
  onClose: () => { if (asrTarget.value === 'complete') asrTarget.value = 'correction'; },
  submit: submitCompleteReason,
  close: () => { completeDialogOpen.value = false; },
  cancel: () => cancelCompleteDialog(),
});

// 录音/流式会话的卸载清理由 useVoiceInput 内的 onScopeDispose 全套兜底
// （cancel：停录音 + 销流式会话——顺带修复旧版卸载只 cancelRecording、
// 流式会话可能泄漏的问题），这里只管连击计时器与弹窗状态上报。
onBeforeUnmount(() => {
  resetAllStreaks();
  void props.client.humanDialog(false, null, props.snapshot?.active_task_id ?? null)
    .catch(() => undefined);
});
</script>

<template>
  <section class="human-judge" :class="{ active }">
    <div class="judge-body">
      <div class="judge-state">
        <span class="status" :class="active ? 'running' : 'idle'">{{ active ? tr('判定进行中') : tr('待命') }}</span>
      </div>
      <div class="instruction-card">
        <div class="instruction-label">{{ tr('当前指令') }}</div>
        <div class="instruction" :class="{ idle: !active }">{{ active ? instruction : '—' }}</div>
        <div v-if="active" class="hint">
          {{ assistMode
            ? (corrPending
              ? tr('人工 mistake 已确认：先输入临时纠偏指令。')
              : corrActive
                ? tr('纠偏指令按同一套状态判断：完成=恢复原步，失败=结束任务，纠偏=替换当前临时指令。')
                : tr('人工判定可覆盖自动结果。'))
            : corrActive
            ? (corrPending
              ? tr('纠偏已确认：先输入临时纠偏指令。')
              : tr('纠偏指令按完成/失败/纠偏三种按钮判断；完成后自动恢复原步，纠偏可直接替换当前临时指令。'))
            : enforced
              ? tr('请观察相机画面；双击（500ms 内同键两击）就是直接判定；单击按设置次数连击累计，误触不会停机。')
              : tr('影子模式：双击直接触发判定（仍只记录，不停机）；单击按设置次数累计。') }}
        </div>
        <div v-else class="hint">{{ snapshot?.busy ? tr('人工辅助未开启') : tr('等待任务启动') }}</div>
        <div class="judge-actions">
          <!-- The order and base labels come from humanActions; state-specific
               wording (pending/active correction) is applied by actionLabel. -->
          <button
            v-for="action in humanActions"
            :key="action.id"
            :class="action.className"
            :disabled="actionDisabled(action.id)"
            @click="handleAction(action.id)"
          >
            <span class="judge-action-label">
              {{ active && action.id === 'mistake' && corrActive
                ? (corrPending ? tr('↩ 取消纠偏') : tr('⚠ 再次纠偏'))
                : tr(action.label) }}
            </span>
            <small>{{ active ? `${streakFor(action.id)}/${needFor(action.id)}` : '—' }}</small>
          </button>
        </div>
        <div v-if="active && disabledStateLabels" class="hint">
          {{ tr('本次运行未启用「') }}{{ disabledStateLabels }}{{ tr('」判定，对应按键已关闭（提交表单时可重新勾选）。') }}
        </div>
        <!-- 人工纠偏状态提示 -->
        <div v-if="active && corrActive" class="correction-banner">
          {{ tr('🛠 纠偏中（第') }} {{ overlay?.step ?? '?' }} {{ tr('步 · 纠偏 #') }}{{ overlay?.episode ?? '?' }}）：{{
            corrPending
              ? tr('机械臂已悬停，等待纠偏指令…')
              : tr('执行「{0}」——完成会自动恢复原步；再次点「纠偏」可替换这条临时指令', { '0': overlay?.instruction })
          }}
        </div>
        <div v-if="active && note" class="note" :class="note.ok ? 'ok' : 'err'">{{ note.text }}</div>
      </div>
    </div>

    <!-- 判定三弹窗（一份实现三种语义 + 两种壳层，JudgeReasonDialog；交互流程
         与接管弹窗同一份 reasonDialogFlow——发送成功绿底「✓ 已记录」停一拍
         自动收窗，失败留窗）：纠偏=mistake 悬停等指令（黄）；失败/完成原因=
         确认后 pending 等说明（红/绿）。toast=静默浮窗右上角（判定偏好，
         缺省开）/ 整页暗化弹窗。 -->
    <JudgeReasonDialog
      v-if="dialogOpen"
      kind="correction"
      v-model:text="correctionInput"
      :toast="judgeDialogToast"
      :required="correctionReasonRequired"
      :enforced="enforced"
      :sending="correctionDialogFlow.sending.value || corrSending"
      :error="correctionDialogFlow.error.value"
      :note="correctionDialogFlow.note.value"
      :done="correctionDialogFlow.done.value"
      done-text="✓ 已记录"
      :voice="voice"
      :client="client"
      @confirm="correctionDialogFlow.confirm"
      @cancel="correctionDialogFlow.cancel"
    />
    <JudgeReasonDialog
      v-if="errDialogOpen"
      kind="error"
      v-model:text="errReason"
      :toast="judgeDialogToast"
      :required="errorReasonRequired"
      :enforced="enforced"
      :sending="errorDialogFlow.sending.value || sending"
      :error="errorDialogFlow.error.value"
      :note="errorDialogFlow.note.value"
      :done="errorDialogFlow.done.value"
      done-text="✓ 已记录"
      :voice="voice"
      :client="client"
      @confirm="errorDialogFlow.confirm"
      @cancel="errorDialogFlow.cancel"
    />
    <JudgeReasonDialog
      v-if="completeDialogOpen"
      kind="complete"
      v-model:text="completeReason"
      :toast="judgeDialogToast"
      :required="completeReasonRequired"
      :enforced="enforced"
      :sending="completeDialogFlow.sending.value || sending"
      :error="completeDialogFlow.error.value"
      :note="completeDialogFlow.note.value"
      :done="completeDialogFlow.done.value"
      done-text="✓ 已记录"
      :voice="voice"
      :client="client"
      @confirm="completeDialogFlow.confirm"
      @cancel="completeDialogFlow.cancel"
    />
  </section>
</template>

<style scoped>
.human-judge {
  display: flex;
  flex-direction: column;
  container-type: inline-size;
}
.judge-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}
.judge-state { padding: 8px 12px 0; }
.status {
  padding: 3px 9px;
  border-radius: 999px;
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  white-space: nowrap;
}
.status.running { color: var(--xr-accent-teal); background: var(--xr-teal-surface); }
.status.idle { color: var(--xr-text-2); background: var(--xr-surface-3); }
.instruction-label {
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
}
.instruction-card {
  display: grid;
  flex: 1;
  align-content: start;
  gap: 10px;
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
  scrollbar-gutter: stable;
  padding: 12px;
}
.instruction {
  padding-bottom: 10px;
  border-bottom: 1px solid var(--xr-line-soft);
  white-space: pre-wrap;
  color: var(--xr-text-strong);
  font-size: var(--xr-fs-heading);
  line-height: 1.55;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.instruction.idle { color: var(--xr-muted); }
.hint {
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
  line-height: 1.55;
}
.judge-actions {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
}
.judge-actions button {
  display: flex;
  flex-wrap: wrap;
  align-content: center;
  align-items: center;
  justify-content: center;
  gap: 4px 6px;
  min-width: 0;
  min-height: 44px;
  padding: 6px 4px;
  border: 1px solid var(--judge-line);
  border-radius: var(--xr-radius-sm);
  background: var(--judge-surface);
  color: var(--judge-text);
  font: inherit;
  font-size: var(--xr-fs-body);
  font-weight: 600;
  line-height: 1.35;
  cursor: pointer;
}
.judge-action-label { overflow-wrap: anywhere; }
.judge-actions button small {
  padding: 1px 5px;
  border-radius: var(--xr-radius-pill);
  background: var(--judge-counter);
  font-size: var(--xr-fs-micro);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.judge-ok {
  --judge-text: var(--xr-ok-strong);
  --judge-line: var(--xr-ok-line);
  --judge-surface: var(--xr-ok-surface);
  --judge-counter: color-mix(in srgb, var(--judge-surface) 86%, var(--judge-text));
}
.judge-fail {
  --judge-text: var(--xr-danger);
  --judge-line: var(--xr-danger-line);
  --judge-surface: var(--xr-danger-surface);
  --judge-counter: var(--xr-danger-hover);
}
.judge-correct {
  --judge-text: var(--xr-warn);
  --judge-line: var(--xr-warn-line);
  --judge-surface: var(--xr-warn-surface);
  --judge-counter: color-mix(in srgb, var(--judge-surface) 86%, var(--judge-text));
}
.judge-actions button:hover:not(:disabled) { background: var(--judge-counter); }
.judge-actions button:disabled { opacity: 1; cursor: default; color: var(--xr-text-3); border-color: var(--xr-line-soft); background: var(--xr-surface-2); }
.judge-actions button:disabled small { background: var(--xr-line-soft); }
.note {
  padding: 8px 10px;
  border-radius: 6px;
  font-size: var(--xr-fs-caption);
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.note.ok { color: var(--xr-ok-strong); background: var(--xr-surface-soft); border: 1px solid var(--xr-ok-line); }
.note.err { color: var(--xr-danger); background: var(--xr-danger-surface); border: 1px solid var(--xr-danger-line); }
.correction-banner {
  padding: 10px 12px;
  border-radius: 6px;
  border: 1px solid var(--xr-warn-line);
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  font-size: var(--xr-fs-title);
  line-height: 1.5;
}
@container (max-width: 360px) {
  .judge-actions button { flex-direction: column; }
}
</style>
