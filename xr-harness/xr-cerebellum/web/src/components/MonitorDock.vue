<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch, type ComponentPublicInstance } from 'vue';
import { t as tr } from '../i18n';
import PanelLayoutButton from './PanelLayoutButton.vue';
import UiTooltip from './UiTooltip.vue';
import CardIconNavigation from './CardIconNavigation.vue';
import { cameraWidthPresets, dockOpening, dockOpeningAt, dockSeparators, placeDockCards, projectDockCards, snapDockDimension, resizeFloatingRect, type CameraWidthPreset, type DockRect as FloatRect, type DockBand } from '../dockLayout';
import { groupOwner, mergeDockGroups, normalizeDockGroups, type DockGroups } from '../dockGroups';

const cards = {
  judge: { title: '人工判定', icon: 'M5 3h14v18H5zM8 12l3 3 5-6' },
  feed: { title: '判定记录', icon: 'M12 4v15M5 20h14M3 8l3-3 3 3m6 0 3-3 3 3M3 8h6m6 0h6M6 8l-3 6h6L6 8Zm12 0-3 6h6l-3-6Z' },
  task: { title: '任务控制', icon: 'M6 5H4v15h16V5h-3M8 3h8v4H8zM10 10l5 3-5 3z' },
  cameras: { title: '实时画面', icon: 'M3 6h12v12H3zM15 10l6-3v10l-6-3' },
  robot: { title: '设备状态', icon: 'M7 8h10l2 3v7H5v-7zM12 4v4M9 13h.01M15 13h.01M9 16h6M2 13h3m14 0h3' },
  submission: { title: '指令编排', icon: 'M12 16V3m-5 5 5-5 5 5M4 14v6h16v-6' },
  taskSetup: { title: '任务卡片', icon: 'M5 4h14v16H5zM8 8h8M8 12h4m1 4h3m-1.5-1.5v3' },
  settings: { title: '运行参数', icon: 'M4 6h16M4 12h16M4 18h16M8 4v4m8 2v4m-6 2v4' },
  status: { title: '运行状态', icon: 'M3 12h4l3-6 4 12 3-6h4' },
  outbox: { title: '发件记录', icon: 'M3 10v9h18v-9l-9 5-9-5Zm9 1V3m-3 3 3-3 3 3' },
  inbox: { title: '收件记录', icon: 'M3 10v9h18v-9l-9 5-9-5Zm9-7v8m-3-3 3 3 3-3' },
  vla: { title: '动作日志', icon: 'M4 5h16v14H4zM7 9l3 3-3 3m6 0h4' },
  watcher: { title: '系统事件', icon: 'M8 5h12M8 12h12M8 19h12M4 5h.01M4 12h.01M4 19h.01' },
} as const;
type Panel = keyof typeof cards;
const panelIds = Object.keys(cards) as Panel[];
type Primary = 'judge' | 'feed';
type Preset = { span?: number; height?: number };
type DockZone = 'left' | 'right' | 'top';
type DockFit = { area: 'camera' | 'grid'; anchor: Panel; columns: number; start: number; span: number };
type Placement = {
  order: Panel[];
  wide: Primary;
  sizes: Partial<Record<Panel, Preset>>;
  groups: DockGroups<Panel>;
  zones: Partial<Record<Panel, DockZone>>;
  starts: Partial<Record<Panel, number>>;
  rowBreaks: Panel[];
  fits: Partial<Record<Panel, DockFit>>;
  topOrder: Panel[];
  collapsed: Panel[];
  floats: Partial<Record<Panel, FloatRect>>;
  tabs: Partial<Record<Panel, Panel>>;
  fullHeight?: Panel;
  cameraWidth?: CameraWidthPreset;
};
const props = defineProps<{
  enabled: boolean;
  vertical?: boolean;
  railTarget?: HTMLElement | null;
  navigationTarget?: HTMLElement | null;
  navigationExpanded?: boolean;
  showJudge: boolean;
  showFeed: boolean;
  showTask: boolean;
  autoTaskId?: string | null;
  autoTaskFloat?: boolean;
  taskIdle?: boolean;
  showCameras: boolean;
  cameraSquare?: boolean;
  showRobot: boolean;
  showSubmission: boolean;
  showSettings: boolean;
  showLogs: boolean;
  homeTargets?: Partial<Record<Panel, string>>;
  leftTarget?: string;
  topTarget?: string;
  fullHeightTarget?: string;
}>();
const emit = defineEmits<{ 'return-task': []; 'open-left': []; 'visual-order': [order: { status: number; cameras: number; columns: number }]; 'height-change': [panel: Panel | null] }>();
const titleOf = (id: Panel) => cards[id].title;
const legacyAgentKey = 'xr.monitorDock.agent';
const key = computed(() => props.vertical ? 'xr.monitorDock.agent.canvas' : 'xr.monitorDock');
const focused = ref<Panel>();
const leftPreview = ref<FloatRect>();
const groupPicker = ref<Panel>();
const groupPreview = ref<Panel>();
const payloadHost = ref<Partial<Record<Panel, string>>>({});


function load(): Placement {
  const order: Panel[] = props.vertical ? ['status', 'cameras', 'task', 'robot', 'judge', 'feed'] : ['task', 'judge', 'feed', 'submission', 'taskSetup', 'settings', 'robot'];
  order.push(...(['submission', 'taskSetup', 'settings', 'cameras', 'status', 'outbox', 'inbox', 'vla', 'watcher'] as Panel[]).filter(id => !order.includes(id)));
  const defaults: Placement = { order, wide: 'feed', sizes: {}, groups: {}, zones: {}, starts: {}, rowBreaks: [], fits: {}, floats: {}, tabs: {}, collapsed: [], topOrder: ['status', 'cameras'] };
  try {
    const saved = localStorage.getItem(key.value);
    const legacyAgent = props.vertical && saved === null;
    const value = JSON.parse(saved ?? (legacyAgent ? localStorage.getItem(legacyAgentKey) : null) ?? 'null') as
      (Partial<Placement> & { statusBelowCamera?: boolean }) | null;
    if (Array.isArray(value?.order) && (value.wide === 'judge' || value.wide === 'feed')) {
      const known = value.order.filter(id => order.includes(id));
      if (!known.includes('taskSetup') && known.includes('submission')) {
        known.splice(known.indexOf('submission') + 1, 0, 'taskSetup');
      }
      const sizes: Placement['sizes'] = {};
      const zones: Placement['zones'] = {};
      const starts: Placement['starts'] = {};
      const floats: Placement['floats'] = {};
      const fits: Placement['fits'] = {};
      const tabs: Placement['tabs'] = {};
      const groups = normalizeDockGroups(order, value.groups ?? {});
      const legacyTop: Panel[] = value.statusBelowCamera ? ['cameras', 'status'] : defaults.topOrder;
      const topOrder = Array.isArray(value.topOrder)
        ? [...new Set([...value.topOrder.filter(id => order.includes(id)), ...legacyTop])] : legacyTop;
      for (const id of order) {
        const zone = value.zones?.[id];
        if (zone === 'left' || zone === 'right' || zone === 'top') zones[id] = zone;
        const float = value.floats?.[id];
        if (float && [float.left, float.top, float.width, float.height].every(Number.isFinite)
            && float.width > 0 && float.height > 0) floats[id] = float;
        const fit = value.fits?.[id];
        if (fit && (fit.area === 'camera' || fit.area === 'grid') && id !== fit.anchor && order.includes(fit.anchor)
          && (fit.columns === 2 || fit.columns === 3) && Number.isInteger(fit.start) && Number.isInteger(fit.span)
          && fit.start > 0 && fit.span > 0 && fit.start + fit.span <= fit.columns + 1) fits[id] = fit;
        const tab = value.tabs?.[id];
        if (tab && (tab === id || groups[id]?.includes(tab))) tabs[id] = tab;
        const start = value.starts?.[id];
        if (start === 1 || start === 2 || start === 3) starts[id] = start;
        const item = value.sizes?.[id];
        if (!item) continue;
        sizes[id] = { span: [1, 2, 3].includes(item.span ?? 0) ? item.span : undefined,
          height: [0, 1, 2].includes(item.height ?? -1) ? item.height : undefined };
      }
      for (const id of order) if (zones[id] === 'top' && !topOrder.includes(id)) topOrder.push(id);
      // The previous Agent rail rendered its top cards in a separate strip.
      const top = !legacyAgent ? [] : topOrder.filter(id => (zones[id] === 'top'
        || ((id === 'cameras' || id === 'status') && zones[id] !== 'right')) && id !== value.fullHeight);
      return { order: [...new Set([...top, ...known, ...order])], wide: value.wide, sizes, zones, starts, groups, fits,
        rowBreaks: Array.isArray(value.rowBreaks) ? value.rowBreaks.filter(id => order.includes(id)) : [],
        floats, tabs, topOrder,
        collapsed: Array.isArray(value.collapsed) ? value.collapsed.filter(id => order.includes(id)) : [],
        fullHeight: !props.vertical && value.fullHeight && order.includes(value.fullHeight) ? value.fullHeight : undefined,
        cameraWidth: cameraWidthPresets.find(preset => preset.value === value.cameraWidth)?.value };
    }
  } catch { /* Fall back to the default placement when storage is unavailable. */ }
  return defaults;
}

const placement = ref(load());
const automaticTaskRect = ref<FloatRect>();
const manualTaskOwner = computed(() => groupOwner(placement.value.groups, 'task') ?? 'task');
const taskManuallyFloating = computed(() => !!placement.value.floats[manualTaskOwner.value]);
const floating = computed(() => automaticTaskRect.value && !taskManuallyFloating.value
  ? { ...placement.value.floats, task: automaticTaskRect.value }
  : placement.value.floats);
const displayGroups = computed(() => {
  const groups = placement.value.groups;
  if (!automaticTaskRect.value || manualTaskOwner.value === 'task') return groups;
  const owner = manualTaskOwner.value;
  return { ...groups, [owner]: groups[owner]?.filter(id => id !== 'task') ?? [] };
});
const activeGroups = computed(() => placement.value.tabs);
const fullHeight = computed({
  get: () => placement.value.fullHeight,
  set: value => { placement.value.fullHeight = value; },
});
watch(placement, value => {
  try { localStorage.setItem(key.value, JSON.stringify(value)); }
  catch { /* Placement is still usable for this page. */ }
}, { deep: true, flush: 'sync' });

const root = ref<HTMLElement>();
const guides = ref<HTMLElement>();
const panelNodes: Partial<Record<Panel, HTMLElement>> = {};
function setPanelNode(id: Panel, node: Element | ComponentPublicInstance | null): void {
  const previous = panelNodes[id];
  if (previous === node) return;
  if (previous) observer?.unobserve(previous);
  if (node instanceof HTMLElement) {
    panelNodes[id] = node;
    observer?.observe(node);
  } else delete panelNodes[id];
}
const width = ref(0);
const columnCount = computed(() => {
  if (!props.enabled || props.vertical || width.value < 500) return 1;
  return width.value < 680 ? 2 : 3;
});
const columns = computed(() => columnCount.value > 1);
const visible = computed<Record<Panel, boolean>>(() => ({
  judge: props.showJudge, feed: props.showFeed, task: props.showTask, cameras: props.showCameras,
  robot: props.showRobot, submission: props.showSubmission, taskSetup: props.showSubmission, settings: props.showSettings, status: props.showCameras,
  outbox: props.showLogs, inbox: props.showLogs, vla: props.showLogs, watcher: props.showLogs,
}));
const ownerOf = (id: Panel) => groupOwner(displayGroups.value, id);
const membersOf = (id: Panel) => [id, ...(displayGroups.value[id] ?? [])].filter(panel => visible.value[panel]);
function activeMember(id: Panel): Panel {
  const active = activeGroups.value[id];
  const members = membersOf(id);
  if (id === 'task' && automaticTaskRect.value) return 'task';
  return active && members.includes(active) ? active : members[0] ?? id;
}
function shown(id: Panel): boolean { return !ownerOf(id) && membersOf(id).length > 0; }
const headingOf = (id: Panel) =>
  membersOf(id).map(member => tr(titleOf(member))).join(' · ') || tr(titleOf(id));
const hasTabs = (id: Panel) => membersOf(id).length > 1;
const isSlim = (id: Panel) => id === 'status' && !hasTabs(id);
const groupPaneId = (owner: Panel, panel: Panel) => `dock-group-${owner}-${panel}`;
watch(() => placement.value.groups, async groups => {
  const targets: Partial<Record<Panel, string>> = {};
  for (const id of panelIds) {
    const owner = groupOwner(groups, id);
    if (owner) targets[id] = '#' + groupPaneId(owner, id);
  }
  // The destination tab body must be mounted before moving a live subtree.
  await nextTick();
  if (groups === placement.value.groups) payloadHost.value = targets;
}, { immediate: true });
function payloadTarget(id: Panel): HTMLElement | string | undefined {
  if (railMember.value === id && railPayload.value) return railPayload.value;
  if (id === 'task' && automaticTaskRect.value) return;
  return payloadHost.value[id];
}
const displayedFullHeight = computed(() => props.enabled && fullHeight.value && !floating.value[fullHeight.value] && shown(fullHeight.value)
  ? fullHeight.value : null);
watch(displayedFullHeight, value => emit('height-change', value), { immediate: true });

function homeTarget(id: Panel): string | undefined {
  if (!props.enabled && props.homeTargets?.[id] === props.leftTarget) return props.leftTarget;
  if (placement.value.zones[id] === 'left' && props.leftTarget) return props.leftTarget;
  if (placement.value.zones[id] === 'right') return;
  if (placement.value.zones[id] === 'top' && id !== 'cameras' && id !== 'status') return props.topTarget;
  return props.homeTargets?.[id];
}
function atHome(id: Panel): boolean {
  return !!homeTarget(id) && (!props.enabled || (!floating.value[id] && displayedFullHeight.value !== id));
}
function baseHost(id: Panel): string | undefined {
  if (displayedFullHeight.value === id) return props.fullHeightTarget;
  if (floating.value[id] && props.enabled) return 'body';
  if (atHome(id)) return homeTarget(id);
}
function topHost(id: Panel): string | undefined {
  return id === 'cameras' || id === 'status' ? props.homeTargets?.[id] : props.topTarget;
}
const visualRows = computed(() => placement.value.topOrder.filter(id =>
  shown(id) && !!topHost(id) && baseHost(id) === topHost(id)));
