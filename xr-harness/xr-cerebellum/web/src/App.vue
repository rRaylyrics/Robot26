<script setup lang="ts">
import { t as tr } from './i18n';
import { systemLanguage } from './systemLanguage';
import { computed, nextTick, onMounted, onUnmounted, provide, reactive, ref, watch } from 'vue';
import {
  CerebellumClient,
  FALLBACK_WATCHER_SCHEMES,
  type GroundingDocument,
  type Snapshot,
  type System0StatePayload,
  type System0Machine,
  type TaskEntry,
  type WatcherScheme,
  type WatcherType,
} from './api';
import type { RunControls } from './controls';
import type { TaskCard, TaskCardGroup } from './taskCard';
import { usePoller } from './polling';
import { useExecutionDeviceSelection } from './executionDeviceSelection';
import { system0ExecutionId, system0ExecutionProfile } from './system0Execution';
import { currentMode, setMode, type WorkMode } from './mode';
import { cameraWidthPresets } from './dockLayout';
import { runAdmissionBlocked } from './workflowState';
import WorkflowNav from './components/WorkflowNav.vue';
import { hydrateAsrFromSettings } from './asr';
import AgentWorkspace from './components/AgentWorkspace.vue';
import GettingStarted, { type GettingStartedAction } from './components/GettingStarted.vue';
import System0RegisterModal from './components/System0RegisterModal.vue';
import SettingsNavigation from './components/SettingsNavigation.vue';
import type { SettingsCategory } from './components/SettingsNavigation.vue';
import { clearOperatorId, loadOperatorId, saveOperatorId } from './operator';
import AgentMessageCenter from './components/AgentMessageCenter.vue';
import PanelLayoutButton from './components/PanelLayoutButton.vue';
import UiTooltip from './components/UiTooltip.vue';
import DeviceControls from './components/DeviceControls.vue';
import PlatformConnection from './components/PlatformConnection.vue';
import ConsoleRail from './components/ConsoleRail.vue';
import MonitorDock from './components/MonitorDock.vue';
import RunForm from './components/RunForm.vue';
import AgentAnnouncementToast from './components/AgentAnnouncementToast.vue';
import AgentMessageDetail from './components/AgentMessageDetail.vue';
import {
  fetchAgentAnnouncementHistory,
  onAgentAnnouncements,
  startAgentAnnouncements,
  stopAgentAnnouncements,
  TAKEOVER_RETURNED,
  type AgentAnnouncement,
} from './agentAnnouncements';
import CurrentTaskCard from './components/CurrentTaskCard.vue';
import RobotStateCard from './components/RobotStateCard.vue';
import CameraWall from './components/CameraWall.vue';
import CameraViewMenu from './components/CameraViewMenu.vue';
import {
  loadCameraViewPreferences, orderedCameraViews, saveCameraViewPreferences, swapCameraViews, visibleCameraViews,
  type CameraLayout, type CameraViewPreferences,
} from './cameraViews';
import { system0Cameras } from './system0Media';
import AgentDevicePicker from './components/AgentDevicePicker.vue';
import AgentDeviceDivider from './components/AgentDeviceDivider.vue';
import { useNetStats } from './netStats';
import { flowStateFromSnapshot } from './flowState';
import { activeRunTaskId } from './runIdentity';
import { acceptsNotification, legacyMcpNotifications, notificationPreferences, type NotificationSource } from './notificationPreferences';
import WatcherLanes from './components/WatcherLanes.vue';
// 可信插件面板贡献注册（构建期静态收集——见 src/panels/index.ts；挂载点由宿主页面声明）。
import './panels';
import HumanJudgePanel from './components/HumanJudgePanel.vue';
import HumanLogView from './components/HumanLogView.vue';
import SchemeStatusPanel from './components/SchemeStatusPanel.vue';
import WatcherStream from './components/WatcherStream.vue';
import VlaLogView from './components/VlaLogView.vue';
import TaskHistory from './components/TaskHistory.vue';
import SettingsView from './components/SettingsView.vue';
import ExtensionsManageView from './components/ExtensionsManageView.vue';
import SystemMonitor from './components/SystemMonitor.vue';
import ReplayView from './components/ReplayView.vue';

import CollectorConsole from './components/CollectorConsole.vue';
import { useWatchLog, watchLogFeedKey } from './watchLog';
import { taskMailboxesKey, useTaskMailboxes } from './taskMailboxes';
import { primeTaskHistoryCache } from './taskHistoryCache';
import type { ActionStopNotice } from './actionStop';

const client = new CerebellumClient('/cerebellum');
const actionOutcome = ref<{taskId: string; notice: ActionStopNotice | null} | null>(null);

// ── Agent 操作公告（2026-10-27）────────────────────────────────────────────
// MCP/Agent 改了平台配置 → 后端记一条公告 → 页面轮询到后：① 右上角吐司说清
// 「谁把什么从什么改成了什么」；② 把 RunForm 的本机草稿同步成新值（否则开关
// 还是亮的，用户以为没生效）。见 ./agentAnnouncements.ts 的完整来龙去脉。
const agentAnnouncements = ref<AgentAnnouncement[]>([]);
/** 全部历史（含已从气泡消失的）——顶栏消息中心下拉用。 */
const localNoticeKey = 'xr.notifications.local-history';
function loadLocalNotices(): AgentAnnouncement[] {
  try {
    const values = JSON.parse(localStorage.getItem(localNoticeKey) ?? '[]');
    return Array.isArray(values) ? values.filter(item => item?.seq < 0 && typeof item.label === 'string').slice(-100) : [];
  } catch { return []; }
}
const agentAnnouncementHistory = ref<AgentAnnouncement[]>(loadLocalNotices());
watch(agentAnnouncementHistory, history => {
  try { localStorage.setItem(localNoticeKey, JSON.stringify(history.filter(item => item.seq < 0).slice(-100))); }
  catch { /* Notifications remain visible in the current page. */ }
});
const runFormRef = ref<InstanceType<typeof RunForm> | null>(null);
const collectorRef = ref<InstanceType<typeof CollectorConsole> | null>(null);

function dismissAnnouncement(seq: number): void {
  // 只从「当前气泡」里摘掉；历史里那条留着（消息中心还要看）。
  agentAnnouncements.value = agentAnnouncements.value.filter((item) => item.seq !== seq);
}

/** 未读条数：消息中心红点。打开下拉即清零；页面不可见时不累加（回来再看）。 */
const agentUnread = ref(0);
const visibleAnnouncements = computed(() => notificationPreferences.value.bubbles
  ? agentAnnouncements.value.filter(item => acceptsNotification(item.category ?? 'mcp')) : []);
watch(() => notificationPreferences.value.bubbles, enabled => { if (!enabled) agentAnnouncements.value = []; });
watch(() => notificationPreferences.value.badge, enabled => { if (!enabled) agentUnread.value = 0; });

function rememberAnnouncement(item: AgentAnnouncement, countUnread: boolean): void {
  const next = [...agentAnnouncementHistory.value, item];
  agentAnnouncementHistory.value = next.slice(-200);
  // 通知被关掉时不累加未读——否则铃铛一直亮着红点，关通知就失去意义了。
  if (countUnread) agentUnread.value += 1;
}

/** 消息中心下拉是否打开：打开时气泡让位（同批消息没必要铺两遍）。 */
const agentMessagesOpen = ref(false);

/** 正在看的消息详情（null = 弹窗关闭）。气泡/卡片点击都走这里。 */
const agentDetail = ref<AgentAnnouncement | null>(null);

function openAgentDetail(item: AgentAnnouncement): void {
  agentDetail.value = item;
}

/** 清空历史（页面侧 + 关掉已开的下拉）：清空的是「刚才发生了什么」的页面凭据，
 *  二次确认在消息中心里做过了。 */
function clearAgentHistory(): void {
  agentAnnouncementHistory.value = [];
  agentAnnouncements.value = [];
  agentUnread.value = 0;
  agentDetail.value = null;
}

function onAgentMessagesOpen(value: boolean): void {
  agentMessagesOpen.value = value;
  if (value) agentUnread.value = 0;
}

/** 「设置实时联动」平台开关（settings_follow_live）：null = 还没拉到，按开处理。 */
const followLiveSetting = ref<boolean | null>(null);

const notifyStyle = ref<'follow' | 'light' | 'dark'>('follow');

function applyNotifyPrefs(saved: Record<string, unknown> | undefined): void {
  if (!saved) return;
  if (typeof saved.notify_mcp === 'boolean') legacyMcpNotifications.value = saved.notify_mcp;
  const style = saved.notify_style;
  if (style === 'follow' || style === 'light' || style === 'dark') notifyStyle.value = style;
}

/** 拉一次开关真值，并同步给 RunForm（它据此决定要不要动草稿）。 */
async function refreshFollowLive(): Promise<void> {
  try {
    const payload = await client.settings();
    const settings = payload.settings as Record<string, unknown> | undefined;
    const value = settings?.settings_follow_live;
    if (typeof value === 'boolean') {
      followLiveSetting.value = value;
      runFormRef.value?.setFollowLive?.(value);
    }
    if (settings) {
      hydrateAsrFromSettings(settings);
      humanAssistDefault.value = settings.human_assist !== false;
    }
    applyNotifyPrefs(settings);
  } catch {
    // 拉不到就保持默认（跟随）
  }
}

function presentAnnouncement(item: AgentAnnouncement, source: NotificationSource, bubble = true): void {
  const accepted = acceptsNotification(source);
  const message = { ...item, category: source };
  rememberAnnouncement(message, accepted && notificationPreferences.value.badge && !agentMessagesOpen.value);
  if (accepted && bubble && notificationPreferences.value.bubbles && !agentMessagesOpen.value) {
    agentAnnouncements.value = [...agentAnnouncements.value, message].slice(-4);
  }
}

