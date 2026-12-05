<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue';
import type { CerebellumClient, Snapshot } from '../api';
import type { ActiveTaskControls, RunControls } from '../controls';
import { brainStreaming } from '../agentRun';
import { shouldShowTakeoverReasonPane, takeoverJudgeEquivalent } from '../humanInteraction';
import { reportUiButton, reportUiKey } from '../uiEvents';
import TakeoverReasonPane from './TakeoverReasonPane.vue';
import { runAdmissionBlocked } from '../workflowState';
import ExecutionStatus from './ExecutionStatus.vue';
import LivePlanInstructions from './LivePlanInstructions.vue';
import { isObservationOnly } from '../flowState';
import type { ActionStopNotice } from '../actionStop';

const props = defineProps<{
  client: CerebellumClient;
  snapshot: Snapshot | null;
  /** Shared channel the RunForm registeres its submit action + result note on. */
  controls: RunControls;
  actionStop?: ActionStopNotice | null;
  /** Show the operator-facing details without exposing live task edits. */
  readOnlyDetails?: boolean;
  /** Presentation only; does not change run admission or execution controls. */
  compact?: boolean;
  agentWorkspace?: boolean;
  submitLabel?: string;
  inDock?: boolean;
}>();

const humanWatcher = computed(() => props.snapshot?.active_watcher_type === 'human');
const observationOnly = computed(() => isObservationOnly(props.snapshot));
const instructionLabel = computed(() => observationOnly.value
  || props.snapshot?.active_execution_scheme === 'manual'
  ? tr('当前任务指令') : tr('实际传给 VLA 的指令'));
// 规则判定头角标（2026-09）：active_watcher_type='rules' → 来源行打「规则判定」
// 芯片，与「人工判定」芯片同位；归位带状态行（active_home_judge）对两者一致。
const rulesWatcher = computed(() => props.snapshot?.active_watcher_type === 'rules');
// Monitor 监视角标（Monitor 方案 2026-09）：active_monitor 非 null = 独立监视
// 进程在跑中期观察（产出只走邮件；MAIL_PROTOCOL 监视节）——来源行打
// 「监视中」芯片，与判定方式芯片同位；title 里带上本 run 的观察节奏与窗口
// （window_s > interval_s 即相邻观察重叠），操作员据此判断监视的粒度。
const monitorActive = computed(() => props.snapshot?.active_monitor != null);
const monitorTitle = computed(() => {
  const m = props.snapshot?.active_monitor;
  const base = tr('独立监视进程在跑中期观察（阶段汇报/规则命中见邮件流）');
  if (!m || m.window_s == null || m.interval_s == null) return base;
  const overlap = m.overlap != null ? tr('，重叠 {0}×', { '0': m.overlap }) : '';
  return tr('{0}；每 {1}s 观察一次、每次看 {2}s{3}', { '0': base, '1': m.interval_s, '2': m.window_s, '3': overlap });
});

const statusText = computed(() => {
  if (!props.snapshot) return tr('服务不可达');
  if (props.snapshot.teleop?.error) return tr('遥操作已停止 · 输入或执行异常');
  if (props.snapshot.zeroing?.active) return tr('关节回零中…');
  if (props.snapshot.scene_change?.scene_state === 'loading') return tr('仿真场景切换中');
  // 暂停是可恢复状态，优先于旧的终止收尾提示。
  if (props.snapshot.busy && props.snapshot.paused) return tr('已暂停');
  if (props.snapshot.busy && (terminating.value || terminationAck.value)) return tr('停止确认中');
  if (!props.snapshot.busy && props.snapshot.run_slot_busy) return tr('任务收尾中');
  if (props.snapshot.startup_state === 'failed') return tr('启动失败');
  if (props.snapshot.busy && props.snapshot.startup_state === 'starting') return tr('正在启动');
  if (props.snapshot.busy && replayAdjusting.value) return tr('接管准备 · 轨迹回放调整');
  if (props.snapshot.busy && takeoverActive.value) return tr('已接管 · 人工遥操');
  if (props.snapshot.busy && observationOnly.value) return tr('仅观察中');
  if (props.snapshot.busy && humanWatcher.value) return tr('执行中 · 等待人工判定');
  if (!props.snapshot.busy && props.agentWorkspace && brainStreaming.value) return tr('Agent 处理中');
  return props.snapshot.busy ? tr('正在执行') : tr('当前无任务');
});

const busy = computed(() => props.snapshot?.busy ?? false);
const paused = computed(() => props.snapshot?.paused ?? false);

const sourceText = computed(() => {
  if (props.snapshot?.active_card_id) return tr('任务卡片');
  const source = props.snapshot?.active_source?.trim() ?? '';
  return /^system[ _-]*2$/i.test(source) ? 'Agent' : source || '—';
});
const instructionText = computed(() => {
  if (props.snapshot?.active_vla_prompt) return props.snapshot.active_vla_prompt;
  // 兜底（旧服务器无 active_vla_prompt）：单指令 detail 空时不把同一文本拼两行。
  const task = props.snapshot?.active_task?.trim();
  const detail = props.snapshot?.active_detail?.trim();
  if (task && detail) return `Task: ${task}\nInstruction: ${detail}`;
  return detail || props.snapshot?.active_instruction?.trim() || task || '—';
});

/* 任务一旦起起忙（运营启动成功），左侧提交栏的「已提交…」便签即消化——
 *  channels 协议：RunForm 注册的 clearNote 一次性清除器（2026-09-24 用户定调）。 */
watch(busy, (on, off) => {
  if (on && !off) props.controls?.clearNote?.();
});
// ---- run control (运行 / pause / resume / terminate) — one unified button row.
// The 运行 side rides the shared RunControls channel the RunForm registers on.

const pausing = ref(false);
const terminating = ref(false);
let terminateGeneration = 0;
const terminationAck = ref(false);
const ctlNote = ref<{ ok: boolean; text: string } | null>(null);

watch(() => props.snapshot?.busy, (isBusy) => {
  if (!isBusy) terminationAck.value = false;
});
watch(() => props.snapshot?.active_task_id, () => {
  // 终止回执只属于当前 run，不能跨任务残留。
  terminateGeneration += 1;
  terminating.value = false;
  terminationAck.value = false;
  ctlNote.value = null;
});
watch(() => props.snapshot?.paused, (isPaused) => {
  // pause/resume 都保持 busy=true，不能只依赖 busy 下降沿清理旧回执。
  if (isPaused) terminationAck.value = false;
});

// Do not submit while the health poll has no current snapshot.  During a
// container restart the form may still contain a valid instruction, but a
// POST /run would have no listener and the browser can only report the vague
// "Failed to fetch" network error.  Once /healthz succeeds the snapshot is
// populated and the button unlocks automatically.
const canRunCtl = computed(
  () => props.snapshot !== null && (props.controls.canRun?.() ?? false),
);
const sendingCtl = computed(() => props.controls.sending?.() ?? false);
const startReason = computed(() => {
  if (!props.snapshot) return tr('服务连接状态待确认，请稍后运行');
  const blocked = props.controls.blockedReason?.();
  if (blocked) return blocked;
  if (sendingCtl.value) return tr('运行请求正在处理，请稍候');
  if (props.snapshot.zeroing?.active) return tr('设备正在归位，请结束后再运行');
  if (props.snapshot.scene_change?.scene_state === 'loading') return tr('场景正在切换，请结束后再运行');
  if (props.snapshot.teleop?.active) return tr('忙：请先结束当前 RAP 遥操作会话');
  if (runAdmissionBlocked(props.snapshot)) return tr('设备仍在收尾，请等待控制权释放');
  return canRunCtl.value ? null : props.controls.validation?.() ?? tr('请先补全运行指令和必要参数');
});
const explainStart = ref(false);
const startHintId = useId();
watch([startReason, busy], ([reason, running]) => {
  if (!reason || running) explainStart.value = false;
});
const formNote = computed(() => props.controls.note?.() ?? null);