const visualRow = (id: Panel) => visualRows.value.indexOf(id) + 1;
watch([visualRows, columnCount], () => emit('visual-order', {
  status: visualRow('status'), cameras: visualRow('cameras'), columns: columnCount.value,
}), { immediate: true });

const activeFits = computed(() => {
  const active = new Map<Panel, DockFit>();
  if (!columns.value) return active;
  const cameraHost = props.homeTargets?.cameras;
  for (const id of placement.value.order) {
    const fit = placement.value.fits[id];
    if (!fit || fit.columns !== columnCount.value || !shown(id) || baseHost(id) || floating.value[id]
      || !shown(fit.anchor) || floating.value[fit.anchor] || placement.value.fits[fit.anchor]) continue;
    if (fit.area === 'camera' ? fit.anchor === 'cameras' && cameraHost && baseHost('cameras') === cameraHost
      : !baseHost(fit.anchor)) active.set(id, fit);
  }
  return active;
});
function host(id: Panel): string | undefined {
  return activeFits.value.get(id)?.area === 'camera' ? props.homeTargets?.cameras : baseHost(id);
}
const docked = computed(() => placement.value.order.filter(id => shown(id) && !activeFits.value.has(id) && !baseHost(id) && !floating.value[id]));
const leftPanels = computed(() => placement.value.order.filter(id => shown(id) && !!props.leftTarget && host(id) === props.leftTarget));
const cardBodyId = (id: Panel) => `dock-card-body-${id}`;
function canCollapse(id: Panel): boolean {
  return props.vertical ? !host(id) && !floating.value[id] : !!props.leftTarget && host(id) === props.leftTarget;
}
function isCollapsed(id: Panel): boolean {
  return canCollapse(id) && placement.value.collapsed.includes(id);
}
function expandCard(id: Panel): void {
  if (isCollapsed(id)) placement.value.collapsed = placement.value.collapsed.filter(card => card !== id);
}

let suppressHeaderClick: Panel | undefined;
function isHeaderControl(target: EventTarget | null): boolean {
  return target instanceof Element && !!target.closest('button:not(.dock-disclosure), select, input, textarea, a, label');
}
function pressHeader(event: PointerEvent, id: Panel): void {
  suppressHeaderClick = undefined;
  focused.value = id;
  if (props.enabled && !isHeaderControl(event.target)) drag(event, id);
}
function clickHeader(event: MouseEvent, id: Panel): void {
  if (!canCollapse(id) || isHeaderControl(event.target)) return;
  if (event.detail && suppressHeaderClick === id) {
    suppressHeaderClick = undefined;
    return;
  }
  if (isCollapsed(id)) expandCard(id);
  else {
    placement.value.collapsed = [...placement.value.collapsed, id];
    if (groupPicker.value === id) groupPicker.value = undefined;
  }
}
const libraryPanels = computed(() => props.vertical ? docked.value : leftPanels.value);
const railTrack = ref<HTMLElement>();
const iconReorderTrack = ref<HTMLElement>();
const iconPreview = ref<FloatRect>();

function reorderLibrary(ordered: Panel[]): void {
  const cards = ordered.filter(id => libraryPanels.value.includes(id));
  let next = 0;
  const order = placement.value.order.map(id => cards.includes(id) ? cards[next++]! : id);
  if (order.some((id, index) => id !== placement.value.order[index])) {
    placement.value = { ...placement.value, order };
  }
}

function moveIconBy(id: Panel, offset: number, ids: Panel[]): void {
  const index = ids.indexOf(id);
  const next = index + offset;
  if (index < 0 || next < 0 || next >= ids.length) return;
  const ordered = ids.filter(item => item !== id);
  ordered.splice(next, 0, id);
  reorderLibrary(ordered);
}

function preventIconPan(event: TouchEvent): void {
  if (iconReorderTrack.value && event.cancelable) event.preventDefault();
}
const railCard = ref<{
  id: Panel; anchor: HTMLButtonElement; pinned: boolean;
  placeholder?: { owner: Panel; height: number };
}>();
const railMember = computed(() => railCard.value ? activeMember(railCard.value.id) : undefined);
const railPopup = ref<HTMLElement>();
const railPayload = ref<HTMLElement>();
const railPopupStyle = ref<Record<string, string>>({});
let hoverOpen: number | undefined;
let hoverClose: number | undefined;
let ignoreClick: HTMLElement | undefined;

function closeRailCard(restoreFocus = false): void {
  window.clearTimeout(hoverOpen);
  window.clearTimeout(hoverClose);
  const anchor = railCard.value?.anchor;
  railCard.value = undefined;
  if (restoreFocus) anchor?.focus({ preventScroll: true });
}

function positionRailCard(): void {
  const button = railCard.value?.anchor.getBoundingClientRect();
  const rail = props.railTarget?.getBoundingClientRect();
  if (!rail || !button) return;
  const gap = 8;
  const right = !!props.vertical;
  const available = right ? rail.left : window.innerWidth - rail.right;
  const width = Math.min(390, Math.max(0, available - 2 * gap));
  railPopupStyle.value = {
    width: `${width}px`,
    left: `${right ? rail.left - width - gap : rail.right + gap}px`,
    '--dock-popup-top': `${Math.max(gap, Math.min(button.top, window.innerHeight - gap))}px`,
  };
}

function openRailCard(id: Panel, anchor: HTMLButtonElement, pinned: boolean): void {
  window.clearTimeout(hoverClose);
  const owner = ownerOf(id) ?? id;
  const height = panelNodes[owner]?.getBoundingClientRect().height;
  const placeholder = railCard.value?.placeholder?.owner === owner
    ? railCard.value.placeholder : height ? { owner, height } : undefined;
  railCard.value = { id, anchor, pinned, placeholder };
  positionRailCard();
}

function hoverRailCard(id: Panel, event: PointerEvent): void {
  if (event.pointerType !== 'mouse' || railCard.value?.pinned || gestureCursor.value
      || (id === 'task' && (automaticTaskRect.value || taskManuallyFloating.value))) return;
  window.clearTimeout(hoverOpen);
  window.clearTimeout(hoverClose);
  const anchor = event.currentTarget as HTMLButtonElement;
  hoverOpen = window.setTimeout(() => openRailCard(id, anchor, false), 160);
}

function keepRailCardOpen(): void { window.clearTimeout(hoverClose); }

function hasRailOverlay(target?: Node): boolean {
  const triggers = railPopup.value?.querySelectorAll('[aria-expanded="true"][aria-controls]') ?? [];
  return [...triggers].some(trigger => {
    const overlay = document.getElementById(trigger.getAttribute('aria-controls') ?? '');
    return overlay && (!target || overlay.contains(target));
  });
}

function leaveRailCard(): void {
  window.clearTimeout(hoverOpen);
  if (!railCard.value?.pinned) {
    window.clearTimeout(hoverClose);
    hoverClose = window.setTimeout(() => { if (!hasRailOverlay()) closeRailCard(); }, 180);
  }
}

function consumeIconDragClick(event: MouseEvent): boolean {
  if (!event.detail || ignoreClick !== event.currentTarget) return false;
  ignoreClick = undefined;
  return true;
}

function clickRailCard(id: Panel, event: MouseEvent): void {
  const anchor = event.currentTarget as HTMLButtonElement;
  if (consumeIconDragClick(event)) return;
  window.clearTimeout(hoverOpen);
  if (id === 'task' && (automaticTaskRect.value || taskManuallyFloating.value)) {
    focused.value = automaticTaskRect.value ? 'task' : manualTaskOwner.value;
    if (taskManuallyFloating.value && manualTaskOwner.value !== 'task') activeGroups.value[manualTaskOwner.value] = 'task';
    return;
  }
  if (railCard.value?.id === id && railCard.value.pinned) closeRailCard();
  else {
    openRailCard(id, anchor, true);
    if (!event.detail) void nextTick(() => railPopup.value?.querySelector<HTMLElement>('.panel-layout-button')?.focus());
  }
}

function onRailOutside(event: PointerEvent): void {
  const target = event.target as Node | null;
  if (target && !props.railTarget?.contains(target) && !railPopup.value?.contains(target) && !hasRailOverlay(target)) closeRailCard();
}

function onRailEscape(event: KeyboardEvent): void {
  if (event.key === 'Escape' && railCard.value && !gestureCursor.value && !event.defaultPrevented && !hasRailOverlay()) {
    event.preventDefault();
    closeRailCard(true);
  }
}

function pressRailCard(event: PointerEvent, id: Panel, fromPopup = false): void {
  if (event.button !== 0) return;
  const handle = event.currentTarget as HTMLElement;
  if (fromPopup && (event.target as Element).closest('button, select')) return;
  ignoreClick = undefined;
  armHold(event, () => {
    ignoreClick = handle;
    drag(event, id, handle, railCard.value?.id === id ? railPopup.value : undefined, true);
  });
}

function cardInView(id: Panel): boolean {
  const owner = ownerOf(id) ?? id;
  return railMember.value === id || (!!floating.value[owner] && activeMember(owner) === id);
}

watch(() => props.railTarget, () => {
  closeRailCard();
  stopHold?.();
});
watch(libraryPanels, ids => {
  if (railCard.value && !ids.includes(railCard.value.id)) closeRailCard();
});

const preview = ref<{ start: number; span: number; top?: number; height?: number }>();
function spanFor(id: Panel, ids: Panel[]): number {
  const size = placement.value.sizes[id]?.span;
  if (size) return size;
  if (id === 'cameras' || id === 'status' || ids.length === 1) return 3;
  const wide = ids.includes(placement.value.wide) ? placement.value.wide : ids.find(item => item !== 'task');
  const first = ids.slice(0, 2);
  const decisionRow = first.includes('judge') && first.includes('feed');
  return (ids.length === 2 || decisionRow) && id === wide ? 2 : 1;
}
type DockTracks = Partial<Record<Panel, number>>;

type GridChange = { spans: DockTracks; starts: DockTracks; rowBreaks: Panel[] };

function gridPositions(ids: Panel[], { spans, starts, rowBreaks }: Partial<GridChange> = {}) {
  const count = columnCount.value;
  return placeDockCards(ids, count, id => Math.round((spans?.[id] ?? spanFor(id, ids)) * count / 3),
    id => (starts ?? placement.value.starts)[id], rowBreaks ?? placement.value.rowBreaks);
}
const positions = computed(() => gridPositions(docked.value));
const dividers = computed(() => columnCount.value === 3 ? dockSeparators(positions.value) : []);
type Divider = typeof dividers.value[number];
const spanOptions = computed(() => columnCount.value === 2 ? [1, 3] : [1, 2, 3]);

let observer: ResizeObserver | undefined;
let stopDrag: (() => void) | undefined;
watch(() => props.enabled, enabled => {
  if (enabled) return;
  stopHold?.();
  stopDrag?.();
});
watch(key, () => {
  stopHold?.();
  stopDrag?.();
  groupPicker.value = undefined;
  closeRailCard();
  placement.value = load();
});
function measure(): void {
  width.value = root.value?.clientWidth ?? 0;
  scheduleFitLayout();
}
onMounted(() => {
  measure();
  window.addEventListener('resize', constrainFloats);
  window.addEventListener('resize', positionRailCard);
  window.addEventListener('pointerdown', onRailOutside, true);
  window.addEventListener('keydown', onRailEscape);
  if (root.value && typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(measure);
    observer.observe(root.value);
    for (const node of Object.values(panelNodes)) observer.observe(node);
  }
});
onUnmounted(() => {
  stopHold?.();
  stopDrag?.();
  observer?.disconnect();
  if (fitFrame) cancelAnimationFrame(fitFrame);
  window.removeEventListener('resize', constrainFloats);
  window.removeEventListener('resize', positionRailCard);
  window.removeEventListener('pointerdown', onRailOutside, true);
  window.removeEventListener('keydown', onRailEscape);
  window.clearTimeout(taskHideTimer);
  closeRailCard();
});

function tracks(): DOMRect[] {
  return Array.from(guides.value?.querySelectorAll('i') ?? [], child => child.getBoundingClientRect());
}

function movePanel(id: Panel, to: number, ids: Panel[]): Panel[] {
  const ordered = ids.filter(item => item !== id);
  return [...ordered.slice(0, to), id, ...ordered.slice(to),
    ...placement.value.order.filter(item => item !== id && !ids.includes(item))];
}

const center = (rect: DOMRect) => rect.left + rect.width / 2;

function inCanvasViewport(node: Element | undefined, x: number, y: number): boolean {
  const rect = node?.closest('.right-scroll, .rail-body')?.getBoundingClientRect();
  return !rect || (x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom);
}

type GridDrop = { index: number; change?: GridChange };

function stackDropIndex(ids: Panel[], y: number, viewport: Pick<DOMRect, 'top' | 'bottom'>): number {
  const next = ids.findIndex(id => {
    const rect = panelNodes[id]?.getBoundingClientRect();
    if (!rect || rect.bottom <= viewport.top) return false;
    if (rect.top >= viewport.bottom) return true;
    const visibleTop = Math.max(rect.top, viewport.top);
    const visibleBottom = Math.min(rect.bottom, viewport.bottom);
    return y < (visibleTop + visibleBottom) / 2;
  });
  return next < 0 ? ids.length : next;
}

function breaksWithout(id: Panel): Panel[] {
  const breaks = new Set(placement.value.rowBreaks);
  if (breaks.delete(id)) {
    const row = positions.value.get(id)?.row;
    const next = docked.value.slice(docked.value.indexOf(id) + 1).find(panel => positions.value.get(panel)?.row === row);
    if (next) breaks.add(next);
  }
  return [...breaks];
}

function keepGridRow(row: number, first: Panel, moving?: Panel): Panel[] {
  const breaks = new Set(moving ? breaksWithout(moving) : placement.value.rowBreaks);
  for (const [panel, cell] of positions.value) if (cell.row === row) breaks.delete(panel);
  breaks.add(first);
  const following = docked.value.find(panel => panel !== moving && positions.value.get(panel)!.row > row);
  if (following) breaks.add(following);
  return [...breaks];
}

const spanPreset = (tracks: number) => tracks === columnCount.value ? 3 : tracks;