let localNoticeIndex = 0;
function notify(source: NotificationSource, label: string, taskId?: string | null, note?: string): void {
  if (!acceptsNotification(source)) return;
  const time = Date.now();
  presentAnnouncement({
    seq: -(time * 1000 + (++localNoticeIndex % 1000)), at_unix_ms: time, path: source,
    before: null, after: null, label, task_id: taskId, note,
  }, source);
}

onAgentAnnouncements((items) => {
  for (const item of items) {
    if (item.path === TAKEOVER_RETURNED) {
      presentAnnouncement(item, 'takeover', false);
      continue;
    }
    // 草稿回灌：只有 RunForm 认得的 settings.* 键才动，其余交给吐司说明。
    // RunForm 内部还会按「设置实时联动」开关二次把关（关 = 草稿优先，不动）。
    if (item.path.startsWith('settings.')) {
      try {
        runFormRef.value?.applyAgentSetting?.(item.path, item.after);
      } catch {
        // 回灌失败不影响提示
      }
      // 平台开关自己被改（可能是别的浏览器/Agent 改的）→ 本页也要跟着变
      if (item.path === 'settings.settings_follow_live') {
        followLiveSetting.value = item.after !== false;
        runFormRef.value?.setFollowLive?.(item.after !== false);
      }
      if (item.path === 'settings.human_assist') humanAssistDefault.value = item.after !== false;
      if (item.path === 'settings.notify_mcp') legacyMcpNotifications.value = item.after !== false;
      if (item.path === 'settings.notify_style'
          && (item.after === 'follow' || item.after === 'light' || item.after === 'dark')) {
        notifyStyle.value = item.after;
      }
    }
    presentAnnouncement(item, 'mcp');
  }
});

/* ── 工作区与操作人员（mode.ts / operator.ts 的挂载点）─────────────────────
 * 调试工作区在同一左栏挂载任务提交与任务设定。
 * operatorId：卡片归属人（created_by）的归因身份——「生成卡片」对话框的署名
 * 栏填写/确认后经 RunForm 上抛到这里落 localStorage（operator.ts 单一存储源），
 * 下次打开对话框预填用。执行台的执行人 ID 是另一套身份——每卡会话级、
 * 组件内部状态，与本值无关（见 CollectorConsole 头部注释）。 */
const mode = currentMode();
const devicePanelKey = 'xr.agent.devicePanelOpen';
function loadDevicePanel(): boolean | null {
  try {
    const saved = localStorage.getItem(devicePanelKey);
    if (saved === 'true' || saved === 'false') return saved === 'true';
  } catch { /* Use the viewport default when storage is unavailable. */ }
  return null;
}
let savedDevicePanelOpen = loadDevicePanel();
const devicePanelOpen = ref(savedDevicePanelOpen ?? window.innerWidth >= 1200);
const devicePanelAnimating = ref(false);
let devicePanelAnimationTimer: ReturnType<typeof setTimeout> | undefined;
function toggleDevicePanel(): void {
  clearTimeout(devicePanelAnimationTimer);
  devicePanelAnimating.value = true;
  devicePanelAnimationTimer = setTimeout(() => { devicePanelAnimating.value = false; }, 350);
  devicePanelOpen.value = !devicePanelOpen.value;
  savedDevicePanelOpen = devicePanelOpen.value;
  try { localStorage.setItem(devicePanelKey, String(savedDevicePanelOpen)); }
  catch { /* The panel remains usable for this session. */ }
}
const agentDeviceWidth = ref<number>();
const leftRailIcons = ref<HTMLElement | null>(null);
const rightRailIcons = ref<HTMLElement | null>(null);
const cardNavigationTarget = ref<HTMLElement | null>(null);
const cardNavigationOpen = ref(true);
const consoleCardNavigationTarget = ref<HTMLElement | null>(null);
const consoleCardNavigationOpen = ref(true);
const collapsedCardRail = computed(() => consoleWorkspace.value && consoleRail.value?.collapsed
  ? leftRailIcons.value : agentWorkspaceOpen.value && !devicePanelOpen.value ? rightRailIcons.value : null);
const formsMounted = ref(false);
function selectMode(value: WorkMode): void {
  setMode(value);
  onTab('lanes');
}
const managementView = computed(() => ['history', 'sysmon', 'settings'].includes(activeTab.value));
const consoleWorkspace = computed(() => mode.value !== 'agent' && !managementView.value);
const agentWorkspaceOpen = computed(() => mode.value === 'agent' && !managementView.value);
const composerDeviceSeat = ref<HTMLElement>();
const gettingStartedSeat = ref<HTMLElement>();
const agentModelId = ref('');
const agentWorkspaceRef = ref<InstanceType<typeof AgentWorkspace>>();
const gettingStartedRegister = ref(false);
async function onGettingStartedAction(id: GettingStartedAction): Promise<void> {
  if (id === 'device') { gettingStartedRegister.value = true; return; }
  if (id === 'model') { openSettings('models'); return; }
  if (id === 'review') { onTab('history'); return; }
  if (id === 'task') { agentWorkspaceRef.value?.focusComposer(); return; }
  if (id === 'vla') settingsSource.value = 'pro';
  if (!devicePanelOpen.value) toggleDevicePanel();
  await nextTick();
  await monitorDock.value?.showCard(id === 'scene' ? 'cameras' : 'settings');
  if (id === 'vla') await runFormRef.value?.openActionSetup();
}
function recordGettingStartedReview(): void {
  try {
    const value = JSON.parse(localStorage.getItem('xr.getting-started.v1') ?? '{}');
    localStorage.setItem('xr.getting-started.v1', JSON.stringify({ ...value, reviewed: true }));
  } catch { /* Viewing a task remains available without local progress storage. */ }
}
const agentMonitor = computed(() => agentWorkspaceOpen.value && devicePanelOpen.value);
const operatorId = ref<string | null>(loadOperatorId());

/** 署名确认后同步：内存广播 + localStorage 持久（null = 除名，防御路径）。 */
function onOperator(id: string | null): void {
  if (id) saveOperatorId(id);
  else clearOperatorId();
  operatorId.value = id;
}

type WorkspaceView = 'lanes' | 'history' | 'sysmon' | 'settings' | 'extensions' | 'vla';
const activeTab = ref<Exclude<WorkspaceView, 'extensions' | 'vla'>>('lanes');
watch(agentWorkspaceOpen, open => {
  if (!open) { clearTimeout(devicePanelAnimationTimer); devicePanelAnimating.value = false; }
}, { flush: 'sync' });
const settingsCategory = ref<SettingsCategory>('platform');
const settingsContent = ref<HTMLElement | null>(null);
const workspacePanes = ref<HTMLElement | null>(null);
// Kept-mounted views retain drafts, but a new destination starts at its heading.
watch(settingsCategory, () => {
  if (settingsContent.value) settingsContent.value.scrollTop = 0;
}, { flush: 'post' });
watch([mode, activeTab], () => {
  if (workspacePanes.value) workspacePanes.value.scrollTop = 0;
}, { flush: 'post' });
const settingsReturnTab = ref<typeof activeTab.value>('lanes');
const settingsOpen = computed(() => activeTab.value === 'settings');
const agentSettingsSection = computed(() => ({ agent: 'general', models: 'models', presets: 'agent-presets', plugins: 'plugins' } as Partial<Record<SettingsCategory, string>>)[settingsCategory.value]);
const agentSettingsOpen = computed(() => settingsOpen.value && !!agentSettingsSection.value);
const agentSettingsTitle = computed(() => tr(({ agent: '对话与外观', models: '模型', presets: 'Agent 预设', plugins: 'Agent 插件' } as Partial<Record<SettingsCategory, string>>)[settingsCategory.value] ?? '设置'));
function openSettings(category: SettingsCategory = settingsCategory.value): void {
  if (!settingsOpen.value) settingsReturnTab.value = activeTab.value;
  settingsCategory.value = category;
  if (category === 'devices') formsMounted.value = true;
  activeTab.value = 'settings';
}
function closeSettings(): void {
  if (settingsOpen.value) onTab(settingsReturnTab.value);
}

const selectedWatcherSchemeId = ref('link');
const watcherSchemes = ref<WatcherScheme[]>(FALLBACK_WATCHER_SCHEMES);

const snapshot = ref<Snapshot | null>(null);
const { net: netStats } = useNetStats();
const reachable = ref(false);
const latencyMs = ref<number | null>(null);
const serverLatencyMs = ref<number | null>(null);
const grounding = ref<GroundingDocument | null>(null);
const controlConnected = ref(false);
const controlPhase = ref('');
const controlMetrics = reactive({
  platformMs: null as number | null,
  gateMs: null as number | null,
  processingMs: null as number | null,
  rttMs: null as number | null,
  queueDepth: null as number | null,
});
let streamRefreshInFlight = false;

function applyStatePatch(message: { revision?: number; payload?: Record<string, unknown> }): void {
  const current = snapshot.value;
  const payload = message.payload ?? {};
  if (!current || typeof current !== 'object') return;
  const next = { ...(current as unknown as Record<string, unknown>) };
  const set = payload.set;
  if (set && typeof set === 'object') Object.assign(next, set as Record<string, unknown>);
  const remove = payload.remove;
  if (Array.isArray(remove)) for (const key of remove) delete next[String(key)];
  if (typeof message.revision === 'number') next.state_revision = message.revision;
  snapshot.value = next as unknown as Snapshot;
  reachable.value = true;
}