const runText = computed(() => {
  if (sendingCtl.value) return tr('发送中…');
  if (zeroing.value) return tr('回零中…');
  if (props.snapshot?.scene_change?.scene_state === 'loading') return tr('场景切换中…');
  if (!busy.value && props.snapshot?.run_slot_busy) return tr('收尾中…');
  if (busy.value) return tr(paused.value ? '已暂停' : '运行中…');
  return `▶ ${tr(props.submitLabel ?? '运行')}`;
});

function submitRun() {
  if (startReason.value) {
    explainStart.value = true;
    return;
  }
  explainStart.value = false;
  reportUiButton(props.client, '运行', { context: 'current-task-card' });
  void props.controls.submit?.();
}

function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

async function togglePause() {
  if (pausing.value || terminating.value || terminationAck.value || !busy.value) return;
  pausing.value = true;
  // 暂停/继续是可恢复链路，立即清除可能残留的终止回执。
  terminationAck.value = false;
  reportUiButton(props.client, paused.value ? '继续' : '暂停', {
    context: 'current-task-card',
    taskId: props.snapshot?.active_task_id ?? null,
  });
  try {
    const resp = paused.value ? await props.client.resume() : await props.client.pause();
    ctlNote.value = resp.ok
      ? { ok: true, text: tr('请求已受理，执行状态以设备回执为准。') }
      : { ok: false, text: tr('操作失败: {0}', { 0: resp.error ?? tr('未知') }) };
  } catch (err) {
    ctlNote.value = { ok: false, text: tr('请求失败: {0}', { '0': errMsg(err) }) };
  } finally {
    pausing.value = false;
  }
}

async function terminateRun() {
  if (terminating.value || !busy.value) return;
  const taskId = props.snapshot?.active_task_id;
  const generation = ++terminateGeneration;
  terminating.value = true;
  reportUiButton(props.client, '终止', {
    context: 'current-task-card',
    taskId: props.snapshot?.active_task_id ?? null,
  });
  try {
    const resp = await props.client.terminate('web console terminate', taskId ?? undefined);
    if (generation !== terminateGeneration || !busy.value) return;
    if (resp.ok) terminationAck.value = true;
    ctlNote.value = resp.ok
      // HTTP acknowledgement only means the stop request was accepted.
      // Keep admission disabled until the authoritative run state clears.
      ? { ok: true, text: tr('终止请求已受理，等待执行退出和控制权确认。') }
      : { ok: false, text: tr('终止失败: {0}', { '0': resp.error ?? tr('未知') }) };
  } catch (err) {
    if (generation === terminateGeneration && busy.value) {
      ctlNote.value = { ok: false, text: tr('终止请求失败: {0}', { '0': errMsg(err) }) };
    }
  } finally {
    if (generation === terminateGeneration) terminating.value = false;
  }
}

const terminateDisabled = computed(() => terminating.value || (terminationAck.value && !paused.value));
const pauseDisabled = computed(() => !busy.value || pausing.value || terminating.value || terminationAck.value);
const activeTaskControls = computed<ActiveTaskControls | undefined>(() => {
  if (!busy.value || !props.snapshot?.active_task_id) return;
  return {
    paused: paused.value, pausePending: pausing.value, pauseDisabled: pauseDisabled.value,
    terminationLabel: terminating.value ? '终止中…' : terminationAck.value && !paused.value ? '停止确认中' : '终止',
    terminateDisabled: terminateDisabled.value, togglePause, terminate: terminateRun, note: ctlNote.value?.text ?? null,
  };
});
defineExpose({ activeTaskControls });

// ---- 接管（模型驱动 ⇄ 人工遥操，可逆切换）：仅模型 run 可见。接管时模型原地
// 悬停、厂商遥操任务接管机械臂（任务队列 / 判定 / 录制全程不变）；再点「取消
// 接管」无缝恢复模型驱动（未开主从跟随时主臂随矩阵回落自然归位）。

const executionScheme = computed(() => props.snapshot?.active_execution_scheme ?? null);
// ---- 归位判断·实时归位带（本 run 开了归位判断才有）——两种口径：
// 位姿球模式（标定过球心）= 两臂末端位置到球心距离；关节零位模式（未标定）
// = 臂身电机零位带（底座旋转电机豁免）。鼠标不用翻 watcher.log 就看得见
// 「还差多少进带」。
const homeZone = computed(() => props.snapshot?.active_home_zone ?? null);
const homeZoneClass = computed(() =>
  homeZone.value === 'at_home' ? 'ok'
  : homeZone.value === 'tween' ? 'warn'
  : homeZone.value === 'far' ? 'err'
  : 'muted');
const homeZoneText = computed(() =>
  homeZone.value === 'at_home' ? tr('归位带内')
  : homeZone.value === 'tween' ? tr('中间带·未完全收回')
  : homeZone.value === 'far' ? tr('远离 home 区')
  : tr('读数失败'));
/** 底座 L/R 豁免读数（仅关节零位模式）：从 homeWorstText 拆出的独立段——底座
 *  不属于任一臂，按臂分行渲染时分行块尾单独成行（fix F6：分行压住 worst 行后
 *  底座角度读数从卡上消失）；老服务器回退路径仍由 homeWorstText 原样带出。 */
const homeBaseText = computed(() => {
  const s = props.snapshot;
  // 与 homeWorstText 同闸：位姿球模式无底座分量；无最大偏差读数 = 无零位模式数据。
  if (s?.active_home_pos_err_cm != null || !s?.active_home_max_deg) return '';
  const base = s.active_home_base_deg;
  if (!base) return '';
  return tr('底座 L{0}° R{1}°（豁免）', { '0': base.left ?? '—', '1': base.right ?? '—' });
});
const homeWorstText = computed(() => {
  const s = props.snapshot;
  const w = s?.active_home_worst;
  // 位姿球模式：偏差以厘米计（active_home_pos_err_cm 在场即本模式）。
  if (s?.active_home_pos_err_cm != null) {
    const parts = [tr('最大位置偏差 {0}cm', { '0': s.active_home_pos_err_cm })];
    if (w?.side) parts.push(tr('{0}臂末端', { '0': w.side === 'left' ? tr('左') : tr('右') }));
    if (s.active_home_judge_pos_tol_m != null) {
      parts.push(tr('球半径 {0}cm', { '0': (s.active_home_judge_pos_tol_m * 100).toFixed(1) }));
    }
    parts.push(tr('按位姿球'));
    return parts.join(' · ');
  }
  if (!s?.active_home_max_deg) return '';
  const parts = [tr('最大偏差 {0}°', { '0': s.active_home_max_deg })];
  if (w?.joint != null) {
    parts.push(tr('{0}臂 J{1} {2}°', { '0': w.side === 'left' ? tr('左') : tr('右'), '1': w.joint, '2': w.deg }));
  }
  // 底座段已拆为 homeBaseText；老服务器（无按臂分行）在此原样渲染同一文本。
  if (homeBaseText.value) parts.push(homeBaseText.value);
  parts.push(tr('按零位基准'));
  return parts.join(' · ');
});
// ---- 按臂实时归位状态（判定带 + 距离共用一个固定表格）：trigger 须双臂
// 同时在带内；页面把每一臂的状态和距离放进固定格子，避免长文案改变布局。
interface HomeArmCell {
  key: string;
  side: 'left' | 'right';
  sideLabel: string;
  cls: string;
  zoneLabel: string;
  distanceLabel: string;
  text: string;
}
const homeArms = computed(() => {
  const arms = props.snapshot?.active_home_arms;
  if (!Array.isArray(arms) || !arms.length) return null;
  // 渲染顺序钉左→右（与操作台机位一致），忽略未知侧。
  return [arms.find((a) => a.side === 'left'), arms.find((a) => a.side === 'right')]
    .filter((a): a is NonNullable<typeof a> => !!a);
});
const homeRadiusCm = computed(() => {
  const meters = props.snapshot?.active_home_judge_pos_tol_m;
  if (meters != null) return meters * 100;
  const armTolerance = homeArms.value?.find((arm) => arm.tolerance_cm != null)?.tolerance_cm;
  return armTolerance ?? null;
});
const homeArmCells = computed<HomeArmCell[]>(() => {
  const arms = homeArms.value;
  if (!arms) return [];
  return arms.map((a) => {
    const side = a.side === 'left' ? tr('左臂') : tr('右臂');
    if (!a.valid) {
      return {
        key: a.side, side: a.side as 'left' | 'right', sideLabel: side,
        cls: 'muted', zoneLabel: tr('读数失败'), distanceLabel: '—', text: side + tr(' 读数失败'),
      };
    }
    const cls = a.zone === 'at_home' ? 'ok' : a.zone === 'tween' ? 'warn'
      : a.zone === 'far' ? 'err' : 'muted';
    const zoneLabel = a.zone === 'at_home' ? tr('带内')
      : a.zone === 'tween' ? tr('中间带')
        : a.zone === 'far' ? tr('远离') : tr('未知');
    if (a.distance_cm != null) {
      // 位姿球模式：末端位置到球心距离 vs 球半径。
      const detail = a.in_band
        ? tr('距球心 ') + a.distance_cm + 'cm'
        : tr('距球心 ') + a.distance_cm + 'cm';
      return {
        key: a.side, side: a.side as 'left' | 'right', sideLabel: side, cls,
        zoneLabel, distanceLabel: `${a.distance_cm} cm`,
        text: a.in_band ? side + tr(' 已归位 · ') + detail : side + tr(' 未归位 · ') + detail,
      };
    }
    // 关节零位模式：臂身最偏电机与容差（底座已豁免，独立展示在分行块尾的底座行）。
    const dev = a.max_dev_deg != null ? 'J' + (a.worst_joint ?? '?') + ' ' + a.max_dev_deg + '°' : '';
    const detail = a.in_band
      ? (dev ? tr('最偏 ') + dev : '')
      : (dev ? dev + tr('，容差 ') + (a.tolerance_deg ?? '?') + '°' : '');
    return {
      key: a.side, side: a.side as 'left' | 'right', sideLabel: side, cls,
      zoneLabel, distanceLabel: dev ? `${a.max_dev_deg}°` : '—',
      text: (a.in_band ? side + tr(' 已归位') : side + tr(' 未归位')) + (detail ? ' · ' + detail : ''),
    };
  });
});
const homeRightArm = computed(() => homeArmCells.value.find((arm) => arm.side === 'right') ?? null);
const homeLeftArm = computed(() => homeArmCells.value.find((arm) => arm.side === 'left') ?? null);
/** 聚合芯片的口径修正：双臂有效才分带；任一臂失联不再虚报 at_home
 *  （与触发语义同源）。arms 在场且聚合 zone 为 null = 一臂失联（芯片如实
 *  标「一臂失联」，不是迷惑性的「读数失败」）。 */