function dropAt(x: number, y: number, id: Panel): GridDrop | null {
  const box = root.value?.getBoundingClientRect();
  const viewport = root.value?.closest('.right-scroll')?.getBoundingClientRect() ?? box;
  if (!props.enabled || !box?.width || !viewport || x < box.left - 18 || x > box.right + 18
    || y < box.top - 18 || y > Math.max(box.bottom + 18, viewport.bottom)) return null;
  const ids = docked.value.filter(panel => panel !== id);
  if (!columns.value) return { index: stackDropIndex(ids, y, viewport) };
  const trackRects = tracks();
  const col = trackRects.findIndex((rect, index) => index === trackRects.length - 1
    || x <= (rect.right + (trackRects[index + 1]?.left ?? rect.right)) / 2) + 1;
  const rows = new Map<number, { row: number; top: number; bottom: number; panels: Panel[]; insertAt: number }>();
  let preceding = 0;
  for (const panel of docked.value) {
    const rect = panelNodes[panel]?.getBoundingClientRect();
    const cell = positions.value.get(panel);
    if (!cell || !rect) continue;
    const row = rows.get(cell.row) ?? { row: cell.row, top: rect.top, bottom: rect.bottom, panels: [], insertAt: preceding };
    row.bottom = Math.max(row.bottom, rect.bottom);
    if (panel !== id) { row.panels.push(panel); preceding++; }
    rows.set(cell.row, row);
  }
  const hovered = [...rows.values()].find(row => y <= row.bottom + 6);
  if (!hovered || col < 1) return { index: ids.length };
  const next = hovered.panels.find(panel => {
    const cell = positions.value.get(panel)!;
    return col < cell.start + cell.span;
  });
  let index = next ? ids.indexOf(next) : hovered.insertAt + hovered.panels.length;
  if (y < hovered.top - 6) return { index };

  const nextCell = next && positions.value.get(next);
  const end = nextCell ? nextCell.start + nextCell.span - 1 : 0;
  const gap = (nextCell ? nextCell.start : columnCount.value + 1) - col;
  const starts = plannedStarts(id, col);
  const spans: DockTracks = {};
  for (const panel of hovered.panels) {
    const cell = positions.value.get(panel)!;
    starts[panel] = cell.start;
    if (!placement.value.sizes[panel]?.span) spans[panel] = spanFor(panel, docked.value);
  }
  if (next && nextCell && gap <= 0) {
    // Inserting on the outer track of a wide card leaves the other tracks to that card.
    if (nextCell.span < 2 || (col !== end && col !== nextCell.start)) return { index };
    spans[next] = spanPreset(nextCell.span - 1);
    spans[id] = spanPreset(1);
    if (col === end) index++;
    else starts[next] = col + 1;
  } else {
    const currentSpan = Math.max(1, Math.round(spanFor(id, [...ids, id]) * columnCount.value / 3));
    spans[id] = spanPreset(Math.min(currentSpan, gap));
  }
  const first = index === hovered.insertAt ? id : hovered.panels[0]!;
  return { index, change: { spans, starts, rowBreaks: keepGridRow(hovered.row, first, id) } };
}

function topDropAt(id: Panel, x: number, y: number): { order: Panel[]; rect: FloatRect } | undefined {
  const top = props.topTarget && document.querySelector<HTMLElement>(props.topTarget);
  if (!top) return;
  const flow = top.getBoundingClientRect();
  if (!flow.width || x < flow.left - 12 || x > flow.right + 12 || y < flow.top - 14 || y > flow.bottom + 9) return;
  const cards = placement.value.topOrder.flatMap(panel => {
    const target = topHost(panel);
    const box = panelNodes[panel]?.getBoundingClientRect();
    return panel !== id && shown(panel) && host(panel) === target && box?.height ? [{ panel, box }] : [];
  });
  const next = cards.findIndex(({ box }) => y < box.top + box.height / 2);
  const index = next === -1 ? cards.length : next;
  const visibleOrder = cards.map(({ panel }) => panel);
  visibleOrder.splice(index, 0, id);
  const order = [...visibleOrder, ...placement.value.topOrder.filter(panel => !visibleOrder.includes(panel))];
  const gap = Number.parseFloat(getComputedStyle(top).rowGap) || 0;
  const yAfterDrop = cards.slice(0, index).reduce((position, { box }) => position + box.height + gap, flow.top);
  const box = panelNodes[id]?.getBoundingClientRect();
  const preset = id === 'cameras' ? (props.cameraSquare && columnCount.value === 3
    ? cameraWidthPresets.find(option => option.value === cameraWidth.value) : undefined) : topCell(id);
  const trackRects = preset ? tracks() : [];
  const left = preset ? trackRects[preset.start - 1]?.left ?? flow.left : flow.left;
  const right = preset ? trackRects[preset.start + preset.span - 2]?.right ?? flow.right : flow.right;
  const width = right - left;
  const height = heightAfterDocking(id, box, 'top');
  return { order, rect: { left, top: yAfterDrop, width,
    height: squareCamera(id) && box ? Math.max(32, width + box.height - box.width) : height } };
}

type FitBand = DockBand & { area: DockFit['area']; row: number; anchor: Panel; tracks: DOMRect[]; gap: number };
type FitLayout = { row: number; offset: number; height: number };
const fittedLayout = ref<Partial<Record<Panel, FitLayout>>>({});
let fitFrame = 0;

function fitBands(moving?: Panel): FitBand[] {
  const trackRects = tracks();
  if (!columns.value || trackRects.length !== columnCount.value || !trackRects[0]?.width) return [];
  const gap = trackRects[1]!.left - trackRects[0]!.right;
  const rows = new Map<number, FitBand>();
  for (const [id, cell] of positions.value) {
    if (id === moving) continue;
    const box = panelNodes[id]?.getBoundingClientRect();
    if (!box?.height) continue;
    const band = rows.get(cell.row) ?? {
      area: 'grid', row: cell.row, anchor: id, top: box.top, bottom: box.bottom, tracks: trackRects, gap, occupied: [],
    };
    if (!placement.value.fits[id] && (placement.value.fits[band.anchor] || box.bottom > band.bottom)) band.anchor = id;
    band.bottom = Math.max(band.bottom, box.bottom);
    band.occupied.push({ start: cell.start, span: cell.span, bottom: box.bottom });
    rows.set(cell.row, band);
  }
  const cameraNode = panelNodes.cameras;
  const camera = cameraNode?.getBoundingClientRect();
  const cameraCell = cameraHomeCell.value;
  const cameraGrid = cameraNode?.parentElement;
  if (moving !== 'cameras' && camera?.height && cameraCell && cameraGrid) {
    const style = getComputedStyle(cameraGrid);
    const widths = style.gridTemplateColumns.split(/\s+/).map(parseFloat);
    const columnGap = parseFloat(style.columnGap) || 0;
    let left = cameraGrid.getBoundingClientRect().left;
    const cameraTracks = widths.map(width => {
      const rect = new DOMRect(left, 0, width, 0);
      left = rect.right + columnGap;
      return rect;
    });
    if (cameraTracks.length === columnCount.value && cameraTracks.every(track => track.width > 0)) rows.set(0, {
      area: 'camera', row: 1, anchor: 'cameras', top: camera.top, bottom: camera.bottom, tracks: cameraTracks, gap: columnGap,
      occupied: [{ start: cameraCell.start, span: cameraCell.span, bottom: camera.bottom }],
    });
  }
  return [...rows.values()];
}

function fitForBand(fit: DockFit, bands: FitBand[]): FitBand | undefined {
  const row = fit.area === 'camera' ? 1 : positions.value.get(fit.anchor)?.row;
  return bands.find(band => band.area === fit.area && band.row === row);
}

function projectFits(bands: FitBand[], moving?: Panel): Partial<Record<Panel, FitLayout>> {
  const layout: Partial<Record<Panel, FitLayout>> = {};
  for (const [id, fit] of activeFits.value) {
    if (id === moving) continue;
    const band = fitForBand(fit, bands);
    const rect = band && dockOpening(band, band.tracks, band.gap, fit.start, fit.span);
    if (!band || !rect) continue;
    band.occupied.push({ start: fit.start, span: fit.span, bottom: band.bottom });
    layout[id] = { row: band.row, offset: rect.top - band.top, height: rect.height };
  }
  return layout;
}

function scheduleFitLayout(): void {
  if (fitFrame) return;
  fitFrame = requestAnimationFrame(() => {
    fitFrame = 0;
    const next = activeFits.value.size ? projectFits(fitBands()) : {};
    if (JSON.stringify(next) !== JSON.stringify(fittedLayout.value)) fittedLayout.value = next;
  });
}

function fitDropAt(id: Panel, x: number, y: number): {
  fit: DockFit; rect: FloatRect; layout: FitLayout; grid?: GridChange;
} | undefined {
  const bands = fitBands(id);
  projectFits(bands, id);
  for (const band of bands) {
    if (placement.value.fits[band.anchor]) continue;
    const opening = dockOpeningAt(band, band.tracks, band.gap, x, y);
    if (opening) return {
      fit: { area: band.area, anchor: band.anchor, columns: columnCount.value, start: opening.start, span: opening.span },
      rect: opening.rect,
      layout: { row: band.row, offset: opening.rect.top - band.top, height: opening.rect.height },
      grid: positions.value.has(id) ? pinGridWithout(id) : undefined,
    };
  }
}

function pinGridWithout(id: Panel): GridChange {
  const starts = plannedStarts(id);
  const spans: DockTracks = {};
  const rowBreaks = new Set(breaksWithout(id));
  let row = 0;
  for (const [panel, cell] of positions.value) {
    if (panel === id) continue;
    if (cell.row !== row) rowBreaks.add(panel);
    row = cell.row;
    starts[panel] = cell.start;
    spans[panel] = placement.value.sizes[panel]?.span ?? spanFor(panel, docked.value);
  }
  return { spans, starts, rowBreaks: [...rowBreaks] };
}

watch([activeFits, positions, () => placement.value.cameraWidth], scheduleFitLayout, { flush: 'post' });

function plannedStarts(id: Panel, start?: number): DockTracks {
  const starts = { ...placement.value.starts };
  if (start) starts[id] = start;
  else delete starts[id];
  return starts;
}

function leftDropAt(x: number, y: number, id: Panel): { index: number; outline: FloatRect; folded?: boolean } | null {
  if (!props.enabled || !props.leftTarget) return null;
  const stack = document.querySelector(props.leftTarget);
  const rail = stack?.closest('.console-rail');
  const rect = rail?.getBoundingClientRect();
  if (!rect || x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) return null;
  if (rail?.classList.contains('collapsed')) {
    return { index: leftPanels.value.length, folded: true,
      outline: { left: rect.left + 4, top: rect.top + 6, width: rect.width - 8, height: rect.height - 12 } };
  }
  const ids = leftPanels.value.filter(panel => panel !== id);
  const viewport = stack?.closest('.rail-body')?.getBoundingClientRect() ?? rect;
  const at = stackDropIndex(ids, y, viewport);
  const before = ids[at], after = ids[at - 1];
  const top = (before ? panelNodes[before]?.getBoundingClientRect().top
    : after ? panelNodes[after]?.getBoundingClientRect().bottom : stack?.getBoundingClientRect().top) ?? rect.top;
  return { index: at, outline: { left: rect.left + 10, top: Math.min(viewport.bottom - 3, Math.max(viewport.top, top)),
    width: rect.width - 20, height: 3 } };
}

function groupTargets(source: Panel): Panel[] {
  return placement.value.order.filter(id => id !== source && shown(id) && !placement.value.groups[source]?.includes(id));
}

function groupTargetAt(x: number, y: number, source: Panel): Panel | undefined {
  return groupTargets(source).find(target => {
    const rect = panelNodes[target]?.querySelector('.dock-group-button')?.getBoundingClientRect();
    return rect?.width && inCanvasViewport(panelNodes[target], x, y) && x >= rect.left - 5 && x <= rect.right + 5 && y >= rect.top - 4 && y <= rect.bottom + 4;
  });
}

function joinGroup(source: Panel, target: Panel): void {
  const groups = mergeDockGroups(placement.value.groups, source, target);
  if (groups === placement.value.groups) return;
  placement.value = { ...placement.value, groups };
  activeGroups.value[target] = source;
  groupPicker.value = undefined;
  dock(source);
  if (fullHeight.value === source) fullHeight.value = undefined;
}

function detachMember(owner: Panel): void {
  const active = activeMember(owner);
  const groups = { ...placement.value.groups };
  if (active === owner) delete groups[owner];
  else {
    const remaining = groups[owner]?.filter(item => item !== active) ?? [];
    if (remaining.length) groups[owner] = remaining;
    else delete groups[owner];
  }
  activeGroups.value[owner] = owner;
  placement.value = { ...placement.value, groups };
}

function columnDropAt(id: Panel, x: number, y: number): FloatRect | undefined {
  if (!displayedFullHeight.value || !props.fullHeightTarget) return;
  const column = document.querySelector<HTMLElement>(props.fullHeightTarget);
  const box = column?.getBoundingClientRect();
  if (!column || !box?.width || x < box.left || x > box.right || y < box.top || y > box.bottom) return;
  const span = placement.value.sizes[id]?.span;
  const width = columnWidth(column, span ? fixedWidths[span - 1]! : 380);
  return { left: box.right - width, top: box.top, width, height: box.height };
}

function iconDropAt(id: Panel, track: HTMLElement, horizontal: boolean, x: number, y: number): DropPlan | undefined {
  const box = track.getBoundingClientRect();
  if (x < box.left || x > box.right || y < box.top || y > box.bottom) return;
  const attr = horizontal ? 'data-card-nav' : 'data-dock-rail-card';
  const icons = [...track.querySelectorAll<HTMLButtonElement>(`[${attr}]`)].map(button => ({
    id: button.getAttribute(attr) as Panel, box: button.getBoundingClientRect(),
  }));
  const source = icons.find(icon => icon.id === id);
  if (!source) return;
  const items = icons.filter(icon => icon.id !== id);
  const value = horizontal ? x : y;
  const target = items.findIndex(item => value < (horizontal ? center(item.box) : item.box.top + item.box.height / 2));
  const at = target === -1 ? items.length : target;
  const before = items[at]?.box;
  const after = items[at - 1]?.box;
  const earlier = source.box;
  const edge = horizontal ? before?.left ?? after?.right ?? earlier.left : before?.top ?? after?.bottom ?? earlier.top;
  const marker = horizontal ? {
    left: Math.max(box.left + 2, Math.min(box.right - 4, edge - 2)), top: earlier.top + 2,
    width: 2, height: earlier.height - 4,
  } : {
    top: Math.max(box.top + 2, Math.min(box.bottom - 4, edge - 2)), left: earlier.left,
    width: earlier.width, height: 2,
  };
  const order = items.map(item => item.id);
  order.splice(at, 0, id);
  return { kind: 'icons', rect: marker, order };
}