async function refreshFromControlEvent(): Promise<void> {
  if (streamRefreshInFlight) return;
  streamRefreshInFlight = true;
  try {
    const started = performance.now();
    const health = await client.statusWithTiming();
    snapshot.value = health.snapshot;
    reachable.value = true;
    latencyMs.value = performance.now() - started;
    serverLatencyMs.value = health.serverMs;
  } catch {
    reachable.value = false;
  } finally {
    streamRefreshInFlight = false;
  }
}

const controlPollActive = computed(() => !controlConnected.value);
client.connectControl((message) => {
  if (message.type === 'snapshot' && message.state) {
    snapshot.value = message.state as Snapshot;
    reachable.value = true;
  } else if (message.type === 'pong') {
    if (typeof message.client_timestamp_ms === 'number') {
      controlMetrics.rttMs = Math.max(0, Date.now() - message.client_timestamp_ms);
    }
    if (typeof message.queue_depth === 'number') controlMetrics.queueDepth = Number(message.queue_depth);
  } else if (message.type === 'command.received') {
    controlPhase.value = '平台已收到';
    const p = message.payload ?? {};
    if (typeof p.received_at === 'number' && typeof p.client_timestamp_ms === 'number') {
      controlMetrics.platformMs = Math.max(0, p.received_at - p.client_timestamp_ms);
    }
    if (typeof p.queue_depth === 'number') controlMetrics.queueDepth = Number(p.queue_depth);
  } else if (message.type === 'command.accepted') {
    controlPhase.value = '门控已切换';
    const p = message.payload ?? {};
    if (typeof p.accepted_at === 'number' && typeof p.received_at === 'number') {
      controlMetrics.gateMs = Math.max(0, p.accepted_at - p.received_at);
    }
  } else if (message.type === 'command.completed') {
    controlPhase.value = '执行完成';
    const p = message.payload ?? {};
    const r = p.result;
    if (r && typeof r === 'object' && typeof (r as Record<string, unknown>).processing_ms === 'number') {
      controlMetrics.processingMs = Number((r as Record<string, number>).processing_ms);
    }
  } else if (message.type === 'command.rejected') {
    controlPhase.value = '执行失败';
  } else if (message.type === 'state.patch') {
    applyStatePatch(message);
  } else if (message.type === 'state.changed') {
    void refreshFromControlEvent();
  } else if (message.type === 'config.changed') {
    void systemLanguage.refresh(client);
  }
}, (connected) => {
  controlConnected.value = connected;
  if (connected) void systemLanguage.refresh(client);
  if (!connected) void refreshFromControlEvent();
});

const system0State = ref<System0StatePayload | null>(null);
const deviceInventory = ref<System0Machine[]>([]);
const executionDeviceId = computed(() => system0ExecutionId(system0State.value));
const executionMachine = computed(() => deviceInventory.value.find(machine => machine.id === executionDeviceId.value) ?? null);
const deviceSelection = useExecutionDeviceSelection(client, system0State, deviceInventory,
  computed(() => runAdmissionBlocked(snapshot.value)));
async function selectExecutionDevice(id: string): Promise<void> {
  if (await deviceSelection.select(id)) {
    if (savedDevicePanelOpen === null) devicePanelOpen.value = true;
    void refreshFromControlEvent();
  }
}
watch(executionDeviceId, (next, previous) => {
  if (previous && next !== previous) grounding.value = null;
});
const gripperRange = computed(() => (system0ExecutionProfile(system0State.value)?.robot_description?.state as
  { gripper_range?: [number, number] } | undefined)?.gripper_range);

onMounted(() => {
  void systemLanguage.refresh(client);
  window.addEventListener('focus', refreshSystemLanguage);
  void deviceSelection.refresh().catch(() => { /* health/config panels surface connectivity errors */ });
  // Agent 公告轮询（消息中心 + 草稿回灌）；卸载时关掉，避免热更新叠定时器。
  startAgentAnnouncements('/cerebellum');
  // 「设置实时联动」开关真值（默认开）：RunForm 据此决定是否跟随平台默认。
  void refreshFollowLive();
  // 统一 profile 的面板开关（只读；不做持续轮询）。
  // 消息中心补全历史（页面刚打开也要能往回翻；未读不算历史）。
  void fetchAgentAnnouncementHistory('/cerebellum').then((rows) => {
    if (!rows.length) return;
    const all = new Map([...rows, ...agentAnnouncementHistory.value].map(item => [item.seq, item]));
    agentAnnouncementHistory.value = [...all.values()].sort((a, b) => a.at_unix_ms - b.at_unix_ms).slice(-200);
  });
});

onUnmounted(() => {
  clearTimeout(devicePanelAnimationTimer);
  window.removeEventListener('focus', refreshSystemLanguage);
  stopAgentAnnouncements();
});

function refreshSystemLanguage(): void { void systemLanguage.refresh(client); }

function onSystem0Changed(state: System0StatePayload): void {
  deviceSelection.apply(state);
  if (state.registration_selection_error) {
    notify('safety', tr('设备已添加，自动切换失败：{0}', { 0: state.registration_selection_error }));
  }
}

watch([() => snapshot.value?.system0, () => snapshot.value?.execution_system0], ([selected, executor]) => {
  if ((selected !== undefined && selected !== system0State.value?.selected)
      || (executor !== undefined && executor !== executionDeviceId.value)) {
    void deviceSelection.refresh().catch(() => undefined);
  }
});

usePoller(
  async () => {
    const t0 = performance.now();
    try {
      const health = await client.statusWithTiming();
      snapshot.value = health.snapshot;
      reachable.value = true;
      latencyMs.value = performance.now() - t0;
      serverLatencyMs.value = health.serverMs;
    } catch {
      snapshot.value = null;
      reachable.value = false;
      latencyMs.value = null;
      serverLatencyMs.value = null;
    }
  },
  // Human input and modal hardware events need a much fresher snapshot than
  // the idle dashboard.  Physical SW1/SW2 run controls are available in both
    // professional and execution modes, so keep the mailbox responsive while
    // idle as well (the server retains a bounded edge history).
  //
  // 2026-09-17（「任务历史」卡顿排查）：空闲档原先 150 ms ≈ **6.7 次/秒** 的全量
  // 快照；控制台开着不动也在打平台，单进程 GIL 把交互请求（点「任务历史」那一次
  // /tasks）排在后面——现场实测点一次要等几十~几百 ms，宿主满载时被放大成"卡着
  // 好久"。物理按钮是边缘事件、服务端留有有界历史，500 ms 取件人眼无差，负载
  // 直接降到 1/3。忙时（人工档 100 ms / 其它 500 ms）不动：跑任务时要跟手。
  computed(() => {
    if (controlConnected.value) return 5000;
    // 2026-11-01 带宽收敛：空闲档 500ms → 2s（3.7KB/次）；忙时仍 100/500ms 跟手。
    if (!snapshot.value?.busy) return 2000;
    const human = snapshot.value.active_watcher_type === 'human'
      || snapshot.value.active_human_assist === true;
    return human ? 100 : 500;
  }),
  { immediate: true, active: controlPollActive },
);

const busy = computed(() => snapshot.value?.busy ?? false);
// 录制计时（相机头「当前录制时间」大号绿色计时器）：run 进行中 = 数据包录制
// 进行中；老服务器无 active_recording 键时按 busy 推导（回放包 per-run 默认开）。
const recordingLive = computed(() => busy.value && (snapshot.value?.active_recording ?? true));
// 系统状态提示牌（录制时间旁）：接管/回放调整/暂停/启动中/人工弹窗…优先级与
// 文案全在 flowState.ts（纯函数 + 单测），这里只喂快照。
const flowState = computed(() => flowStateFromSnapshot(snapshot.value));
// One canonical label for the command currently sent to the VLA.  Prefer the
// plan's live step (including correction overlays), then fall back to the
// single-instruction fields used by older servers.
const liveVlaInstruction = computed(() => {
  const current = snapshot.value?.active_plan?.current_instruction?.trim();
  if (current) return current;
  const prompt = snapshot.value?.active_vla_prompt?.trim();
  if (prompt) return prompt;
  const detail = snapshot.value?.active_detail?.trim();
  if (detail) return detail;
  return snapshot.value?.active_instruction?.trim() || '';
});
// The streams may be pinned to an explicit task (just-started / conflict-resolved).
// Declare this state before currentScheme: currentScheme（经 surface 推
// humanMode / 主窗口换芯）在下方 setup 期间即被读。
const pinnedTaskId = ref<string | null>(null);
const lastActiveTaskId = ref<string | null>(null);

onMounted(async () => {
  // #/replay/<task_id> 深链：刷新/分享链接直达回看界面；之后地址栏变化继续跟随。
  window.addEventListener('hashchange', onReplayHashChange);
  onReplayHashChange();
  // 「任务历史」启动预取（2026-09-19 现场反馈"每次点进来都像从头刷一遍"）：
  // 趁用户还在主窗口，把默认视图第一页暖进 SWR 缓存——第一次点进页签即
  // 0 ms 呈数（taskHistoryCache.ts 三件套之一）。开销 = 每次页面加载多一发
  // /tasks（服务端扫描有 ≤1 s 缓存，稳态 p95 43 ms）；失败静默不报错。
  void primeTaskHistoryCache(client);
  try {
    const response = await client.watcherSchemes();
    if (response.schemes.length) watcherSchemes.value = response.schemes;
  } catch {
    // Older server: the built-in Link/Human descriptors remain authoritative.
  }
});