const homeZoneTextArmed = computed(() => {
  if (homeZone.value != null || !homeArms.value) return homeZoneText.value;
  return homeArms.value.some((a) => a.valid) ? tr('一臂失联') : tr('读数失败');
});
const takeoverPhase = computed(() => props.snapshot?.takeover?.phase ?? null);
const takeoverActive = computed(() => takeoverPhase.value === 'active');
const takingOver = computed(() => takeoverPhase.value === 'requested');
const replayAdjusting = computed(() => takeoverPhase.value === 'replay');
const takeoverFailed = computed(() => takeoverPhase.value === 'failed');
// modal 接管理由门（mistake 弹窗同构「先停再输入」）：哨兵已落、机械臂原地悬停，
// 服务端正等弹窗提交理由；遥操在理由送达前不会拉起。
const takeoverAwaiting = computed(
  () => !!props.snapshot?.busy
    && props.snapshot?.takeover?.awaiting_reason === true
    && (takeoverPhase.value === 'requested' || takeoverPhase.value === 'replay'),
);
const masterFollow = computed(() => props.snapshot?.active_master_follow === true);
const replayStatus = computed(() => props.snapshot?.takeover ?? null);
const replayCursorText = computed(() => {
  const status = replayStatus.value;
  if (!status || status.cursor_index == null || status.cursor_total == null) return '';
  const current = Math.round(status.cursor_index);
  const total = Math.max(0, status.cursor_total - 1);
  const direction = status.direction === 'backward' ? tr('回退') : status.direction === 'forward' ? tr('前进') : tr('保持');
  const edge = status.at_earliest ? tr(' · 已到起点') : status.at_latest ? tr(' · 已到接管点') : '';
  return tr('轨迹 {0}/{1} · {2}{3}', { '0': current, '1': total, '2': direction, '3': edge });
});
/** 模型驱动的活动 run 才提供接管入口（manual run 本就是人工；旧服务器无此字段按可接管显示由服务端 409 兜）。 */
const showTakeover = computed(
  () => busy.value && (!executionScheme.value || executionScheme.value === 'model'),
);
const takeoverRequesting = ref(false);
const takeoverCancelCooling = ref(false);
watch(
  [takeoverPhase, () => props.snapshot?.takeover?.session_id] as const,
  ([phase]) => {
    if (phase !== 'replay') takeoverCancelCooling.value = false;
  },
  { immediate: true },
);
const takeoverButtonText = computed(() => {
  // The control stream publishes the requested phase as soon as the command
  // is admitted.  Surface that acknowledgement immediately instead of leaving
  // the button as an indeterminate spinner while the vendor teleoperation RPC
  // finishes (which is intentionally much slower than the UI acknowledgement).
  if (takeoverRequesting.value && takingOver.value) return tr('✓ 已受理 · 交接中…');
  if (takeoverRequesting.value && takeoverActive.value) return tr('✓ 已受理 · 恢复中…');
  if (takeoverRequesting.value) return tr('请求中…');
  if (takeoverActive.value) return tr('↩ 取消接管（恢复模型驱动）');
  if (takeoverAwaiting.value) return tr('✍ 等接管理由（弹窗提交/取消）');
  if (replayAdjusting.value) return tr('✓ 确认位置并正式接管');
  if (takingOver.value) return tr('正在直接接管…（点击可取消）');
  return tr('🕹 接管（人工遥操）');
});
const takeoverHint = computed(() => {
  if (takeoverAwaiting.value) {
    return tr('理由必填已开启：机械臂已原地悬停，弹窗里填理由提交后才正式交权（关闭「理由必填」就不会有这个弹窗——非必填接管不弹窗、直接交权）。弹窗期间手柄仅 SW2=确认 / SW1=取消，物理接管键与回放搓动轴暂停。');
  }
  if (takeoverActive.value) {
    return tr('人工遥操中：双臂已立即接管、机械臂可直接运动；左右夹爪仍分别保持接管前的真实开度，对应扳机实际移到当时匹配值 ±5% 内才接通该侧夹爪。主从双臂默认跟随厂商人工遥操方向（扣下=闭合），可在 System 0 反转。');
  }
  if (takingOver.value) {
    return masterFollow.value
      ? tr('主从跟随已开启，模型与 Watcher 已联动暂停；按钮请求将直接交权，不等待扳机，Watcher 随即自动恢复。')
      : tr('主臂正在映射到从臂当前位置，模型与 Watcher 已联动暂停；到位后立即交权，不等待扳机，Watcher 随即自动恢复。');
  }
  if (replayAdjusting.value) {
    const keyboard = parallelPaneVisible.value
      ? tr('理由面板打开期间键盘优先给理由打字（手柄摇杆照常搓动）；关闭面板后')
      : '';
    return tr('轨迹回放调整中：{0}右手柄摇杆或键盘 ←/→ 控制回退/前进；按住会逐渐加速，松开停止。机械臂会平滑移动到选中的历史位置。再次按接管按钮才正式进入人工遥操。', { '0': keyboard });
  }
  if (takingOver.value) return tr('模型正原地悬停交出机械臂…点击可取消，立即回模型驱动。');
  if (takeoverFailed.value) {
    return tr('上次接管失败（{0}），模型已自动恢复驱动，可再次接管。', { '0': props.snapshot?.takeover?.error ?? tr('未知') });
  }
  return tr('可点击此处，或短按右手柄摇杆按键直接接管；不检查左右扳机。再次点击/按键即可取消。两种按钮入口共用同一接管状态。');
});