type DropPlan =
  | { kind: 'icons'; order: Panel[]; rect: FloatRect }
  | { kind: 'group'; target: Panel }
  | { kind: 'left'; order: Panel[]; rect: FloatRect; folded?: boolean }
  | { kind: 'top'; order: Panel[]; rect: FloatRect }
  | { kind: 'fit'; fit: DockFit; rect: FloatRect; layout: FitLayout; grid?: GridChange }
  | { kind: 'column'; rect: FloatRect }
  | { kind: 'grid'; order: Panel[]; change: GridChange }
  | { kind: 'float'; rect: FloatRect };

function resolveDrop(id: Panel, x: number, y: number, free: FloatRect): DropPlan {
  const group = groupTargetAt(x, y, id);
  if (group) return { kind: 'group', target: group };
  const left = leftDropAt(x, y, id);
  if (left) return { kind: 'left', order: movePanel(id, left.index, leftPanels.value), rect: left.outline, folded: left.folded };
  const column = columnDropAt(id, x, y);
  if (column) return { kind: 'column', rect: column };
  if (!inCanvasViewport(root.value, x, y)) return { kind: 'float', rect: free };
  const fit = fitDropAt(id, x, y);
  if (fit) return { kind: 'fit', ...fit };
  const top = topDropAt(id, x, y);
  if (top) return { kind: 'top', ...top };
  const grid = dropAt(x, y, id);
  if (grid) return {
    kind: 'grid',
    order: movePanel(id, grid.index, docked.value),
    change: grid.change ?? { spans: {}, starts: plannedStarts(id), rowBreaks: breaksWithout(id) },
  };
  return { kind: 'float', rect: free };
}

function showPreview(id: Panel, plan: DropPlan | undefined): void {
  clearOutline();
  preview.value = undefined;
  leftPreview.value = plan?.kind === 'left' ? plan.rect : undefined;
  groupPreview.value = plan?.kind === 'group' ? plan.target : undefined;
  iconPreview.value = plan?.kind === 'icons' ? plan.rect : undefined;
  if (!plan) return;
  if (plan.kind === 'float' || plan.kind === 'top' || plan.kind === 'column' || plan.kind === 'fit') {
    outline.value = plan.rect;
    return;
  }
  if (plan.kind !== 'grid') return;
  const box = root.value?.getBoundingClientRect();
  const planned = plan.order.filter(panel => panel === id || docked.value.includes(panel));
  if (!box) return;
  if (!columns.value) {
    const gap = Number.parseFloat(getComputedStyle(root.value!).rowGap) || 0;
    const before = planned.slice(0, planned.indexOf(id));
    const top = before.reduce((offset, panel) =>
      offset + (panelNodes[panel]?.getBoundingClientRect().height ?? 0) + gap, box.top);
    outline.value = { left: box.left, top, width: box.width, height: heightAfterDocking(id, panelNodes[id]?.getBoundingClientRect()) };
    return;
  }
  const position = gridPositions(planned, plan.change).get(id);
  const grid = captureGrid(planned);
  if (!position || !grid) return;
  const projected = grid.project(plan.change, { id, height: heightAfterDocking(id, grid.current.get(id)) });
  const target = projected.get(id);
  if (!target) return;
  preview.value = { start: position.start, span: position.span, top: Math.max(0, target.top - box.top), height: target.height };
  previewNeighbors(id, grid, projected);
}

function heightAfterDocking(id: Panel, existing?: DOMRect, destination: 'grid' | 'top' = 'grid'): number {
  const preset = dockHeightPreset(id, !columns.value, destination === 'top');
  return preset === undefined ? existing?.height ?? 30 : resizeHeights(id, false)[preset]!;
}

function applyDrop(id: Panel, plan: DropPlan): void {
  if (plan.kind === 'icons') {
    reorderLibrary(plan.order);
    return;
  }
  if (id === 'task' && automaticTaskRect.value && plan.kind === 'float') {
    saveFloat(id, plan.rect);
    return;
  }
  if (plan.kind === 'group') {
    joinGroup(id, plan.target);
    return;
  }
  const current = placement.value;
  const floats = { ...current.floats };
  if (plan.kind === 'float') floats[id] = plan.rect;
  else delete floats[id];
  const zones = { ...current.zones };
  const fits = { ...current.fits };
  if (plan.kind === 'fit') {
    fits[id] = plan.fit;
    fittedLayout.value[id] = plan.layout;
  } else if (plan.kind !== 'float' && plan.kind !== 'column') delete fits[id];
  if (plan.kind !== 'float' && plan.kind !== 'column') zones[id] = plan.kind === 'grid' || plan.kind === 'fit' ? 'right' : plan.kind;
  const change = plan.kind === 'grid' ? plan.change : plan.kind === 'fit' ? plan.grid : undefined;
  placement.value = {
    ...current, floats, zones, fits,
    order: plan.kind === 'grid' || plan.kind === 'left' ? plan.order : current.order,
    topOrder: plan.kind === 'top' ? plan.order : current.topOrder,
    sizes: change ? applySpans(current.sizes, change.spans) : current.sizes,
    starts: change?.starts ?? (plan.kind === 'float' || plan.kind === 'column' ? current.starts : plannedStarts(id)),
    rowBreaks: change?.rowBreaks ?? breaksWithout(id),
    fullHeight: plan.kind === 'column' ? id : current.fullHeight === id ? undefined : current.fullHeight,
  };
  if (plan.kind === 'left' && plan.folded) emit('open-left');
}
function applySpans(sizes: Placement['sizes'], spans: DockTracks): Placement['sizes'] {
  const updated = { ...sizes };
  for (const id of panelIds) if (spans[id] !== undefined) updated[id] = { ...sizes[id], span: spans[id] };
  return updated;
}

function pairChange(divider: Divider, boundary: number): GridChange {
  const { left, right } = divider;
  return { spans: { [left]: boundary, [right]: 3 - boundary },
    starts: { ...placement.value.starts, [left]: 1, [right]: boundary + 1 },
    rowBreaks: placement.value.rowBreaks };
}

function setBoundary(divider: Divider, boundary: number): void {
  const { spans, starts, rowBreaks } = pairChange(divider, boundary);
  placement.value = { ...placement.value, sizes: applySpans(placement.value.sizes, spans), starts, rowBreaks };
}

const resizingFloat = ref<{ id: Panel; rect: FloatRect }>();
const taskUserSizeKey = 'xr-cerebellum-web:task-user-sized';
const taskUserSized = ref(false);
try { taskUserSized.value = localStorage.getItem(taskUserSizeKey) === 'true'; } catch { /* Use automatic idle sizing until a resize. */ }
function rememberUserSize(id: Panel): void {
  if (id !== 'task') return;
  taskUserSized.value = true;
  try { localStorage.setItem(taskUserSizeKey, 'true'); } catch { /* Keep the preference for this page. */ }
}
const viewport = ref({ width: window.innerWidth, height: window.innerHeight });
function constrain(rect: FloatRect): FloatRect {
  const width = Math.min(rect.width, viewport.value.width - 16);
  const height = Math.min(rect.height, viewport.value.height - 16);
  return { width, height,
    left: Math.min(Math.max(8, rect.left), viewport.value.width - width - 8),
    top: Math.min(Math.max(8, rect.top), viewport.value.height - height - 8) };
}

function constrainFloats(): void {
  viewport.value = { width: window.innerWidth, height: window.innerHeight };
}

const automaticTaskStorageKey = 'xr-cerebellum-web:task-window';
const taskHideDelayMs = 4000;
let taskHideTimer: number | undefined;
let suppressedTaskId: string | null | undefined;

function savedTaskFloat(): FloatRect {
  try {
    const saved = JSON.parse(localStorage.getItem(automaticTaskStorageKey) ?? 'null');
    if (saved && [saved.x, saved.y, saved.width, saved.height].every(Number.isFinite) && saved.width > 0 && saved.height > 0) {
      return constrain({ left: saved.x, top: saved.y, width: saved.width, height: saved.height });
    }
  } catch { /* Default to a position beside navigation. */ }
  const rail = document.querySelector('.workflow-nav')?.getBoundingClientRect();
  const left = rail && rail.height > rail.width ? rail.right + 12 : 12;
  const height = Math.min(440, viewport.value.height - 24);
  return constrain({ left, top: viewport.value.height - height - 12, width: 350, height });
}

function saveFloat(id: Panel, rect: FloatRect): void {
  if (id !== 'task' || !automaticTaskRect.value) {
    placement.value.floats[id] = rect;
    return;
  }
  automaticTaskRect.value = rect;
  try {
    localStorage.setItem(automaticTaskStorageKey, JSON.stringify({
      x: rect.left, y: rect.top, width: rect.width, height: rect.height,
    }));
  } catch { /* The window remains usable when storage is unavailable. */ }
}

watch([() => props.autoTaskId, () => props.enabled, () => props.autoTaskFloat, taskManuallyFloating], ([id, enabled, autoFloat, manual]) => {
  window.clearTimeout(taskHideTimer);
  if (enabled && autoFloat && manual && id) suppressedTaskId = id;
  if (!enabled || !autoFloat || manual) {
    automaticTaskRect.value = undefined;
    if (enabled && id && manual && manualTaskOwner.value !== 'task') {
      activeGroups.value[manualTaskOwner.value] = 'task';
    }
  } else if (id && id !== suppressedTaskId && !automaticTaskRect.value) {
    if (railCard.value?.id === 'task') closeRailCard();
    automaticTaskRect.value = savedTaskFloat();
    focused.value = 'task';
  } else if (!id && automaticTaskRect.value) {
    taskHideTimer = window.setTimeout(() => { automaticTaskRect.value = undefined; }, taskHideDelayMs);
  }
}, { immediate: true });

function dock(id: Panel): void {
  if (id === 'task' && automaticTaskRect.value) {
    suppressedTaskId = props.autoTaskId;
    window.clearTimeout(taskHideTimer);
    automaticTaskRect.value = undefined;
  } else delete placement.value.floats[id];
}

function toggleFullHeight(id: Panel): void {
  if (fullHeight.value === id) fullHeight.value = undefined;
  else {
    dock(id);
    fullHeight.value = id;
  }
}

function returnHome(id: Panel): void {
  if (fullHeight.value === id) fullHeight.value = undefined;
  const zones = { ...placement.value.zones };
  const fits = { ...placement.value.fits };
  delete zones[id];
  delete fits[id];
  const defaults: Panel[] = ['task', 'submission', 'taskSetup', 'settings', 'robot'];
  const homeIndex = defaults.indexOf(id);
  const left = leftPanels.value.filter(panel => panel !== id);
  const before = left.findIndex(panel => defaults.indexOf(panel) > homeIndex);
  placement.value = { ...placement.value, zones, fits, starts: plannedStarts(id),
    order: homeIndex < 0 ? placement.value.order : movePanel(id, before < 0 ? left.length : before, left) };
  dock(id);
  if (id === 'task') emit('return-task');
}

function toggleFloat(id: Panel): void {
  if (floating.value[id]) {
    dock(id);
    return;
  }
  const rect = panelNodes[id]?.getBoundingClientRect();
  if (!rect) return;
  if (fullHeight.value === id) fullHeight.value = undefined;
  focused.value = id;
  saveFloat(id, constrain({
    left: rect.left, top: rect.top, width: Math.max(250, Math.min(460, rect.width)),
    height: isSlim(id) ? Math.max(88, rect.height) : Math.max(230, rect.height),
  }));
}

const heightPresets = [[220, 30, 320], [280, 42, 460], [340, 56, 620]] as const;
const heightRules = heightPresets.map(([min, percent, max]) => `clamp(${min}px, ${percent}dvh, ${max}px)`);
const fixedWidths = [300, 460, 620];
const floatHeights = [260, 400, 580];
const slimFloatHeights = [88, 112, 156];
const slimDockHeights = [64, 88, 112];
const outline = ref<FloatRect>();
const movingFloat = ref<{ id: Panel; rect: FloatRect }>();
const neighborOutlines = ref<{ id: Panel; rect: FloatRect }[]>([]);
const heldCard = ref<Panel>();
const gestureCursor = ref<string>();
const holdDelayMs = 320;
let stopHold: (() => void) | undefined;

function clearOutline(): void {
  outline.value = undefined;
  neighborOutlines.value = [];
}

const resizeEdges = [
  { side: 'n', x: 0, y: -1 }, { side: 's', x: 0, y: 1 },
  { side: 'w', x: -1, y: 0 }, { side: 'e', x: 1, y: 0 },
  { side: 'nw', x: -1, y: -1 }, { side: 'ne', x: 1, y: -1 },
  { side: 'sw', x: -1, y: 1 }, { side: 'se', x: 1, y: 1 },
] as const;
type ResizeEdge = typeof resizeEdges[number];

const topWidthAvailable = (id: Panel) => id !== 'cameras' && columns.value && visualRow(id) > 0;
function topCell(id: Panel, preset = placement.value.sizes[id]?.span ?? 3) {
  const count = columnCount.value;
  const span = Math.max(1, Math.round(preset * count / 3));
  return { start: Math.min(placement.value.starts[id] ?? 1, count - span + 1), span };
}

const cameraAtTop = computed(() => !floating.value.cameras && !!props.homeTargets?.cameras
  && host('cameras') === props.homeTargets.cameras);
const cameraWidthAvailable = computed(() => props.enabled && props.cameraSquare
  && columnCount.value === 3 && cameraAtTop.value);
const cameraWidth = computed(() => placement.value.cameraWidth ?? 'full');
const cameraHomeCell = computed(() => cameraWidthAvailable.value
  ? cameraWidthPresets.find(preset => preset.value === cameraWidth.value) : undefined);

function setCameraWidth(value: string): void {
  const preset = cameraWidthPresets.find(option => option.value === value);
  if (preset) placement.value = { ...placement.value, cameraWidth: preset.value };
}

const squareCamera = (id: Panel) => id === 'cameras' && props.cameraSquare && !hasTabs(id);
const autoCameraHeight = (id: Panel) => squareCamera(id) && !floating.value[id] && displayedFullHeight.value !== id;