const currentScheme = computed<WatcherScheme>(() => {
  const activeId = snapshot.value?.active_watcher_scheme
    ?? (snapshot.value?.active_watcher_type === 'vlm'
      ? 'link'
      : snapshot.value?.active_watcher_type === 'human'
        ? 'human'
        : snapshot.value?.active_watcher_type === 'rules' ? 'rules' : null);
  const id = snapshot.value?.busy && activeId
    ? activeId
    : selectedWatcherSchemeId.value;
  return watcherSchemes.value.find((scheme) => scheme.id === id)
    ?? FALLBACK_WATCHER_SCHEMES.find((scheme) => scheme.id === id)
    ?? FALLBACK_WATCHER_SCHEMES[0]!;
});
const activeSurface = computed(() => currentScheme.value.surface);
const humanMode = computed(() => activeSurface.value === 'human-judge');
// The live run owns its authorization. Draft and card preferences only preview the next run.
const humanAssistDefault = ref(true);
type SettingsSource = 'pro' | 'card';
type SchemeSource = WorkMode | 'card';
const settingsSource = ref<SettingsSource>('pro');
const hasTaskCard = ref(false);
const previewSource = computed<SchemeSource>(() => mode.value === 'agent' ? 'agent' : settingsSource.value);
const assistPreviews = reactive<Record<SchemeSource, boolean | null>>({ agent: null, pro: null, card: null });
const schemePreviews = reactive<Record<SchemeSource, string>>({ agent: 'link', pro: 'link', card: 'link' });

watch(previewSource, source => {
  if (!snapshot.value?.busy) selectedWatcherSchemeId.value = schemePreviews[source];
});

function onAssistChanged(on: boolean | null, source: SchemeSource): void {
  assistPreviews[source] = on;
}

const assistAvailable = computed(() => !humanMode.value && (snapshot.value?.busy
  ? snapshot.value.active_human_assist === true
    && (snapshot.value.active_watcher_type === 'vlm' || snapshot.value.active_watcher_type === 'rules')
  : assistPreviews[previewSource.value] ?? humanAssistDefault.value));
const humanConsoleVisible = computed(() => activeTab.value === 'lanes'
  && (consoleWorkspace.value || agentWorkspaceOpen.value || humanMode.value || assistAvailable.value));
// Both launch sources share the same admission window in this workspace.
const debugControls = reactive<RunControls>({});
const taskSetupControls = reactive<RunControls>({});
const launching = ref(false);
const applyingTaskDevice = ref(false);
const changingRunDevice = computed(() => applyingTaskDevice.value || !!deviceSelection.pendingId.value);
const runControls = computed<RunControls>(() => {
  const source = hasTaskCard.value ? 'card' : 'pro';
  const controls = source === 'card' ? taskSetupControls : debugControls;
  return {
    ...controls,
    sending: () => launching.value || !!controls.sending?.(),
    blockedReason: () => changingRunDevice.value ? tr('设备配置正在变更，请稍后运行') : null,
    submit: () => launchTask(source),
  };
});

async function launchTask(source: SettingsSource): Promise<void> {
  const controls = source === 'card' ? taskSetupControls : debugControls;
  if (launching.value || changingRunDevice.value || runAdmissionBlocked(snapshot.value) || !controls.canRun?.()) return;
  launching.value = true;
  try {
    settingsSource.value = source;
    await controls.submit?.();
  } finally {
    launching.value = false;
  }
}

function onTaskSetupSelection(selected: boolean): void {
  hasTaskCard.value = selected;
  settingsSource.value = selected ? 'card' : 'pro';
}

async function showTaskSetupSettings(): Promise<void> {
  settingsSource.value = 'card';
  if (consoleWorkspace.value) consoleRail.value?.restore();
  if (agentWorkspaceOpen.value && !devicePanelOpen.value) toggleDevicePanel();
  await nextTick();
  await monitorDock.value?.showCard('settings');
}

const consoleRail = ref<InstanceType<typeof ConsoleRail>>();
const monitorDock = ref<InstanceType<typeof MonitorDock>>();
const fullHeightPanel = ref<string | null>(null);
const visualOrder = ref({ status: 1, cameras: 2, columns: 1 });
const statusCardContent = ref<HTMLElement>();
const currentTaskRef = ref<InstanceType<typeof CurrentTaskCard> | null>(null);
const submissionCardContent = ref<HTMLElement>();
const settingsCardContent = ref<HTMLElement>();
const taskSetupContent = ref<HTMLElement>();
const taskSetupSettings = ref<HTMLElement>();
const workspaceTaskSettings = computed<TaskCardGroup[]>(() => runFormRef.value?.taskSettings?.() ?? []);
const onboardingActionSetup = computed(() => runFormRef.value?.actionSetupStatus());
const workspaceTaskSettingsError = computed(() => runFormRef.value?.taskSettingsError?.() ?? null);
const workspaceInstruction = computed(() => runFormRef.value?.workspaceInstruction?.());
const workspaceValidation = computed(() => runFormRef.value?.workspaceValidation?.() ?? null);

async function loadWorkspaceCard(card: TaskCard): Promise<void> {
  const form = runFormRef.value;
  if (!form) return;
  await form.loadWorkspaceCard(card);
}

function onWorkspaceCardLoaded(card: TaskCard, executor: string | null): void {
  collectorRef.value?.acceptWorkspaceCard(card, executor);
}
const cameraLayoutKey = computed(() => mode.value === 'agent' ? 'xr.cameraLayout.agent' : 'xr.cameraLayout');
function loadCameraLayout(): CameraLayout {
  try {
    const value = localStorage.getItem(cameraLayoutKey.value);
    if (value === 'single' || value === 'square' || value === 'triple') return value;
  } catch { /* Layout can still be used with storage disabled. */ }
  return mode.value === 'agent' ? 'square' : 'single';
}
const cameraLayout = ref(loadCameraLayout());
watch(cameraLayoutKey, () => { cameraLayout.value = loadCameraLayout(); });
function setCameraLayout(layout: CameraLayout): void {
  cameraLayout.value = layout;
  try { localStorage.setItem(cameraLayoutKey.value, layout); }
  catch { /* Layout is retained for this workspace session. */ }
}
const cameraPreferences = ref(loadCameraViewPreferences(executionDeviceId.value));
watch(executionDeviceId, id => { cameraPreferences.value = loadCameraViewPreferences(id); });
function setCameraPreferences(preferences: CameraViewPreferences): void {
  cameraPreferences.value = preferences;
  saveCameraViewPreferences(executionDeviceId.value, preferences);
}
const cameraViews = computed(() => orderedCameraViews(
  system0Cameras(system0State.value), cameraPreferences.value.order, cameraLayout.value,
));
const cameraIds = computed(() => visibleCameraViews(cameraViews.value, cameraPreferences.value.hidden).map(view => view.id));
function reorderCameras(source: string, target: string): void {
  if (!cameraIds.value.includes(source) || !cameraIds.value.includes(target)) return;
  const preferences = cameraPreferences.value;
  setCameraPreferences({ ...preferences, order: swapCameraViews(cameraViews.value, preferences.order, source, target) });
}
const dockHomes = computed(() => mode.value === 'agent'
  ? undefined
  : { cameras: '#workspace-camera-dock', status: '#workspace-status-dock', task: '#console-card-stack', robot: '#console-card-stack',
      submission: '#console-card-stack', taskSetup: '#console-card-stack', settings: '#console-card-stack' });
const monitoringOpen = computed(() => (consoleWorkspace.value || agentWorkspaceOpen.value) && activeTab.value === 'lanes');
watch(monitoringOpen, open => { if (open) formsMounted.value = true; }, { immediate: true });
const runningTaskId = computed(() => busy.value ? snapshot.value?.active_task_id ?? null : null);

// Left-gripper SW2/SW1 execution controls.  The platform exposes a monotonic
// edge mailbox; consuming it here keeps the gesture independent from any one
// form component and avoids duplicate listeners when panes are switched.
let physicalButtonSeq = 0;
let physicalMailboxReady = false;
let physicalLastButton: string | null = null;
let physicalLastAt = 0;
let physicalActionBusy = false;
const PHYSICAL_DOUBLE_CLICK_MS = 520;
watch(() => [system0State.value?.selected, system0State.value?.motion_addr, system0State.value?.updated_at], () => {
  physicalLastButton = null;
  physicalLastAt = 0;
});

function consumePhysicalButton(event: { seq?: number; button?: string | null; source?: string | null; at?: number | null }): void {
    // Only the left-gripper mailbox drives browser run controls.  Right-side
    // SW1/SW2 are judgment/takeover inputs and share the server event stream,
    // so accepting them here would create an apparent double-click conflict.
    if (event?.source && !['execution', 'left'].includes(event.source)) return;
    const seq = Number(event?.seq || 0);
    const rawButton = String(event?.button || '').toLowerCase();
    const button = ({ complete: 'sw2', error: 'sw1' } as Record<string, string>)[rawButton] || rawButton;
    if (!seq || seq <= physicalButtonSeq || !['sw1', 'sw2'].includes(button)) return;
    physicalButtonSeq = seq;
    const at = Number(event?.at || 0) * 1000;
    const now = Number.isFinite(at) && at > 0 ? at : Date.now();
    const double = physicalLastButton === button && now - physicalLastAt >= 0
      && now - physicalLastAt <= PHYSICAL_DOUBLE_CLICK_MS;
    physicalLastButton = button;
    physicalLastAt = now;
    // On the shared workspace an idle hardware start uses the visible run
    // settings source. During a run the hardware gestures control that run.
    if (!double || physicalActionBusy) return;
    // A legacy professional human-watcher run (without a collection card)
    // still owns SW1/SW2 as its verdict controls.  Leave those semantic clicks
    // to the server; card-based execution explicitly reserves the pair for
    // run/pause/terminate and is already filtered there.
    if (snapshot.value?.busy
        && snapshot.value.active_watcher_type === 'human'
        && !snapshot.value.active_card_id) return;
    physicalActionBusy = true;
    void (async () => {
      try {
        if (button === 'sw2') {
          if (snapshot.value?.busy) await client.terminate('SW2 double-click');
          else if (consoleWorkspace.value) await launchTask(settingsSource.value);
        } else if (snapshot.value?.busy) {
          if (snapshot.value.paused) await client.resume();
          else await client.pause();
        }
      } catch {
        // The normal control card will surface the next health/state result;
        // physical input must never create an unhandled promise rejection.
      } finally {
        physicalActionBusy = false;
        physicalLastButton = null;
        physicalLastAt = 0;
      }
    })();
}