// ---- 接管理由面板：modal 弹窗与并行浮窗/弹窗共用 TakeoverReasonPane ----------
// modal（接管理由必填开）：快照 takeover.awaiting_reason → 理由弹窗（mistake
//   同构，壳按 takeoverPrefs 吐司/整页偏好），提交理由才解除服务端扣门、
//   正式交权；取消接管走显式 action=cancel。必填 = 弹窗的唯一触发源
//   （服务端 awaiting_reason 只由「接管理由必填」驱动，与 parallel_reason
//   无关）。
// parallel（回放调整期并行补录）：接管回放开启 + 并行输入开 + 理由非必填
//   时，回放调整相位弹出补录面板——边调整边补录；按 humanInteraction 的
//   shouldShowTakeoverReasonPane 快照口径判定（与服务端同一个真值表）。
const parallelPaneOpen = computed(() => shouldShowTakeoverReasonPane(props.snapshot));
// 「接管等效判定」本 run 读数（modal 弹窗主文案用）：active_* 键存准——老服务器
// 无键 → on=null（按「等效关/未知」的中性文案，不声称等效任何判定）。
const takeoverEquivalent = computed(() => {
  const snap = (props.snapshot ?? {}) as Record<string, unknown>;
  const known = snap.active_takeover_judge_equivalent != null
    || snap.takeover_judge_equivalent != null;
  const eq = takeoverJudgeEquivalent(props.snapshot);
  return { on: known ? eq.on : null, state: eq.state };
});
// modal 接管理由弹窗与 mistake 弹窗同一套实体键交互：同步给服务端后，手柄
// 全部输入归弹窗映射——SW2=确认提交接管 / SW1=取消接管的边沿转成一次性事件，
// 物理接管键与回放搓动轴在弹窗期间暂停（服务端 on_joystick 弹窗模式一律吞
// 掉；键盘 ←/→ 同步在 queueReplayAxis 抑制）。边沿经快照回灌进 pane 的
// buttonSeq/buttonAction，由 pane 自己消费（与 HumanJudgePanel 同构）。
// source 必须是「多个独立 getter」而不是「一个返回新数组的 getter」：后者每次
// snapshot 轮询换新对象都会让数组换新引用，于是每拍都 POST 一次 /human-dialog
// （2026-09-11 实测：一次 50 秒的 run 灌进 430 条「关闭弹窗」把事件流刷屏）。
watch(
  [takeoverAwaiting, () => props.snapshot?.active_task_id ?? null] as const,
  ([open, taskId]) => {
    void props.client
      .humanDialog(open, open ? 'takeover' : null, taskId ?? null)
      .catch(() => undefined);
  },
  { immediate: true },
);

// 手动收起后本次接管会话不再自动弹——下一个接管会话（session_id 变化）自动重获。
const parallelPaneDismissed = ref<string | null>(null);
const parallelPaneVisible = computed(
  () => parallelPaneOpen.value
    && parallelPaneDismissed.value !== (props.snapshot?.takeover?.session_id ?? null),
);
function dismissParallelPane(): void {
  parallelPaneDismissed.value = props.snapshot?.takeover?.session_id ?? '';
}


async function takeoverRun() {
  if (takeoverRequesting.value || !showTakeover.value) return;
  takeoverRequesting.value = true;
  // 接管是模型驱动 ⇄ 人工遥操的可逆切换：同一按钮两种语义，如实按当前相位记名。
  reportUiButton(props.client, takeoverActive.value ? '取消接管' : '接管', {
    context: 'current-task-card',
    phase: takeoverPhase.value,
  });
  try {
    const resp = takeoverActive.value
      ? await props.client.takeoverCancel()
      : await props.client.takeover();
    if (takeoverActive.value && !resp.ok) {
      const fresh = await props.client.healthz().catch(() => null);
      if ((fresh?.takeover?.phase as string | undefined) === 'idle' || fresh?.busy === false) {
        ctlNote.value = { ok: true, text: tr('已取消接管') };
        return;
      }
    }
    const notes: Record<string, string> = {
      requested: tr('接管已受理：模型与 Watcher 已联动暂停，机械臂收手/主臂到位后立即交权，不等待扳机，Watcher 自动恢复。'),
      replay: tr('已进入轨迹回放调整：摇杆左/右回退或前进，再按一次接管按钮正式接管。'),
      cancelled: tr('已取消接管：模型未交出机械臂，立即恢复驱动。'),
      resumed_model: tr('已取消接管：遥操已退出，模型无缝恢复驱动。'),
    };
    ctlNote.value = resp.ok
      ? { ok: true, text: notes[resp.takeover ?? ''] ?? tr('操作完成。') }
      : { ok: false, text: tr('接管操作失败: {0}', { '0': resp.error ?? tr('未知') }) };
  } catch (err) {
    ctlNote.value = { ok: false, text: tr('接管请求失败: {0}', { '0': errMsg(err) }) };
  } finally {
    takeoverRequesting.value = false;
  }
}

async function cancelReplayTakeover(): Promise<void> {
  if (takeoverRequesting.value || takeoverCancelCooling.value || !showTakeover.value) return;
  takeoverRequesting.value = true;
  reportUiButton(props.client, '取消接管', {
    context: 'current-task-card',
    phase: takeoverPhase.value,
  });
  try {
    const resp = await props.client.takeoverCancel();
    if (!resp.ok) {
      // A replay cancel can race the backend's phase transition. If the
      // fresh snapshot is already idle, the requested cancellation succeeded.
      const fresh = await props.client.healthz().catch(() => null);
      if ((fresh?.takeover?.phase as string | undefined) === 'idle' || fresh?.busy === false) {
        ctlNote.value = { ok: true, text: tr('已取消接管') };
        takeoverCancelCooling.value = true;
        return;
      }
      ctlNote.value = { ok: false, text: tr('取消接管失败: {0}', { '0': resp.error ?? tr('未知') }) };
      return;
    }
    ctlNote.value = { ok: true, text: tr('已取消接管') };
    takeoverCancelCooling.value = true;
  } catch (err) {
    ctlNote.value = { ok: false, text: tr('取消接管请求失败: {0}', { '0': errMsg(err) }) };
  } finally {
    takeoverRequesting.value = false;
  }
}

// 回放阶段：键盘 ←/→ 等效于右手柄水平轴。按住持续发送，松开回中。
// 只在 replay 相位拦截，避免影响输入框、正式遥操和其它页面快捷键。
const replayKeys = new Set<'ArrowLeft' | 'ArrowRight'>();
let replayKeyTimer: number | undefined;
let replayKeyAxis = 0;

function isReplayEditableTarget(target: EventTarget | null): boolean {
  const el = target instanceof HTMLElement ? target : null;
  if (!el) return false;
  const tag = el.tagName.toLowerCase();
  return tag === 'input' || tag === 'textarea' || tag === 'select' || el.isContentEditable;
}

// 键盘是否被理由输入保留（优先给打字）：modal 扣门弹窗或并行理由面板可见
// 期间为 true。此时 ←/→ 不搓动回放——手柄摇杆轴走服务端 on_joystick 不中断，
// 仅键盘让位；面板收掉且仍在 replay 相位，键盘自动恢复搓动。
const replayKeyboardReserved = computed(
  () => takeoverAwaiting.value || parallelPaneVisible.value,
);

function queueReplayAxis(axis: number, force = false): void {
  // 理由输入期间（modal 扣门 / 并行面板可见）键盘轴抑制——手柄轴同款（服务端
  // on_joystick 弹窗模式已吞 modal 期；并行面板只保留键盘，不碰手柄）。
  // force 仅供「松手回中」帧用：面板在按键按住期间弹出时，中轴 0 必须送达，
  // 否则后端会等蛇口中性超时才发现摇杆已松开。
  if (!force && replayKeyboardReserved.value) return;
  // The second takeover click can race the last keyup; a 409 is expected then.
  void props.client.replayAxis(axis).catch(() => {});
}

function currentReplayKeyAxis(): number {
  // If both are held, let right win deterministically until it is released.
  return replayKeys.has('ArrowRight') ? 1 : replayKeys.has('ArrowLeft') ? -1 : 0;
}