// Evaluate the host before applying any saved size so a move to a library or
// a narrower viewport preserves the multi-column preset for the return trip.
const singleColumn = (id: Panel) => !columns.value || (!!props.leftTarget && host(id) === props.leftTarget);
function dockHeightPreset(id: Panel, single: boolean, top: boolean): number | undefined {
  if (single || squareCamera(id)) return undefined;
  return placement.value.sizes[id]?.height ?? (isSlim(id) || (top && !hasTabs(id)) ? undefined : 1);
}
function appliedHeightPreset(id: Panel): number | undefined {
  if ((props.enabled && floating.value[id]) || displayedFullHeight.value === id) return undefined;
  return dockHeightPreset(id, singleColumn(id), atHome(id));
}
const canResizeHeight = (id: Panel) => displayedFullHeight.value !== id && !activeFits.value.has(id)
  && (!!floating.value[id] || (!singleColumn(id) && !autoCameraHeight(id)));

function canResizeWidth(id: Panel): boolean {
  return !activeFits.value.has(id) && (!!floating.value[id] || displayedFullHeight.value === id || (columns.value && positions.value.has(id))
    || topWidthAvailable(id) || (id === 'cameras' && cameraWidthAvailable.value));
}

function edgesFor(id: Panel): readonly ResizeEdge[] {
  if (displayedFullHeight.value === id) return resizeEdges.filter(edge => edge.side === 'w');
  const width = canResizeWidth(id);
  const height = canResizeHeight(id);
  return resizeEdges.filter(edge => (width || !edge.x) && (height || !edge.y));
}

function styleFor(id: Panel) {
  if (resizingFloat.value?.id === id) return cssRect(resizingFloat.value.rect);
  if (movingFloat.value?.id === id) return cssRect(movingFloat.value.rect);
  const rect = props.enabled ? floating.value[id] : undefined;
  if (rect) {
    const geometry = cssRect(constrain(rect));
    // Preserve the user's saved running geometry; empty Agent windows size to
    // their content until the next task, instead of leaving a tall blank panel.
    return id === 'task' && props.vertical && props.taskIdle && !taskUserSized.value && !hasTabs(id)
      ? { ...geometry, height: 'auto', maxHeight: 'min(280px, calc(100dvh - 16px))' }
      : geometry;
  }
  const fit = activeFits.value.get(id);
  if (fit) {
    const layout = fittedLayout.value[id];
    if (layout) return {
      gridColumn: `${fit.start} / span ${fit.span}`, gridRow: layout.row,
      marginTop: `${layout.offset}px`, '--dock-height': `${layout.height}px`,
    };
    // When a resize closes the opening, place the card on its own row until
    // the opening can accommodate it again.
    const others = [...activeFits.value].filter(([panel, item]) => item.area === fit.area && !fittedLayout.value[panel]);
    const lastRow = fit.area === 'camera' ? 1 : Math.max(0, ...[...positions.value.values()].map(cell => cell.row));
    return { gridColumn: '1 / -1', gridRow: lastRow + others.findIndex(([panel]) => panel === id) + 1,
      '--dock-height': heightRules[placement.value.sizes[id]?.height ?? 1] };
  }
  const height = appliedHeightPreset(id);
  const cell = columns.value ? positions.value.get(id) : undefined;
  const cameraCell = id === 'cameras' && cameraAtTop.value ? cameraHomeCell.value : undefined;
  const top = visualRow(id);
  const topWidth = topWidthAvailable(id) ? topCell(id) : undefined;
  const horizontal = cameraCell ?? topWidth ?? cell;
  return {
    gridColumn: horizontal ? `${horizontal.start} / span ${horizontal.span}` : top ? '1 / -1' : undefined,
    gridRow: top ? (id === 'cameras' || id === 'status' ? 1 : top) : cell?.row,
    order: placement.value.order.indexOf(id),
    '--dock-height': height === undefined ? undefined : isSlim(id) ? `${slimDockHeights[height]}px` : heightRules[height],
  };
}

function cssRect(rect: FloatRect) {
  return { left: `${rect.left}px`, top: `${rect.top}px`, width: `${rect.width}px`, height: `${rect.height}px` };
}

function nearest(options: number[], requested: number): number {
  return options.reduce((best, value, index) =>
    Math.abs(value - requested) < Math.abs(options[best]! - requested) ? index : best, 0);
}
function resizeHeights(id: Panel, floated = !!floating.value[id]): number[] {
  if (floated) {
    return (isSlim(id) ? slimFloatHeights : floatHeights).map(height => Math.min(height, window.innerHeight - 16));
  }
  if (isSlim(id)) return slimDockHeights;
  return heightPresets.map(([min, percent, max]) => Math.max(min, Math.min(window.innerHeight * percent / 100, max)));
}

type WidthPreset = Pick<FloatRect, 'left' | 'top' | 'width'> & { span: number; camera?: CameraWidthPreset; change?: GridChange };

function captureGrid(ids = docked.value) {
  const origin = root.value?.getBoundingClientRect();
  const trackRects = tracks();
  if (!origin || !columns.value || trackRects.length !== columnCount.value) return;
  const gap = trackRects[1]!.left - trackRects[0]!.right;
  const current = new Map<Panel, DOMRect>();
  for (const id of ids) {
    const box = panelNodes[id]?.getBoundingClientRect();
    if (box) current.set(id, box);
  }
  const camera = panelNodes.cameras;
  const square = camera?.querySelector('.grid-square');
  const wall = square?.closest('.wall');
  const header = camera?.querySelector('.dock-header');
  const cameraChrome = wall && square
    ? wall.getBoundingClientRect().height - square.getBoundingClientRect().height
      + (header?.getBoundingClientRect().height ?? 30) + 2
    : 32;
  return {
    current,
    project: (change?: Partial<GridChange>, changedHeight?: { id: Panel; height: number }) =>
      projectDockCards(gridPositions(ids, change), trackRects, origin.top, gap, (id, width) => {
        if (squareCamera(id)) return width - 2 + cameraChrome;
        return changedHeight?.id === id ? changedHeight.height : current.get(id)?.height ?? 0;
      }),
  };
}
type CapturedGrid = NonNullable<ReturnType<typeof captureGrid>>;

function previewNeighbors(id: Panel, grid: CapturedGrid, boxes: Map<Panel, FloatRect>): void {
  const neighbors: typeof neighborOutlines.value = [];
  for (const [other, rect] of boxes) {
    const before = grid.current.get(other);
    if (other === id || !before?.width) continue;
    if (Math.abs(before.left - rect.left) > 1 || Math.abs(before.top - rect.top) > 1
        || Math.abs(before.width - rect.width) > 1 || Math.abs(before.height - rect.height) > 1) {
      neighbors.push({ id: other, rect });
    }
  }
  neighborOutlines.value = neighbors;
}

function columnWidth(column: HTMLElement, preset: number): number {
  const container = column.parentElement?.clientWidth ?? 0;
  const style = getComputedStyle(column);
  const fraction = parseFloat(style.getPropertyValue('--standalone-width-limit')) / 100;
  const inset = Number.parseFloat(style.paddingLeft) + Number.parseFloat(style.paddingRight);
  const limit = style.position === 'absolute' ? container - 24 : container * fraction;
  return Math.min(Math.max(380, preset), limit) - inset - (column.offsetWidth - column.clientWidth);
}

function resizeWidths(id: Panel, box: DOMRect, edge: ResizeEdge, grid?: CapturedGrid): WidthPreset[] {
  if (floating.value[id]) {
    return fixedWidths.map((preset, index) => {
      const width = Math.min(preset, window.innerWidth - 16);
      return { left: edge.x < 0 ? box.right - width : box.left, top: box.top, width, span: index + 1 };
    });
  }
  if (displayedFullHeight.value === id) {
    const column = panelNodes[id]?.parentElement;
    if (!column) return [];
    return fixedWidths.map((preset, index) => {
      const width = columnWidth(column, preset);
      return { left: box.right - width, top: box.top, width, span: index + 1 };
    });
  }
  if (id === 'cameras' && cameraWidthAvailable.value) {
    const trackRects = tracks();
    if (trackRects.length !== 3) return [];
    return cameraWidthPresets.map(({ value, start, span }) => {
      const left = trackRects[start - 1]!.left;
      const width = trackRects[start + span - 2]!.right - left;
      return { left, top: box.top, width, span, camera: value };
    });
  }
  if (topWidthAvailable(id)) {
    const trackRects = tracks();
    if (trackRects.length !== columnCount.value) return [];
    const cell = topCell(id);
    return spanOptions.value.flatMap(span => {
      const count = topCell(id, span).span;
      const start = edge.x < 0 ? cell.start + cell.span - count : cell.start;
      const first = trackRects[start - 1];
      const last = trackRects[start + count - 2];
      if (!first || !last) return [];
      const change = { spans: {}, starts: plannedStarts(id, start), rowBreaks: placement.value.rowBreaks };
      return [{ left: first.left, top: box.top, width: last.right - first.left, span, change }];
    });
  }
  if (!grid) return [];
  return spanOptions.value.map(span => {
    const change = gridResize(id, span, edge.x);
    return { ...grid.project(change).get(id)!, span, change };
  });
}

function gridResize(id: Panel, span: number, direction: number): GridChange {
  const { starts, rowBreaks } = placement.value;
  const cell = positions.value.get(id)!;
  const columns = columnCount.value;
  const count = Math.max(1, Math.round(span * columns / 3));
  const spans = { [id]: span };
  if (count >= cell.span) return { spans, starts, rowBreaks };

  // Keep the opposite edge and prevent the following row from filling the freed tracks.
  const adjusted = { ...starts };
  const row = docked.value.filter(panel => positions.value.get(panel)?.row === cell.row);
  for (const panel of row) adjusted[panel] = positions.value.get(panel)!.start;
  if (direction < 0) adjusted[id] = cell.start + cell.span - count;
  return { spans, starts: adjusted, rowBreaks: keepGridRow(cell.row, row[0]!) };
}

function trackPointer(
  event: PointerEvent, handle: HTMLElement, cursor: string, move: (event: PointerEvent) => void,
  commit: () => void, cancelled: () => void,
): void {
  const pointerId = event.pointerId;
  let receivedMove = false;
  function cleanup() {
    window.removeEventListener('pointermove', onMove, true);
    window.removeEventListener('pointerup', onUp, true);
    window.removeEventListener('pointercancel', onCancel, true);
    window.removeEventListener('keydown', onKey, true);
    window.removeEventListener('blur', cancel);
    gestureCursor.value = undefined;
    stopDrag = undefined;
    if (handle.hasPointerCapture(pointerId)) handle.releasePointerCapture(pointerId);
  }
  function onMove(next: PointerEvent) {
    if (next.pointerId !== pointerId) return;
    receivedMove = true;
    next.preventDefault();
    move(next);
  }
  function onUp(next: PointerEvent) {
    if (next.pointerId !== pointerId) return;
    // A quick gesture can deliver only down/up. Once there was a preview,
    // commit that exact plan rather than recalculating against the release event.
    if (!receivedMove) move(next);
    cleanup();
    commit();
  }
  function cancel() { cleanup(); cancelled(); }
  function onCancel(next: PointerEvent) { if (next.pointerId === pointerId) cancel(); }
  function onKey(next: KeyboardEvent) {
    if (next.key !== 'Escape') return;
    next.preventDefault();
    cancel();
  }
  stopDrag = cancel;
  gestureCursor.value = cursor;
  window.addEventListener('pointermove', onMove, { capture: true, passive: false });
  window.addEventListener('pointerup', onUp, true);
  window.addEventListener('pointercancel', onCancel, true);
  window.addEventListener('keydown', onKey, true);
  window.addEventListener('blur', cancel);
  // The page shield keeps the stream in this document even if a handle is
  // replaced while dragging or the pointer crosses the embedded Agent.
  try { handle.setPointerCapture(pointerId); } catch { /* Window listeners still own the gesture. */ }
}

function resizePair(event: PointerEvent, divider: Divider): void {
  if (event.button !== 0) return;
  stopHold?.();
  stopDrag?.();
  const grid = captureGrid();
  const middle = tracks()[1];
  if (!grid || !middle) return;
  event.preventDefault();
  const handle = event.currentTarget as HTMLElement;
  handle.focus({ preventScroll: true });
  const boundary = (x: number) => x > center(middle) ? 2 : 1;
  let selected: number | undefined;
  const move = (next: PointerEvent) => {
    const count = boundary(next.clientX);
    if (Math.abs(next.clientX - event.clientX) <= 4 || count === divider.boundary) {
      selected = undefined;
      clearOutline();
      return;
    }
    selected = count;
    const boxes = grid.project(pairChange(divider, count));
    outline.value = boxes.get(divider.left);
    previewNeighbors(divider.left, grid, boxes);
  };
  trackPointer(event, handle, 'col-resize', move, () => {
    if (selected !== undefined) setBoundary(divider, selected);
    clearOutline();
  }, clearOutline);
}

function resize(event: PointerEvent, id: Panel, edge: ResizeEdge): void {
  if (event.button !== 0) return;
  const box = panelNodes[id]?.getBoundingClientRect();
  if (!box) return;
  stopHold?.();
  stopDrag?.();
  event.preventDefault();
  focused.value = id;
  const handle = event.currentTarget as HTMLElement;
  const floated = !!floating.value[id];
  const automatic = id === 'task' && !!automaticTaskRect.value;
  const grid = !floated && positions.value.has(id) && !host(id) ? captureGrid() : undefined;
  const widths = edge.x ? resizeWidths(id, box, edge, grid) : [];
  const widthValues = widths.map(preset => preset.width);
  const heights = edge.y ? resizeHeights(id) : [];
  let selectedWidth: number | undefined;
  let selectedHeight: number | undefined;
  const move = (next: PointerEvent) => {
    if (floated) {
      resizingFloat.value = { id, rect: resizeFloatingRect(box, { x: next.clientX - event.clientX, y: next.clientY - event.clientY }, edge, viewport.value) };
      clearOutline();
      return;
    }
    const dx = (next.clientX - event.clientX) * edge.x;
    const dy = (next.clientY - event.clientY) * edge.y;
    selectedWidth = snapDockDimension(widthValues, box.width, dx);
    selectedHeight = snapDockDimension(heights, box.height, dy);
    if (selectedWidth === undefined && selectedHeight === undefined) {
      clearOutline();
      return;
    }
    const horizontal = selectedWidth === undefined ? box : widths[selectedWidth]!;
    const height = autoCameraHeight(id) ? Math.max(0, box.height + horizontal.width - box.width)
      : selectedHeight === undefined ? box.height : heights[selectedHeight]!;
    const top = floated && edge.y < 0 ? box.bottom - height : horizontal.top;
    const rect = { left: horizontal.left, top, width: horizontal.width, height };
    if (grid) {
      const change = selectedWidth === undefined ? undefined : widths[selectedWidth]!.change;
      const boxes = grid.project(change, { id, height });
      outline.value = boxes.get(id);
      previewNeighbors(id, grid, boxes);
    } else {
      outline.value = floated ? constrain(rect) : rect;
    }
  };
  const cursor = edge.x && edge.y ? (edge.x === edge.y ? 'nwse-resize' : 'nesw-resize')
    : edge.x ? 'ew-resize' : 'ns-resize';
  const cancelResize = () => { resizingFloat.value = undefined; clearOutline(); };
  trackPointer(event, handle, cursor, move, () => {
    if (floated && resizingFloat.value?.id === id) { rememberUserSize(id); saveFloat(id, resizingFloat.value.rect); }
    resizingFloat.value = undefined;
    if (outline.value && (!automatic || automaticTaskRect.value)) {
      const width = selectedWidth === undefined ? undefined : widths[selectedWidth];
      if (floated) saveFloat(id, outline.value);
      else if (width?.camera) setCameraWidth(width.camera);
      else setPreset(id, width?.span, selectedHeight, width?.change);
    }
    clearOutline();
  }, cancelResize);
}