watch(
  () => snapshot.value?.physical_button_events,
  (events) => {
    if (!physicalMailboxReady) {
      physicalButtonSeq = Math.max(0, ...(events ?? []).map((item) => Number(item.seq || 0)));
      physicalMailboxReady = true;
      return;
    }
    for (const event of events ?? []) consumePhysicalButton(event);
  },
);

// The streams are pinned to an explicit task (just-started); until then they
// follow whatever the cerebellum says is active.
// active_task_id goes null the moment a run ends — remember the last one so the
// streams stay on the just-finished task's logs instead of blanking out.
watch(
  () => activeRunTaskId(snapshot.value),
  (id) => {
    if (!id) return;
    lastActiveTaskId.value = id;
    // A DIFFERENT task went active while the user was reviewing an old one —
    // follow the live task (a stale pin would silently show a finished run
    // while the robot busy-runs something else).
    if (pinnedTaskId.value && pinnedTaskId.value !== id) {
      pinnedTaskId.value = null;
    }
  },
);

watch(
  () => snapshot.value?.active_watcher_scheme,
  (schemeId) => {
    // Agent-issued tasks also choose the operator surface. Keep that scheme selected
    // after completion so the just-finished result never jumps into another renderer.
    if (snapshot.value?.busy && schemeId) selectedWatcherSchemeId.value = schemeId;
  },
);

const viewedTaskId = computed(() => pinnedTaskId.value ?? activeRunTaskId(snapshot.value) ?? lastActiveTaskId.value);

// watch 日志 feed 的唯一实例:「主窗口」(WatcherLanes) 的判定栏 inject 它。
// 「系统事件流」(WatcherStream) 升级为读统一接口 GET /events 后不再消费这份 feed
// (它自己带一个 poller);feed 仍在这里建立并提供,三栏视图的语义与拉取方式不变。
// 人工判定日志(HumanLogView)绑定 humanLogTaskId,语义不同源,不走这份共享 feed。
const watcherLog = useWatchLog(client, viewedTaskId);
const taskMailboxes = useTaskMailboxes(client, viewedTaskId);
provide(watchLogFeedKey, watcherLog);
provide(taskMailboxesKey, taskMailboxes);

watch(snapshot, (current, previous) => {
  if (!current || !previous) return;
  const task = activeRunTaskId(current);
  const last = activeRunTaskId(previous);
  if (task && task !== last) notify('task', '任务已开始', task);
  if (last && !task) notify('task', '任务已结束', last);
  if (task && task === last && current.paused !== previous.paused) {
    notify('task', current.paused ? '任务已暂停' : '任务已继续', task);
  }
  if (current.active_recording && !previous.active_recording) notify('recording', '已开始录制', task);
  if (previous.active_recording && !current.active_recording) notify('recording', '录制已停止', last);
});
watch(watcherLog.terminal, event => {
  const task = viewedTaskId.value;
  if (!event || !task || (task !== activeRunTaskId(snapshot.value) && task !== lastActiveTaskId.value)) return;
  const result = event.state === 'complete' ? '判定完成' : event.state === 'error' ? '判定失败' : '判定已确认';
  notify('verdict', result, task);
});
watch([executionDeviceId, () => executionMachine.value?.online], ([id, online], [previous, wasOnline]) => {
  if (id && id === previous && online !== undefined && wasOnline !== undefined && online !== wasOnline) {
    notify('device', online ? 'RAP 已重新连接' : 'RAP 连接已断开');
  }
});
watch(taskMailboxes.mailBoxes, (current, previous) => {
  if (!current || !previous || current.task_id !== previous.task_id || current.scope !== previous.scope) return;
  const known = new Set(previous.in.map(item => item.message_id));
  if (current.in.some(item => !known.has(item.message_id))) notify('mail', '收到任务邮件', current.task_id);
});
watch(actionOutcome, outcome => {
  if (outcome?.notice) notify('task', 'Action 执行消息', outcome.taskId, outcome.notice.text);
});
const watchUploads = computed(() => acceptsNotification('recording'));
let uploadStates = new Map<string, string>();
watch(watchUploads, () => { uploadStates.clear(); });
usePoller(async () => {
  const queue = await client.uploadQueueStatus();
  if (!queue.ok || !watchUploads.value) return;
  for (const item of queue.items) {
    const previous = uploadStates.get(item.id);
    if (previous && previous !== item.state && (item.state === 'done' || item.state === 'failed')) {
      notify('recording', item.state === 'done' ? '录制已上传' : '录制上传失败', item.task_id);
    }
  }
  uploadStates = new Map(queue.items.map(item => [item.id, item.state]));
}, 5000, { active: watchUploads });

function onStarted(payload: { taskId: string; started: boolean | null }): void {
  pinnedTaskId.value = payload.taskId;
  if (!controlConnected.value) void refreshFromControlEvent();
  // A grounding belongs to one frozen scene. Never reuse it silently for the next run.
  grounding.value = null;
  // 开跑一律回「主窗口」——内容随判定头自动换芯（lanes/判定日志/方案态）。
  activeTab.value = 'lanes';
}

function onWatcherChanged(watcherType: WatcherType): void {
  // 三方案映射（2026-09 修复「非人工恒回落 link」：规则方案曾被静默压回
  // Link——用户选了规则但面板/预览仍按 link 走）。vlm 档下有 Link /
  // Link / Wall Brain 多个方案：当前选中的方案若仍属于该 wire
  // 类型，保持其 scheme id，不能被 form.watcher_type 的 watch 压回 link。
  const current = watcherSchemes.value.find(
    (scheme) => scheme.id === selectedWatcherSchemeId.value);
  if (current && current.wire.watcher_type === watcherType) return;
  selectedWatcherSchemeId.value =
    watcherType === 'human' ? 'human' : watcherType === 'rules' ? 'rules' : 'link';
}

function onWatcherSchemeChanged(scheme: WatcherScheme, workspace: SchemeSource = 'pro'): void {
  schemePreviews[workspace] = scheme.id;
  if (previewSource.value !== workspace || busy.value) return;
  selectedWatcherSchemeId.value = scheme.id;
  if (workspace === 'pro') {
    // Choosing a run scheme immediately previews that scheme.
    pinnedTaskId.value = null;
    lastActiveTaskId.value = null;
  }
}

function onConflict(payload: { activeTaskId: string | null }): void {
  if (payload.activeTaskId) pinnedTaskId.value = payload.activeTaskId;
}

// 判定日志栏跟随的任务：运行中 = 当前人工 run；结束/空闲 = 刚结束的那个任务
//（终态那几行不能随 active_task_id 清空而消失）。
const humanLogTaskId = computed(() => {
  if (snapshot.value?.busy && snapshot.value.active_watcher_type === 'human') {
    return activeRunTaskId(snapshot.value);
  }
  return humanMode.value ? lastActiveTaskId.value : null;
});

/* ── 专用任务回看界面（ReplayView 内嵌替换页签内容区，不再是浮层） ────────────--
 * 打开入口：任务历史行 / 组行「接续回放」/ 执行台「回看上轮」/ hash 深链。
 * 交互约定（符合直觉）：回看属于「任务历史」页的内容——打开时先把页签切到
 * history；观看中点任何页签（=「去别处」）即退出回看并落在目标页，重击当前
 * 页签同样收起回看回到列表；onStarted 等的自动跳页（watch activeTab）也视
 * 为离开。页签 panes 在回看期间保持挂载（v-show 整组藏起），返回即原状。
 * hash 深链 #/replay/<task_id> 双向同步——打开写入、返回清除、mounted 时识别
 *（刷新/分享链接直达回看）。 */
const replayTaskId = ref<string | null>(null);
const replayPlaylist = ref<{ name: string; ids: string[] } | null>(null);

function closeReplay(): void {
  replayTaskId.value = null;
  replayPlaylist.value = null;
}

/* 打开回看时的「归位 history 页签」不能被「跳页退出」的 watch 当成离开：
 * watch 默认 post-flush 批触发——同 tick 里先改 tab 后改 replayTaskId 时，
 * activeTab watcher 触发那一刻 replayTaskId 已是新值，会被误关（深链直达 /
 * 执行台入口复现的 bug）。用显式一次性豁免旗标，而非依赖赋值顺序。 */
let replayNavPending = false;
function gotoHistoryForReplay(): void {
  replayNavPending = true;
  activeTab.value = 'history';
  // 生命期只覆盖本 tick：watch 走 microtask queue 先于这个宏任务消费旗标；
  // 同 tab（无变化不入队）时此处兜底撤销——防用户随后点别的页签被误豁免。
  setTimeout(() => {
    replayNavPending = false;
  }, 0);
}

function openReplay(payload: { tasks: TaskEntry[]; name?: string }): void {
  const first = payload.tasks[0];
  if (!first) return;
  replayPlaylist.value = payload.tasks.length > 1
    ? { name: payload.name ?? tr('长程任务'), ids: payload.tasks.map((t) => t.task_id) }
    : null;
  replayTaskId.value = first.task_id;
  gotoHistoryForReplay();
}