function stopReplayKeyHold(): void {
  if (replayKeyTimer !== undefined) {
    window.clearInterval(replayKeyTimer);
    replayKeyTimer = undefined;
  }
  if (replayKeyAxis !== 0) {
    replayKeyAxis = 0;
    // 中轴帧不受理由面板抑制：按住中被面板抢占键盘时也要把 0 送到。
    queueReplayAxis(0, true);
  }
}

function updateReplayKeyHold(): void {
  if (!replayAdjusting.value) {
    replayKeys.clear();
    stopReplayKeyHold();
    return;
  }
  const nextAxis = currentReplayKeyAxis();
  if (nextAxis === replayKeyAxis) return;
  replayKeyAxis = nextAxis;
  queueReplayAxis(nextAxis);
  if (nextAxis === 0) {
    stopReplayKeyHold();
    return;
  }
  if (replayKeyTimer !== undefined) window.clearInterval(replayKeyTimer);
  // 100ms is below the backend neutral timeout; the motion worker still owns
  // acceleration and command timing, while this keeps a held key alive.
  replayKeyTimer = window.setInterval(() => {
    if (replayAdjusting.value) queueReplayAxis(replayKeyAxis);
    else stopReplayKeyHold();
  }, 100);
}

function onReplayKeyDown(event: KeyboardEvent): void {
  // 理由弹窗（modal/并行面板）未结束 = 可能要打字，键盘优先给输入用，
  // replay 相位的 ←/→ 搓动整体让位；面板收掉仍在回放调整时自动恢复。
  if (!replayAdjusting.value || replayKeyboardReserved.value
    || isReplayEditableTarget(event.target)) return;
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
  event.preventDefault();
  replayKeys.add(event.key);
  updateReplayKeyHold();
  // 键盘交互记进系统事件流（best-effort）：按住会连发 keydown（event.repeat），
  // 只在真正按下那一次上报，不刷屏。
  if (!event.repeat) {
    reportUiKey(props.client, {
      key: event.key,
      code: event.code,
      action: event.key === 'ArrowLeft' ? '回放调整 · 后退' : '回放调整 · 前进',
      context: 'takeover-replay',
      data: { axis: event.key === 'ArrowLeft' ? -1 : 1 },
    });
  }
}

function onReplayKeyUp(event: KeyboardEvent): void {
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
  replayKeys.delete(event.key);
  if (replayAdjusting.value) updateReplayKeyHold();
  else stopReplayKeyHold();
}

function onReplayWindowBlur(): void {
  replayKeys.clear();
  stopReplayKeyHold();
}

onMounted(() => {
  window.addEventListener('keydown', onReplayKeyDown);
  window.addEventListener('keyup', onReplayKeyUp);
  window.addEventListener('blur', onReplayWindowBlur);
});
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onReplayKeyDown);
  window.removeEventListener('keyup', onReplayKeyUp);
  window.removeEventListener('blur', onReplayWindowBlur);
  onReplayWindowBlur();
});

watch(replayAdjusting, (active) => {
  if (!active) {
    replayKeys.clear();
    stopReplayKeyHold();
  }
});

// 理由面板中途打开（如正按着 ←/→ 时接管会话切入并行补录）：立即松轴、
// 丢弃按键状态——键盘交还给理由输入；面板收掉后重新按键即可继续搓动。
watch(replayKeyboardReserved, (reserved) => {
  if (reserved) {
    replayKeys.clear();
    stopReplayKeyHold();
  }
});

// ---- safety state (关节回零 lives in DeviceControls, next to 安全停止) — the card
// only reflects the zeroing lock: the run button and the status chip.

const zeroing = computed(() => props.snapshot?.zeroing?.active ?? false);
const homeClock = ref(Date.now());
watch(zeroing, (active, _, onCleanup) => {
  if (!active) return;
  homeClock.value = Date.now();
  const timer = window.setInterval(() => { homeClock.value = Date.now(); }, 1000);
  onCleanup(() => window.clearInterval(timer));
}, { immediate: true });
const homeWait = computed(() => {
  const start = props.snapshot?.zeroing?.started_at;
  return start == null ? null : Math.max(0, Math.floor(homeClock.value / 1000 - start));
});
const homeFailure = computed(() => {
  const status = props.snapshot?.zeroing;
  if (busy.value || status?.active || !status?.error) return undefined;
  const label = /ReturnHome (arms did not converge|arrival could not be confirmed)/.test(status.error)
    ? tr('RAP 未确认机械臂到达回零位置') : tr('上次回零未完成');
  return { label, error: status.error, seconds: status.elapsed_ms == null ? null : Math.round(status.elapsed_ms / 1000) };
});
</script>