function setPreset(id: Panel, width: number | undefined, height: number | undefined, change?: GridChange): void {
  const current = placement.value;
  const old = current.sizes[id];
  placement.value = { ...current, starts: change?.starts ?? current.starts, rowBreaks: change?.rowBreaks ?? current.rowBreaks,
    sizes: { ...current.sizes, [id]: { span: width ?? old?.span, height: height ?? old?.height } } };
}
function stepSize(id: Panel, axis: 'width' | 'height', direction: number): void {
  const saved = floating.value[id];
  if (saved) {
    const rect = constrain(saved);
    rememberUserSize(id);
    const edge = { x: axis === 'width' ? 1 : 0, y: axis === 'height' ? 1 : 0 };
    saveFloat(id, resizeFloatingRect(rect, { x: direction * 8, y: direction * 8 }, edge, viewport.value));
  } else if (axis === 'width' && id === 'cameras' && cameraWidthAvailable.value) {
    const index = cameraWidthPresets.findIndex(preset => preset.value === cameraWidth.value);
    const next = Math.max(0, Math.min(cameraWidthPresets.length - 1, index + direction));
    setCameraWidth(cameraWidthPresets[next]!.value);
  } else if (axis === 'width' && canResizeWidth(id)) {
    const grid = displayedFullHeight.value !== id;
    const options = grid ? spanOptions.value : [1, 2, 3];
    const preferred = spanFor(id, docked.value);
    const current = topWidthAvailable(id) ? nearest(options, placement.value.sizes[id]?.span ?? 3)
      : grid && columnCount.value === 2 && preferred === 2 ? 0 : nearest(options, preferred);
    const span = options[Math.max(0, Math.min(options.length - 1, current + direction))]!;
    setPreset(id, span, undefined, grid && positions.value.has(id) ? gridResize(id, span, 1) : undefined);
  } else if (axis === 'height' && canResizeHeight(id)) {
    setPreset(id, undefined, Math.min(2, Math.max(0, (placement.value.sizes[id]?.height ?? 1) + direction)));
  }
}

function drag(event: PointerEvent, id: Panel, heldFrom?: HTMLElement, railOrigin?: HTMLElement,
  fromRail = false, horizontalTrack?: HTMLElement): void {
  const handle = heldFrom ?? event.currentTarget as HTMLElement;
  if (event.button !== 0 || (!heldFrom && isHeaderControl(event.target))) return;
  const iconTrack = horizontalTrack ?? (fromRail ? railTrack.value : undefined);
  const origin = (fromRail ? railOrigin ?? handle : horizontalTrack ? handle : panelNodes[id])?.getBoundingClientRect();
  if (!origin) return;
  if (fromRail) closeRailCard();
  stopHold?.();
  stopDrag?.();
  event.preventDefault();
  (handle.querySelector<HTMLElement>('.dock-disclosure') ?? handle).focus({ preventScroll: true });
  focused.value = id;
  const floated = !!floating.value[id] && !fromRail && !horizontalTrack;
  const automatic = id === 'task' && !!automaticTaskRect.value;
  const width = floated ? origin.width : Math.max(250, Math.min(railOrigin || !fromRail ? origin.width : 360, 460));
  const height = floated ? origin.height : Math.max(origin.height, isSlim(id) ? 88 : 230);
  const freeAt = (event: Pick<MouseEvent, 'altKey' | 'shiftKey'>) =>
    automatic || (fromRail && !!props.vertical)
    || event.altKey || (floated && !event.shiftKey);
  const fraction = Math.max(0, Math.min(1, (event.clientX - origin.left) / Math.max(1, origin.width)));
  const showHold = () => {
    heldCard.value = id;
    if (!heldFrom) suppressHeaderClick = id;
  };
  const holdFeedback = heldFrom ? undefined : window.setTimeout(showHold, holdDelayMs);
  if (heldFrom && !horizontalTrack) showHold();
  const scrollers = [root.value?.closest<HTMLElement>('.right-scroll'),
    props.leftTarget ? document.querySelector(props.leftTarget)?.closest<HTMLElement>('.rail-body') : undefined];
  let pointer: { x: number; y: number; free: boolean } | undefined;
  let plan: DropPlan | undefined;
  let frame = 0;

  function update(x: number, y: number, free: boolean) {
    pointer = { x, y, free };
    const rect = constrain({ left: x - width * fraction, top: origin!.top + y - event.clientY, width, height });
    plan = iconTrack ? iconDropAt(id, iconTrack, !!horizontalTrack, x, y) : undefined;
    if (!plan && !horizontalTrack) {
      const next = free ? { kind: 'float' as const, rect } : resolveDrop(id, x, y, rect);
      if (!fromRail || props.vertical || (next.kind !== 'float' && next.kind !== 'left')) plan = next;
    }
    showPreview(id, plan);
    if (floated) {
      movingFloat.value = { id, rect };
      if (plan?.kind === 'float') outline.value = undefined;
    }
  }

  function scroll() {
    frame = 0;
    if (!pointer) return;
    if (iconTrack && plan?.kind === 'icons') {
      const { x, y } = pointer;
      const box = iconTrack.getBoundingClientRect();
      const [position, start, end] = horizontalTrack ? [x, box.left, box.right] : [y, box.top, box.bottom];
      const delta = position < start + 24 ? -Math.min(10, start + 24 - position)
        : position > end - 24 ? Math.min(10, position - end + 24) : 0;
      const offset = horizontalTrack ? 'scrollLeft' : 'scrollTop';
      const before = iconTrack[offset];
      iconTrack[offset] += delta;
      if (before !== iconTrack[offset]) {
        update(x, y, pointer.free);
        frame = requestAnimationFrame(scroll);
      }
      return;
    }
    if (pointer.free || horizontalTrack) return;
    for (const container of scrollers) {
      if (!container || container.scrollHeight <= container.clientHeight) continue;
      const box = container.getBoundingClientRect();
      if (pointer.x < box.left || pointer.x > box.right || pointer.y < box.top || pointer.y > box.bottom) continue;
      const distance = pointer.y < box.top + 26 ? -Math.min(12, box.top + 26 - pointer.y)
        : pointer.y > box.bottom - 26 ? Math.min(12, pointer.y - box.bottom + 26) : 0;
      if (!distance) break;
      const before = container.scrollTop;
      container.scrollTop += distance;
      if (container.scrollTop === before) break;
      update(pointer.x, pointer.y, pointer.free);
      frame = requestAnimationFrame(scroll);
      break;
    }
  }

  const move = (next: PointerEvent) => {
    if (!pointer && Math.hypot(next.clientX - event.clientX, next.clientY - event.clientY) <= 4) return;
    window.clearTimeout(holdFeedback);
    if (!heldFrom) suppressHeaderClick = id;
    if (iconTrack) {
      ignoreClick = handle;
      iconReorderTrack.value = iconTrack;
      if (horizontalTrack) heldCard.value = id;
    }
    update(next.clientX, next.clientY, freeAt(next));
    if (!frame) frame = requestAnimationFrame(scroll);
  };

  function modifierChanged(next: KeyboardEvent): void {
    if (!pointer || (next.key !== 'Alt' && next.key !== 'Shift')) return;
    const free = freeAt(next);
    if (free !== pointer.free) update(pointer.x, pointer.y, free);
  }

  function reset() {
    window.clearTimeout(holdFeedback);
    if (frame) cancelAnimationFrame(frame);
    window.removeEventListener('keydown', modifierChanged);
    window.removeEventListener('keyup', modifierChanged);
    heldCard.value = undefined;
    movingFloat.value = undefined;
    preview.value = undefined;
    leftPreview.value = undefined;
    groupPreview.value = undefined;
    iconReorderTrack.value = undefined;
    iconPreview.value = undefined;
    clearOutline();
  }

  if (iconTrack && fromRail) iconReorderTrack.value = iconTrack;
  window.addEventListener('keydown', modifierChanged);
  window.addEventListener('keyup', modifierChanged);
  trackPointer(event, handle, 'grabbing', move, () => {
    if (plan && (!automatic || automaticTaskRect.value)) applyDrop(id, plan);
    reset();
  }, reset);
}

function pressCard(event: PointerEvent, id: Panel): void {
  focused.value = id;
  if (props.enabled && event.button === 0 && event.target === event.currentTarget) {
    const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
    const x = event.clientX - box.left <= 2 ? -1 : box.right - event.clientX <= 2 ? 1 : 0;
    const y = event.clientY - box.top <= 2 ? -1 : box.bottom - event.clientY <= 2 ? 1 : 0;
    if (x || y) {
      const edges = edgesFor(id);
      const edge = edges.find(item => item.x === x && item.y === y)
        ?? edges.find(item => (x !== 0 && item.x === x && item.y === 0) || (y !== 0 && item.y === y && item.x === 0));
      if (edge) {
        resize(event, id, edge);
        return;
      }
    }
  }
  holdToDrag(event, id);
}

function holdToDrag(event: PointerEvent, id: Panel): void {
  const target = event.target;
  if (!props.enabled || event.button !== 0 || event.pointerType === 'touch' || !(target instanceof HTMLElement)) return;
  const hasText = Array.from(target.childNodes).some(node => node.nodeType === Node.TEXT_NODE && node.textContent?.trim());
  if (hasText || target.closest('button, a, input, textarea, select, summary, label, video, audio, img, [contenteditable], [role="button"]')) return;

  const card = event.currentTarget as HTMLElement;
  armHold(event, () => drag(event, id, card));
}

function armHold(event: PointerEvent, start: () => void): void {
  stopHold?.();
  const timeout = window.setTimeout(() => {
    cancel();
    start();
  }, holdDelayMs);
  function cancel() {
    window.clearTimeout(timeout);
    stopHold = undefined;
    window.removeEventListener('pointermove', move, true);
    window.removeEventListener('pointerup', finish, true);
    window.removeEventListener('pointercancel', finish, true);
    window.removeEventListener('blur', cancel);
  }
  function finish(next: PointerEvent) { if (next.pointerId === event.pointerId) cancel(); }
  function move(next: PointerEvent) {
    if (next.pointerId === event.pointerId && Math.hypot(next.clientX - event.clientX, next.clientY - event.clientY) > 5) cancel();
  }
  stopHold = cancel;
  window.addEventListener('pointermove', move, true);
  window.addEventListener('pointerup', finish, true);
  window.addEventListener('pointercancel', finish, true);
  window.addEventListener('blur', cancel);
}

function moveBy(id: Panel, direction: number): void {
  const ids = leftPanels.value.includes(id) ? leftPanels.value : docked.value;
  const index = ids.indexOf(id);
  if (index < 0) return;
  const next = index + direction;
  if (next >= 0 && next < ids.length) {
    placement.value = { ...placement.value, order: movePanel(id, next, ids) };
  }
}

const activeNavigationCard = ref<Panel>();
const navigationCards = computed(() => libraryPanels.value.map(id => ({ id, title: headingOf(id), icon: cards[activeMember(id)].icon })));

function pressNavigationIcon(id: Panel, event: PointerEvent): void {
  if (event.button !== 0) return;
  const button = event.currentTarget as HTMLElement;
  const track = button.closest<HTMLElement>('.card-nav-track');
  if (!track) return;
  ignoreClick = undefined;
  if (event.pointerType === 'touch') armHold(event, () => {
    ignoreClick = button;
    drag(event, id, button, undefined, false, track);
    iconReorderTrack.value = track;
  });
  else drag(event, id, button, undefined, false, track);
}
let navigationScroller: HTMLElement | null = null;
let navigationFrame = 0;
let navigationDestination: Panel | undefined;
let navigationIdle: ReturnType<typeof setTimeout> | undefined;
function followVisibleCard(): void {
  if (!props.enabled || !navigationScroller) return;
  if (navigationDestination && navigationCards.value.some(card => card.id === navigationDestination)) return;
  const viewport = navigationScroller.getBoundingClientRect();
  if (!viewport.height) return;
  const edge = viewport.top + Math.min(48, viewport.height * .15);
  const current = libraryPanels.value.find(id => {
    const box = panelNodes[id]?.getBoundingClientRect();
    return box && box.height > 0 && box.bottom > edge && box.top < viewport.bottom;
  });
  activeNavigationCard.value = current;
}
function scheduleNavigationFollow(): void {
  if (!navigationScroller || navigationFrame) return;
  navigationFrame = requestAnimationFrame(() => { navigationFrame = 0; followVisibleCard(); });
}
function releaseNavigationDestination(): void {
  clearTimeout(navigationIdle);
  // Hold the clicked icon during smooth scrolling, then resume following on
  // the next scroll. A short last card need not align with the viewport top.
  navigationIdle = setTimeout(() => { navigationDestination = undefined; }, 160);
}
function onNavigationScroll(): void {
  if (navigationDestination) releaseNavigationDestination();
  scheduleNavigationFollow();
}
let navigationObserver: ResizeObserver | undefined;
function bindNavigationScroller(): void {
  const next = !props.enabled ? null : props.vertical ? root.value?.closest<HTMLElement>('.right-scroll') ?? null
    : props.leftTarget ? document.querySelector(props.leftTarget)?.closest<HTMLElement>('.rail-body') ?? null : null;
  if (next !== navigationScroller) {
    navigationScroller?.removeEventListener('scroll', onNavigationScroll);
    navigationScroller = next;
    navigationScroller?.addEventListener('scroll', onNavigationScroll, { passive: true });
    navigationObserver?.disconnect();
    if (navigationScroller && typeof ResizeObserver !== 'undefined') {
      navigationObserver ??= new ResizeObserver(scheduleNavigationFollow);
      navigationObserver.observe(navigationScroller);
      if (root.value) navigationObserver.observe(root.value);
    }
  }
  scheduleNavigationFollow();
}
onMounted(() => { bindNavigationScroller(); window.addEventListener('resize', scheduleNavigationFollow); });
watch([() => props.enabled, () => props.vertical, () => props.leftTarget, () => props.navigationExpanded,
  () => navigationCards.value.map(card => card.id).join(',')], async () => {
  await nextTick();
  bindNavigationScroller();
});
watch(() => placement.value.tabs, scheduleNavigationFollow, { deep: true });
onUnmounted(() => {
  navigationScroller?.removeEventListener('scroll', onNavigationScroll);
  window.removeEventListener('resize', scheduleNavigationFollow);
  navigationObserver?.disconnect();
  if (navigationFrame) cancelAnimationFrame(navigationFrame);
  clearTimeout(navigationIdle);
});
async function navigateCard(id: Panel, event: MouseEvent): Promise<void> {
  if (consumeIconDragClick(event)) return;
  focused.value = id;
  expandCard(id);
  activeNavigationCard.value = id;
  navigationDestination = id;
  releaseNavigationDestination();
  await nextTick();
  panelNodes[id]?.scrollIntoView({
    block: 'start', inline: 'nearest',
    behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
  });
}