function onReplaySegment(taskId: string): void {
  replayTaskId.value = taskId;
}

/** 执行台「回看上轮」：只有 task_id、无播放列表语境——按单任务回看打开。 */
function onCollectorReplay(taskId: string): void {
  replayPlaylist.value = null;
  replayTaskId.value = taskId;
  gotoHistoryForReplay();
}

/* 离开记录页或再次点击记录，都会退出回看。 */
function onTab(id: WorkspaceView): void {
  if (id === 'settings' || id === 'extensions') {
    openSettings(id === 'extensions' ? 'extensions' : settingsCategory.value);
    return;
  }
  if (id === 'vla') {
    if (replayTaskId.value) closeReplay();
    if (mode.value === 'agent') devicePanelOpen.value = true;
    activeTab.value = 'lanes';
    void nextTick(() => monitorDock.value?.showCard('vla'));
    return;
  }
  if (replayTaskId.value && id === activeTab.value) {
    // 重击当前页签 = 收起回看回到该页列表（回看属于本页内容，非独立页面）。
    closeReplay();
    return;
  }
  activeTab.value = id;
}

watch(activeTab, () => {
  if (replayNavPending) {
    // 打开回放路径自带的 tab 归位——消费豁免旗标，不当「去别处」。
    replayNavPending = false;
    return;
  }
  if (replayTaskId.value) closeReplay();
});

const REPLAY_HASH_RE = /^#\/replay\/(.+)$/;

/** replayTaskId → location.hash（replaceState 不留历史栈，返回键不会被塞满）。 */
function syncReplayHash(): void {
  const id = replayTaskId.value;
  const want = id ? `#/replay/${encodeURIComponent(id)}` : '';
  if ((window.location.hash || '') === want) return;
  const url = want || `${window.location.pathname}${window.location.search}`;
  window.history.replaceState(null, '', url);
}

watch(replayTaskId, syncReplayHash);
watch(replayTaskId, id => { if (id) recordGettingStartedReview(); });

/** location.hash → replayTaskId（手改地址/后退时跟随；replaceState 不会触发，无回环）。 */
function onReplayHashChange(): void {
  const match = window.location.hash.match(REPLAY_HASH_RE);
  const id = match ? decodeURIComponent(match[1]!) : null;
  if (id) {
    if (id !== replayTaskId.value) {
      // 深链直达的任务不在播放列表语境里——按单任务回看打开；同样归位
      // history 页签（回看属于任务历史，进入时切换直播与回放画面）。
      replayPlaylist.value = null;
      replayTaskId.value = id;
      gotoHistoryForReplay();
    }
  } else if (replayTaskId.value) {
    replayTaskId.value = null;
    replayPlaylist.value = null;
  }
}
</script>