<template>
  <section class="current-task" :class="{ 'compact-control': compact, 'full-control': !compact, 'in-dock': inDock, 'agent-task': agentWorkspace }">
    <div v-if="!compact" class="head">
      <h3 v-if="!inDock">{{ tr('任务控制') }}</h3>
      <span class="status" :class="snapshot?.busy ? 'busy' : 'idle'">{{ statusText }}</span>
    </div>

    <p v-if="!busy && actionStop" class="action-stop" :class="actionStop.tone" role="status">{{ tr('上次运行：') }}{{ actionStop.text }}</p>

    <p v-if="agentWorkspace && brainStreaming === true && !busy && !runAdmissionBlocked(snapshot)" class="agent-reply-note">{{ tr('Agent 正在整理思路，执行进展会显示在这里。') }}</p>

    <!-- Keep run controls above task details in both workspaces. -->
    <ExecutionStatus :snapshot="snapshot" :stopping="terminating || terminationAck" :details-only="!compact" :phase-note="!agentWorkspace || !busy" :compact="compact" :ready="canRunCtl" :idle-detail="''">
      <template #controls>
        <div class="actions">
          <button
            class="run-btn primary-action-btn"
            :class="{ terminate: busy }"
            :title="busy ? tr('终止当前任务并执行收尾') : startReason ?? undefined"
            :aria-disabled="!busy && !!startReason ? 'true' : undefined"
            :aria-describedby="!busy && startReason && explainStart ? startHintId : undefined"
            :disabled="busy && terminateDisabled"
            @click="busy ? terminateRun() : submitRun()"
          >
            {{ busy
              ? (terminating ? tr('终止中…') : terminationAck && !paused ? tr('停止确认中') : tr(compact ? '终止执行' : '✕ 终止'))
              : runText }}
          </button>
          <button v-if="busy || !compact" class="pause-btn" :class="{ resume: paused }" :disabled="pauseDisabled" @click="togglePause">
            {{ pausing ? '…' : paused ? tr('▶ 继续') : tr('⏸ 暂停') }}
          </button>
        </div>
      </template>
      <template #details>
        <component :is="compact ? 'details' : 'div'" v-if="snapshot?.busy" class="task-details">
          <summary v-if="compact">{{ tr('任务详情与调整') }}</summary>
          <div class="task-body">
            <LivePlanInstructions
              :client="client"
              :snapshot="snapshot"
              :instruction="snapshot.active_plan?.current_instruction ?? instructionText"
              :instruction-label="instructionLabel"
              :read-only="readOnlyDetails"
              :compact="compact"
            />
            <div class="task-context">
              <div class="kv source-row">
                <span>{{ tr('来源') }}</span>
                <strong>
                  <span class="source-name">{{ sourceText }}</span>
                  <span v-if="humanWatcher" class="mode-chip human">{{ tr('人工判定') }}</span>
                  <span v-else-if="rulesWatcher" class="mode-chip human">{{ tr('规则判定') }}</span>
                  <span v-if="monitorActive" class="mode-chip monitor" :title="monitorTitle">{{ tr('监视中') }}</span>
                </strong>
              </div>
              <div v-if="snapshot.active_home_judge" class="kv home-judge-row">
                <!-- 位姿判断固定表格：两臂列宽不随文案变化，判断带与距离同框、同源着色。 -->
                <div class="home-judge-box" :class="`home-${homeZoneClass}`" :title="homeZoneTextArmed">
                  <div class="home-judge-grid">
                    <span class="home-judge-corner">{{ tr('位姿') }}</span>
                    <span class="home-judge-head">{{ tr('右臂') }}</span>
                    <span class="home-judge-head">{{ tr('左臂') }}</span>
                    <span class="home-judge-label">{{ tr('判断带') }}</span>
                    <span class="home-judge-value" :class="`home-${homeRightArm?.cls ?? 'muted'}`">{{ homeRightArm?.zoneLabel ?? '—' }}</span>
                    <span class="home-judge-value" :class="`home-${homeLeftArm?.cls ?? 'muted'}`">{{ homeLeftArm?.zoneLabel ?? '—' }}</span>
                    <span class="home-judge-label">{{ tr('距离') }}</span>
                    <span class="home-judge-value" :class="`home-${homeRightArm?.cls ?? 'muted'}`">{{ homeRightArm?.distanceLabel ?? '—' }}</span>
                    <span class="home-judge-value" :class="`home-${homeLeftArm?.cls ?? 'muted'}`">{{ homeLeftArm?.distanceLabel ?? '—' }}</span>
                  </div>
                  <div v-if="homeRadiusCm != null || homeBaseText || (!homeArmCells.length && homeWorstText)" class="home-judge-foot">
                    <span v-if="homeRadiusCm != null" class="home-radius">{{ tr('半径') }} {{ homeRadiusCm.toFixed(0) }} cm</span>
                    <span v-if="homeBaseText" class="home-worst">{{ homeBaseText }}</span>
                    <span v-if="!homeArmCells.length && homeWorstText" class="home-worst">{{ homeWorstText }}</span>
                  </div>
                </div>
              </div>
              <component :is="agentWorkspace ? 'details' : 'div'" v-if="!readOnlyDetails" class="task-technical">
                <summary v-if="agentWorkspace">{{ tr('配置详情') }}</summary>
                <div class="meta">
                  <span v-if="snapshot.active_task_id">{{ tr('任务') }} {{ snapshot.active_task_id }}</span>
                  <span v-if="snapshot.active_vla_backend">VLA {{ snapshot.active_vla_backend }}</span>
                  <span v-if="snapshot.active_vla_prompt_variant">prompt {{ snapshot.active_vla_prompt_variant }}</span>
                  <span v-if="snapshot.active_cycles">cycles {{ snapshot.active_cycles }}</span>
                </div>
              </component>
            </div>
          </div>
        </component>
      </template>
    </ExecutionStatus>
    <!-- 接管（运动执行方案=模型 的活动 run，可逆切换）：模型原地悬停、厂商遥操
         任务接管机械臂；任务队列 / 判定 / 录制全程不变。active 时按钮翻为「取消
         接管」——再点无缝恢复模型驱动，run 收尾（终止/判定终局）自动退出遥操。 -->
    <div v-if="showTakeover" class="takeover-row" :class="{ active: takeoverActive }">
      <button
        class="takeover-btn"
        :class="{ release: takeoverActive }"
        :title="takeoverHint"
        :disabled="takeoverRequesting || (replayAdjusting && takeoverCancelCooling)"
        @click="takeoverRun"
      >
        {{ takeoverButtonText }}
      </button>
      <button
        v-if="replayAdjusting"
        class="takeover-cancel-btn"
        :disabled="takeoverRequesting || takeoverCancelCooling"
        @click="cancelReplayTakeover"
      >
        {{ tr('✕ 取消接管') }}
      </button>
      <span class="takeover-hint">{{ takeoverHint }}</span>
    </div>
    <div v-if="replayAdjusting && replayCursorText" class="replay-control-status">
      {{ replayCursorText }}<span v-if="replayStatus?.trajectory_point_count != null"> {{ tr('· 共') }} {{ replayStatus.trajectory_point_count }} {{ tr('点') }}</span>
    </div>
    <div v-if="zeroing" class="ctl-note zeroing-note">
      {{ homeWait === null ? tr('等待回位完成') : tr('回零已等待 {0} 秒', { 0: homeWait }) }}
    </div>
    <details v-else-if="homeFailure" class="ctl-note err">
      <summary>
        {{ homeFailure.label }}<span v-if="homeFailure.seconds !== null"> · {{ tr('用时 {0} 秒', { 0: homeFailure.seconds }) }}</span>
      </summary>
      <div>{{ homeFailure.error }}</div>
    </details>
    <div v-if="!busy && startReason && explainStart" :id="startHintId" class="ctl-note err" role="status">{{ startReason }}</div>
    <div v-if="formNote" class="ctl-note" :class="formNote.ok ? 'ok' : 'err'">{{ formNote.text }}</div>
    <div v-if="ctlNote" class="ctl-note" :class="ctlNote.ok ? 'ok' : 'err'">{{ ctlNote.text }}</div>

    <!-- 接管理由面板：一套 TakeoverReasonPane——modal（mistake 同构，整页弹窗、
         提交解扣门才交权）；并行（toast=on 静默浮窗右上角 / toast=off 整页
         弹窗，autoSend=on 识别完自动补录）。 -->
    <TakeoverReasonPane
      v-if="takeoverAwaiting"
      :client="props.client"
      :task-id="props.snapshot?.active_task_id ?? null"
      mode="modal"
      :live="takeoverAwaiting"
      :equivalent="takeoverEquivalent.on"
      :equivalent-state="takeoverEquivalent.state"
      :button-seq="props.snapshot?.active_human_dialog?.kind === 'takeover'
        ? (props.snapshot?.active_human_dialog?.button_seq ?? null) : null"
      :button-action="props.snapshot?.active_human_dialog?.kind === 'takeover'
        ? (props.snapshot?.active_human_dialog?.button_action ?? null) : null"
    />
    <TakeoverReasonPane
      v-if="parallelPaneVisible"
      :client="props.client"
      :task-id="props.snapshot?.active_task_id ?? null"
      mode="parallel"
      :live="parallelPaneVisible"
      @close="dismissParallelPane"
    />
  </section>
</template>

<style scoped>
.action-stop { margin: 10px 0; padding: 10px 12px; border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); background: var(--xr-surface-soft); color: var(--xr-text-soft); font-size: 12px; line-height: 1.65; }
.action-stop.warn { background: var(--xr-warn-surface); border-color: var(--xr-warn-line); color: var(--xr-warn); }
.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
h3 {
  margin: 0;
  font-size: var(--xr-fs-title);
  color: var(--xr-text-soft);
  font-weight: 600;
}
.status {
  font-size: var(--xr-fs-caption);
  border-radius: 999px;
  padding: 2px 8px;
}
.status.busy { color: var(--xr-action-strong); background: var(--xr-info-surface); }
.status.idle { color: var(--xr-text-2); background: var(--xr-surface-3); }
.kv {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: var(--xr-fs-body);
  color: var(--xr-text-soft);
  margin-bottom: 7px;
}
.kv > span { flex: none; white-space: nowrap; }
.kv strong {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px 6px;
  min-width: 0;
  color: var(--xr-text-strong);
  font-weight: 600;
  text-align: right;
}
.kv strong .mode-chip, .kv strong .home-arm, .kv strong .home-worst,
.kv strong .mode-note, .kv strong .home-radius { margin-left: 0; }
.mode-chip {
  margin-left: 6px;
  font-size: var(--xr-fs-micro);
  border-radius: 999px;
  padding: 1.5px 8px;
  font-weight: 600;
  white-space: nowrap;
  color: var(--xr-action-strong);
  background: var(--xr-info-surface);
}
.mode-chip.vla { color: var(--xr-warn); background: var(--xr-warn-surface); }
.mode-chip.watcher { color: var(--xr-violet); background: var(--xr-surface-soft); }
.mode-chip.human { color: var(--xr-accent-teal); background: var(--xr-teal-surface); }
/* Monitor 监视中（2026-09）：浅青底，与判定方式芯片同位。 */
.mode-chip.monitor { color: var(--xr-accent-teal); background: var(--xr-teal-surface); }
/* 归位带实时状态：位姿球（两臂末端落球）或关节零位（底座豁免、臂身带内）两档。 */
.mode-chip.home-ok { color: var(--xr-ok-strong); background: var(--xr-ok-surface); }
.mode-chip.home-warn { color: var(--xr-warn); background: var(--xr-warn-surface); }
.mode-chip.home-err { color: var(--xr-danger); background: var(--xr-danger-surface); }
.mode-chip.home-muted { color: var(--xr-text-2); background: var(--xr-line-soft); }
.home-worst { margin-left: 6px; color: var(--xr-text-2); font-size: var(--xr-fs-caption); font-weight: 500; }
/* 按臂分行实时归位状态（2026-10）：小芯片行，左臂/右臂各一枚。 */
.home-arm {
  margin-left: 6px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: var(--xr-fs-caption);
  font-weight: 600;
  white-space: nowrap;
}
.home-arm.home-ok { color: var(--xr-ok-strong); background: var(--xr-ok-surface); }
.home-arm.home-warn { color: var(--xr-warn); background: var(--xr-warn-surface); }
.home-arm.home-err { color: var(--xr-danger); background: var(--xr-danger-surface); }
.home-arm.home-muted { color: var(--xr-text-2); background: var(--xr-line-soft); }
.home-radius { display: block; margin: 3px 0 0 6px; color: var(--xr-text-2); font-size: var(--xr-fs-micro); font-weight: 600; }
/* 归位带行左固定信息列（2026-09-24 用户定调）：半径小字 + 状态短码片；
   短码片宽 96px 居中，三色随分带着色；标题即状态、颜色即判断。 */