defineExpose({
  cardInView,
  closeRailCard,
  showCard: async (id: Panel) => {
    const owner = ownerOf(id) ?? id;
    activeGroups.value[owner] = id;
    expandCard(owner);
    await nextTick();
    panelNodes[owner]?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  },

});
</script>

<template>
  <div id="monitor-dock-canvas" ref="root" class="live-monitor" :class="{ 'monitor-layout': enabled, 'monitor-single-column': !columns, 'monitor-columns': columns, 'monitor-two-columns': columnCount === 2, 'dock-empty': enabled && docked.length === 0 && !activeFits.size }">
    <Teleport :to="navigationTarget ?? '#monitor-dock-canvas'" :disabled="!navigationTarget">
      <CardIconNavigation v-if="enabled && (vertical || navigationTarget) && navigationCards.length" :items="navigationCards"
        :expanded="navigationExpanded !== false" :active="activeNavigationCard"
        :dragging="iconReorderTrack && iconReorderTrack !== railTrack ? heldCard : undefined"
        @navigate="(id, event) => navigateCard(id as Panel, event)" @press="(id, event) => pressNavigationIcon(id as Panel, event)"
        @move="(id, offset) => moveIconBy(id as Panel, offset, libraryPanels)" @pan="preventIconPan" />
    </Teleport>
    <div ref="guides" class="dock-guides" :class="{ preview }" aria-hidden="true">
      <i v-for="index in columnCount" :key="index" />
      <b v-if="preview" :style="columns ? { gridColumn: `${preview.start} / span ${preview.span}`, marginTop: `${preview.top ?? 0}px`, height: preview.height ? `${preview.height}px` : undefined } : { top: `${preview.top ?? 0}px` }" />
    </div>
    <!-- Keep the grid as a real Teleport destination so floating after a page switch cannot reuse the old rail target. -->
    <Teleport v-for="id in panelIds" :key="id" defer :to="host(id) ?? '#monitor-dock-canvas'">
    <section dir="ltr" v-show="shown(id) && (!floating[id] || enabled || atHome(id))" :ref="node => setPanelNode(id, node)"
      class="dock-cell" :class="{ 'dock-managed': enabled || atHome(id), 'dock-fitted': activeFits.has(id), 'dock-floating': enabled && floating[id],
        'dock-library': libraryPanels.includes(id), 'dock-collapsible': canCollapse(id), 'dock-collapsed': isCollapsed(id), 'dock-quiet-scroll': singleColumn(id), 'dock-fixed-height': activeFits.has(id) || appliedHeightPreset(id) !== undefined,
        'dock-moving': movingFloat?.id === id, 'dock-auto-task': id === 'task' && !!automaticTaskRect, 'dock-idle-task': id === 'task' && vertical && taskIdle && !hasTabs(id), 'dock-focused': focused === id, 'dock-held': heldCard === id, 'dock-slim': isSlim(id), 'dock-column': displayedFullHeight === id, 'dock-group-target': groupPreview === id }"
      :data-monitor-panel="id" :data-dock-span="placement.sizes[id]?.span"
      :data-dock-height="appliedHeightPreset(id) === undefined ? undefined : placement.sizes[id]?.height"
      :style="[styleFor(id), railCard?.placeholder?.owner === id ? { minHeight: railCard.placeholder.height + 'px' } : null]"
      :aria-label="headingOf(id)"
      @pointerdown="pressCard($event, id)">
      <header v-if="!ownerOf(id) && (enabled || atHome(id))" class="dock-header"
        :class="{ 'dock-group-header': hasTabs(id), 'dock-camera-header': activeMember(id) === 'cameras' }"
        :tabindex="enabled && !canCollapse(id) ? 0 : undefined"
        :aria-label="enabled && !canCollapse(id) ? tr('移动{0}', { '0': headingOf(id) }) : undefined"
        @pointerdown.stop="pressHeader($event, id)" @click="clickHeader($event, id)"
        @keydown.left.self.prevent="moveBy(id, -1)" @keydown.up.self.prevent="moveBy(id, -1)"
        @keydown.right.self.prevent="moveBy(id, 1)" @keydown.down.self.prevent="moveBy(id, 1)">
        <h3>
          <button v-if="canCollapse(id)" type="button" class="dock-disclosure"
            :aria-expanded="!isCollapsed(id)" :aria-controls="cardBodyId(id)"
            @keydown.left.prevent="moveBy(id, -1)" @keydown.up.prevent="moveBy(id, -1)"
            @keydown.right.prevent="moveBy(id, 1)" @keydown.down.prevent="moveBy(id, 1)">
            <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4.5 6.5 3.5 3.5 3.5-3.5" /></svg>
            <span>{{ headingOf(id) }}</span>
          </button>
          <template v-else>{{ headingOf(id) }}</template>
        </h3>
        <slot :name="`${activeMember(id)}-tools`" :camera-width="cameraWidth" :tools-hidden="isCollapsed(id)"
          :set-camera-width="id === 'cameras' && cameraWidthAvailable ? setCameraWidth : undefined" />
        <UiTooltip v-if="enabled && groupTargets(id).length" :label="tr('拖到此处成组，也可点击选择目标')">
          <button type="button" class="dock-group-button" :aria-label="tr('合并卡片')"
            :aria-expanded="groupPicker === id" @click="groupPicker = groupPicker === id ? undefined : id">
            <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="7" width="12" height="13" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-4M6 13h6m-3-3v6"/></svg>
          </button>
        </UiTooltip>
        <UiTooltip v-if="enabled && fullHeightTarget" :label="tr(displayedFullHeight === id ? '退出独立栏' : '移到独立栏')">
          <button type="button" class="dock-column-toggle"
            :aria-label="tr(displayedFullHeight === id ? '退出独立栏' : '移到独立栏')"
            :aria-pressed="displayedFullHeight === id" @click="toggleFullHeight(id)">
            <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M15 3v18M6 12h6m-2-2 2 2-2 2"/></svg>
          </button>
        </UiTooltip>
        <UiTooltip v-if="enabled" :label="tr(floating[id] ? '收回主窗口' : '浮窗（可拖动）')">
          <button type="button" class="dock-float" :aria-label="tr(floating[id] ? '收回主窗口' : '浮窗（可拖动）')" @click="toggleFloat(id)">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path v-if="floating[id]" d="M9 3H3v18h18v-6M15 3h6v6m0-6L10 14m0-5v5h5"/><template v-else><path d="M8 3H3v18h18v-5M14 3h7v7M21 3 10 14"/></template></svg>
          </button>
        </UiTooltip>
        <UiTooltip v-if="enabled && homeTargets?.[id] && host(id) !== homeTargets[id]"
          :label="tr(id === 'cameras' || id === 'status' ? '归位顶部' : '归位左侧栏')">
          <button type="button" class="dock-return" :aria-label="tr(id === 'cameras' || id === 'status' ? '归位顶部' : '归位左侧栏')" @click="returnHome(id)">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 10V4h6M4 4l9 9M20 8v12H8"/></svg>
          </button>
        </UiTooltip>
      </header>
      <div v-if="groupPicker === id" class="dock-group-picker">
        <label :for="'dock-merge-' + id">{{ tr('合并到') }}</label>
        <select :id="'dock-merge-' + id" value="" @change="joinGroup(id, ($event.target as HTMLSelectElement).value as Panel)">
          <option value="" disabled>{{ tr('选择卡片') }}</option>
          <option v-for="target in groupTargets(id)" :key="target" :value="target">{{ headingOf(target) }}</option>
        </select>
      </div>
      <div v-show="!isCollapsed(id)" :id="cardBodyId(id)" class="dock-card-body">
        <div v-if="hasTabs(id)" class="dock-tab-row">
          <div class="dock-tabs" role="tablist" :aria-label="tr('卡片组')">
            <button v-for="member in membersOf(id)" :key="member" type="button" role="tab"
              :id="groupPaneId(id, member) + '-tab'" :aria-controls="groupPaneId(id, member)"
              :aria-selected="activeMember(id) === member" @click="activeGroups[id] = member">{{ tr(titleOf(member)) }}</button>
          </div>
          <button type="button" class="dock-tab-remove" @click="detachMember(id)"
            :aria-label="tr(activeMember(id) === id ? '解散卡片组' : '拆出当前卡片')"><UiTooltip parent-trigger :label="tr(activeMember(id) === id ? '解散卡片组' : '拆出当前卡片')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 4H4v16h12v-4"/><rect x="10" y="3" width="11" height="11" rx="2"/><path d="M13 11 18 6m-4 0h4v4"/></svg></UiTooltip></button>
        </div>
        <div v-show="!ownerOf(id) && activeMember(id) === id" class="dock-content"
          :data-camera-pane="id === 'cameras' ? '' : undefined"
          :id="groupPaneId(id, id)" :role="hasTabs(id) ? 'tabpanel' : undefined"
          :aria-labelledby="hasTabs(id) ? groupPaneId(id, id) + '-tab' : undefined">
          <Teleport :to="payloadTarget(id) ?? 'body'" :disabled="!payloadTarget(id)">
            <div class="dock-payload"><slot :name="id" /></div>
          </Teleport>
        </div>
        <div v-for="member in placement.groups[id] ?? []" v-show="activeMember(id) === member" :key="member" class="dock-content"
          :data-camera-pane="member === 'cameras' ? '' : undefined"
          :id="groupPaneId(id, member)" role="tabpanel" :aria-labelledby="groupPaneId(id, member) + '-tab'" />
      </div>
      <template v-if="enabled && shown(id) && !isCollapsed(id) && (canResizeWidth(id) || canResizeHeight(id))">
        <span v-for="edge in edgesFor(id)" :key="edge.side" class="dock-resize-edge" :data-edge="edge.side"
          aria-hidden="true" :title="tr(floating[id] ? '拖动自由调整尺寸' : '拖动调整，松手对齐预设尺寸')" @pointerdown.stop="resize($event, id, edge)" />
        <button type="button" class="dock-resize" :aria-label="tr('调整卡片尺寸')"
          @keydown.left.prevent="stepSize(id, 'width', -1)" @keydown.right.prevent="stepSize(id, 'width', 1)"
          @keydown.up.prevent="stepSize(id, 'height', -1)" @keydown.down.prevent="stepSize(id, 'height', 1)" />
      </template>
    </section>
    </Teleport>
    <Teleport v-if="railTarget && enabled" :to="railTarget">
      <div ref="railTrack" class="dock-icon-rail" role="group" :aria-label="tr('卡片库')"
        @scroll.passive="positionRailCard" @touchmove="preventIconPan">
        <button v-for="id in libraryPanels" :key="id" type="button" class="dock-rail-icon"
          :data-dock-rail-card="id" :aria-label="headingOf(id)" :class="{ 'drag-source': iconReorderTrack === railTrack && heldCard === id }"
          :aria-expanded="railCard?.id === id" aria-controls="dock-rail-popover"
          @click="clickRailCard(id, $event)" @pointerenter="hoverRailCard(id, $event)"
          @pointerleave="leaveRailCard" @pointerdown="pressRailCard($event, id)"
          @keydown.alt.up.prevent="moveIconBy(id, -1, libraryPanels)"
          @keydown.alt.down.prevent="moveIconBy(id, 1, libraryPanels)"><UiTooltip parent-trigger :label="headingOf(id)">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="cards[activeMember(id)].icon" /></svg>
        </UiTooltip></button>
      </div>
    </Teleport>
    <Teleport to="body">
      <section v-show="railCard" id="dock-rail-popover" ref="railPopup" class="dock-managed dock-rail-popover"
        :style="railPopupStyle" role="region"
        :aria-label="railCard ? headingOf(railCard.id) : undefined"
        @pointerenter="keepRailCardOpen" @pointerleave="leaveRailCard">
        <header v-if="railCard" class="dock-header" :class="{ 'dock-group-header': hasTabs(railCard.id), 'dock-camera-header': railMember === 'cameras' }" @pointerdown="pressRailCard($event, railCard.id, true)">
          <h3>{{ headingOf(railCard.id) }}</h3>
          <slot :name="`${railMember}-tools`" :camera-width="cameraWidth" :tools-hidden="false"
            :set-camera-width="railCard.id === 'cameras' && cameraWidthAvailable ? setCameraWidth : undefined" />
          <PanelLayoutButton v-if="railCard.pinned" action="dock" :side="vertical ? 'right' : undefined"
            :label="tr('收起卡片')" @click="closeRailCard(true)" />
        </header>
        <div v-if="railCard && hasTabs(railCard.id)" class="dock-tab-row">
          <div class="dock-tabs" role="group" :aria-label="tr('卡片组')">
            <button v-for="member in membersOf(railCard.id)" :key="member" type="button"
              :aria-pressed="railMember === member" @click="activeGroups[railCard.id] = member">{{ tr(titleOf(member)) }}</button>
          </div>
        </div>
        <div ref="railPayload" class="dock-rail-payload" />
      </section>
      <div v-if="gestureCursor" class="dock-drag-shield" :style="{ cursor: gestureCursor }" aria-hidden="true" />
      <div v-if="outline" class="dock-size-outline" :style="cssRect(outline)" aria-hidden="true" />
      <div v-for="{ id, rect } in neighborOutlines" :key="id" class="dock-neighbor-outline" :data-preview-panel="id"
        :style="cssRect(rect)" aria-hidden="true" />
      <div v-if="iconPreview" class="dock-icon-preview" :style="cssRect(iconPreview)" aria-hidden="true" />
      <div v-if="leftPreview" class="dock-left-preview" :class="{ 'dock-left-rail-preview': leftPreview.height > 3 }" :style="cssRect(leftPreview)" aria-hidden="true" />
    </Teleport>
    <div v-for="divider in dividers" :key="divider.left" class="dock-divider" role="separator" tabindex="0"
      :aria-label="tr('调整监控面板宽度')" aria-orientation="vertical" :aria-valuemin="1" :aria-valuemax="2"
      :aria-valuenow="divider.boundary" :style="{ gridColumn: `${divider.boundary + 1} / -1`, gridRow: `${divider.row} / span 1` }"
      @pointerdown="resizePair($event, divider)" @keydown.left.prevent="setBoundary(divider, 1)" @keydown.right.prevent="setBoundary(divider, 2)" />
  </div>