<template>
  <div class="shell xr-shell">
    <div class="main" :class="{ 'main-ext': settingsOpen && settingsCategory === 'extensions', 'agent-main': mode === 'agent' && !managementView }">
      <WorkflowNav :mode="mode" :active-tab="activeTab" @mode="selectMode" @tab="onTab">
        <div class="nav-device-controls">
          <div class="nav-footer-group nav-device-group" role="group" :aria-label="tr('设备')">
            <AgentDevicePicker :client="client" :execution-id="executionDeviceId" navigation
              :execution-label="system0ExecutionProfile(system0State)?.label || executionDeviceId"
              :pending-id="deviceSelection.pendingId.value" :selection-error="deviceSelection.error.value"
              :busy="runAdmissionBlocked(snapshot) || launching || applyingTaskDevice" @select="selectExecutionDevice" @inventory="deviceInventory = $event" @registered="onSystem0Changed" />
            <DeviceControls :client="client" :snapshot="snapshot" :system0="system0State" :composer-target="agentWorkspaceOpen ? composerDeviceSeat : undefined"
              :task-controls="currentTaskRef?.activeTaskControls" icon-only
              @notice="(label, text) => notify('safety', label, activeRunTaskId(snapshot), text)" />
          </div>
          <div class="nav-footer-group nav-system-group" role="group" :aria-label="tr('系统')">
            <div class="nav-system-tools">
              <AgentMessageCenter placement="navigation" :history="agentAnnouncementHistory" :unread="notificationPreferences.badge ? agentUnread : 0"
                @open="onAgentMessagesOpen" @detail="openAgentDetail" @clear="clearAgentHistory" />
              <PlatformConnection
                :client="client"
                :rap-id="executionDeviceId"
                :rap-label="system0ExecutionProfile(system0State)?.label || executionDeviceId"
                :server-latency-ms="serverLatencyMs"
                :control-connected="controlConnected"
                :control-phase="controlPhase"
                :control-metrics="controlMetrics"
                :net-stats="netStats"
                :reachable="reachable"
                :latency-ms="latencyMs"
              />
            </div>
          </div>
        </div>
      </WorkflowNav>
      <div class="workspace-content" :class="{ 'settings-workspace': settingsOpen }">
      <SettingsNavigation v-if="settingsOpen" :category="settingsCategory" @select="openSettings" />
      <div ref="workspacePanes" class="workspace-panes" :style="{ '--agent-device-width': agentDeviceWidth ? `${agentDeviceWidth}px` : undefined }" :class="{ 'split-layout': consoleWorkspace, 'agent-layout': mode === 'agent' && !managementView, 'device-collapsed': !devicePanelOpen, 'sidebar-animating': devicePanelAnimating, 'management-layout': managementView }">
      <AgentDeviceDivider :visible="agentWorkspaceOpen && devicePanelOpen" @resize="agentDeviceWidth = $event" />
      <section ref="settingsContent" v-show="settingsOpen && !agentSettingsOpen" class="settings-content">
        <div v-show="settingsCategory === 'devices'" class="settings-page">
          <h2>{{ tr('设备与工具') }}</h2>
          <p class="settings-description">{{ tr('管理设备连接、主从配置与可用工具。') }}</p>
          <div id="device-settings-content" />
        </div>
        <div v-show="settingsCategory === 'platform'" class="settings-page">
          <h2>{{ tr('通用设置') }}</h2>
          <SettingsView :client="client" :active="settingsOpen && settingsCategory === 'platform'" />
        </div>
        <ExtensionsManageView v-show="settingsCategory === 'extensions'" :client="client" :active="settingsOpen && settingsCategory === 'extensions'" />
      </section>
      <AgentWorkspace ref="agentWorkspaceRef" v-show="(mode === 'agent' && !managementView) || agentSettingsOpen" :client="client"
        :settings-open="agentSettingsOpen" :settings-section="agentSettingsSection" :settings-title="agentSettingsTitle" @device-seat="composerDeviceSeat = $event" @getting-started-seat="gettingStartedSeat = $event" @model-selected="agentModelId = $event" @frame-interaction="monitorDock?.closeRailCard()" @settings-open="!settingsOpen && openSettings('agent')" @settings-close="agentSettingsOpen && closeSettings()" />
      <Teleport v-if="gettingStartedSeat && agentWorkspaceOpen" :to="gettingStartedSeat">
        <GettingStarted :client="client" :model-id="agentModelId" :vla-id="onboardingActionSetup?.vlaId" :vla-compatible="onboardingActionSetup?.compatible" :manual-execution="onboardingActionSetup?.manual" :device-id="executionDeviceId" :device-online="!!executionMachine?.online"
          :active-task-id="runningTaskId" :replay-task-id="replayTaskId" @action="onGettingStartedAction" />
      </Teleport>
      <System0RegisterModal :client="client" :visible="gettingStartedRegister" title="添加设备" :busy="runAdmissionBlocked(snapshot)"
        @close="gettingStartedRegister = false" @registered="gettingStartedRegister = false; onSystem0Changed($event)" />
      <ConsoleRail v-show="consoleWorkspace" ref="consoleRail" title="卡片库" v-model:navigation-open="consoleCardNavigationOpen">
        <template #navigation><div id="console-card-navigation" ref="consoleCardNavigationTarget" /></template>
        <template #icons><div ref="leftRailIcons" class="card-library-icons" /></template>
        <div id="console-card-stack" />
        <div v-if="formsMounted">
          <div class="sec">
            <RunForm
              :voice-active="mode === 'pro' && !managementView"
              :task-panel-target="monitoringOpen ? submissionCardContent : undefined"
              :run-settings-target="monitoringOpen ? settingsCardContent : undefined"
              ref="runFormRef"
              device-settings-target="#device-settings-content"
              :device-settings-active="settingsOpen && settingsCategory === 'devices'"
              @open-settings="openSettings('devices')"
              :client="client"
              :controls="debugControls"
              :grounding-id="grounding?.grounding_id ?? null"
              :operator-id="operatorId"
              :system0="system0State"
              :refresh-system0="deviceSelection.refresh"
              :busy="busy"
              @started="onStarted"
              @conflict="onConflict"
              @watcher-changed="previewSource === 'pro' && onWatcherChanged($event)"
              @watcher-scheme-changed="onWatcherSchemeChanged($event)"
              @operator="onOperator"
              @card-loaded="onWorkspaceCardLoaded"
              @assist-changed="onAssistChanged($event, 'pro')"
              @system0-changed="onSystem0Changed"
            />
          </div>
        </div>
        <div v-if="formsMounted">
          <CollectorConsole ref="collectorRef"
            :client="client" :cards-api="client" :snapshot="snapshot" :system0="system0State"
            :controls="taskSetupControls" direct-start :launcher-busy="launching || !!deviceSelection.pendingId.value"
            @device-config-busy="applyingTaskDevice = $event"
            :workspace-settings="workspaceTaskSettings" :workspace-settings-error="workspaceTaskSettingsError"
            :workspace-instruction="workspaceInstruction" :workspace-validation="workspaceValidation"
            :apply-workspace-card="loadWorkspaceCard"
            :task-panel-target="monitoringOpen ? taskSetupContent : undefined"
            :run-settings-target="monitoringOpen ? taskSetupSettings : undefined"
            @selection-changed="onTaskSetupSelection"
            @run-card="launchTask('card')" @started="onStarted" @view-settings="showTaskSetupSettings"
            @system0-changed="onSystem0Changed" @replay="onCollectorReplay"
            @scheme-changed="onWatcherSchemeChanged($event, 'card')" @assist-changed="onAssistChanged($event, 'card')"
          />
        </div>
      </ConsoleRail>

      <!-- 卡片库自适应内容高度，多列画布的常规卡片使用高度预设。 -->
      <div v-show="!settingsOpen" class="right-pane">
      <header v-if="agentWorkspaceOpen" class="workspace-pane-heading agent-canvas-head">
        <PanelLayoutButton side="right" :action="devicePanelOpen ? 'collapse' : 'expand'"
          :label="tr(devicePanelOpen ? '收起卡片库' : '展开卡片库')" :aria-expanded="devicePanelOpen"
          aria-controls="device-panel" @click="toggleDevicePanel" />
        <h2 class="workspace-pane-title sidebar-expanded-content" :aria-hidden="!devicePanelOpen">{{ tr('卡片库') }}</h2>
        <div class="card-navigation-toggle sidebar-expanded-content" :inert="!devicePanelOpen">
          <UiTooltip :label="tr(cardNavigationOpen ? '收起卡片导航' : '展开卡片导航')">
            <button type="button" :aria-label="tr(cardNavigationOpen ? '收起卡片导航' : '展开卡片导航')"
              :aria-expanded="cardNavigationOpen" aria-controls="agent-card-navigation" @click="cardNavigationOpen = !cardNavigationOpen">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="cardNavigationOpen ? 'm7 14 5-5 5 5' : 'm7 10 5 5 5-5'" /></svg>
            </button>
          </UiTooltip>
        </div>
      </header>
      <div v-show="agentWorkspaceOpen" id="agent-card-navigation" ref="cardNavigationTarget"
        class="agent-card-navigation sidebar-expanded-content" :inert="!devicePanelOpen" />
      <div v-show="agentWorkspaceOpen" ref="rightRailIcons" class="card-library-icons sidebar-rail-content"
        :inert="devicePanelOpen" />
      <div class="right-columns" :class="{ 'with-standalone': !!fullHeightPanel, 'sidebar-expanded-content': agentWorkspaceOpen }"
        :inert="agentWorkspaceOpen && !devicePanelOpen">
      <section id="device-panel" class="right" :class="{ 'right-scroll': activeTab === 'lanes' && !replayTaskId, 'console-monitoring': consoleWorkspace, 'management-content': managementView }"
        :tabindex="agentMonitor ? 0 : undefined" :aria-label="agentMonitor ? tr('卡片库') : undefined">
        <div v-if="mode === 'agent' && !managementView && executionMachine && !executionMachine.online" class="device-preview-status">
          {{ tr('设备离线，请在导航栏底部切换到在线设备。') }}
        </div>
        <!-- 记录、监控和设置共用右侧页面；相机只在工作区激活。 -->
        <div v-show="monitoringOpen && !agentWorkspaceOpen" id="workspace-visual-docks" class="workspace-visual-docks"
          :data-columns="visualOrder.columns">
          <div v-show="visualOrder.status" id="workspace-status-dock" :style="{ gridRow: visualOrder.status }" />
          <div v-show="visualOrder.cameras" id="workspace-camera-dock" :style="{ gridRow: visualOrder.cameras }" />
        </div>

        <div class="lower">
          <div class="tabpane">
          <MonitorDock v-show="activeTab === 'lanes'" ref="monitorDock" :enabled="monitoringOpen"
            :vertical="mode === 'agent'" :rail-target="collapsedCardRail"
            :navigation-target="agentWorkspaceOpen ? cardNavigationTarget : consoleCardNavigationTarget"
            :navigation-expanded="agentWorkspaceOpen ? cardNavigationOpen && devicePanelOpen
              : consoleWorkspace && consoleCardNavigationOpen && !consoleRail?.collapsed" :show-judge="humanConsoleVisible" :show-feed="monitoringOpen || !!viewedTaskId"
            :show-task="monitoringOpen" :auto-task-id="runningTaskId" :auto-task-float="agentWorkspaceOpen && !devicePanelOpen"
            :task-idle="!busy" :home-targets="dockHomes" :show-cameras="monitoringOpen" :camera-square="cameraLayout === 'square' && cameraIds.length === 3"
            :show-logs="monitoringOpen" :show-robot="consoleWorkspace || agentWorkspaceOpen" :show-submission="monitoringOpen" :show-settings="monitoringOpen"
            :left-target="mode === 'agent' ? undefined : '#console-card-stack'"
            :top-target="mode === 'agent' ? undefined : '#workspace-visual-docks'"
            :full-height-target="mode === 'agent' ? undefined : '#standalone-layout-panel'"
            @return-task="consoleRail?.restore()" @open-left="consoleRail?.restore()" @visual-order="visualOrder = $event"
            @height-change="fullHeightPanel = $event">
            <template #cameras-tools="{ cameraWidth, setCameraWidth, toolsHidden }">
              <div class="camera-tools" :class="{ 'camera-tools-hidden': toolsHidden }" :inert="toolsHidden"
                role="group" :aria-label="tr('实时画面')" @pointerdown.stop>
                <label class="camera-control camera-select">
                  <select :value="cameraLayout" :aria-label="tr('相机排列')"
                    @change="setCameraLayout(($event.target as HTMLSelectElement).value as CameraLayout)">
                    <option value="single">{{ tr('一行') }}</option>
                    <option value="square">{{ tr('两行') }}</option>
                    <option value="triple">{{ tr('三行') }}</option>
                  </select>
                </label>
                <CameraViewMenu v-if="executionDeviceId && cameraViews.length" :views="cameraViews" :preferences="cameraPreferences"
                  @update:preferences="setCameraPreferences" />
                <label v-if="setCameraWidth" class="camera-control camera-select">
                  <select :value="cameraWidth" :aria-label="tr('三视图宽度')"
                    @change="setCameraWidth(($event.target as HTMLSelectElement).value)">
                    <option v-for="preset in cameraWidthPresets" :key="preset.value" :value="preset.value">{{ tr(preset.label) }}</option>
                  </select>
                </label>
              </div>
            </template>
            <template #cameras>
              <CameraWall
                :active="monitoringOpen && (mode !== 'agent' || (!!executionMachine?.online && (devicePanelOpen || monitorDock?.cardInView('cameras'))))"
                :client="client"
                :layout="cameraLayout"
                :camera-ids="cameraIds"
                :reorderable="!!executionDeviceId"
                @reorder="reorderCameras"
                :show-camera-names="cameraPreferences.showNames"
                :show-camera-fps="cameraPreferences.showFps"
                :show-annotation-button="cameraPreferences.showAnnotationButton"
                :status-target="statusCardContent"
                :composer-status-target="agentWorkspaceOpen ? composerDeviceSeat : undefined"
                :busy="busy"
                :active-instruction="busy ? liveVlaInstruction : null"
                :grounding="grounding"
                @grounding="grounding = $event"
                :active-task-id="snapshot?.active_task_id ?? null"
                :system0="system0State"
                :recording="recordingLive"
                :recording-clock="snapshot?.recording_clock ?? null"
                :record-video="snapshot?.active_record_video ?? null"
                :record-skip-pause="snapshot?.active_record_skip_pause ?? null"
                :paused="!!snapshot?.paused"
                :started-at="snapshot?.started_at ?? null"
                :flow="flowState"
              />
            </template>
            <template #status><div id="monitor-camera-status" ref="statusCardContent" /></template>
            <template #robot>
              <RobotStateCard :client="client" :busy="busy" :expanded="true" :docked="true"
                :execution-id="executionDeviceId" :gripper-range="gripperRange" />
            </template>
            <template #submission><div id="monitor-submission" ref="submissionCardContent" class="dock-form-body" /></template>
            <template #taskSetup><div id="monitor-task-setup" ref="taskSetupContent" class="dock-form-body" /></template>
            <template #settings>
              <div v-if="hasTaskCard" class="settings-source" role="group" :aria-label="tr('运行参数来源')">
                <button type="button" :aria-pressed="settingsSource === 'pro'" @click="settingsSource = 'pro'">{{ tr('工作区设置') }}</button>
                <button type="button" :aria-pressed="settingsSource === 'card'" @click="settingsSource = 'card'">{{ tr('任务卡设置') }}</button>
              </div>
              <div v-show="settingsSource === 'pro'" id="monitor-settings" ref="settingsCardContent" class="dock-form-body" />
              <div v-show="settingsSource === 'card'" id="monitor-task-setup-settings" ref="taskSetupSettings" class="dock-form-body" />
            </template>
            <template #judge>
              <!-- Keep one listener for deliberate operator inputs across tabs. -->
              <HumanJudgePanel
                v-show="humanConsoleVisible"
                :client="client"
                :snapshot="snapshot"
                :human-mode="humanMode"
                id="human-judge-console"
                :human-assist="assistAvailable"
              />
            </template>
            <template #feed>
              <HumanLogView v-if="activeSurface === 'human-judge'"
                            :client="client" :task-id="humanLogTaskId" />
              <SchemeStatusPanel v-else-if="activeSurface !== 'link-lanes'"
                                 :client="client" :snapshot="snapshot" :scheme="currentScheme" />
              <WatcherLanes v-else lane="judge" :client="client"
                            :task-id="viewedTaskId"
                            :watcher-scheme="snapshot?.active_task_id === viewedTaskId ? snapshot?.active_watcher_scheme : null"
                            :active="busy && snapshot?.active_task_id === viewedTaskId && currentScheme.surface === 'link-lanes'" />
            </template>
            <template #task>
              <CurrentTaskCard ref="currentTaskRef" :client="client" :snapshot="snapshot" :controls="runControls"
                :read-only-details="!!snapshot?.active_card_id" :agent-workspace="mode === 'agent'" in-dock
                :action-stop="actionOutcome?.taskId === viewedTaskId ? actionOutcome.notice : null" />
            </template>
            <template #watcher>
              <WatcherStream :client="client" :task-id="snapshot?.active_task_id ?? null" />
            </template>
            <template #outbox>
              <WatcherLanes lane="out" :client="client" :task-id="viewedTaskId" />
            </template>
            <template #inbox>
              <WatcherLanes lane="in" :client="client" :task-id="viewedTaskId" />
            </template>
            <template #vla>
              <VlaLogView :client="client" :task-id="viewedTaskId" :busy="busy" @outcome="actionOutcome = $event" />
            </template>
          </MonitorDock>
          <div v-show="activeTab === 'history'" class="tabpane">
            <TaskHistory :client="client" :current-task-id="viewedTaskId"
                         :active="activeTab === 'history' && !replayTaskId" :replaying="!!replayTaskId"
                         @replay="openReplay" @back="closeReplay"
                         @action-log="pinnedTaskId = $event; onTab('vla')">
              <template #replay>
                <ReplayView v-if="replayTaskId" :client="client" :task-id="replayTaskId"
                  :playlist="replayPlaylist" hide-back @segment-change="onReplaySegment" />
              </template>
            </TaskHistory>
          </div>
          <div v-show="activeTab === 'sysmon'" class="tabpane">
            <SystemMonitor :client="client" :active="activeTab === 'sysmon'" />
          </div>
          </div>
        </div>
      </section>
      <aside id="standalone-layout-panel" v-show="fullHeightPanel" class="standalone-panel" :aria-label="tr('独立栏')" />
      </div>
      </div>
      <!-- 通用网页嵌入右栏：固定宽、可折叠/拖拽，页面本身在独立 iframe
           中运行。这里不绑定 XR-Harness 协议；输入任意 HTTP(S) URL 即可换页。 -->
      </div>
      </div>
    </div>
    <!-- Notifications rise beside the navigation bell. -->
    <AgentAnnouncementToast
      :items="visibleAnnouncements"
      :suppressed="agentMessagesOpen"
      :skin="notifyStyle"
      @dismiss="dismissAnnouncement"
      @detail="openAgentDetail"
    />
    <AgentMessageDetail
      v-if="agentDetail"
      :item="agentDetail"
      @close="agentDetail = null"
    />
  </div>