.home-left {
  width: 108px;
  min-width: 108px;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 3px;
  padding-top: 1px;
}
.zone-pill {
  width: 100%; box-sizing: border-box; text-align: center;
  padding: 1px 6px; border-radius: 999px;
  font-size: var(--xr-fs-micro); font-weight: 800; white-space: nowrap;
  color: var(--xr-ok-strong); background: var(--xr-ok-surface);
}
.zone-pill.home-warn { color: var(--xr-warn); background: var(--xr-warn-surface); }
.zone-pill.home-err { color: var(--xr-danger); background: var(--xr-danger-surface); }
.zone-pill.home-muted { color: var(--xr-text-2); background: var(--xr-line-soft); }
.source-row {
  display: grid;
  grid-template-columns: 34px minmax(0, 1fr);
  align-items: center;
  gap: 8px;
}
.source-row strong {
  min-width: 0;
  justify-content: flex-end;
  flex-wrap: wrap;
}
.source-row strong > :first-child {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.home-judge-row {
  display: grid;
  grid-template-columns: 108px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  min-width: 0;
  padding: 4px 0;
}
.home-status {
  display: grid !important;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  grid-auto-rows: minmax(24px, auto);
  align-items: center;
  gap: 4px 6px;
  min-width: 0;
  text-align: center !important;
}
.home-status .home-arm {
  display: block;
  min-width: 0;
  width: 100%;
  box-sizing: border-box;
  margin-left: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: center;
}
.home-status .home-base,
.home-status .home-worst {
  grid-column: 1 / -1;
  min-width: 0;
  margin-left: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: center;
}
/* 位姿判断固定三列：左侧是指标，右侧两列固定对应右臂/左臂。
 * 判断带和距离同一块展示，单臂状态颜色同步到两行，内容长短不改变布局。 */
.home-judge-row {
  display: block;
  padding: 0;
}
.home-judge-box {
  min-width: 0;
  overflow: hidden;
  border: 1px solid var(--xr-line-control);
  border-left: 3px solid var(--xr-text-3);
  border-radius: 7px;
  background: var(--xr-surface-2);
}
.home-judge-box.home-ok { border-color: var(--xr-ok-line); border-left-color: var(--xr-ok); }
.home-judge-box.home-warn { border-color: var(--xr-warn-line); border-left-color: #d97706; }
.home-judge-box.home-err { border-color: var(--xr-danger-line); border-left-color: var(--xr-danger-strong); }
.home-judge-box.home-muted { border-color: var(--xr-line-control); border-left-color: var(--xr-text-3); }
.home-judge-grid {
  display: grid;
  grid-template-columns: 64px repeat(2, minmax(0, 1fr));
  align-items: stretch;
  min-width: 0;
}
.home-judge-corner,
.home-judge-head,
.home-judge-label,
.home-judge-value {
  min-width: 0;
  min-height: 25px;
  display: flex;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  padding: 3px 6px;
  border-right: 1px solid var(--xr-line-soft);
  border-bottom: 1px solid var(--xr-line-soft);
  font-size: var(--xr-fs-caption);
  line-height: 1.2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.home-judge-grid > :nth-child(3n) { border-right: 0; }
.home-judge-grid > :nth-last-child(-n + 3) { border-bottom: 0; }
.home-judge-corner,
.home-judge-label {
  justify-content: flex-start;
  color: var(--xr-text-2);
  font-weight: 700;
  background: var(--xr-surface-3);
}
.home-judge-head {
  color: var(--xr-text-strong);
  font-weight: 700;
  background: var(--xr-surface-soft);
}
.home-judge-value {
  color: var(--xr-text-strong);
  font-weight: 700;
  background: var(--xr-surface);
}
.home-judge-value.home-ok { color: var(--xr-ok-strong); background: var(--xr-ok-surface); }
.home-judge-value.home-warn { color: var(--xr-warn); background: var(--xr-warn-surface); }
.home-judge-value.home-err { color: var(--xr-danger); background: var(--xr-danger-surface); }
.home-judge-value.home-muted { color: var(--xr-text-2); background: var(--xr-line-soft); }
.home-judge-foot {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  padding: 3px 7px;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-micro);
  line-height: 1.25;
}
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  color: var(--xr-muted);
  font-size: var(--xr-fs-micro);
  overflow-wrap: anywhere;
}
.run-btn {
  flex: 1.2;
  background: var(--xr-action-fill);
  color: #fff;
  border: none;
  border-radius: 6px;
  padding: 9px 0;
  font-size: var(--xr-fs-title);
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.run-btn:hover:not(:disabled) {
  background: var(--xr-action-fill-hover);
}
.run-btn.terminate {
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
  border: 1px solid var(--xr-danger-line);
}
.run-btn.terminate:hover:not(:disabled) {
  background: var(--xr-danger-surface);
}
.run-btn:disabled {
  background: var(--xr-surface-2);
  color: var(--xr-text-2);
  cursor: default;
}
.pause-btn,
.term-btn {
  flex: 1;
  border-radius: 6px;
  padding: 9px 0;
  font-size: var(--xr-fs-title);
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.term-btn {
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
  border: 1px solid var(--xr-danger-line);
}
.term-btn:hover:not(:disabled) {
  background: var(--xr-danger-surface);
}
.takeover-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
}
.takeover-btn {
  flex: none;
  border-radius: 6px;
  padding: 8px 18px;
  font-size: var(--xr-fs-title);
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  background: var(--xr-surface-soft);
  color: var(--xr-accent-teal);
  border: 1px solid var(--xr-teal-line);
}
.takeover-btn:hover:not(:disabled) {
  background: var(--xr-teal-surface);
}
.takeover-btn:disabled {
  opacity: 0.55;
  cursor: default;
}
/* 已接管后按钮翻为「取消接管」——橙色系提示这是「交还模型」的方向性动作。 */
.takeover-btn.release {
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  border: 1px solid var(--xr-warn-line);
}
.takeover-btn.release:hover:not(:disabled) {
  background: var(--xr-warn-surface);
}
.takeover-cancel-btn {
  flex: none;
  border-radius: 6px;
  padding: 8px 12px;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  cursor: pointer;
  white-space: nowrap;
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
  border: 1px solid var(--xr-danger-line);
}
.takeover-cancel-btn:hover:not(:disabled) { background: var(--xr-danger-surface); }
.takeover-cancel-btn:disabled { opacity: .5; cursor: default; }
.takeover-hint {
  flex: 1;
  min-width: 0;
  font-size: var(--xr-fs-micro);
  line-height: 1.3;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.replay-control-status {
  margin: -3px 0 8px;
  padding: 5px 8px;
  border-left: 3px solid var(--xr-ok-line);
  color: var(--xr-ok-strong);
  background: var(--xr-surface-soft);
  font-size: var(--xr-fs-caption);
  font-variant-numeric: tabular-nums;
}
.takeover-row.active {
  background: var(--xr-surface-soft);
  color: var(--xr-accent-teal);
  border: 1px solid var(--xr-teal-line);
  border-radius: 6px;
  padding: 7px 10px;
  font-size: var(--xr-fs-body);
  font-weight: 600;
  line-height: 1.45;
}
.pause-btn:disabled,
.term-btn:disabled {
  opacity: 0.45;
  cursor: default;
}
.ctl-note {
  margin-top: 8px;
  font-size: var(--xr-fs-body);
  padding: 6px 10px;
  border-radius: 6px;
  word-break: break-all;
}
.zeroing-note {
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  border: 1px solid var(--xr-warn-line);
}
.ctl-note.ok {
  background: var(--xr-surface-soft);
  color: var(--xr-ok-strong);
  border: 1px solid var(--xr-ok-line);
}
.ctl-note.err {
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
  border: 1px solid var(--xr-danger-line);
}

.current-task {
  --task-section-gap: 10px;
  --xr-blue: var(--xr-action);
  --xr-blue-soft: var(--xr-blue-050);
  --xr-magenta: var(--xr-danger);
  --xr-magenta-soft: var(--xr-danger-surface);
  container-type: inline-size;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-content: start;
  min-width: 0;
  gap: var(--task-section-gap);
  padding: 10px 18px 16px;
  overflow-wrap: anywhere;
  border-bottom: 1px solid var(--xr-line);
}
.current-task.in-dock {
  border-bottom: 0;
  padding: var(--dock-content-padding, 12px);
}
.current-task.in-dock .status { white-space: normal; }
.current-task .head h3 {
  color: var(--xr-ink);
  font-size: var(--xr-fs-title);
  font-weight: 600;
}
.current-task .status {
  padding: 4px 10px;
  font-size: var(--xr-fs-micro);
  font-weight: 500;
  letter-spacing: 0;
}
.current-task .status.busy { color: var(--xr-blue); background: var(--xr-blue-soft); }
.current-task .status.idle { color: var(--xr-text-3); background: var(--xr-surface-soft); }
.task-body, .task-context {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--task-section-gap);
  min-width: 0;
}
.task-context { border-top: 1px solid var(--xr-line); padding-top: var(--task-section-gap); }
.current-task .kv { margin: 0; color: var(--xr-muted); font-size: var(--xr-fs-caption); }
.current-task .kv strong { color: var(--xr-ink); font-size: var(--xr-fs-body); }
.current-task .actions {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 112px), 1fr));
  gap: 8px;
  margin: 0;
}
.current-task .actions > button,
.current-task .takeover-btn {
  flex: none;
  width: auto;
  min-width: 0;
  min-height: 34px;
  border-radius: var(--xr-radius-sm);
  font-size: var(--xr-fs-body);
  font-weight: 600;
  line-height: 1.35;
  white-space: normal;
  overflow-wrap: anywhere;
  transition: background .15s ease, border-color .15s ease;
}
.current-task .actions > button:hover:not(:disabled),
.current-task .takeover-btn:hover:not(:disabled) { transform: none; }
.current-task .run-btn { background: var(--xr-blue); box-shadow: none; }
.current-task .run-btn:hover:not(:disabled, [aria-disabled='true']) { background: #2459dd; }
.current-task .run-btn:is(:disabled, [aria-disabled='true']) { cursor: help; background: var(--xr-surface-2); color: var(--xr-text-3); box-shadow: none; }
.current-task .pause-btn {
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  border: 1px solid var(--xr-warn-line);
}
.current-task .pause-btn:hover:not(:disabled) { background: var(--xr-warn-surface); }
.current-task .pause-btn.resume {
  background: var(--xr-surface-2);
  color: var(--xr-ok-strong);
  border-color: var(--xr-ok-line);
}
.current-task .pause-btn.resume:hover:not(:disabled) { background: var(--xr-ok-surface); }
.current-task .pause-btn:disabled {
  background: var(--xr-disabled-bg);
  color: var(--xr-disabled-text);
  border-color: var(--xr-line);
  opacity: 1;
}
.current-task .term-btn { color: var(--xr-magenta); background: var(--xr-control-bg); border: 1px solid var(--xr-pink-100); }
.current-task .term-btn:hover:not(:disabled) { background: var(--xr-magenta-soft); }
.current-task .takeover-row {
  flex-wrap: wrap;
  margin: 0;
  padding: 8px 10px;
  border: 1px solid var(--xr-pink-100);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.current-task .takeover-btn { padding: 0 13px; color: var(--xr-magenta); background: var(--xr-control-bg); border: 1px solid var(--xr-pink-100); }
.current-task .takeover-btn:hover:not(:disabled) { background: var(--xr-magenta-soft); }
.current-task .takeover-btn.release { color: var(--xr-pink-700); background: var(--xr-magenta-soft); border-color: var(--xr-pink-100); }
.current-task .takeover-cancel-btn {
  max-width: 100%;
  min-height: 38px;
  padding: 0 12px;
  white-space: normal;
}
.current-task .takeover-hint { flex-basis: 100%; color: var(--xr-text-2); font-size: var(--xr-fs-micro); white-space: normal; }
.current-task .replay-control-status, .current-task .ctl-note, .current-task .action-stop { margin: 0; }
.current-task .ctl-note { border: 0; padding: 9px 11px; border-radius: 6px; font-size: var(--xr-fs-caption); line-height: 1.65; overflow-wrap: anywhere; word-break: normal; }
@container (max-width: 380px) {
  .current-task .takeover-row { display: grid; grid-template-columns: minmax(0, 1fr); }
  .current-task .takeover-btn { min-height: 36px; }
  .home-judge-row {
    grid-template-columns: 92px minmax(0, 1fr);
    gap: 6px;
  }
  .home-left {
    width: 92px;
    min-width: 92px;
  }
  .home-arm {
    padding-inline: 4px;
    font-size: var(--xr-fs-micro);
  }
  .home-radius { font-size: var(--xr-fs-micro); }
  .zone-pill { font-size: var(--xr-fs-micro); }
}
.current-task.compact-control { padding: 10px 12px; gap: 8px; }
.compact-control .actions { display: flex; gap: 6px; margin: 0; padding: 0; border: 0; flex-wrap: wrap; }
.current-task.compact-control .actions > button { min-width: 0; width: auto; min-height: 32px; padding: 6px 12px; font-size: 12px; font-weight: 500; box-shadow: none; }
.task-details > summary { cursor: pointer; color: var(--xr-muted); font-size: 11px; padding-top: 8px; }
.compact-control .takeover-row { margin-top: 8px; padding-top: 8px; }
.compact-control .takeover-btn { min-height: 32px; padding: 6px 12px; font-size: 12px; }
.current-task.full-control {
  --xr-blue: var(--xr-info);
  --xr-blue-soft: var(--xr-info-surface);
  --xr-magenta: var(--xr-pink-700);
  --xr-magenta-soft: var(--xr-pink-050);
}
.full-control .takeover-btn { width: 100%; }
.current-task .run-btn.terminate:not(:disabled) {
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
  border-color: var(--xr-danger-line);
}
.current-task .run-btn.terminate:hover:not(:disabled) { background: var(--xr-danger-surface); }
/* Agent's floating task window uses one quiet reading surface. */
.current-task.agent-task {
  --xr-muted: var(--xr-text-3);
  --xr-ink: var(--xr-text-strong);
  gap: 12px;
  padding: 16px;
}
.agent-task .head { margin: 0; }
.agent-task .status { font-size: 11px; padding: 3px 9px; }
.current-task.agent-task .actions > button { min-height: 34px; font-size: 12px; font-weight: 500; }
.agent-task .source-row { font-size: 11px; }
.agent-task .source-name { font-weight: 500; }
.task-technical { min-width: 0; }
.task-technical > summary { cursor: pointer; color: var(--xr-text-3); font-size: 11px; padding: 4px 0; }
.task-technical[open] > summary { margin-bottom: 6px; }
.agent-task .meta { font-size: 10px; line-height: 1.7; gap: 3px 10px; }
</style>