</template>

<style scoped>
.dock-icon-rail {
  display: flex; flex-direction: column; align-items: center; gap: 4px;
  overflow: auto; overscroll-behavior: contain; scrollbar-width: none; padding: 7px 2px;
}
.dock-rail-icon {
  display: grid; place-items: center; flex: none; width: 32px; height: 32px; padding: 0;
  border: 0; border-radius: 7px; background: transparent; color: var(--xr-muted);
  cursor: pointer; touch-action: pan-y;
  transition: background-color var(--xr-duration-fast), color var(--xr-duration-fast);
}
.dock-rail-icon:is(:hover, :focus-visible) { color: var(--xr-text-strong); background: var(--xr-hover-bg); }
.dock-rail-icon[aria-expanded='true'], .dock-rail-icon.drag-source { color: var(--xr-selected-text); background: var(--xr-selected-bg); }
.dock-rail-icon svg { width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.55; stroke-linecap: round; stroke-linejoin: round; pointer-events: none; }
.dock-managed.dock-rail-popover {
  --dock-content-padding: 14px;
  position: fixed; z-index: 62; display: flex; flex-direction: column; min-height: 0;
  top: var(--dock-popup-top, 8px);
  /* Use the rendered height for clearance on the very first frame. */
  transform: translateY(min(0px, calc(100dvh - var(--dock-popup-top, 8px) - 8px - 100%)));
  max-height: min(580px, calc(100dvh - 16px)); box-shadow: var(--xr-shadow-float);
}
.dock-rail-popover .dock-header { padding-inline: 12px 4px; cursor: grab; touch-action: none; }
.dock-rail-payload { overflow: auto; overscroll-behavior: contain; min-height: 0; scrollbar-width: thin; }
.live-monitor { position: relative; display: grid; gap: var(--xr-camera-gap); min-width: 0; }
.monitor-layout { grid-auto-rows: auto; align-items: start; }
.monitor-single-column { grid-template-columns: minmax(0, 1fr); }
.monitor-columns { grid-template-columns: var(--dock-track-layout, var(--xr-camera-columns)); }
.monitor-two-columns { --dock-track-layout: repeat(2, minmax(0, 1fr)); }
.dock-empty { min-height: 72px; border: 1px dashed var(--xr-line-control); border-radius: var(--xr-radius-md); }
.dock-cell { --dock-content-padding: 14px; display: flex; flex-direction: column; min-width: 0; min-height: 0; }
.dock-managed {
  position: relative;
  height: var(--dock-height);
  box-sizing: border-box;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-workspace-radius, 8px);
  background: var(--xr-surface);
  box-shadow: 0 1px 3px #25233304;
  overflow: hidden;
}
.dock-fitted { align-self: start; }
.dock-column { height: 100%; }
.dock-managed:is(.dock-fixed-height, .dock-column, .dock-floating) > .dock-card-body > .dock-content {
  overflow: auto;
}
.dock-managed:is(.dock-fixed-height, .dock-column, .dock-floating) > .dock-card-body > .dock-content[data-camera-pane] {
  container: dock-camera / size;
}
.dock-managed.dock-floating {
  position: fixed;
  z-index: 50;
  min-width: min(180px, calc(100vw - 16px));
  min-height: min(72px, calc(100dvh - 16px));
  max-width: calc(100vw - 16px);
  max-height: calc(100dvh - 16px);
  box-shadow: var(--xr-shadow-float);
}
.dock-managed.dock-floating.dock-focused { z-index: 51; }
.dock-managed.dock-moving { z-index: 75; transition: none; pointer-events: none; }
.dock-managed.dock-floating.dock-slim { min-height: min(72px, calc(100dvh - 16px)); }
.dock-managed.dock-floating.dock-idle-task { min-height: 0; }
.dock-card-body { display: contents; }
.dock-collapsed > .dock-header { border-bottom-color: transparent; }
.dock-content, .dock-payload { display: flex; flex-direction: column; flex: 1; min-width: 0; min-height: 0; }
.dock-quiet-scroll > .dock-card-body > .dock-content, .dock-quiet-scroll :deep(.dock-payload *) { scrollbar-width: none; scrollbar-gutter: auto; }
.dock-library :deep(.dock-history-window) {
  box-sizing: border-box;
  max-block-size: min(var(--dock-history-window, 28rem), 75dvh);
  scrollbar-width: thin;
  scrollbar-gutter: auto;
}
.dock-payload { overflow-wrap: anywhere; }
.dock-payload > :slotted(*) { flex: 1; min-width: 0; min-height: 0; width: 100%; max-width: 100%; box-sizing: border-box; }
.dock-payload > :slotted(.diagnostic-view), .dock-payload > :slotted(.stream) { padding: var(--dock-content-padding); }
.dock-tab-row { display: flex; align-items: center; border-bottom: 1px solid var(--xr-line-soft); min-width: 0; flex: none; background: var(--xr-surface-2); }
.dock-tabs { display: flex; flex: 1; min-width: 0; gap: 2px; padding: 2px 4px; overflow-x: auto; scrollbar-width: thin; }
.dock-tabs button, .dock-tab-remove {
  border: 0; border-radius: 4px; background: transparent; color: var(--xr-muted);
  min-height: 24px; padding: 0 7px; font: inherit; font-size: var(--xr-fs-caption); white-space: nowrap; cursor: pointer;
}
.dock-tabs button:is([aria-selected="true"], [aria-pressed="true"]) { background: var(--xr-selected-bg); color: var(--xr-selected-text); }
.dock-tab-remove svg { display: block; width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
.dock-tab-remove:hover { background: var(--xr-hover-bg); color: var(--xr-text-strong); }
.dock-tab-remove { display: grid; place-items: center; margin-inline: 2px 4px; min-width: 24px; color: var(--xr-text-soft); }
.dock-group-picker { display: flex; gap: 8px; padding: 6px 10px; align-items: center; border-bottom: 1px solid var(--xr-line-soft); font-size: var(--xr-fs-caption); }
.dock-group-picker select { min-width: 0; max-width: 100%; font: inherit; }
.dock-group-target { outline: 2px solid var(--xr-action); outline-offset: -2px; }
.dock-group-target .dock-group-button { background: var(--xr-selected-bg); color: var(--xr-selected-text); }
.dock-header {
  display: flex;
  align-items: center;
  gap: 6px;
  box-sizing: border-box;
  min-height: 40px;
  padding: 7px 12px;
  border-bottom: 1px solid var(--xr-line-soft);
  flex: none;
  touch-action: none;
  user-select: none;
  cursor: grab;
}
.dock-camera-header, .dock-group-header { flex-wrap: wrap; }
.dock-camera-header:not(.dock-group-header) h3 { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dock-managed[data-monitor-panel="status"] .dock-header button:not(.dock-disclosure) { height: 24px; }
.dock-header h3 { letter-spacing: -.01em; flex: 1; min-width: 0; overflow-wrap: anywhere; margin: 0; color: var(--xr-text-strong); font-size: var(--xr-fs-title); line-height: 1.25; font-weight: 600; }
.dock-group-header h3 { flex-basis: min(100%, 9em); word-break: keep-all; }
.dock-collapsible > .dock-header { cursor: pointer; }
.dock-disclosure {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  min-width: 0;
  padding: 2px 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: start;
  cursor: pointer;
}
.dock-disclosure svg {
  flex: none;
  width: 14px;
  height: 14px;
  fill: none;
  stroke: var(--xr-muted);
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.dock-disclosure[aria-expanded="false"] svg { transform: rotate(-90deg); }
.dock-camera-header:not(.dock-group-header) .dock-disclosure span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.dock-float, .dock-return, .dock-column-toggle, .dock-group-button { flex: none; display: grid; place-items: center; height: 24px; min-width: 24px; border: 0; border-radius: 4px; padding: 0 5px; background: transparent; color: var(--xr-muted); opacity: .68; transition: opacity 140ms ease, background-color 140ms ease; }
.dock-header:hover :is(.dock-float, .dock-return, .dock-column-toggle, .dock-group-button), .dock-header:focus-within :is(.dock-float, .dock-return, .dock-column-toggle, .dock-group-button) { opacity: 1; }
.dock-header :is(.dock-float, .dock-return, .dock-column-toggle, .dock-group-button) svg { width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; pointer-events: none; }
.dock-header:focus-visible { outline: 2px solid var(--xr-action); outline-offset: -2px; }
.dock-header:active, .dock-held { cursor: grabbing; }
.dock-held > .dock-header { background: var(--xr-selected-bg); }
.dock-float, .dock-return, .dock-column-toggle, .dock-group-button { cursor: pointer; }
.dock-group-button:hover, .dock-float:hover, .dock-return:hover, .dock-column-toggle:hover, .dock-column-toggle[aria-pressed="true"] { background: var(--xr-hover-bg); color: var(--xr-text-strong); }
.dock-resize-edge { position: absolute; z-index: 2; touch-action: none; }
.dock-resize-edge[data-edge="n"] { inset: 0 0 auto; height: 5px; cursor: ns-resize; }
.dock-resize-edge[data-edge="s"] { inset: auto 0 0; height: 5px; cursor: ns-resize; }
.dock-resize-edge[data-edge="w"] { inset: 8px auto 8px 0; width: 12px; cursor: ew-resize; }
.dock-resize-edge[data-edge="e"] { inset: 8px 0 8px auto; width: 12px; cursor: ew-resize; }
.dock-resize-edge:is([data-edge="w"], [data-edge="e"]):hover::after {
  content: ''; position: absolute; top: 50%; width: 2px; height: min(40px, 60%); translate: 0 -50%;
  border-radius: 2px; background: var(--xr-action); pointer-events: none;
}
.dock-resize-edge[data-edge="w"]::after { left: 0; }
.dock-resize-edge[data-edge="e"]::after { right: 0; }
.dock-resize-edge:is([data-edge="nw"], [data-edge="ne"], [data-edge="sw"], [data-edge="se"]) { width: 9px; height: 9px; }
.dock-resize-edge[data-edge="nw"] { top: 0; left: 0; cursor: nwse-resize; }
.dock-resize-edge[data-edge="ne"] { top: 0; right: 0; cursor: nesw-resize; }
.dock-resize-edge[data-edge="sw"] { bottom: 0; left: 0; cursor: nesw-resize; }
.dock-resize-edge[data-edge="se"] { bottom: 0; right: 0; cursor: nwse-resize; }
.dock-column > .dock-resize-edge[data-edge="w"] { inset-block: 0; }
.dock-resize {
  position: absolute;
  inset: auto 2px 2px auto;
  width: 16px;
  height: 16px;
  border: 0;
  border-radius: 3px;
  background: transparent;
  pointer-events: none;
}
.dock-resize:focus-visible { outline: 2px solid var(--xr-action); }
.dock-drag-shield { position: fixed; inset: 0; z-index: 70; touch-action: none; }
.dock-size-outline, .dock-neighbor-outline {
  position: fixed;
  z-index: 80;
  border: 1px dashed var(--xr-action);
  border-radius: var(--xr-radius-md);
  box-sizing: border-box;
  background: color-mix(in srgb, var(--xr-action) 2%, transparent);
  pointer-events: none;
}
.dock-neighbor-outline {
  z-index: 79;
  border: 1px dashed color-mix(in srgb, var(--xr-action) 70%, transparent);
  background: color-mix(in srgb, var(--xr-action) 5%, transparent);
}
.dock-icon-preview, .dock-left-preview { position: fixed; z-index: 80; background: var(--xr-action); border-radius: 2px; pointer-events: none; }
.dock-left-rail-preview { border: 1px solid var(--xr-action); background: color-mix(in srgb, var(--xr-action) 15%, transparent); box-sizing: border-box; }
.dock-divider {
  position: absolute; z-index: 4; top: 0; bottom: 0; left: 0; width: var(--xr-camera-gap);
  transform: translateX(-100%); display: grid; place-items: center; touch-action: none; cursor: col-resize;
}
.dock-divider:is(:hover, :focus-visible, :active)::after {
  content: ''; width: 3px; height: min(48px, 70%); border-radius: 3px; background: var(--xr-action);
}
.dock-guides { position: absolute; inset: 0; z-index: 8; display: grid; grid-template-columns: var(--dock-track-layout, var(--xr-camera-columns)); gap: var(--xr-camera-gap); pointer-events: none; visibility: hidden; }
.dock-guides.preview { visibility: visible; }
.dock-guides > * { grid-row: 1; border-radius: var(--xr-radius-md); }
.dock-guides i { border: 1px dashed var(--xr-line-control); }
.dock-guides i:nth-child(1) { grid-column: 1; }
.dock-guides i:nth-child(2) { grid-column: 2; }
.dock-guides i:nth-child(3) { grid-column: 3; }
.dock-guides b { background: color-mix(in srgb, var(--xr-action) 3%, transparent); border: 1px dashed var(--xr-action); }
.live-monitor:not(.monitor-columns) .dock-guides i { visibility: hidden; }
.live-monitor:not(.monitor-columns) .dock-guides b { position: absolute; inset-inline: 0; height: 3px; }
</style>