</template>

<style scoped>
.shell {
  display: flex;
  flex-direction: column;
  height: 100vh;
  height: 100dvh;
  overflow: hidden;
}
/* 三列:左侧控制台(可调宽/收起) | 主内容(视频墙 + tab 区,自适应) | 网页嵌入侧栏
 * (宽度由 BrainChatPanel 自定:默认 380,左缘拖拽 320–900 记忆 / 折叠 32) */
.main {
  flex: 1;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
  display: grid;
  grid-template-columns: 190px minmax(0, 1fr);
  grid-template-rows: minmax(0, 1fr);
}
.brain-lamp {
  margin-left: 8px;
  font-size: 11px;
  font-weight: 500;
  padding: 2px 8px 2px 6px;
  border-radius: 999px;
  vertical-align: 1px;
}
.brain-lamp::before {
  content: '●';
  margin-right: 4px;
}
.brain-lamp.running {
  color: var(--xr-ok-strong);
  background: rgba(31, 157, 85, 0.1);
}
.brain-lamp.running::before {
  animation: lamp-pulse 1.4s ease-in-out infinite;
}
.brain-lamp.ended {
  color: var(--xr-text-2);
  background: var(--xr-surface-3);
}
.brain-lamp.offline {
  color: var(--xr-danger);
  background: rgba(207, 63, 63, 0.08);
}
.brain-lamp.pending {
  color: var(--xr-warn);
  background: rgba(217, 160, 43, 0.12);
}
@keyframes lamp-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}
.sec-title {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 14px 16px 0;
  font-size: 11px;
  font-weight: 700;
  color: var(--xr-text-3);
  letter-spacing: 0.14em;
  white-space: nowrap;
}
.sec-title::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--xr-line-soft);
}
.right {
  min-width: 0;
  min-height: 0;
  padding: 10px 14px 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: hidden;
}
.workspace-visual-docks {
  display: grid; grid-template-columns: minmax(0, 1fr); align-items: start;
  gap: 12px var(--xr-camera-gap); min-height: 4px;
}
.workspace-visual-docks[data-columns="2"] { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.workspace-visual-docks[data-columns="3"] { grid-template-columns: var(--xr-camera-columns); }
#workspace-status-dock { display: grid; grid-column: 1 / -1; grid-template-columns: subgrid; }
#workspace-camera-dock { position: relative; display: grid; grid-column: 1 / -1; align-items: start; grid-template-columns: var(--xr-camera-columns); gap: var(--xr-camera-gap); }
#workspace-camera-dock:empty, #workspace-status-dock:empty { display: none; }
#monitor-camera-status { container: camera-wall / inline-size; }
#console-card-stack { display: flex; min-width: 0; flex-direction: column; gap: 10px; margin: 10px var(--xr-card-library-inset); }
.right-columns { position: relative; display: flex; flex: 1; min-width: 0; min-height: 0; }
.right-columns > .right { flex: 1; min-width: 0; }
.camera-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; min-width: 0; }
.camera-tools-hidden { visibility: hidden; }
.camera-tools :deep(.camera-control) {
  box-sizing: border-box;
  position: relative;
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  padding: 0 20px 0 8px;
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-xs);
  background: var(--xr-surface);
  color: var(--xr-text);
  font: inherit;
  font-size: var(--xr-fs-caption);
  white-space: nowrap;
  cursor: pointer;
}
.camera-tools :deep(.camera-control)::after {
  content: '';
  position: absolute;
  right: 8px;
  top: calc(50% - 3px);
  width: 4px;
  height: 4px;
  border: solid currentColor;
  border-width: 0 1px 1px 0;
  transform: rotate(45deg);
  pointer-events: none;
}
.camera-tools :deep(.camera-control[aria-expanded="true"]) { border-color: var(--xr-control-hover-line); }
.camera-tools .camera-select { padding: 0; }
.camera-tools .camera-select select {
  appearance: none;
  min-height: 0;
  height: 22px;
  border: 0;
  border-radius: inherit;
  padding: 0 20px 0 8px;
  background-color: transparent !important;
  color: inherit;
  font: inherit;
  cursor: pointer;
}
.settings-source { display: flex; flex: none; align-items: center; gap: 4px; padding: 6px var(--dock-content-padding); border-bottom: 1px solid var(--xr-line-soft); }
.settings-source button { border: 0; border-radius: 5px; padding: 5px 8px; font: inherit; font-size: var(--xr-fs-caption); color: var(--xr-muted); background: transparent; cursor: pointer; }
.settings-source button[aria-pressed="true"] { color: var(--xr-selected-text); background: var(--xr-selected-bg); }
.dock-form-body { container: run-form / inline-size; overflow: auto; scrollbar-gutter: stable; }
.standalone-panel { min-width: 0; min-height: 0; height: 100%; background: var(--xr-surface); border-left: 1px solid var(--xr-line); }
/* Cameras size to their content; the tab area takes whatever remains. */
.lower {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

/* 主窗口（信息流页签）：整列滚动，内容按自然高度排布。
   —— 信息流区块固定长度（--lanes-height），一屏放不下就滚，不再把三栏压扁。
   只在这一档生效：其它页签（系统事件流 / 邮件 / Action 日志 / 历史 / 设置）仍旧
   各自吃满高度、内部滚动，行为一字未改。 */
.right-scroll {
  overflow-x: hidden;
  overflow-y: auto;
  scrollbar-gutter: stable;
}
/* Keep the cameras and monitoring region at their declared sizes inside the scroller. */
.right-scroll > * {
  flex: none;
}
.right-scroll .lower,
.right-scroll .tabpane {
  flex: 0 0 auto;
  min-height: 0;
}
.tabpane {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.dock-managed .scheme-panel { overflow-y: auto; scrollbar-gutter: stable; }
@media (max-width: 900px) {
  .main {
    grid-template-columns: minmax(0, 1fr);
  }
  .main > .console-rail { max-width: 100%; }
  .main > .brain-panel { box-sizing: border-box; }
  /* 插件管理 tab 窄屏（浏览器验收实测 430x900）：单列堆叠时左控制台/网页
     嵌入栏把管理区挤成 141px 一条，保存条盖住正文。仅此 tab：管理区独占
     主区高度；控制台/网页栏只隐藏不卸载（运行控制与 iframe 保活），顶栏
     （含急停）在 .main 之外不受影响。桌面与其余页签布局不变。 */
  .main-ext {
    grid-template-rows: minmax(0, 1fr);
  }
  .main-ext > .console-rail,
  .main-ext > .brain-panel {
    display: none;
  }
}
</style>
