<script setup lang="ts">
import { t as tr } from '../i18n';
/**
 * 专用任务回看界面（任务历史 → 「回看」进入；hash 深链 #/replay/<task_id>）。
 *
 * 顶部：三视图录像同步回放 —— left(4:3)/front(16:9)/right(4:3) 与 CameraWall 同款
 *       3fr/4fr/3fr 栅格；主时钟 = front 视频，从视图 drift > 0.2s 时校正；无录像
 *       任务退化为占位块 + 虚拟时钟（时间轴照常走，日志级回放可用）。
 * 统一控制条：播放/暂停（三路一起）、进度条、当前时间/总时长、倍速；键盘同款
 *       （空格播放暂停 · ←/→ 逐帧步进 · ↑/↓ 倍速）。
 * 帧级回放（F6）：帧级视图三路画面按帧号（↔ 时刻，编码侧构造恒等）从 mp4
 *       按需抽帧——像素单源，包里不再重复存样本 JPEG；随动拉取 sample.json
 *       展示多钟对照 + 双臂底层真实状态。无视频锚点的老包回退包内 JPEG。
 * 底部：ReplayTimeline 七轨道时间轴（刻度尺 + 指令/运动/Watcher/Mails F12/
 *       语音/帧样本/运动波形 F7）+ 详情面板（绑定帧画面、判定帧绑定徽标、完整
 *       判定 prompt、时间戳 measured/estimated 徽标、运动轨迹多通道大图 +
 *       基座系轨迹投影；Mails 节点的详情按真实邮件形态展开完整信封）。
 * 组接续回放：任务历史组行的 playlist 迁到这里（上一段/下一段/退出，播完自动接续）。
 *
 * 本组件自取数据（timeline + manifest），不 inject 共享 watchLog feed；
 * 覆盖层 v-if 卸载即停：onUnmounted 暂停视频并清掉时钟定时器。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import type { CerebellumClient, RecordingFrameSample, RecordingManifest, UploadQueueItem } from '../api';
import RecordingDownloads from './RecordingDownloads.vue';
import { reportUiKey } from '../uiEvents';
import {
  buildActionTree,
  finishLabel,
  fmtClock,
  fmtMeters,
  fmtSpanMs,
  fmtWallMs,
  motionAxisBounds,
  motionImageOverlay,
  motionPathPlot,
  motionStripPaths,
  msToRelSec,
  nearestFrameIndex,
  buildTimelineMask,
  compactReplayTimeline,
  hiddenRanges,
  instructionChangeCategoryLabel,
  instructionChangeStatusLabel,
  instructionChangeTimeSourceLabel,
  nearestMotionPoint,
  parseTrajectoryOverlay,
  replayJudgeLabel,
  splitTakeoverHandoff,
  buildVideoSkipAnchor,
  REPLAY_VIDEO_SKIP_KIND_LABELS,
  subtractRanges,
  voiceRecordingRows,
  stepFrame,
  takeoverResultLabel,
  timelineDurationS,
  videoAnchorMs,
  type ActionTreeNode,
  type MotionImageOverlay,
  type MotionPathPlot,
  type ReplayAlignmentReport,
  type ReplayCameraId,
  type ReplayFrameSample,
  type ReplayInstructionChange,
  type ReplayInstructionIdentity,
  type ReplaySystemEvent,
  type ReplayTimeline,
  type ReplayVoiceItem,
  type TimelineSelection,
  type ReplayWatcherPoint,
  type TrajectoryOverlayCalib,
} from '../replayTimeline';
import { SkipPump, type SkipMediaView, type SkipSlot, type SkipStep } from '../replaySkip';
import { simulationCounterAtReceipt } from '../simulationRecordingClock';
import { projectNativeSimulationReplay } from '../nativeSimulationReplay';
import {
  recordingHealthHint,
  recordingHealthRows,
  recordingPackagePending,
  videoPlaceholderText,
} from '../recordingStatus';
import MailEnvelopeView from './MailEnvelopeView.vue';
import ReplayTimelineTracks from './ReplayTimeline.vue';

const props = defineProps<{
  client: CerebellumClient;
  taskId: string;
  hideBack?: boolean;
  /** 组接续回放（任务历史组行迁入）：组内成员 id 按时间正序；单任务回看为 null。 */
  playlist: { name: string; ids: string[] } | null;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  /** 组回放切换到下一段（父级换 taskId → 本组件 watch 重载并自动开播）。 */
  (e: 'segment-change', taskId: string): void;
}>();

// ── 三视图栅格（与 CameraWall 一致的 3:4:3 几何） ─────────────────────────────

/** 三视图物理摆放顺序（左腕/正面/右腕，与现场一致）——按 ReplayCameraId
 *  键定的 Record 索引必须用本数组（模板里裸写字符串数组 index 会被 TS 拦）。 */
const CAM_ORDER: ReplayCameraId[] = ['left', 'front', 'right'];

/** 后端对齐块的新增/可选字段（旧后端无这些键）：只影响展示措辞，不猜数。 */
type AlignmentVideoMeta = ReplayAlignmentReport['video'][string] & {
  time_axis?: string;
  source_max_gap_ms?: number | null;
  playable_max_gap_ms?: number | null;
};

const CAMERAS = [
  { id: 'left', label: '左臂' },
  { id: 'front', label: 'Face' },
  { id: 'right', label: '右臂' },
] as const satisfies ReadonlyArray<{ id: ReplayCameraId; label: string }>;

const RATES = [0.5, 1, 2, 4] as const;
/** 从视图与主时钟的允许偏差（秒），超过即校正。
 *
 *  2026-09 现场「三视角时间帧没对齐」：旧值 0.2s（30fps 下 ≈6 帧）允许两路腕部
 *  视频肉眼可见地差半秒。三路 mp4 由同一份样本表、同一 fps、同一帧数编出
 *  （recordings._make_recording_videos「摆位 = 样本序号」），「同一个 currentTime」
 *  就是「同一帧」——所以容差只需覆盖解码抖动，1.5 帧（0.05s @30fps）足够。 */
const DRIFT_S = 0.05;
const TICK_MS = 200;

// ── 数据态 ───────────────────────────────────────────────────────────────────

const loading = ref(false);
const loadError = ref('');
const timeline = ref<ReplayTimeline | null>(null);

/** 时间对齐自检 → 面板展示行（全部来自后端 alignment 块，前端不猜）。
 *  源时间戳（可能含暂停空窗）与剪窗后的播放坐标分开显示；执行窗口只有
 *  measured 是命令下发时钟直读，estimated 明确标成推算。 */
const alignmentRows = computed(() => {
  const report = timeline.value?.alignment;
  if (!report) return [];
  const rows: { label: string; value: string; ok: boolean }[] = [];
  const videoMeta = Object.values(report.video || {})[0] as AlignmentVideoMeta | undefined;
  const vfr = videoMeta?.placement === 'vfr';
  const sourceGap = videoMeta?.source_max_gap_ms ?? videoMeta?.max_gap_ms;
  const playableGap = videoMeta?.playable_max_gap_ms;
  const gapText = sourceGap != null
    ? tr('；源时间戳最长间隔 {0}ms{1}', { '0': sourceGap, '1': playableGap != null ? tr('，剪窗后播放最长间隔 {0}ms', { '0': playableGap }) : '' })
    : '';
  rows.push({
    label: tr('视频帧时刻'),
    value: timeline.value?.presentation_time_basis === 'simulation'
      ? tr('原生物理步同步 · 仿真时间 1×（{0} 帧）', { '0': videoMeta?.frames ?? '?' })
      : vfr
      ? tr('VFR · 按归档采样/接收时刻定位（{0} 帧{1}）', { '0': videoMeta?.frames ?? '?', '1': gapText })
      : tr('CFR 等距近似（本包实测最大累积漂移 ≈ {0}ms）', { '0': videoMeta?.drift_ms ?? '?' }),
    ok: vfr || (videoMeta?.drift_ms ?? 0) <= 50,
  });
  const t = report.action_timing;
  rows.push({
    label: tr('执行窗口'),
    value: t
      ? tr('实测（命令下发时钟直读）{0} 个 · 推算（非实测）{1} 个 · 失败拍 {2} 个', { '0': t.measured, '1': t.estimated, '2': t.failed })
      : tr('无'),
    ok: !t || t.estimated === 0,
  });
  rows.push({
    label: tr('运动/事件'),
    value: tr('{0} 个运动点 · {1} 条判定/运动事件 · {2} 条执行 RPC', { '0': report.motion_points, '1': report.vla_events, '2': report.rpc_events }),
    ok: true,
  });
  const delay = report.camera_link_delay;
  rows.push({
    label: tr('帧↔样本'),
    value: delay
      ? tr('帧时刻→样本时刻差 中位 {0}ms（最大 {1}ms；两个物理事件之差，非误差）', { '0': Math.round(delay.median_ms), '1': Math.round(delay.max_ms) })
      : tr('无帧时刻数据'),
    ok: true,
  });
  return rows;
});
const alignmentSummary = computed(() => {
  const report = timeline.value?.alignment;
  if (!report) return '';
  const videoMeta = Object.values(report.video || {})[0];
  const vfr = videoMeta?.placement === 'vfr';
  const measured = report.action_timing?.measured ?? 0;
  const estimated = report.action_timing?.estimated ?? 0;
  if (timeline.value?.presentation_time_basis === 'simulation') {
    const native = timeline.value.native_exposure;
    return tr('原生物理步同步 · 仿真时间 1×{0}', { '0': native && 'missing_samples_30fps' in native ? tr(' · 缺帧 {0}', { '0': native.missing_samples_30fps }) : '' });
  }
  if (vfr && estimated === 0) return tr('视频按归档采样/接收时刻定位 · 执行窗口实测 {0} 个（不代表硬件同步）', { '0': measured });
  if (vfr) return tr('视频按归档采样/接收时刻定位；执行窗口实测 {0} 个 · 推算 {1} 个（非实测）', { '0': measured, '1': estimated });
  return tr('视频为等距近似（最大漂移 {0}ms）；执行窗口实测 {1} 个 · 推算 {2} 个', { '0': videoMeta?.drift_ms ?? '?', '1': measured, '2': estimated });
});
/** 统一系统事件流（时间轴「系统事件」轨）：读不到就按空轨渲染，不影响回放。 */
const systemEvents = ref<ReplaySystemEvent[]>([]);
/** 时间对齐自检面板是否展开（默认收起：核对时才看）。 */
const alignOpen = ref(false);
const manifest = ref<RecordingManifest | null>(null);
/** manifest 请求失败 = 该任务没有录制包（时间轴仍可日志级回放）。 */
const manifestMissing = ref(false);

// ── 数据包上传（自研标准 bag 通道）：队列状态 + 上传进度 + 一键上传 ──────────
// 厂商上传通道已下线（2026-09-16：厂商 UploadRecordBags 只认它自己录的 bag，
// 我们导出的标准 tar 点名上传直接 failed_bags——留着只会让人点错）。本条走
// 持久化队列：入队幂等、失败指数退避、断点续传；上传中的项由 oss 分片回调
// 回写 progress_bytes，这里轮询 /upload_queue 画进度%。
const uploadItem = ref<UploadQueueItem | null>(null);
const uploadBusy = ref(false);
const uploadMsg = ref('');
const uploadMsgErr = ref(false);
// 全局上传队列暂停位（随 uploadItem 同一次轮询带出）：控制「暂停/恢复队列」
// 按钮与本任务按钮态（2026-09-18）。
const queuePaused = ref(false);
let uploadTimer: number | null = null;

/** manifest 有标准 bag 回执，或队列里已有本任务条目（含已传过）即显示。 */
const standardBagName = computed(() =>
  manifest.value?.standard_bag?.bag_name || `cerebellum_${props.taskId}`);
const showUploadBar = computed(() =>
  !!(manifest.value?.standard_bag || manifest.value?.bag_export || uploadItem.value));

function uploadPct(item: UploadQueueItem | null): number {
  if (!item?.size_bytes) return 0;
  return Math.min(100, Math.round(((item.progress_bytes || 0) / item.size_bytes) * 100));
}

function fmtMB(bytes?: number | null): string {
  if (!bytes) return '';
  return `${(bytes / 1048576).toFixed(0)}MB`;
}

/** 上传速率（用户 2026-09-16 要）：两次轮询的 progress 差分，EMA 平滑抖动；
 * 只在上传中显示。 */
const uploadRate = ref('');
let _rateSample: { key: string; bytes: number; at: number } | null = null;
let _rateStallSince: number | null = null;
// 服务端进度按 8MB 分片粒度回调：轮询窗内零增量是常态（分片在传），不是
// 停传——任何一轮 db==0 就清零会让速率在「实值 ↔ 0.00」之间不停闪。零增
// 量窗保留上次速率；持续 RATE_STALL_MS 无字节推进（真停滞）才归零。
const RATE_STALL_MS = 45000;

function trackRate(item: UploadQueueItem | null): void {
  if (!item || item.state !== 'uploading') {
    _rateSample = null;
    _rateStallSince = null;
    uploadRate.value = '';
    return;
  }
  const now = performance.now();
  const key = item.id || item.task_id || '';
  const pb = item.progress_bytes ?? 0;
  if (_rateSample && _rateSample.key === key) {
    const dt = (now - _rateSample.at) / 1000;
    const db = pb - _rateSample.bytes;
    if (dt > 0.3 && db > 0) {
      const mbps = db / 1048576 / dt;
      const prev = parseFloat(uploadRate.value);
      const smooth = Number.isFinite(prev) && prev > 0
        ? prev * 0.6 + mbps * 0.4 : mbps;
      uploadRate.value = smooth >= 1 ? smooth.toFixed(1) : smooth.toFixed(2);
      _rateStallSince = null;
    } else if (dt > 0.3 && db === 0) {
      // 零增量窗：保持上次速率；持续无进展超过阈值才显示 0.00（停滞）。
      if (_rateStallSince === null) _rateStallSince = now;
      else if (now - _rateStallSince >= RATE_STALL_MS) uploadRate.value = '0.00';
    }
    // db < 0 = 重排/重传字节回退：沿用上次值，等下一轮样本。
  } else if (!pb) {
    // 刚开传尚无进度：清掉上一条的残留速率，避免新台继承旧值。
    uploadRate.value = '';
    _rateStallSince = null;
  }
  _rateSample = { key, bytes: pb, at: now };
}

/** done 后的可拷贝对象地址：优先 uploader 落的 https URL，兜底 oss:// 路径。 */
const uploadRemoteUrl = computed(() => {
  const it = uploadItem.value;
  if (!it || it.state !== 'done') return '';
  return it.remote_url || it.remote || '';
});

async function copyRemoteUrl(): Promise<void> {
  const url = uploadRemoteUrl.value;
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    uploadMsg.value = tr('云端地址已复制');
    uploadMsgErr.value = false;
  } catch {
    uploadMsg.value = tr('复制失败，手动复制：{0}', { '0': url });
    uploadMsgErr.value = true;
  }
}

/** 包大小展示（用户 2026-09-16 要）：队列条目优先，未入队用 manifest 回执。 */
const uploadSizeLabel = computed(() =>
  fmtMB(uploadItem.value?.size_bytes ?? manifest.value?.standard_bag?.size_bytes));

/** 进度条 hover：远端地址 / 错误明细。 */
const uploadStateTitle = computed(() => {
  const it = uploadItem.value;
  if (!it) return '';
  if (it.state === 'done') return tr('✓ 已上传 → {0}', { '0': it.remote || tr('云端') });
  if (it.state === 'failed') return tr('上传失败：{0}', { '0': it.last_error || tr('未知错误') });
  const size = it.size_bytes ? `${(it.size_bytes / 1048576).toFixed(0)}MB` : '';
  return `${it.state === 'uploading' ? tr('上传中') : tr('排队中')} ${size}`;
});

async function refreshUploadState(): Promise<void> {
  try {
    const q = await props.client.uploadQueueStatus();
    uploadItem.value = q.items.find((it) => it.task_id === props.taskId) || null;
    queuePaused.value = !!q.paused;  // 队列暂停位随同一次轮询带出（取消/暂停按钮的态）。
    trackRate(uploadItem.value);
  } catch {
    uploadItem.value = null; // 队列不可达：不打扰回看，条目按未上传显示
  }
  scheduleUploadPoll();
}

function scheduleUploadPoll(): void {
  if (uploadTimer != null) window.clearTimeout(uploadTimer);
  const active = uploadItem.value?.state === 'uploading' || uploadItem.value?.state === 'pending';
  uploadTimer = window.setTimeout(refreshUploadState, active ? 1200 : 10000);
}

async function uploadStandardBag(): Promise<void> {
  uploadBusy.value = true;
  uploadMsg.value = '';
  try {
    // force=true：done 项清零重走（「重新上传」）；pending/uploading 幂等。
    await props.client.standardBagEnqueue(props.taskId, true);
    await props.client.uploadQueueDrain();
    uploadMsgErr.value = false;
    uploadMsg.value = tr('已入队上传（失败自动重试；状态与进度见本条）');
    void refreshUploadState();
  } catch (err) {
    uploadMsgErr.value = true;
    uploadMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    uploadBusy.value = false;
  }
}

// ── 本任务上传的控制按钮（用户 2026-09-18 定调：回看页操作逻辑只针对
//    当前这个任务，不做队列级开关）：
//    在传中 → 暂停（分片边界停、账本保留）+ 取消（彻底从队列删除）两个按钮；
//    排队未传 → 取消上传（直接删——还没传，没有可暂停的东西）；
//    已暂停（held）→ 继续上传（解扣 + 催传，带账本续传）；
//    失败 → 重试/继续上传。

/** 本任务主按钮的态（暂停/继续）。无条目 = null（一键上传按钮自管）。 */
const uploadControlItem = computed<{ label: string; cls: string; disabled: boolean; title: string } | null>(() => {
  const it = uploadItem.value;
  if (!it) return null;
  if (it.state === 'uploading') {
    return { label: tr('暂停'), cls: 'orange', disabled: false,
             title: tr('暂停本任务上传：到分片边界停下，已传分片保留（继续上传只补缺片）') };
  }
  if (it.held) {
    return { label: tr('继续上传'), cls: 'orange', disabled: false,
             title: tr('继续上传：解扣重新排队，带账本只补缺失分片') };
  }
  if (it.state === 'pending') {
    if (queuePaused.value) return { label: tr('已暂停'), cls: 'gray', disabled: true, title: tr('队列整体暂停中（任务历史页可恢复）') };
    return null;  // 排队未传：主按钮让位给「取消上传」（有专用按钮）。
  }
  if (it.state === 'failed') {
    return it.resume?.upload_id
      ? { label: tr('继续上传'), cls: 'orange', disabled: false, title: tr('续传（带账本）：{0}', { '0': it.last_error.slice(0, 100) }) }
      : { label: tr('重试'), cls: 'blue', disabled: false, title: tr('重试（清零退避）：{0}', { '0': it.last_error.slice(0, 100) }) };
  }
  return null;
});

/** 取消按钮（彻底从队列删除，用户 2026-09-18 要的「取消上传任务」）：
 *  在传/排队/已暂停/失败时都给（done 不给——重传走一键上传）。 */
const uploadDiscardItem = computed<{ label: string; disabled: boolean; title: string } | null>(() => {
  const it = uploadItem.value;
  if (!it || it.state === 'done') return null;
  if (it.state === 'uploading') {
    return { label: tr('取消上传'), disabled: false,
             title: tr('取消上传任务：在传到分片边界停下后从队列移除（进度与账本一并清除；想再传点一键上传重来）') };
  }
  return { label: tr('取消上传'), disabled: false,
           title: tr('取消上传任务：从队列移除，不再上传（想再传点一键上传重来）') };
});

async function uploadControlItemAction(): Promise<void> {
  const it = uploadItem.value;
  if (!it) return;
  if (it.state === 'uploading' || (it.state === 'pending' && !it.held)) {
    // 在传 = 暂停本任务（分片边界停、账本留）。
    try {
      const r = await props.client.uploadQueueHold(props.taskId);
      uploadMsgErr.value = !r?.ok;
      uploadMsg.value = r?.detail || tr('已请求暂停本任务上传');
    } catch (err) {
      uploadMsgErr.value = true;
      uploadMsg.value = tr('暂停失败：{0}', { '0': err instanceof Error ? err.message : String(err) });
    }
  } else {
    // held（已暂停）或 failed：继续上传（enqueue 解扣 + 催传，带账本）。
    try {
      await props.client.standardBagEnqueue(props.taskId, false);
      await props.client.uploadQueueDrain();
      uploadMsgErr.value = false;
      uploadMsg.value = tr('已继续上传（带账本只补缺片）');
    } catch (err) {
      uploadMsgErr.value = true;
      uploadMsg.value = tr('继续上传失败：{0}', { '0': err instanceof Error ? err.message : String(err) });
    }
  }
  void refreshUploadState();
}

/** 彻底取消本任务的上传（从队列删除，连同进度/账本）。 */
async function uploadDiscardAction(): Promise<void> {
  if (!window.confirm(tr('确定取消这个任务的上传吗？\n（进度与续传账本会一并清除；想再传可随时点「一键上传」重来）'))) return;
  try {
    const r = await props.client.uploadQueueDiscard(props.taskId);
    uploadMsgErr.value = !r?.ok;
    uploadMsg.value = r?.detail || tr('已取消上传');
  } catch (err) {
    uploadMsgErr.value = true;
    uploadMsg.value = tr('取消失败：{0}', { '0': err instanceof Error ? err.message : String(err) });
  }
  void refreshUploadState();
}

// ── 有效动作模式（F9）：隐藏回退/回放调整段，连贯动作压缩时间轴 ──────────────

const effectiveMode = ref(false);
/** 展示用基础时间线：先把人工接管的**交接阶段**拆成独立的「人工处理」段（F13，
 *  见 splitTakeoverHandoff）——时间轴、隐藏区间、详情树都读这一份，wire 原件不动。 */
const baseTimeline = computed(() =>
  timeline.value ? splitTakeoverHandoff(timeline.value) : null);
/** 录制时已被物理剪掉的窗口默认直接折叠。它们没有 MP4 内容，回看不应
 * 先展示一段空白再依赖用户手动点击「连贯动作」；按钮仍可切回审计坐标。 */
const hasRecordedVideoCuts = computed(() =>
  (baseTimeline.value?.video_skip?.ranges?.length ?? 0) > 0);
watch(hasRecordedVideoCuts, (hasCuts, hadCuts) => {
  if (hasCuts) effectiveMode.value = true;
  else if (hadCuts) effectiveMode.value = false;
}, { immediate: true });
/** 可隐藏区间（原始视图）：回放调整段 + 人工处理（交接）段 + 已执行·已否定块 +
 *  无动作空闲；空 = 无内容可隐藏。 */
const hiddens = computed(() => hiddenRanges(baseTimeline.value));
/** 压缩坐标掩码（有效模式下使用；锚点/基线同 started_at，双向可逆）。 */
const mask = computed(() => {
  const t = baseTimeline.value;
  return t && t.started_at_unix_ms != null
    ? buildTimelineMask(
        hiddens.value,
        t.started_at_unix_ms,
        t.ended_at_unix_ms
          ?? t.started_at_unix_ms + (t.duration_s ?? 0) * 1000)
    : null;
});
/** 剪切标记（压缩坐标）：被剪掉的段在轴上留一条像素宽的标记 + 跳过秒数，
 *  而不是凭空消失——操作员一眼能看出「这里剪掉了一段」。 */
const cutBands = computed(() => {
  const m = mask.value;
  if (!effectiveMode.value || !m || !m.ranges.length) return [];
  return m.ranges.map((r) => ({
    at_ms: m.toCompactMs(r.start_ms),
    skipped_ms: r.end_ms - r.start_ms,
  }));
});
/** 连贯动作跳过：有效模式 + 确实有可剪的段（没有就走单槽老路径）。 */
const skipMode = computed(() => effectiveMode.value && !!(mask.value && mask.value.ranges.length));
/** 剪掉的段数与总时长（按钮 tooltip / 徽标）。 */
const cutStats = computed(() => ({
  count: mask.value?.ranges.length ?? 0,
  totalMs: mask.value?.cutTotalMs ?? 0,
}));

/** 给时间轴的「录制时剪掉」斜纹带：只给审计模式（墙钟坐标）。连贯动作的
 *  压缩坐标里这些段本就零宽，画了也是叠在连贯剪切标记上——两套语义要分得
 *  清：琥珀 = 播放时剪过去，青绿斜纹 = 录制时就没录。kinds 已本地化。 */
const skipCutBands = computed(() => {
  if (effectiveMode.value) return [];
  const skip = baseTimeline.value?.video_skip;
  if (!skip || !skip.ranges?.length) return [];
  return skip.ranges.map((r) => ({
    start_ms: r.start_ms,
    end_ms: r.end_ms,
    kinds: r.kinds.map((k) => REPLAY_VIDEO_SKIP_KIND_LABELS[k] ?? k),
  }));
});
/** 帧样本轨的物理视频剪集窗口。有效模式下坐标已被连贯动作掩码压缩，
 * 因此同步把区间映射到当前显示坐标；数据样本本身仍完整保留在 timeline
 * 和 sample.json/bag 中，只是不再显示成可点击的视频帧。 */
const frameVideoSkipRanges = computed(() => {
  const ranges = baseTimeline.value?.video_skip?.ranges ?? [];
  if (!effectiveMode.value || !mask.value) return ranges;
  return ranges
    .map((r) => ({
      start_ms: mask.value!.toCompactMs(r.start_ms),
      end_ms: mask.value!.toCompactMs(r.end_ms),
    }))
    .filter((r) => r.end_ms > r.start_ms);
});

/** 显示用时间轴：有效模式 = 隐藏段抽掉的压缩整表；审计模式 = 原始全量。 */
const viewTimeline = computed(() =>
  effectiveMode.value && hiddens.value.length && baseTimeline.value
    ? compactReplayTimeline(baseTimeline.value)
    : baseTimeline.value);

const startMs = computed(() => viewTimeline.value?.started_at_unix_ms ?? null);
const durationS = computed(() => (viewTimeline.value ? timelineDurationS(viewTimeline.value) : 0));
const anchorMs = computed(() => (baseTimeline.value ? videoAnchorMs(baseTimeline.value) : 0));
/** 录制空窗口剪集的换算锚（record_skip）：这段墙钟**已经不在录出来的视频里**——
 *  所有「墙钟 → 视频秒」走 compressMs、「视频秒 → 墙钟」走 expandMs；无剪集时
 *  两个换算都退化成恒等（锚点线性），老行为逐字保留。 */
const videoSkip = computed(() =>
  buildVideoSkipAnchor(baseTimeline.value?.video_skip?.ranges, anchorMs.value));
/** SkipPump 用的预滚掩码：显示 mask 减去录制时已剪掉的段——那些段在视频里
 *  物理零宽，播放头自己会跨过去，让 skip pump 对切点做换槽/预滚纯属白绕
 *  （零宽目标 currentTime 不变 → 换槽空转、徽标误闪）。 */
const pumpMask = computed(() => {
  const t = baseTimeline.value;
  if (!t || t.started_at_unix_ms == null) return null;
  return buildTimelineMask(
    subtractRanges(hiddens.value, videoSkip.value.ranges),
    t.started_at_unix_ms,
    t.ended_at_unix_ms ?? t.started_at_unix_ms + (t.duration_s ?? 0) * 1000);
});
const usable = computed(() => usableTimeline());
function usableTimeline(): boolean {
  return !!viewTimeline.value && startMs.value != null && durationS.value > 0;
}
const relSec = (atMs: number): number => msToRelSec(atMs, startMs.value ?? 0, durationS.value);

// ── 播放态（唯一时钟 = playSec，任务相对秒） ──────────────────────────────────

const playing = ref(false);
const rate = ref(1);
const playSec = ref(0);
const selection = ref<TimelineSelection | null>(null);

const INSTRUCTION_CHANGE_EVENT_LABELS: Record<string, string> = {
  requested: '请求受理',
  applied: '设备 ACK 已装载',
  superseded: '旧候选物理提交（竞态）',
  cancelled: '取消（回退到已生效指令）',
  degraded: '降级/拒绝',
  deferred: '推理中收到新请求',
  observed: '变更观测',
  execution_goal: '执行目标切换',
  step_advance: 'Watcher 换步',
  correction_start: '纠偏开始',
  correction_apply: '纠偏指令提交',
  correction_done: '纠偏完成返回',
  plan_updated: 'Plan 审计写入',
};

function instructionChangeTime(ms: number | null, source: string | null): string {
  if (ms == null) return tr('未知（{0}）', { '0': instructionChangeTimeSourceLabel(source) });
  return `@${relSec(ms).toFixed(3)}s · ${fmtWallMs(ms)}.${String(Math.trunc(ms % 1000)).padStart(3, '0')} · ${instructionChangeTimeSourceLabel(source)}`;
}

function instructionIdentityLabel(identity: ReplayInstructionIdentity | null): string {
  if (!identity) return '—';
  const parts = [
    identity.instruction,
    identity.mode ? `mode=${identity.mode}` : null,
    identity.step_id != null ? `step=${identity.step_id}` : null,
    identity.goal_id ? `goal=${identity.goal_id}` : null,
    identity.correction_episode != null ? `episode=${identity.correction_episode}` : null,
    identity.revision != null ? `rev=${identity.revision}` : null,
  ].filter((part): part is string => !!part);
  return parts.join(' · ') || '—';
}

function instructionChangeEventLabel(type: string): string {
  return tr(INSTRUCTION_CHANGE_EVENT_LABELS[type] ?? type);
}

function instructionChangeEventDetail(event: ReplayInstructionChange['events'][number]): string {
  if (event.type === 'superseded') {
    return tr('旧候选 {0} 仍物理提交；待切 {1}', { '0': instructionIdentityLabel(event.committed), '1': instructionIdentityLabel(event.desired) });
  }
  if (event.type === 'cancelled') {
    return tr('取消 {0}，保持 {1}', { '0': instructionIdentityLabel(event.old), '1': instructionIdentityLabel(event.new) });
  }
  if (event.error) return event.error;
  if (event.reason) return event.reason;
  return '';
}

/** 已判死亡的视频路（@error：mp4 404/解码失败；play() 被拒）。
 *  主路（front）死亡 → masterVideo() 返回 null，tick 自动降级虚拟时钟——
 *  否则时钟读恒 0 的 currentTime，界面「播放中」但进度不走、黑屏无提示。 */
const deadCams = ref(new Set<string>());

let tickTimer: number | null = null;
let lastTickAt = 0;
/** 一段播完只自动前进一次（front ended 事件 + tick 轮询都会触发）。 */
let advancedThisSegment = false;

/** 连贯动作「直接跳过」的预缓冲引擎（A/B 双槽乒乓，状态机见 replaySkip.ts）。 */
const slotEls: Record<string, { a: HTMLVideoElement | null; b: HTMLVideoElement | null }> = {};
/** 每路当前在播槽位（换槽回调更新 → 模板据此切两个 <video> 的可见性）。 */
const activeSlot = ref<Record<string, SkipSlot>>({ left: 'a', front: 'a', right: 'a' });
const skipPump = new SkipPump({
  seek: (media, sec) => {
    try {
      (media as HTMLVideoElement).currentTime = sec;
    } catch {
      /* 元数据未就绪：loadedmetadata 之后由 tick 重新预滚 */
    }
  },
  play: (media) => {
    const p = (media as HTMLVideoElement).play();
    if (p && typeof (p as Promise<void>).catch === 'function') (p as Promise<void>).catch(() => {});
  },
  pause: (media) => {
    try {
      (media as HTMLVideoElement).pause();
    } catch {
      /* 元素已卸载 */
    }
  },
  onSwap: (cam, slot) => {
    activeSlot.value = { ...activeSlot.value, [cam]: slot };
    // 换槽 = 在播元素换人：主路的帧回调整条链跟着换到新元素上。
    if (cam === 'front') armFrameWatch();
  },
});

function setSlot(el: unknown, cam: string, slot: SkipSlot): void {
  const slots = slotEls[cam] ?? { a: null, b: null };
  slotEls[cam] = slots;
  if (el instanceof HTMLVideoElement) {
    slots[slot] = el;
    skipPump.setMedia(cam, slot, el);
    // 暂停中（尤其 seek 后）只有 progress 事件在走：阴影要跟着下载长。
    el.addEventListener('progress', updateBuffered);
  } else {
    slots[slot] = null;
    skipPump.setMedia(cam, slot, null);
  }
}

/** 当前在播元素（审计模式恒为 a 槽；连贯模式 = 乒乓换到的那一槽）。 */
function activeVideo(cam: string): HTMLVideoElement | null {
  const slot = skipMode.value ? (activeSlot.value[cam] ?? 'a') : 'a';
  return slotEls[cam]?.[slot] ?? null;
}

/** 标记某路视频死亡：模板随即卸下 <video> 换占位提示；主路被标即降级虚拟时钟。 */
function markCamDead(cam: string): void {
  deadCams.value.add(cam);
}

function masterVideo(): HTMLVideoElement | null {
  // 主路死亡（404/解码失败/autoplay 被拒）→ 返回 null：tick 走虚拟时钟分支。
  if (deadCams.value.has('front')) return null;
  return activeVideo('front');
}

/** 遍历三路**在播**元素：播放/暂停/seek/drift 校正只碰在播槽位。 */
function eachVideo(fn: (video: HTMLVideoElement, cam: string) => void): void {
  for (const cam of Object.keys(slotEls)) {
    const v = activeVideo(cam);
    if (v) fn(v, cam);
  }
}

/** 遍历**全部槽位**元素：倍速/暂停这类没有位置语义的操作两槽一起写。 */
function eachSlotVideo(fn: (video: HTMLVideoElement) => void): void {
  for (const slots of Object.values(slotEls)) {
    for (const v of [slots.a, slots.b]) if (v) fn(v);
  }
}

function clampSec(sec: number): number {
  const s = Number.isFinite(sec) ? sec : 0;
  return Math.min(Math.max(s, 0), durationS.value);
}

/** 有效动作模式切换：playSec 的坐标系随模式变换（审计=原始墙钟相对秒，
 *  有效=压缩坐标秒），切换瞬间把当前位置换算到新坐标系重贴三路视频。 */
function toggleEffectiveMode(): void {
  const start = startMs.value ?? 0;
  if (mask.value && hiddens.value.length) {
    if (!effectiveMode.value) {
      // 审计坐标 → 压缩坐标。
      const wallMs = start + playSec.value * 1000;
      playSec.value = clampSecMode(
        (mask.value.toCompactMs(wallMs) - start) / 1000,
        mask.value.compactTotalMs / 1000);
    } else {
      // 压缩坐标 → 审计坐标。
      const wallMs = mask.value.toWallMs(start + playSec.value * 1000);
      playSec.value = (wallMs - start) / 1000;
    }
  }
  effectiveMode.value = !effectiveMode.value;
  selection.value = null;
  // 坐标系换了：预滚目标作废，回到 a 槽再按新坐标贴三路（B 槽若在播，unmount
  // 之前先切回来——否则被换下去的那一槽会带着旧位置继续当在播槽位）。
  skipPump.reset();
  for (const cam of Object.keys(slotEls)) skipPump.forceActive(cam, 'a');
  applyVideos(playSec.value);
}

function clampSecMode(sec: number, durS: number): number {
  return Math.min(Math.max(Number.isFinite(sec) ? sec : 0, 0), Math.max(durS, 0));
}

/** 显示坐标（任务相对秒；有效模式 = 压缩坐标）→ 绝对墙钟毫秒。 */
function displayToWallMs(sec: number): number {
  const start = startMs.value ?? 0;
  if (!effectiveMode.value || !mask.value) return start + sec * 1000;
  // toWallMs 的入参是压缩绝对毫秒（基线 = started_at）。
  return mask.value.toWallMs(start + sec * 1000);
}

const simulationCounter = computed(() => timeline.value?.presentation_time_basis === 'simulation'
  ? (displayToWallMs(playSec.value)-(timeline.value.started_at_unix_ms ?? 0))/1000
  : simulationCounterAtReceipt(timeline.value?.recording_clock, displayToWallMs(playSec.value)));

/** 绝对墙钟毫秒 → seek 的显示坐标秒：有效模式先压成压缩坐标（目标帧之前
 *  存在被剪隐藏段时落点不会因切掉时长偏后；段内帧压到其切点——段内在压缩
 *  坐标里不存在），审计模式恒等。帧导航（INITIAL/PREVIOUS/绑定帧）统一入口。 */
function wallMsToDisplaySec(atMs: number): number {
  const compactMs = effectiveMode.value && mask.value
    ? mask.value.toCompactMs(atMs) : atMs;
  return relSec(compactMs);
}

function videoToDisplaySec(sec: number): number {
  return wallMsToDisplaySec(videoSkip.value.expandMs(sec * 1000));
}

/** 把任务相对秒落到三路视频（锚点换算 + 按各自时长收边；有效模式先压回
 *  墙钟坐标再对视频 seek——压缩坐标在 mp4 里不存在）。 */
function applyVideos(sec: number): void {
  if (startMs.value == null) return;
  // 显式重定位（seek/切模式/元数据就绪）：预滚目标作废，下一拍重新滚。
  skipPump.reset();
  skipHolding.value = false;
  // 剪集包：墙钟 → 视频秒必须过 compressMs（被剪段压到切点）。无剪集时
  // 恒等 = 旧 seekSeconds((wall - anchor)/1000, ∞)。
  const target = videoSkip.value.compressMs(displayToWallMs(sec)) / 1000;
  eachVideo((v) => {
    const dur = Number.isFinite(v.duration) && v.duration > 0 ? v.duration : Number.POSITIVE_INFINITY;
    try {
      v.currentTime = Math.min(target, dur);
    } catch {
      /* 元数据未就绪时赋值可能抛错——loadedmetadata 后会重放一次 */
    }
  });
}

function seek(sec: number): void {
  playSec.value = clampSec(sec);
  applyVideos(playSec.value);
}

// ── 时钟 tick：视频模式读 front 主时钟并校正从视图；无录像走虚拟时钟 ──────────

/** 已写进 <video> 的倍速：避免每拍重复赋值（赋值会打断解码管线）。
 *  连贯跳过不改倍速（用户选几倍就几倍），两槽一起写——预滚槽换上来时得是同一个。 */
let appliedRate = 0;

function applyPlaybackRate(value: number): void {
  if (value === appliedRate) return;
  appliedRate = value;
  eachSlotVideo((v) => {
    v.playbackRate = value;
  });
}

// ── 连贯动作跳过：预缓冲徽标 + 跳过提示（状态机在 replaySkip.ts） ─────────────

/** 预滚没就绪、正在等（画面暂停在切点前的最后一帧）。 */
const skipHolding = ref(false);
/** 跳过后短暂亮一下的「已跳过 N」徽标（毫秒，0 = 不显示）。 */
const skippedFlashMs = ref(0);
let skippedFlashTimer: number | null = null;
/** 兜底原地 seek 的次数（网络跟不上预滚时才会发生；显示出来便于排查）。 */
const skipFallbackCount = ref(0);
/** 等待预缓冲时的轮询间隔：比正常 200ms 密，就绪即走。 */
const SKIP_HOLD_POLL_MS = 60;
/** 「已跳过」徽标停留时长。 */
const SKIP_FLASH_MS = 2000;

/** 跳过一段后亮一下徽标（ms = 这一刀剪掉的时长）。 */
function flashSkipped(ms: number): void {
  skippedFlashMs.value = Math.max(0, Math.round(ms));
  if (skippedFlashTimer != null) window.clearTimeout(skippedFlashTimer);
  skippedFlashTimer = window.setTimeout(() => {
    skippedFlashTimer = null;
    skippedFlashMs.value = 0;
  }, SKIP_FLASH_MS);
}

/** 引擎每拍需要的只读视图：隐藏段查询走压缩掩码，墙钟→视频秒走锚点换算。 */
const skipView = computed<SkipMediaView>(() => ({
  rangeAt: (ms) => pumpMask.value?.rangeAt(ms) ?? null,
  nextRangeAfter: (ms) => pumpMask.value?.nextRangeAfter(ms) ?? null,
  toSec: (ms) => videoSkip.value.compressMs(ms) / 1000,
}));

/** 连贯跳过每拍推进（tick 与帧回调共用；幂等，重复调用不会重复换槽）。 */
function pumpCoherent(now: number): { kind: SkipStep['kind'] | null } {
  if (!skipMode.value || !playing.value || progressDragging || frameMode.value) {
    return { kind: null };
  }
  const master = masterVideo();
  if (!master) return { kind: null };
  const wallAbs = videoSkip.value.expandMs(master.currentTime * 1000);
  const step = skipPump.step(skipView.value, wallAbs, now);
  if (step.kind === 'skipped') flashSkipped(step.skippedMs);
  if (step.kind === 'fallback') {
    skipFallbackCount.value += 1;
    flashSkipped(step.skippedMs);
  }
  skipHolding.value = step.kind === 'holding';
  // 安全网：等待预缓冲时被暂停过，之后用户拖了进度条/换了模式——「逻辑上在播、
  // 元素却还停着」会让进度冻死。不在等待态就把主钟重新拉起来（缓冲中时是空操作）。
  // （!master.ended：播完的元素再 play() 会按规范回到片头——那一步归 onSegmentEnded 管。）
  if (step.kind !== 'holding' && master.paused && !master.ended) {
    void master.play().catch(() => {});
  }
  return { kind: step.kind };
}

/** 帧回调（Chrome 系）：切点落在**具体某一帧**上，比定时器准。挂一次只回调一帧，
 *  所以每帧重挂；换槽（在播元素变人）时本链自动作废，由新元素的链接手。
 *
 *  2026-09 现场「三视角时间帧没对齐」：从视图 drift 校正原本只在 200ms 的 tick
 *  里做、容差 0.2s（≈6 帧）——两路腕部视频可以肉眼可见地差半秒。现在校正挂在
 *  **主路每解出一帧**的回调上（30fps 下 33ms 一次），容差收到 DRIFT_S（≈1 帧），
 *  于是「主路演到第几帧，从路就跟到第几帧」。 */
let frameWatchEl: HTMLVideoElement | null = null;
function armFrameWatch(): void {
  if (!skipMode.value || !playing.value) return;
  const el = activeVideo('front');
  if (!el || frameWatchEl === el) return;
  const rvfc = (el as HTMLVideoElement & {
    requestVideoFrameCallback?: (cb: () => void) => number;
  }).requestVideoFrameCallback;
  if (typeof rvfc !== 'function') return;
  frameWatchEl = el;
  rvfc.call(el, () => {
    if (frameWatchEl !== el) return; // 已经换到别的槽位/段落
    if (!skipMode.value || !playing.value) return;
    pumpCoherent(performance.now());
    syncFollowerCams();
    armFrameWatch();
  });
}

/** 从视图（左右腕）跟主路（front）对齐：偏差超过 DRIFT_S 就拉回。
 *
 *  主钟恒是 front 的 currentTime（tick 与帧回调都读它），从路只做跟随——三路
 *  mp4 由同一份样本表、同一 fps、同一帧数编出（recordings._make_recording_videos
 *  的「摆位 = 样本序号」），所以「同一个 currentTime」就是「同一帧」，不需要
 *  任何额外换算。等待预缓冲（holding）时主钟是暂停的，跟着 seek 只会白烧
 *  Range 请求，由调用方决定要不要调。 */
function syncFollowerCams(): void {
  const live = masterVideo();
  if (!live) return;
  for (const cam of ['left', 'right'] as const) {
    const v = activeVideo(cam);
    if (v && Math.abs(v.currentTime - live.currentTime) > DRIFT_S) {
      try {
        v.currentTime = live.currentTime;
      } catch {
        /* 元数据未就绪，下一拍再校正 */
      }
    }
  }
}

function startTick(): void {
  if (tickTimer != null) return;
  lastTickAt = performance.now();
  tickTimer = window.setTimeout(tick, TICK_MS);
}

function stopTick(): void {
  if (tickTimer != null) {
    window.clearTimeout(tickTimer);
    tickTimer = null;
  }
}

/** 自调度下一拍：连贯模式下按「离下一个切点还有多久」提前叫醒——固定 200ms
 *  一拍会跨过切点最多 200ms（多演几帧本该剪掉的画面），提前叫醒后切点误差 ≈ 一帧。
 *  等待预缓冲时反过来用短间隔快轮询（就绪即换槽），不让操作员干等满一拍。 */
function scheduleTick(delayMs: number): void {
  if (!playing.value) return;
  tickTimer = window.setTimeout(tick, Math.max(25, Math.min(TICK_MS, delayMs)));
}

function tick(): void {
  tickTimer = null;
  const now = performance.now();
  updateBuffered();
  const master = masterVideo();
  if (master) {
    // 连贯动作：隐藏段（回退/回放调整/无动作空闲）**直接剪掉**——切点前把下一段
    // 预滚到另一个槽位，切点整拍换槽；预缓冲没就绪就暂停等（画面停在切点前的
    // 最后一帧，绝不原地 seek 硬跳——那正是「跳过就卡」的来源）。见 replaySkip.ts。
    const pump = pumpCoherent(now);
    const live = masterVideo() ?? master; // 换槽后在播元素变了：读数取新的那个
    // 剪集包：视频秒 → 墙钟必须过 expandMs——播放头走过被剪段时墙钟「硬跳」
    // 过空窗（这才是「暂停期间录制时间也暂停」在审计轴上的真实呈现）；
    // 无剪集恒等 = anchor + currentTime*1000。
    const wallAbs = videoSkip.value.expandMs(live.currentTime * 1000);
    // 主时钟 = front 视频的 currentTime（换算回显示坐标秒：有效模式下把
    // 墙钟压进压缩坐标，审计模式恒等——审计坐标下 (wall - started)/1000 与
    // 旧式 currentTime - anchorOffset 在无剪集时逐字相等）。
    playSec.value = videoToDisplaySec(live.currentTime);
    // 从视图 drift 校正：等待预缓冲时主钟是暂停的，跟着 seek 只会白烧 Range 请求。
    // 帧回调链（armFrameWatch）在支持 rVFC 的内核上每帧校正一次，这里只兜底
    // （不支持 rVFC / 帧回调没接上时仍能收敛）。
    if (pump.kind !== 'holding') syncFollowerCams();
    if (live.ended) onSegmentEnded();
    // 视频模式也滚动 lastTickAt：主路中途死亡（@error/play 被拒）降级虚拟
    // 时钟时，dt 才能从上一拍起算——否则从 startTick 起算会一次性跳到片尾。
    lastTickAt = now;
    let delay = TICK_MS;
    if (pump.kind === 'holding') {
      delay = SKIP_HOLD_POLL_MS;
    } else if (skipMode.value && playing.value) {
      // 提前叫醒到切点：error 最多一帧，换槽才接得上。（泵用掩码：录制时
      // 已剪的零宽段提前叫醒了自己也会跨过，不能喂给泵。）
      const next = pumpMask.value?.nextRangeAfter(wallAbs);
      if (next) delay = Math.max(25, ((next.start_ms - wallAbs) / 1000 / Math.max(rate.value, 0.01)) * 1000);
    }
    scheduleTick(delay);
    return;
  }
  // 虚拟时钟：多数历史任务无录像，自调度照样驱动 playhead（日志级回放）。
  const dt = (now - lastTickAt) / 1000;
  lastTickAt = now;
  const next = playSec.value + dt * rate.value;
  if (next >= durationS.value) {
    playSec.value = durationS.value;
    pause();
    onSegmentEnded();
  } else {
    playSec.value = next;
    scheduleTick(TICK_MS);
  }
}

// ── 播放 / 暂停 / 倍速 ───────────────────────────────────────────────────────

async function play(): Promise<void> {
  if (!usable.value || playing.value) return;
  if (playSec.value >= durationS.value) seek(0);
  // 用户显式点播放（含手动拖回去重看）：重置「本段已自动前进」标记——
  // 否则第二次自然播完时 onSegmentEnded 直接早退，不 pause、tick 空转。
  advancedThisSegment = false;
  playing.value = true;
  startTick();
  appliedRate = 0; // 强制写一遍：与 <video> 实际值同步（幂等写入靠 appliedRate 判等）
  applyPlaybackRate(rate.value);
  eachVideo((v, cam) => {
    // autoplay 被拒不再吞掉：标死该路（组回放自动接续最易命中），主路被拒
    // 即降级虚拟时钟——时间轴照走，绝不出现「播放中但进度冻死」。
    v.play().catch(() => markCamDead(cam));
  });
  // 起播就预滚第一刀：可见段常只有 2 秒级，等播起来再滚就来不及了。
  skipPump.reset();
  void pumpCoherent(performance.now());
  armFrameWatch();
}

function pause(): void {
  playing.value = false;
  stopTick();
  skipHolding.value = false;
  // 两槽都停：预滚槽虽处于暂停态，多停一次无害；在播槽必须停。
  eachSlotVideo((v) => v.pause());
}

function togglePlay(): void {
  if (playing.value) pause();
  else void play();
}

function onRateChange(ev: Event): void {
  const value = Number((ev.target as HTMLSelectElement).value);
  if (!Number.isFinite(value) || value <= 0) return;
  rate.value = value;
  // 连贯跳过不改倍速（没有快进档），用户选几倍就几倍（两槽一起写）。
  applyPlaybackRate(value);
}

// ── 控制条进度条（与时间轴刻度尺同一套像素比例反解） ──────────────────────────

const progressEl = ref<HTMLElement | null>(null);
let progressDragging = false;
const progressPct = computed(() => (durationS.value > 0 ? (playSec.value / durationS.value) * 100 : 0));

/** 预缓冲阴影（进度条上 fill 后面的浅蓝段）：远程打开页面时 mp4 走网络
 *  Range 加载，一眼看出「已经预取到哪儿了」；本地 127.0.0.1 几乎瞬间铺满。
 *  取主路（front，从路 fallback）在播元素 buffered 中盖住 currentTime 的
 *  那一段的末端，用与 tick 相同的一套坐标换算（锚点偏移 + 连贯压缩）折回
 *  显示坐标百分比；不盖住当前位置说明刚 seek、这一段还没开始下。 */
const bufferedPct = ref(0);

function updateBuffered(): void {
  if (!usableTimeline()) { bufferedPct.value = 0; return; }
  const v = masterVideo() ?? activeVideo('left') ?? activeVideo('right');
  if (!v || v.buffered.length === 0) { bufferedPct.value = 0; return; }
  const t = v.currentTime;
  let end = -1;
  for (let i = 0; i < v.buffered.length; i++) {
    // 0.5s 容差：刚 seek 完 currentTime 常贴着 range 起点（甚至略前）。
    if (t >= v.buffered.start(i) - 0.5) end = Math.max(end, v.buffered.end(i));
  }
  if (end < 0 || end <= t) { bufferedPct.value = 0; return; }
  // 剪集包同一套坐标：视频秒 → 墙钟过 expandMs（无剪集恒等 = 旧式
  // anchor + end*1000）；审计分支 (wall - started)/1000 与旧式
  // end - anchorOffset 在无剪集时逐字相等。
  const wallAbs = videoSkip.value.expandMs(end * 1000);
  const sec = effectiveMode.value && mask.value
    ? (mask.value.toCompactMs(wallAbs) - (startMs.value ?? 0)) / 1000
    : (wallAbs - (startMs.value ?? anchorMs.value)) / 1000;
  bufferedPct.value = Math.min(100, Math.max(0, (clampSec(sec) / durationS.value) * 100));
}

function seekProgress(clientX: number): void {
  const el = progressEl.value;
  if (!el) return;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return;
  const fraction = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  seek(fraction * durationS.value);
}

function onProgressDown(ev: PointerEvent): void {
  if (ev.button !== 0) return;
  progressDragging = true;
  (ev.currentTarget as HTMLElement).setPointerCapture(ev.pointerId);
  seekProgress(ev.clientX);
}

function onProgressMove(ev: PointerEvent): void {
  if (progressDragging) seekProgress(ev.clientX);
}

function onProgressUp(ev: PointerEvent): void {
  progressDragging = false;
  try {
    (ev.currentTarget as HTMLElement).releasePointerCapture(ev.pointerId);
  } catch {
    /* pointer 已释放 */
  }
}

// ── 组接续回放（任务历史 playlist 迁入） ─────────────────────────────────────

const playIndex = computed(() => {
  if (!props.playlist) return -1;
  return props.playlist.ids.indexOf(props.taskId);
});
const playlistLast = computed(() =>
  props.playlist ? playIndex.value >= props.playlist.ids.length - 1 : true);

function switchSegment(taskId: string): void {
  if (!taskId || taskId === props.taskId) return;
  emit('segment-change', taskId);
}

function playStep(delta: number): void {
  if (!props.playlist) return;
  const i = playIndex.value;
  if (i < 0) return;
  const nextId = props.playlist.ids[i + delta];
  if (nextId) switchSegment(nextId);
}

// ── 视频抽帧（像素单源）────────────────────────────────────────────────────────
// 包内不再重复存样本 JPEG：所有「某一帧的画面」都从 mp4 按需解码。帧号 ↔ 时刻
// 是编码侧构造恒等（帧 i = t0 + i×1000/fps ms），定位就是纯算术；服务端支持
// 206 Range，seek 只拉所需字节段（moov 尾置的存量包：先取文件尾 moov 一次，
// 之后按目标位置取片）。隐藏 <video> 三路常驻解码器（与主三视图播放互不相
// 干），seek→seeked→canvas；解码失败/缺失返回 null 由渲染层优雅隐藏。
// 无视频锚点的老包回退包内 JPEG（F6 老路径兜底）。

/** 帧号 → 取帧时刻（面内中心）。帧 i 的画面区间是 [i/fps, (i+1)/fps)：恰好
 *  seek 到下界 i/fps 时,浏览器落在 i 还是 i−1 取决于浮点/四舍五入细节
 *  (表现为「差一帧」),取 (i+0.5)/fps 消除歧义。 */
function frameCenterSec(frameNo: number, fps: number): number {
  return (frameNo + 0.5) / fps;
}

const extractEls: Partial<Record<ReplayCameraId, HTMLVideoElement>> = {};
const extractQueue: Record<ReplayCameraId, Promise<unknown>> = {
  front: Promise.resolve(), left: Promise.resolve(), right: Promise.resolve(),
};
let extractCanvas: HTMLCanvasElement | null = null;
const EXTRACT_TIMEOUT_MS = 2500;

function setExtractEl(el: unknown, cam: ReplayCameraId): void {
  extractEls[cam] = el instanceof HTMLVideoElement ? el : undefined;
}

/** 该路有视频锚点 → 隐藏解码器 src；无则 null（不挂元素）。 */
function extractorSrc(cam: ReplayCameraId): string | undefined {
  return timeline.value?.videos?.[cam]
    ? props.client.recordingVideoUrl(props.taskId, cam)
    : undefined;
}

async function decodeSeek(video: HTMLVideoElement, sec: number): Promise<boolean> {
  if (video.readyState < 1) {
    const ok = await new Promise<boolean>((resolve) => {
      const timer = window.setTimeout(() => resolve(false), EXTRACT_TIMEOUT_MS);
      video.addEventListener('loadedmetadata', () => { window.clearTimeout(timer); resolve(true); }, { once: true });
      video.addEventListener('error', () => { window.clearTimeout(timer); resolve(false); }, { once: true });
    });
    if (!ok) return false;
  }
  const target = Number.isFinite(video.duration) && video.duration > 0
    ? Math.max(0, Math.min(sec, video.duration)) : Math.max(0, sec);
  if (Math.abs(video.currentTime - target) < 1e-4 && video.readyState >= 2) return true;
  return new Promise<boolean>((resolve) => {
    const timer = window.setTimeout(() => resolve(false), EXTRACT_TIMEOUT_MS);
    const done = (v: boolean) => { window.clearTimeout(timer); resolve(v); };
    video.addEventListener('seeked', () => done(true), { once: true });
    video.addEventListener('error', () => done(false), { once: true });
    try {
      video.currentTime = target;
    } catch { done(false); }
  });
}

/** cam × 视频秒 → dataURL（JPEG）。同一相机的抽帧串行（一个解码器一次只能
 *  在一个时刻），队列永不 reject——失败用 null 表达。 */
function extractVideoFrame(cam: ReplayCameraId, sec: number): Promise<string | null> {
  const next = extractQueue[cam].then(async () => {
    const video = extractEls[cam];
    if (!video || !timeline.value?.videos?.[cam]) return null;
    if (!(await decodeSeek(video, sec))) return null;
    try {
      const w = video.videoWidth;
      const h = video.videoHeight;
      if (!w || !h) return null;
      if (!extractCanvas) extractCanvas = document.createElement('canvas');
      extractCanvas.width = w;
      extractCanvas.height = h;
      const ctx = extractCanvas.getContext('2d');
      if (!ctx) return null;
      ctx.drawImage(video, 0, 0, w, h);
      return extractCanvas.toDataURL('image/jpeg', 0.85);
    } catch { return null; }
  });
  extractQueue[cam] = next.catch(() => null);
  return next;
}

/** 帧表时刻 → 该路的抽帧秒数：先按摆位公式落到帧号（去采样抖动），再取帧
 *  中心——与视频内容逐帧对应。
 *
 *  坐标纪律（2026-09 现场指正「位置截取错误」）：帧表来自 viewTimeline，有效
 *  模式下它的 at_ms 是**压缩坐标**，而 mp4 的 video_t0_ms 是**原始墙钟锚**。
 *  旧代码把压缩坐标直喂摆位公式 ⇒ 目标帧之前每有一段被剪，抽出来的画面就早
 *  那么多（一次 2s 的交接段 = 30fps 下早 60 帧），接管越多偏得越狠。这里先
 *  用掩码把压缩坐标反查回墙钟，与 seekVideoFrameSec 同一口径（审计模式两口径
 *  恒等，toWallMs 不会被调用）。 */
function frameExtractSec(cam: ReplayCameraId, atMs: number): number | null {
  const meta = timeline.value?.videos?.[cam];
  const t0 = timeline.value?.video_t0_ms;
  if (!meta || t0 == null || !meta.fps || meta.fps <= 0) return null;
  const wallMs = effectiveMode.value && mask.value
    ? mask.value.toWallMs(atMs)
    : atMs;
  // 剪集包：摆位公式的入参是「视频呈现毫秒」——被剪段在 mp4 里零宽，墙钟
  // 必须过 compressMs 再乘 fps（无剪集恒等 = wallMs - t0）。落段内帧压到
  // 切点帧（与后端 _video_slot 同一规则）。
  const slot = Math.max(0, Math.min(
    Math.round((videoSkip.value.compressMs(wallMs) * meta.fps) / 1000),
    Math.max(0, meta.frames - 1)));
  return frameCenterSec(slot, meta.fps);
}

// ── 帧级回放（F6）：帧表导航 + 视频抽帧 + sample.json 状态面板 ─────────────────
// 有视频锚点的包：画面从 mp4 抽（像素单源）；无锚点的老包退包内 JPEG。
// 播放仍走 mp4，退出帧级即回视频轨道。

const frames = computed<ReplayFrameSample[]>(() => viewTimeline.value?.frame_samples ?? []);
const frameMode = ref(false);
/** 当前帧样本路 404 集合（@error 记路，选中/开关切换时清空重试）。 */
const deadFrameCams = ref(new Set<string>());
const playMs = computed(() => (startMs.value ?? 0) + playSec.value * 1000);
const frameIdx = computed(() => nearestFrameIndex(frames.value, playMs.value));
const currentFrame = computed(() => (frameIdx.value >= 0 ? frames.value[frameIdx.value]! : null));

function frameImgUrl(cam: ReplayCameraId): string {
  const f = currentFrame.value;
  return f ? props.client.recordingFrameUrl(props.taskId, f.name, `camera_${cam}.jpg`) : '';
}

function markFrameImgDead(cam: string): void {
  deadFrameCams.value.add(cam);
}

/** 有视频锚点 → 帧级画面走 mp4 抽帧（像素单源）；无锚点的老包 → 包内 JPEG。 */
const hasVideoAnchor = computed(() =>
  !!(timeline.value?.videos?.front ?? timeline.value?.videos?.left ?? timeline.value?.videos?.right));

/** 帧级视图三路画面（抽帧 dataURL；null = 该路抽帧失败/无锚点，渲染层藏起）。 */
const f6Extracted = ref<Partial<Record<ReplayCameraId, string | null>>>({});
let f6Seq = 0;
watch([currentFrame, frameMode], async ([frame, mode]) => {
  const seq = ++f6Seq;
  f6Extracted.value = {};
  if (!mode || !frame || !hasVideoAnchor.value) return;
  const results = await Promise.all(CAMERAS.map(async (cam) => {
    const sec = frameExtractSec(cam.id, frame.at_ms);
    return [cam.id, sec == null ? null : await extractVideoFrame(cam.id, sec)] as const;
  }));
  if (seq !== f6Seq) return; // 已切到下一帧：丢弃晚到响应
  f6Extracted.value = Object.fromEntries(results);
});

function toggleFrameMode(): void {
  frameMode.value = !frameMode.value;
  // 帧级是暂停审查态，双向都先停：退出时若仍 playing，下一拍 tick（≤200ms）
  // 会把重挂载的 front（currentTime=0、从未 play()）当主钟，playSec 从审查
  // 位置塌回片头且界面显示播放中而画面冻死（MR 前对抗评审确认的竞态）。
  pause();
  if (!frameMode.value) {
    // 回视频模式：<video> 此刻才随 v-else 重挂载，等一拍再把三路对回当前
    // 时刻——@loadedmetadata 的 applyVideos 需 range-fetch 到 moov（存量包
    // 尾置），必输给 200ms tick，不能只靠它。
    void nextTick(() => applyVideos(playSec.value));
  }
}

/** 逐帧步进（←/→ 同款）：落在帧表时刻上，帧级视图的图与状态面板随动。 */
function stepFrames(delta: 1 | -1): void {
  const list = frames.value;
  if (!list.length) return;
  pause();
  const next = stepFrame(list, playMs.value, delta);
  if (next) seek(relSec(next.at_ms));
}

// ── 键盘（F6）：空格 播放/暂停 · ←/→ 逐帧（无帧表退 0.5s 步进）· ↑/↓ 倍速 ────
// 监听挂 window **捕获阶段**并对我们接管的键 stopImmediatePropagation：回看页
// 打开时这组键归回看页独占——CurrentTaskCard 在 window 冒泡阶段还有一个把
// ←/→ 转成 /replay-axis 搓动真实机械臂的监听（在值接管 replay 相位），不拦
// 会出现「按 ← 逐帧、臂同时被搓动」的双消费（preventDefault 拦不住同级另一
// 监听器，捕获窗先于冒泡窗，stopImmediatePropagation 才能拦）。输入框焦点仍
// 放行（isTypingTarget）。

function isTypingTarget(target: EventTarget | null): boolean {
  const el = target instanceof HTMLElement ? target : null;
  if (!el) return false;
  return el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName);
}

// 键盘交互记进系统事件流（best-effort，见 uiEvents.ts）：按住会连发 keydown
// （ev.repeat），只在真正按下那一次上报，回看页的按键不会在时间轴上刷屏。
function reportReplayKey(ev: KeyboardEvent, action: string, extra?: Record<string, unknown>): void {
  if (ev.repeat) return;
  reportUiKey(props.client, {
    key: ev.key,
    code: ev.code,
    action,
    context: 'replay-view',
    data: extra,
  });
}

function onKeydown(ev: KeyboardEvent): void {
  if (isTypingTarget(ev.target)) return;
  if (ev.code === 'Space') {
    ev.preventDefault(); // 不触发聚焦按钮的点击、不滚动页面
    ev.stopImmediatePropagation();
    reportReplayKey(ev, playing.value ? tr('暂停') : tr('播放'));
    togglePlay();
  } else if (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') {
    ev.preventDefault();
    ev.stopImmediatePropagation();
    const delta = ev.key === 'ArrowRight' ? 1 : -1;
    const dir = delta === 1 ? tr('前进') : tr('后退');
    if (frames.value.length) {
      reportReplayKey(ev, tr('逐帧{0}', { '0': dir }), { step: delta });
      stepFrames(delta as 1 | -1);
    } else {
      reportReplayKey(ev, tr('{0} 0.5 秒', { '0': dir }), { step: delta });
      seek(playSec.value + delta * 0.5);
    }
  } else if (ev.key === 'ArrowUp' || ev.key === 'ArrowDown') {
    ev.preventDefault();
    ev.stopImmediatePropagation();
    const i = (RATES as readonly number[]).indexOf(rate.value);
    const next = ev.key === 'ArrowUp' ? Math.min(RATES.length - 1, i + 1) : Math.max(0, i - 1);
    rate.value = RATES[next] ?? 1;
    reportReplayKey(ev, tr('倍速 ×{0}', { '0': rate.value }), { rate: rate.value });
    applyPlaybackRate(rate.value);
  }
}

onMounted(async () => {
  window.addEventListener('keydown', onKeydown, { capture: true });
  // F8 画面轨迹叠加：拉一次平台标定（显示偏好；未配/拉取失败 = 开关禁用）。
  try {
    const payload = await props.client.settings();
    overlayCalib.value = parseTrajectoryOverlay(payload.settings?.trajectory_overlay);
  } catch {
    overlayCalib.value = null; // 老服务器无此键/离线：按未标定处理
  }
});

// ── 画面轨迹叠加（F8）：face 画面上的双臂末端轨迹投影 ─────────────────────────
// 数据 = settings.trajectory_overlay（手眼 4×4 + face 内参，服务端清洗）与
// timeline.motion（F7 全程点列）。ghost 鬼影底纹 = 全程，亮线 = 已走过的，
// 亮点 = 播放头位置——与视频严格同一时间轴。开关偏好存 localStorage。

const overlayCalib = ref<TrajectoryOverlayCalib | null>(null);
const overlayOn = ref(localStorage.getItem('xr-cerebellum-web:traj-overlay') === '1');

function toggleOverlay(): void {
  overlayOn.value = !overlayOn.value;
  localStorage.setItem('xr-cerebellum-web:traj-overlay', overlayOn.value ? '1' : '0');
}

/** 双臂各自的画面投影（鬼影/亮线/播放点）；无点侧 null（模板跳过）。 */
const overlaySeries = computed<{
  left: MotionImageOverlay | null;
  right: MotionImageOverlay | null;
} | null>(() => {
  const c = overlayCalib.value;
  const pts = motionPoints.value;
  if (!c || !pts.length) return null;
  return {
    left: motionImageOverlay(pts, c, 'left', playMs.value),
    right: motionImageOverlay(pts, c, 'right', playMs.value),
  };
});

const overlayDrawable = computed(() =>
  !!(overlaySeries.value && (overlaySeries.value.left || overlaySeries.value.right)));

/** 标定宽高比与所指视频元数据是否一致（容差 2%）：编码侧若等比缩放过画面，
 *  宽高比不变、坐标按比例仍重合；宽高比变了（裁剪/重编码）= 画面不是标定
 *  假定的那张，投影层诚实缺位（v-if 截停）而非错位乱画。 */
function aspectAligned(
  meta: { width?: number; height?: number } | null | undefined,
  calib: TrajectoryOverlayCalib,
): boolean {
  if (!meta?.width || !meta?.height) return true; // 无元数据（老包）：不拦
  const videoAspect = meta.width / meta.height;
  const calibAspect = calib.width / calib.height;
  return Math.abs(videoAspect - calibAspect) / calibAspect <= 0.02;
}

/** 开关 tooltip：未标定指路去设置页；已标定带诚实边界（标定时间/失配提示）。 */
const overlayTip = computed(() => {
  const c = overlayCalib.value;
  if (!c) {
    return tr('未标定——把机械臂末端轨迹投影到画面需要 face 相机的手眼矩阵与内参。')
      + tr('该标定按机型归属（换机即失效），平台设置里的标定入口已于 2026-10-27 ')
      + tr('下线待重做，届时入口会放到该机自己的详情里；本开关暂不可用');
  }
  return tr('按手眼标定投影到画面{0}', { '0': c.calibrated_at ? tr('（标定于 {0}）', { '0': c.calibrated_at }) : '' })
    + tr('{0} —— 相机或机器人基座移动后需重新标定；', { '0': c.note ? ` · ${c.note}` : '' })
    + tr('蓝 = 左臂、红 = 右臂、亮色 = 已走段、暗纹 = 全程鬼影');
});

// ── 帧级状态面板（sample.json）：随当前帧/开关变化重取，乱序丢弃 ──────────────

const frameState = ref<RecordingFrameSample | null>(null);
const frameStateLoading = ref(false);
const frameStateError = ref('');
let frameStateSeq = 0;

watch([currentFrame, frameMode], async ([frame, mode]) => {
  const seq = ++frameStateSeq;
  deadFrameCams.value = new Set<string>();
  frameState.value = null;
  frameStateError.value = '';
  if (!mode || !frame) return;
  frameStateLoading.value = true;
  try {
    const doc = await props.client.recordingFrameSample(props.taskId, frame.name);
    if (seq !== frameStateSeq) return; // 已切到下一帧：丢弃晚到响应
    frameState.value = doc;
  } catch (err) {
    if (seq !== frameStateSeq) return;
    frameStateError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (seq === frameStateSeq) frameStateLoading.value = false;
  }
});

/** 多钟对照（F6 透明度）：同一样本里的墙钟/ROS 钟并列，采集链路延迟一眼可辨。 */
const frameClockRows = computed(() => {
  const frame = currentFrame.value;
  const doc = frameState.value;
  if (!frame) return [];
  const row = (label: string, value: string): { label: string; value: string } => ({ label, value });
  const rows = [row(tr('样本完成墙钟（C3）'), `${fmtWallMs(frame.at_ms)} · @${fmtClock(relSec(frame.at_ms))}`)];
  if (!doc) return rows;
  rows.push(row(tr('observation 墙钟'), fmtWallMs(doc.observation_timestamp_unix_ms)));
  for (const cam of ['front', 'left', 'right'] as const) {
    const img = doc.images[`camera_${cam}`];
    rows.push(row(
      tr('{0} 图 ROS 时间戳（C4）', { '0': cam }),
      img ? `${fmtWallMs(img.timestamp_unix_ms)} · frame ${img.frame_id}` : '—',
    ));
  }
  rows.push(row(tr('state 时刻'), fmtWallMs(doc.state.timestamp_unix_ms)));
  return rows;
});

function fmtVec(v: number[] | null | undefined, digits = 3): string {
  if (!v || !v.length) return '—';
  return v.map((x) => (Number.isFinite(x) ? x.toFixed(digits) : String(x))).join(', ');
}

/** 双臂状态行（底层真实读数：末端位姿/夹爪/关节/力觉，与帧同拍）。 */
const armRows = computed(() => {
  const doc = frameState.value;
  if (!doc) return [];
  return (['left', 'right'] as const).map((side) => {
    const arm = doc.state[side]!;
    return {
      side,
      rows: [
        { label: 'end_pose (x,y,z,qw,qx,qy,qz)', value: fmtVec(arm.end_pose) },
        { label: 'gripper', value: Number.isFinite(arm.gripper) ? arm.gripper.toFixed(3) : '—' },
        { label: `joints_pos ×${arm.joints_pos?.length ?? 0}`, value: fmtVec(arm.joints_pos) },
        { label: `joints_vel ×${arm.joints_vel?.length ?? 0}`, value: fmtVec(arm.joints_vel) },
        { label: 'wrench_local (F,τ)', value: fmtVec(arm.wrench_local) },
      ],
    };
  });
});

/** 一段播完：组回放且还有下一段 → 自动接续；否则停在片尾。 */
function onSegmentEnded(): void {
  if (advancedThisSegment) return;
  advancedThisSegment = true;
  pause();
  if (props.playlist && !playlistLast.value) playStep(1);
}

/** <video> ended 只认主时钟（front）：left/right.mp4 常比 front 短（cv2 逐帧
 *  解码丢帧即会），从视图提前 ended 若当真会提前触发组接续——把还没播完的段
 *  掐掉。从视图 ended 静默即可：tick 的 drift 校正下一拍会把它拉回 master
 *  时刻继续跟拍。 */
function onVideoEnded(ev: Event): void {
  const master = masterVideo();
  if (ev.target !== master || !master) return;
  // ended can arrive before the next 200ms tick; publish the final media
  // position before pausing so the playhead does not stop short of the end.
  playSec.value = videoToDisplaySec(master.currentTime);
  onSegmentEnded();
}

// ── 录制收尾自动刷新（run-212953592991：编码窗口内打开回看看不到视频且无任何
//     提示）。包在 recording/finalizing 且时间线未带视频时轮询 manifest（小包，
//     6KB 级）；终态/视频出现即整段重载（loadSegment 自带 loadSeq 防竞态），
//     守在页面上的操作员不用手动刷新即可等到视频。
//     声明必须先于下方 watch(immediate)——后者同步触发 loadSegment。 ──────────

// 12s → 5s（2026-09-12 回看提速）：编码现在三路并行 + 每路分段，front 常在几秒
// 内落地；manifest 端点只回一个小 JSON，轮询成本可以忽略，而 12s 的间隔本身就会
// 在等待里白加一拍。
const PACKAGE_POLL_MS = 5_000;
let packagePollTimer: number | null = null;
/** 已接上的相机集合（排序逗号串）：轮询只在「这组变了」或「包收口了」时整段重载，
 *  免得收尾窗口里每 5 秒白重载一次时间线。 */
let lastVideoKey = '';

/** 时间线/manifest 里已有视频的相机集合键。 */
function videoKey(): string {
  return [...new Set([
    ...Object.keys(manifest.value?.videos ?? {}),
    ...Object.keys(timeline.value?.videos ?? {}),
  ])].sort().join(',');
}

function clearPackagePoll(): void {
  if (packagePollTimer != null) {
    window.clearTimeout(packagePollTimer);
    packagePollTimer = null;
  }
}

function maybeArmPackagePoll(): void {
  clearPackagePoll();
  const mf = manifest.value;
  if (!mf || !recordingPackagePending(mf.status)) return;
  // 三路齐了才没有等待对象。收尾窗口里可能只有一路先落地（2026-09-12：编码三路
  // 并行 + 每路分段，front 先出片），那时仍要继续轮询剩下两路。
  if (Object.keys(timeline.value?.videos ?? {}).length >= CAM_ORDER.length) return;
  packagePollTimer = window.setTimeout(() => {
    packagePollTimer = null;
    void pollPackageStatus();
  }, PACKAGE_POLL_MS);
}

async function pollPackageStatus(): Promise<void> {
  let mf: RecordingManifest | null = null;
  try {
    mf = await props.client.recordingManifest(props.taskId);
  } catch {
    mf = null; // 网络抖动：视为未收口，下轮再试（不打扰当前画面）。
  }
  if (disposed) return;
  const terminal = !!mf && !recordingPackagePending(mf.status);
  const ready = Object.keys(mf?.videos ?? {}).sort().join(',');
  if (terminal || ready !== lastVideoKey) {
    // 终态（ready/error）或「先落地的路又多了几路」：整段重载接上视频/错误文案。
    // 用集合变化判据而不是「非空」：收尾窗口里第一路出片就重载一次，之后每多一路
    // 再重载一次，与 5s 轮询同拍，不会每拍白重载。
    lastVideoKey = ready;
    void loadSegment(props.taskId);
    return;
  }
  maybeArmPackagePoll();
}

// ── 数据装载（taskId 变化即重载一段） ────────────────────────────────────────

/** 段装载请求序号：快速连点「下一段」时旧段响应晚到（网络乱序）不得覆盖
 *  新段的状态——每个 await 之后校验「我还是最新请求吗」。 */
let loadSeq = 0;
/** 组件卸载标志：v-if 卸载后仍在飞的 loadSegment 不得再 autoplay——否则
 *  nextTick → play() → setInterval 在死组件上复活且永不清理。 */
let disposed = false;

watch(
  () => props.taskId,
  (taskId) => {
    void loadSegment(taskId);
  },
  { immediate: true },
);

async function loadSegment(taskId: string): Promise<void> {
  const seq = ++loadSeq;
  pause();
  loading.value = true;
  loadError.value = '';
  timeline.value = null;
  manifest.value = null;
  manifestMissing.value = false;
  uploadItem.value = null;
  uploadMsg.value = '';
  uploadMsgErr.value = false;
  selection.value = null;
  playSec.value = 0;
  // 帧级视图是段内审查态：切段回视频轨道（组接续的自动开播才不会被压住）。
  frameMode.value = false;
  deadFrameCams.value = new Set<string>();
  frameState.value = null;
  frameStateError.value = '';
  advancedThisSegment = false;
  skipPump.reset();
  skipHolding.value = false;
  skippedFlashMs.value = 0;
  skipFallbackCount.value = 0;
  activeSlot.value = { left: 'a', front: 'a', right: 'a' };
  deadCams.value = new Set<string>();
  clearPackagePoll();
  systemEvents.value = [];
  try {
    const [tl, mf, eventsPayload] = await Promise.all([
      props.client.recordingTimeline(taskId),
      // 无录制包（老任务/未勾选录制）manifest 404：时间轴照用，只影响占位文案。
      props.client.recordingManifest(taskId).catch(() => null),
      // 统一系统事件流：读的是 run 目录里各子系统的落盘日志（录制包的
      // system-events.jsonl 是同源快照）；老任务/无权限时降级空轨。
      props.client.events(taskId, { limit: 4000 }).catch(() => null),
    ]);
    if (disposed || seq !== loadSeq) return; // 已卸载/已切新段：丢弃晚到的旧响应
    const events = (eventsPayload?.events ?? []).map((event) => ({
      at_ms: event.at,
      source: event.source,
      kind: event.kind,
      actor: event.actor,
      level: event.level,
      text: event.text,
    }));
    const projected = projectNativeSimulationReplay({...tl, review_system_events: events} as ReplayTimeline) as
      ReplayTimeline & {review_system_events: typeof events};
    timeline.value = projected;
    systemEvents.value = projected.review_system_events;
    manifest.value = mf;
    manifestMissing.value = mf == null;
    lastVideoKey = videoKey();
    // 上传队列状态随装载刷新（无标准 bag 的包 showUploadBar 自动短路）。
    void refreshUploadState();
    if (tl.started_at_unix_ms == null) {
      loadError.value = tr('时间线缺少时间锚点（run.json 无 started_at），无法回放。');
    }
    // 包未收口（录制中/编码中）：轮询 manifest，终态/视频出现即整段重载。
    maybeArmPackagePoll();
  } catch (err) {
    if (disposed || seq !== loadSeq) return;
    loadError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (disposed) return; // 死组件上不再碰状态、不再 autoplay
    if (seq !== loadSeq) return; // loading/autoplay 只归最新请求管
    loading.value = false;
    // 组回放：新载入的一段自动开播（打开界面那次点击已是用户手势）。
    if (props.playlist && playIndex.value >= 0 && !loadError.value) {
      await nextTick();
      if (disposed || seq !== loadSeq) return; // nextTick 期间又切段/卸载
      void play();
    }
  }
}

onUnmounted(() => {
  // 覆盖层 v-if 卸载：显式停视频 + 清定时器 + 摘键盘监听（tabpane 常驻挂载的教训）。
  disposed = true;
  window.removeEventListener('keydown', onKeydown, { capture: true });
  if (uploadTimer != null) window.clearTimeout(uploadTimer);
  clearPackagePoll();
  pause();
});

// ── 无录像占位（区分「未勾选录制」与「编码失败」——manifest 判） ──────────────

/** 有录制包（manifest 拉到）才给下载链接；加载中 manifest 未落时不显示，避免闪一个死链。 */
const hasPackage = computed(() => manifest.value != null);

/** 录制健康档（2026-09）：manifest.recording_health —— motion 侧已经算好却
 *  没有 RPC 出口的数字（实测帧率/丢帧/相机线累计入流/三视角容差）。异常时
 *  在视频区上方出一行提示；健康时留空不占版面（数字仍可在详情面板对账）。
 *  manifest.status=error 的 errors 同样已在本组件手里（视频占位只覆盖无片
 *  的情形）：这里并进同一条元数据提示，有片但不完整的原因不再被藏掉。 */
const manifestErrors = computed(() =>
  (manifest.value?.errors ?? []).filter((item): item is string => typeof item === 'string' && !!item));
const manifestIssue = computed(() => {
  const status = manifest.value?.status;
  if (status !== 'error') return '';
  return manifestErrors.value.length
    ? tr('录制异常：{0}', { '0': manifestErrors.value.join('；') })
    : tr('录制异常（manifest 未留错误明细）');
});
const healthHint = computed(() => {
  const health = recordingHealthHint(manifest.value?.recording_health);
  return [health, manifestIssue.value].filter(Boolean).join(' · ');
});
const healthRows = computed(() => {
  const rows = recordingHealthRows(manifest.value?.recording_health);
  if (manifest.value?.status === 'error') {
    rows.push({
      label: tr('录制状态'),
      value: `error${manifestErrors.value.length ? ` · ${manifestErrors.value.join('；')}` : tr('（无错误明细）')}`,
    });
  }
  return rows;
});

/** 判据全在 recordingStatus.ts 纯函数里（可测）：按 manifest 状态机分档——
 *  判死/无包/未勾录制/任务中/编码中(finishing 期自动刷新)/失败/未生成。 */
function videoPlaceholder(cam: ReplayCameraId): string {
  return videoPlaceholderText({
    cam,
    camDead: deadCams.value.has(cam),
    hasVideo: !!viewTimeline.value?.videos?.[cam],
    manifestMissing: manifestMissing.value,
    manifest: manifest.value,
    // 收尾窗口里已先落地的路（manifest.videos_partial）：文案据此说「其余已可播，
    // 该路仍在编码」，而不是笼统的「正在编码打包」。
    partialReady: manifest.value?.videos_partial?.length ?? 0,
  });
}

// ── 详情面板（时间轴块/点点击后的完整信息） ──────────────────────────────────

/** Action 树拍平成缩进行（树深 ≤3，缩进 + 连接符即可，不必递归组件）。 */
const treeRows = computed(() => {
  if (selection.value?.kind !== 'action' || !viewTimeline.value) return [];
  const nodes = buildActionTree(
    viewTimeline.value.actions,
    selection.value.index,
    startMs.value,
  );
  const out: { node: ActionTreeNode; depth: number; last: boolean }[] = [];
  const walk = (list: ActionTreeNode[], depth: number): void => {
    list.forEach((node, i) => {
      out.push({ node, depth, last: i === list.length - 1 });
      if (node.children) walk(node.children, depth + 1);
    });
  };
  walk(nodes, 0);
  return out;
});

/** F4 判定帧绑定方式的可读标签（video_binding：帧表如何锚定到判定快照）。 */
function bindingLabel(binding: string | null | undefined): string {
  switch (binding) {
    case 'md5': return tr('md5（判定帧内容 = 视频该帧，强一致）');
    case 'exact_ts': return tr('exact_ts（时间戳精确命中）');
    case 'nearest': return tr('nearest（最近邻对帧）');
    case 'time': return tr('time（无快照指纹，按判定时刻取当时视频帧）');
    case 'none': return tr('未绑定（无视频/帧表缺该帧——时刻仍真，帧不指认）');
    default: return binding ?? '—';
  }
}

/** Watcher 详情的字段行（label/value 全字符串，直接表格渲染）。 */
const watcherRows = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'watcher') return [];
  const w = sel.item;
  const row = (label: string, value: string): { label: string; value: string } => ({ label, value });
  return [
    row('phase', w.phase),
    row('state', w.state === 'takeover' ? tr('takeover（人工接管）') : w.state ?? '—'),
    // 判定者标签兼容旧 Watcher 与 Retriever 的四类来源；接管点的判定者恒为
    // 「按下接管的人」——接管本身即一次状态判断。
    row(tr('判定者'), w.state === 'takeover'
      ? tr('人工（接管触发）◆')
      : w.judge === 'human_assist'
      ? tr('人工（辅助覆盖）◆')
      : w.judge === 'human'
        ? tr('人工（人工判定头）◆')
        : replayJudgeLabel(w.judge, w.phase)),
    // 判定底稿来源：'takeover' = 「接管等效判定」——人工接管确认时同记的那笔
    // 判定；home_judge = 归位判断触发的那轮（Link 规则兜底 / 规则判定头共用）；
    // 老包/正常判定无此键 → 模型/人工判定。
    row(tr('触发源'), w.state === 'takeover'
      ? tr('人工接管（接管点：这一刻人判定需要接管）')
      : w.triggered_by === 'takeover'
      ? tr('接管等效判定')
      : w.takeover === true
        ? tr('判定失败转接管（确认 error 未停机，已请求人工接管）')
        : w.judge === 'home_judge'
          ? tr('规则判定（归位触发）')
          : (w.judge === 'human_assist' || w.judge === 'human' ? tr('人工判定') : tr('模型判定'))),
    ...(w.false_positive ? [row(tr('判定性质'), tr('误判（{0} 弹窗已取消）', { '0': w.cancelled_action ?? tr('人工判定') }))] : []),
    ...(w.confirmed_at_unix_ms != null ? [row(tr('确认发送时刻'), fmtWallMs(w.confirmed_at_unix_ms))] : []),
    ...(w.cancelled_at_unix_ms != null ? [row(tr('取消时刻'), fmtWallMs(w.cancelled_at_unix_ms))] : []),
    row('seq', w.seq != null ? String(w.seq) : '—'),
    row('judge_id', w.judge_id ?? '—'),
    row('step', w.step != null ? String(w.step) : '—'),
    row('episode', w.episode != null ? String(w.episode) : '—'),
    row('count/need', w.count != null || w.need != null ? `${w.count ?? '—'}/${w.need ?? '—'}` : '—'),
    row('enforced', w.takeover === true
      ? tr('false（失败转接管——未停机）')
      : w.enforced == null ? '—' : w.enforced ? tr('true（判定后已停机）') : tr('false（影子模式）')),
    row('resolved', w.resolved == null ? '—' : String(w.resolved)),
    row('infer_s', w.infer_s != null ? String(w.infer_s) : '—'),
    row('finish', finishLabel(w.finish)),
    row('snap_md5', w.snap_md5 ?? '—'),
    row(tr('判定帧绑定'), bindingLabel(w.video_binding)),
    row(tr('绑定偏差'), w.binding_skew_ms != null ? `${w.binding_skew_ms} ms` : '—'),
    row(tr('视频帧号'), w.video_frame != null ? `#${w.video_frame}` : '—'),
    row(tr('INITIAL 首帧'), w.initial_ts_unix_ms != null
      ? `${w.initial_video_frame != null ? `#${w.initial_video_frame}` : tr('未绑视频帧')}`
      : tr('未启用/未发送')),
    // PREVIOUS 上一判定帧：与 INITIAL 同行位镜像，并随带绑定档与其对帧偏差
    // （ms）——读「上一帧绑得多准」就在行内，不必去悬停徽标。
    row(tr('PREVIOUS 上帧'), w.prev_ts_unix_ms != null
      ? `${w.prev_video_frame != null ? `#${w.prev_video_frame}` : tr('未绑视频帧')}`
        + ` · ${bindingLabel(w.prev_video_binding)}`
        + `${w.prev_binding_skew_ms != null ? tr(' · 偏差 ±{0}ms', { '0': w.prev_binding_skew_ms }) : ''}`
      : tr('首判/老日志未带')),
    row(tr('快照墙钟'), w.snap_ts_unix_ms != null ? fmtWallMs(w.snap_ts_unix_ms) : '—'),
    // 判定帧自己的三视角配对（2026-09）：watcher 早就落行 snap_left/right_ts，
    // 此前无消费者——「这次判定看到的左右腕是不是旧帧」只能在回看里这样看。
    // 与录制样本的配对口径同源（同一 hub 缓存帧头戳，front 为枢轴）。
    row(tr('判定帧三视角'), w.pair_skew_ms != null
      ? tr('配对偏差 ±{0}ms', { '0': w.pair_skew_ms })
        + (w.snap_left_ts_unix_ms != null ? tr(' · 左 {0}', { '0': fmtWallMs(w.snap_left_ts_unix_ms) }) : '')
        + (w.snap_right_ts_unix_ms != null ? tr(' · 右 {0}', { '0': fmtWallMs(w.snap_right_ts_unix_ms) }) : '')
      : tr('老日志未带左右腕头戳')),
    row(tr('时刻'), `@${fmtClock(relSec(w.at_ms))} · ${fmtWallMs(w.at_ms)}`),
    row('reason', w.reason ?? '—'),
    row('instruction', w.instruction ?? '—'),
    row('note', w.note ?? '—'),
  ];
});

/** Watcher 密集簇（胶囊点开）的成员清单行：逐条可点开单事件详情（并 seek 到该刻）。 */
const clusterRows = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'watcher-cluster') return [];
  return sel.items.map((item, i) => ({
    key: `${item.at_ms}-${i}`,
    item,
    time: fmtClock(relSec(item.at_ms)),
  }));
});

/** 簇的状态分布摘要（标题行副文本）：ongoing ×5 · mistake ×2 … */
const clusterDist = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'watcher-cluster') return '';
  const dist = new Map<string, number>();
  for (const m of sel.items) {
    const key = m.state ?? tr('未知');
    dist.set(key, (dist.get(key) ?? 0) + 1);
  }
  return [...dist.entries()].map(([state, n]) => `${state} ×${n}`).join(' · ');
});

/** 密集簇成员 → 单事件详情（同时 seek 到该判定时刻）。 */
function openClusterMember(item: ReplayWatcherPoint): void {
  seek(relSec(item.at_ms));
  selection.value = { kind: 'watcher', item };
}

/** output 结构化输出的「存在的键」（F14）：watcher.py 按「值非空才收」过滤，
 *  wire 上 output 可能只剩任意子集——全缺时隐藏整个小节，不画空行。 */
const watcherOutputRows = computed(() => {
  const output = selection.value?.kind === 'watcher' ? selection.value.item.output : null;
  if (!output) return [];
  const row = (label: string, value: string): { label: string; value: string } => ({ label, value });
  return [
    output.named_objects_located != null ? row(tr('定位到的目标物'), output.named_objects_located) : null,
    output.current_held_object != null ? row(tr('当前持有物'), output.current_held_object) : null,
    output.outside_target_count != null ? row(tr('目标区外计数'), String(output.outside_target_count)) : null,
    output.direct_placement_evidence != null
      ? row(tr('直接放置证据'), output.direct_placement_evidence ? tr('有') : tr('无'))
      : null,
  ].filter((r): r is { label: string; value: string } => !!r);
});

/** Action 详情的字段行。 */
const actionRows = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'action') return [];
  const a = sel.item;
  const row = (label: string, value: string): { label: string; value: string } => ({ label, value });
  const timingCounts = a.timing_counts;
  const timingLabel = a.timing === 'measured'
    ? tr('measured（底层执行真实时刻）')
    : a.timing === 'estimated'
      ? tr('estimated（请求时刻估算）')
      : a.timing === 'mixed'
        ? tr('mixed（实测 {0} 拍 + 推算 {1} 拍）', { '0': timingCounts?.measured ?? '?', '1': timingCounts?.estimated ?? '?' })
        : '—';
  const rows = [
    row(tr('方案'), a.scheme === 'manual'
      ? (a.rolled_back ? tr('manual（人工遥操·已否定）') : tr('manual（人工遥操）'))
      : a.scheme === 'replay'
        ? tr('replay（接管回放调整·非人工数据）')
        : a.scheme === 'handoff'
          ? (a.handoff_kind === 'latency'
              ? tr('handoff（接管交接空档·运动环收手/等遥操拉起，不是人工处理阶段）')
              : tr('handoff（人工处理·等接管理由，机械臂原地悬停，非人工操控数据）'))
          : a.rolled_back ? tr('model（模型驱动·已否定）') : tr('model（模型驱动）')),
    row(tr('范围'), `@${fmtClock(relSec(a.start_ms))} – ${fmtClock(relSec(a.end_ms))} · ${fmtSpanMs(a.end_ms - a.start_ms)}`),
    // F3：measured = 底层执行器真实回读时刻；estimated = 无底层钟、按请求时刻估算；
    // mixed = RTC 连续带内部分拍实测、部分拍推算（逐拍计数见 timing_counts）。
    row(tr('时间戳'), timingLabel),
    // 帧身份（2026-09）：本拍模型看的 front 帧头戳——与录制样本枢轴同口径，
    // 拿它去 state.json.samples[].timestamp_unix_ms 里找即得录制帧号。
    row(tr('模型看帧'), a.obs_frame_ms != null ? fmtWallMs(a.obs_frame_ms) : '—'),
    row(tr('来源'), a.source === 'physical_button' ? tr('physical_button（手柄）') : a.source === 'web' ? tr('web（网页）') : '—'),
    // 终局四值统一中文标签（恢复模型驱动/取消接管/随任务收尾/接管失败），面板全中文。
    row(tr('结果'), a.result ? takeoverResultLabel(a.result) : '—'),
    row(tr('交接耗时'), a.scheme === 'handoff'
      ? fmtSpanMs(a.end_ms - a.start_ms)
      : a.handoff_ms != null ? fmtSpanMs(a.handoff_ms) : '—'),
    row(tr('接管生效'), a.active_at_ms != null ? fmtWallMs(a.active_at_ms) : '—'),
    row('cycles', a.cycles != null ? String(a.cycles) : '—'),
    row('session', a.session_id ?? '—'),
    row('detail', a.detail ?? '—'),
  ];
  if (a.scheme === 'model' && !a.rtc_chunks?.length) {
    rows.splice(1, 0, row(tr('模型服务 URL'), a.vla_uri ?? tr('未记录')));
  }
  if (a.failed) rows.push(row(tr('失败原因'), a.error ?? tr('未知')));
  return rows;
});

/** 语音详情字段行（窗口本身）：录音起止墙钟 + 时长；孤儿点合成的伪窗口
 *  只给时刻范围（本就没有 begin/end 锚点）。 */
const voiceRows = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'voice') return [];
  const row = (label: string, value: string): { label: string; value: string } => ({ label, value });
  const w = sel.segment.window;
  if (sel.segment.synthetic) {
    return [
      row(tr('类型'), tr('语音记录（无 begin/end 锚点）')),
      row(tr('时刻'), `${fmtWallMs(w.start_ms)} · @${fmtClock(relSec(w.start_ms))}`),
    ];
  }
  return [
    row(tr('类型'), tr('录音窗口（服务端墙钟）')),
    row(tr('开始'), `${fmtWallMs(w.start_ms)} · @${fmtClock(relSec(w.start_ms))}`),
    row(tr('结束'), `${fmtWallMs(w.end_ms)} · @${fmtClock(relSec(w.end_ms))}`),
    row(tr('时长'), fmtSpanMs(w.end_ms - w.start_ms)),
  ];
});

/** 包内音频名 → 可播地址（详情面板直听；audio_file 形如 audio/asr_xxx.wav）。 */
function audioSrc(file: string | null | undefined): string | null {
  if (!file) return null;
  const name = file.split('/').pop();
  return name ? props.client.recordingAudioUrl(props.taskId, name) : null;
}

function audioClip(file: string | null | undefined): { name: string; src: string } | null {
  const src = audioSrc(file);
  return src ? { name: file!.split('/').pop() ?? file!, src } : null;
}

interface VoiceEntryView {
  key: string;
  title: string;
  at: string;
  rows: Array<{ label: string; value: string }>;
  audios: Array<{ name: string; src: string }>;
}

/** 语音窗口的录音行（F13）：按「实际录了几段」归并——接管理由文本与同批留存 WAV
 *  配对成一条（原本一份录音在台账里出现两次，一个窗口点开能列出 4 条）。 */
const voiceRecordings = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'voice') return [];
  return voiceRecordingRows(sel.segment.entries);
});

/** 录音行 → 详情面板视图（格式化成行/可播地址）。 */
const voiceEntries = computed<VoiceEntryView[]>(() => {
  const row = (label: string, value: string): { label: string; value: string } => ({ label, value });
  const clips = (files: Array<string | null | undefined>): Array<{ name: string; src: string }> =>
    files.map(audioClip).filter((a): a is { name: string; src: string } => !!a);
  return voiceRecordings.value.map((r) => {
    const at = `${fmtWallMs(r.at_ms)} · @${fmtClock(relSec(r.at_ms))}`;
    if (r.kind === 'recognized') {
      return {
        key: `asr-${r.at_ms}`,
        title: tr('语音识别'),
        at,
        rows: [
          row(tr('文本'), r.text || tr('（空）')),
          row(tr('语言'), r.language ?? '—'),
          row(tr('识别往返'), r.duration_ms != null ? fmtSpanMs(r.duration_ms) : '—'),
        ],
        audios: clips([r.audio_file]),
      };
    }
    if (r.kind === 'reason') {
      const rows = [row(tr('理由文本'), r.text ?? tr('（无文本——仅录音留存）'))];
      if (r.attempts > 1) rows.push(row(tr('留存'), tr('{0} 次上送（同一段录音，已合并成一条）', { '0': r.attempts })));
      if (r.audio_note) rows.push(row(tr('音频来源'), r.audio_note));
      return {
        key: `reason-${r.at_ms}`,
        title: tr('接管理由'),
        at,
        rows,
        audios: clips([r.audio_file]),
      };
    }
    return {
      key: `retained-${r.at_ms}`,
      title: tr('语音录音（未识别出文本）'),
      at,
      rows: [
        // 「识别成功但文本为空」对操作员是误导：说清楚是没听出内容。
        row(tr('状态'), r.ok ? tr('识别完成但无文本（可能没听清/静音）') : tr('识别失败')),
        row(tr('上送'), r.attempts > 1 ? tr('{0} 次（重复上送，已合并成一条）', { '0': r.attempts }) : tr('1 次')),
        row(tr('留存音频'), r.audio_files.length
          ? r.audio_files.map((f) => f.split('/').pop()).join('、')
          : tr('（未留存）')),
        ...(r.note ? [row(tr('说明'), r.note)] : []),
      ],
      audios: clips(r.audio_files),
    };
  });
});

const voiceSummary = computed(() => {
  const rows = voiceRecordings.value;
  if (!rows.length) return '';
  const reasons = rows.filter((r) => r.kind === 'reason').length;
  const parts = [tr('{0} 段录音', { '0': rows.length })];
  if (reasons) parts.push(tr('{0} 条接管理由', { '0': reasons }));
  return parts.join(' · ');
});

/** 人工处理（交接）段里提交的接管理由（F13）：这段时间操作员正好在说/写理由，
 *  理由点就落在段内——详情面板直接列出来，不用再去语音轨里找。 */
const actionHandoffReasons = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'action' || sel.item.scheme !== 'handoff') return [];
  return (baseTimeline.value?.voice ?? [])
    .filter((v): v is Extract<ReplayVoiceItem, { kind: 'audio' }> =>
      // 右缘取含：后端把段右缘钉在理由提交/交权那刻（理由点的 at_ms = 段
      // end）——< 会把它漏给不存在右邻（右邻是回放调整/人工段，不列理由）。
      v.kind === 'audio' && v.at_ms >= sel.item.start_ms && v.at_ms <= sel.item.end_ms)
    .map((v, i) => ({
      key: `handoff-reason-${i}`,
      text: v.text,
      at_ms: v.at_ms,
      src: audioSrc(v.audio_file),
    }));
});

// ── 运动轨迹可视化（F7）：全程多通道大图 + 基座坐标系轨迹投影 ─────────────────
// 数据 = timeline.motion（模型段指令级轨迹 + 人工段实测状态合并的全程点列）。
// 大图时间轴 = 全程 [0, durationS]（与时间轴全幅同一个坐标系），值域按全段
// 每轴双臂共享范围归一；点击图面 = seek，播放头竖线/读数/轨迹亮点随动。

const motionPoints = computed(() => viewTimeline.value?.motion?.points ?? []);
const motionTotal = computed(() => viewTimeline.value?.motion?.total ?? 0);

/** 全程多通道大图：左/右臂各一块（x/y/z 三色曲线），无可画数据 → null。 */
const motionCharts = computed<Array<{
  key: 'left' | 'right';
  label: string;
  x: string;
  y: string;
  z: string;
}> | null>(() => {
  const pts = motionPoints.value;
  const start = startMs.value;
  if (!pts.length || start == null || durationS.value <= 0) return null;
  const paths = motionStripPaths(pts, start, durationS.value * 1000, motionAxisBounds(pts));
  // F8：折线按 src 切子段后同臂同轴可能多条——拼接回单条（M 分段合法），
  // 大图的轴编码（x/y/z 三色）继续保持，侧枝样式交给时间轴波形条呈现。
  const pick = (arm: 'left' | 'right', axis: 0 | 1 | 2): string =>
    paths.filter((p) => p.arm === arm && p.axis === axis)
      .map((p) => p.d).filter(Boolean).join(' ');
  const left = { x: pick('left', 0), y: pick('left', 1), z: pick('left', 2) };
  const right = { x: pick('right', 0), y: pick('right', 1), z: pick('right', 2) };
  if (![left.x, left.y, left.z, right.x, right.y, right.z].some((d) => d)) return null;
  return [
    { key: 'left' as const, label: tr('左臂'), ...left },
    { key: 'right' as const, label: tr('右臂'), ...right },
  ];
});

/** 播放头在大图里的横向占比（全程坐标，clamp 到 0..1）。 */
const motionPlayFrac = computed(() =>
  durationS.value > 0 ? Math.min(1, Math.max(0, playSec.value / durationS.value)) : 0);

/** 播放头最近邻运动点读数（大图标题行的实时双臂 xyz）。 */
const motionReadout = computed(() => {
  const near = nearestMotionPoint(motionPoints.value, playMs.value);
  if (!near) return null;
  const triplet = (xyz: number[] | null): string =>
    xyz ? xyz.slice(0, 3).map((v) => v.toFixed(3)).join('/') : '—';
  return { left: triplet(near.left_xyz), right: triplet(near.right_xyz) };
});

/** 基座坐标系轨迹投影 2×2：俯视 X-Y / 正视 X-Z × 左/右臂；播放头亮点随动。 */
const motionPathPanels = computed<Array<{
  key: string;
  label: string;
  plot: MotionPathPlot;
}>>(() => {
  const pts = motionPoints.value;
  if (!pts.length) return [];
  const defs = [
    { key: 'top-left', label: tr('俯视 X-Y · 左臂'), arm: 'left' as const, a: 0 as const, b: 1 as const },
    { key: 'top-right', label: tr('俯视 X-Y · 右臂'), arm: 'right' as const, a: 0 as const, b: 1 as const },
    { key: 'side-left', label: tr('正视 X-Z · 左臂'), arm: 'left' as const, a: 0 as const, b: 2 as const },
    { key: 'side-right', label: tr('正视 X-Z · 右臂'), arm: 'right' as const, a: 0 as const, b: 2 as const },
  ];
  return defs
    .map((d) => ({ key: d.key, label: d.label, plot: motionPathPlot(pts, d.arm, d.a, d.b, playMs.value) }))
    .filter((p): p is { key: string; label: string; plot: MotionPathPlot } => p.plot !== null);
});

/** 大图点击 = seek（x 横向占比 → 全程秒）。 */
function onMotionChartClick(ev: MouseEvent): void {
  const el = (ev.currentTarget as HTMLElement).querySelector('svg');
  if (!el || durationS.value <= 0) return;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return;
  const fraction = Math.min(1, Math.max(0, (ev.clientX - rect.left) / rect.width));
  seek(fraction * durationS.value);
}

/** 判定帧 404 优雅隐藏：按路记失败集合（reactive），模板 v-if 隐藏失败相机——
 *  不能直接 remove() DOM：vdom 与真实 DOM 脱节后，先 404 一次再切到有帧的
 *  事件时，同 key 的 figure 不再回插，三路图全消失。选中变化即清空重试。 */
const failedFrameCams = ref(new Set<string>());

watch(selection, () => {
  failedFrameCams.value = new Set<string>();
});

function markFrameFailed(cam: string): void {
  failedFrameCams.value.add(cam);
}

function frameUrl(name: string, cam: string): string {
  return props.client.judgeFrameUrl(props.taskId, `${name}_${cam}.jpg`);
}

// ── Watcher 详情：绑定帧画面（视频抽帧）+ 完整判定 prompt ──────────────────────

/** 绑定帧辅助信息：video（帧号 → 帧中心秒；画面从 mp4 抽）|
 *  sample（无视频锚点的老包：帧级视图老路径 JPEG）| null（无绑定/非 watcher）。 */
const boundFrameAux = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'watcher' || sel.item.video_frame == null) return null;
  const item = sel.item;
  const meta = timeline.value?.videos?.front
    ?? timeline.value?.videos?.left ?? timeline.value?.videos?.right;
  if (meta && meta.fps > 0) {
    return { kind: 'video' as const, item, sec: frameCenterSec(item.video_frame!, meta.fps) };
  }
  // 无视频锚点的老包：序号指回帧表（F6 老路径仍吃包内 JPEG）。
  const sample = frames.value[item.video_frame!];
  if (!sample) return null;
  return { kind: 'sample' as const, item, sample };
});

/** 详情绑定帧三路画面（抽帧 dataURL；null = 失败即藏）。 */
const boundImgs = ref<Partial<Record<ReplayCameraId, string | null>>>({});
const boundImgsCams = computed(() => {
  const aux = boundFrameAux.value;
  if (!aux || aux.kind !== 'video') return [] as ReplayCameraId[];
  return CAMERAS.filter((cam) => extractorSrc(cam.id)).map((cam) => cam.id);
});
let boundSeqNo = 0;
watch(boundFrameAux, async (aux) => {
  const seq = ++boundSeqNo;
  boundImgs.value = {};
  if (!aux || aux.kind !== 'video') return;
  const results = await Promise.all(boundImgsCams.value.map(async (cam) => (
    [cam, await extractVideoFrame(cam, aux.sec)] as const
  )));
  if (seq !== boundSeqNo) return;
  boundImgs.value = Object.fromEntries(results);
}, { immediate: true });

// ── 「喂给模型的输入图像」呈现：有哪些显示哪些，不双重显示 ────────────────────
// CURRENT 三路 = 判定时的即时帧：判帧落盘（seqNNNN）在 → 那就是模型看到的
// 原图；没开 → 按绑定视频帧从 mp4 抽（同一物理帧，像素单源）；再否则老包
// 样本 JPEG。带 INITIAL 的判定（Link 等）再追加起点参考一张（face）。

/** 视图名（左腕/前视/右腕），与现场物理摆位一致。 */
function camLabel(cam: ReplayCameraId): string {
  return cam === 'left' ? tr('左腕') : cam === 'front' ? 'Face' : tr('右腕');
}

/** 输入图来源：dump = 判帧落盘（喂给模型的原图）/ video = 视频抽帧（同
 *  一物理帧）/ sample = 老包样本 JPEG（无视频锚点的包）。 */
interface FeedImage { src: string; via: 'dump' | 'video' | 'sample' }
type FeedState = FeedImage | 'pending' | 'dead' | null;

function currentFeed(cam: ReplayCameraId): FeedState {
  const sel = selection.value;
  if (sel?.kind !== 'watcher') return null;
  if (sel.item.judge_frame && !failedFrameCams.value.has(`cur-dump-${cam}`)) {
    return { src: frameUrl(sel.item.judge_frame!, cam), via: 'dump' };
  }
  const aux = boundFrameAux.value;
  if (aux?.kind === 'video') {
    const img = boundImgs.value[cam];
    if (img) return { src: img, via: 'video' };
    // undefined = 抽帧进行中；null = 该路失败→有判帧落盘兜底可见 dump
    return img === null ? 'dead' : 'pending';
  }
  if (aux?.kind === 'sample' && !failedFrameCams.value.has('bound-sample')) {
    return { src: props.client.recordingFrameUrl(props.taskId, aux.sample.name, `camera_${cam}.jpg`), via: 'sample' };
  }
  return sel.item.judge_frame ? 'dead' : null;
}

const FEED_SOURCE_TEXT: Record<FeedImage['via'], string> = {
  dump: '喂给模型的原图',
  video: '视频抽帧（同一物理帧）',
  sample: '包内样本帧（老包）',
};

function feedCaption(cam: ReplayCameraId): string {
  return `${camLabel(cam)} · CURRENT`;
}

/** 整个判定可视输入为空（三路+INITIAL 都无图）→ 显示统一占位。 */
const watcherFeedEmpty = computed(() => {
  const curDead = CAM_ORDER.every((cam) => {
    const f = currentFeed(cam);
    return f == null || f === 'dead';
  });
  const init = initialFeed();
  const prev = prevFeed();
  return curDead && (init == null || init === 'dead') && (prev == null || prev === 'dead');
});

/** 视频秒域帧（INITIAL/PREVIOUS/绑定帧共用入口）→ 墙钟绝对毫秒 → 显示
 *  坐标 seek。统一走 wallMsToDisplaySec：有效模式下目标帧压在压缩坐标上
 *  （旧 relSec 直喂是把墙钟秒错当压缩坐标——目标帧之前有剪切段时落点偏后
 *  切掉时长；审计模式两口径恒等）。 */
function seekVideoFrameSec(sec: number): void {
  const t0 = timeline.value?.video_t0_ms;
  if (t0 != null) seek(wallMsToDisplaySec(t0 + sec * 1000));
}

/** 跳到这一帧：seek 到绑定帧中心。 */
function seekBoundFrame(aux: { kind: 'video'; sec: number } | { kind: 'sample'; sample: ReplayFrameSample }): void {
  if (aux.kind === 'video') {
    seekVideoFrameSec(aux.sec);
  } else {
    seek(wallMsToDisplaySec(aux.sample.at_ms));
  }
}

/** INITIAL 当前有效指令/子步起点参考帧（喂给模型的第 4 张图，仅前视一路）：有视频帧号 →
 *  mp4 抽帧；旧 run 无绑定但开了判帧落盘 → initial_front(_stepN).jpg 兜底
 *  （@error 藏）；都没启用 → 整组隐藏。 */
const initialAux = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'watcher' || sel.item.initial_ts_unix_ms == null) return null;
  const item = sel.item;
  const meta = timeline.value?.videos?.front;
  const sec = (item.initial_video_frame != null && meta && meta.fps > 0)
    ? frameCenterSec(item.initial_video_frame, meta.fps) : null;
  return {
    item,
    sec,
    dumpName: item.step != null
      ? (item.episode != null
        ? `initial_front_step${item.step}_corr${item.episode}.jpg`
        : `initial_front_step${item.step}.jpg`)
      : 'initial_front.jpg',
  };
});

const initialImg = ref<string | null>(null);
const initialImgState = ref<'idle' | 'pending' | 'dead'>('idle');
let initialSeqNo = 0;
watch(initialAux, async (aux) => {
  const seq = ++initialSeqNo;
  initialImg.value = null;
  initialImgState.value = 'idle';
  if (!aux || aux.sec == null) return;
  initialImgState.value = 'pending';
  const url = await extractVideoFrame('front', aux.sec);
  if (seq !== initialSeqNo) return;
  initialImg.value = url;
  initialImgState.value = url ? 'idle' : 'dead';
}, { immediate: true });

/** PREVIOUS 上一判定帧（2026-09-19 起判定消息固定携带，仅前视一路）：
 *  主源 = prev_video_frame 绑定帧抽帧（像素单源，md5 强一致那档与模型看到
 *  的快照同一张）；无视频锚点但开了判帧落盘时回退「上一派发 seq 的前摄
 *  dump」（琥珀标签原图——shed/中断时序不齐则 404 隐藏，不猜）。 */
const prevAux = computed(() => {
  const sel = selection.value;
  if (sel?.kind !== 'watcher' || sel.item.prev_ts_unix_ms == null) return null;
  const item = sel.item;
  const meta = timeline.value?.videos?.front;
  const sec = (item.prev_video_frame != null && meta && meta.fps > 0)
    ? frameCenterSec(item.prev_video_frame, meta.fps) : null;
  const dumpName = (item.judge_frame && item.seq != null && item.seq > 1)
    ? `seq${String(item.seq - 1).padStart(4, '0')}_front.jpg` : null;
  return { item, sec, dumpName };
});

const prevImg = ref<string | null>(null);
const prevImgState = ref<'idle' | 'pending' | 'dead'>('idle');
let prevSeqNo = 0;
watch(prevAux, async (aux) => {
  const seq = ++prevSeqNo;
  prevImg.value = null;
  prevImgState.value = 'idle';
  if (!aux || aux.sec == null) return;
  prevImgState.value = 'pending';
  const url = await extractVideoFrame('front', aux.sec);
  if (seq !== prevSeqNo) return;
  prevImg.value = url;
  prevImgState.value = url ? 'idle' : 'dead';
}, { immediate: true });

function prevFeed(): FeedState {
  const aux = prevAux.value;
  if (!aux) return null;
  if (aux.sec != null) {
    if (prevImg.value) return { src: prevImg.value, via: 'video' };
    if (prevImgState.value === 'pending') return 'pending';
  }
  if (aux.dumpName && !failedFrameCams.value.has('prev-dump')) {
    return { src: props.client.judgeFrameUrl(props.taskId, aux.dumpName), via: 'dump' };
  }
  return 'dead';
}

/** INITIAL 输入图：判帧落盘原图优先（喂给模型的那一张）；缺失回退视频
 *  抽帧（同一物理帧）。只有本次判定真带了 INITIAL 才显示（Link 等：起点
 *  face 参考）。 */
function initialFeed(): FeedState {
  const aux = initialAux.value;
  if (!aux) return null;
  if (!failedFrameCams.value.has('initial-dump')) {
    return { src: props.client.judgeFrameUrl(props.taskId, aux.dumpName), via: 'dump' };
  }
  if (aux.sec != null) {
    if (initialImg.value) return { src: initialImg.value, via: 'video' };
    return initialImgState.value === 'pending' ? 'pending' : 'dead';
  }
  return 'dead';
}

/** 绑定档位的悬停释义（time 档显式说清：无指纹行的时刻取帧 ≠ 模型实际
 *  看的画面，派发→推理延迟在前）。 */
function bindingTitle(binding: string | null | undefined): string {
  switch (binding) {
    case 'md5': return tr('判定快照与录制帧像素 md5 字节一致——这一帧就是模型看到的同一张图');
    case 'exact_ts': return tr('快照头戳与录制帧头戳精确相等——同一物理帧');
    case 'nearest': return tr('头戳最近邻对帧（可能差一拍，偏差见「绑定偏差」）');
    case 'time': return tr('该行无快照指纹（历史日志/人工/护栏）——按判定触发时刻取帧；模型实际看的画面可能更早（派发→推理有延迟），仅作时刻参照');
    case 'none': return tr('无可定位帧（无可绑视频或超出录像范围）——时刻仍真，帧不指认');
    default: return '';
  }
}

/** 完整判定指令（prompt）：seqNNNN_prompt.txt 逐判落盘（纯文本、常开），
 *  选中即拉取；未落盘（旧 run / 非 kimi 判定）= 404 优雅隐藏。 */
const judgePrompt = ref<{ name: string; text: string } | null>(null);
let promptSeq = 0;
watch(selection, async (sel) => {
  const seq = ++promptSeq;
  judgePrompt.value = null;
  if (sel?.kind !== 'watcher' || sel.item.seq == null) return;
  const name = `seq${String(sel.item.seq).padStart(4, '0')}_prompt.txt`;
  try {
    const res = await fetch(props.client.judgeFrameUrl(props.taskId, name));
    if (!res.ok) return;
    const text = await res.text();
    if (seq === promptSeq) judgePrompt.value = { name, text };
  } catch { /* 读取失败与未落盘同样隐藏——详情面板其它区不受影响 */ }
}, { immediate: true });

function emptySelectionHint(): string {
  return tr('点击时间轴上的指令块 / 运动段 / Watcher 点 / Mails 邮件点 / 语音窗口 / 帧刻度，这里显示完整详情；空格播放暂停、←→ 逐帧、↑↓ 倍速。');
}
</script>

<template>
  <section class="replay">
    <!-- 头部：明显居左的返回 + 任务标识 + 组接续回放导航 + 下载 -->
    <div class="rv-head">
      <button v-if="!hideBack" class="ctl back" :title="tr('返回（点顶栏任意页签同样退出回看）')" @click="emit('close')">{{ tr('⟨ 返回') }}</button>
      <h3>{{ tr('任务回看') }}</h3>
      <code class="task">{{ taskId }}</code>
      <span v-if="playlist && playIndex >= 0" class="chip playlist">
        {{ tr('接续回放 ·') }} {{ playlist.name }} {{ tr('· 第') }} {{ playIndex + 1 }}/{{ playlist.ids.length }} {{ tr('段') }}
      </span>
      <span class="muted">
        {{ fmtWallMs(startMs) }} {{ tr('起 ·') }}
        <template v-if="timeline?.recording_clock">{{ tr('仿真运行') }} {{ timeline.recording_clock.status === 'ready' ? fmtClock(timeline.recording_clock.elapsed_s) : '--:--' }} {{ tr('· 回放') }}</template>
        {{ tr('时长') }} {{ fmtClock(durationS) }} · {{ viewTimeline?.samples ?? 0 }} {{ tr('帧') }}
      </span>
      <span v-if="effectiveMode" class="chip compact-note" :title="tr('被回退作废的动作段、回放调整段与无动作空闲段（模型推理延迟/弹窗输入等待等）已剪掉 {0} 段共 {1}：播放到剪切处直接跳到剪切后（预缓冲槽无缝接管，时间轴上的窄标记就是剪切处），时间轴/读数均为压缩坐标，真实墙钟切回审计模式查看', { '0': cutStats.count, '1': fmtClock(cutStats.totalMs / 1000) })">
        {{ tr('有效动作模式 · 已隐藏') }} {{ hiddens.length }} {{ tr('段（回退/回放调整/空闲）') }}
      </span>
      <div class="spacer" />
      <RecordingDownloads v-if="hasPackage" :client="client" :task-id="taskId"
        :log-only="manifest?.recording_mode === 'log'"
        :deferred="manifest?.bag_export?.mode === 'on_demand'" :recording-status="manifest?.status" />
    </div>
    <div v-if="playlist && playIndex >= 0" class="rv-segnav">
      <button class="ctl" :disabled="playIndex <= 0" @click="playStep(-1)">{{ tr('← 上一段') }}</button>
      <button class="ctl" :disabled="playlistLast" @click="playStep(1)">{{ tr('下一段 →') }}</button>
      <span class="muted">{{ tr('本段播完自动接下一段') }}</span>
    </div>

    <!-- 数据包上传（自研标准 bag 通道）：包大小 + 速率 + 实时进度条 + 可拷贝云端地址 -->
    <div v-if="showUploadBar" class="rv-vendor">
      <span class="chip model">{{ tr('数据包上传') }}</span>
      <code>{{ standardBagName }}</code>
      <span v-if="uploadSizeLabel" class="muted">{{ uploadSizeLabel }}</span>
      <div class="up-track" :class="uploadItem ? `up-${uploadItem.state}` : ''" :title="uploadItem ? uploadStateTitle : tr('未上传')">
        <div class="up-bar" :style="{ width: `${uploadItem ? uploadPct(uploadItem) : 0}%` }" />
      </div>
      <template v-if="uploadItem">
        <span v-if="uploadItem.state === 'done'" class="chip complete">{{ tr('✓ 已上传') }}</span>
        <span v-else-if="uploadItem.state === 'uploading'" class="chip warn">{{ tr('上传中') }} {{ uploadPct(uploadItem) }}%<template v-if="uploadRate"> · {{ uploadRate }}MB/s</template></span>
        <span v-else-if="uploadItem.held" class="chip">{{ uploadItem.progress_bytes ? tr('已暂停') : tr('已取消') }}{{ uploadItem.resume?.upload_id ? tr('（已传 {0}%）', { '0': uploadPct(uploadItem) }) : '' }}</span>
        <span v-else-if="uploadItem.state === 'pending'" class="chip">{{ tr('排队中') }}{{ uploadItem.attempts ? tr('（重试 {0}）', { '0': uploadItem.attempts }) : '' }}<template v-if="queuePaused"> {{ tr('· 队列已暂停') }}</template></span>
        <span v-else-if="uploadItem.state === 'failed'" class="chip error" :title="uploadItem.last_error">{{ tr('失败：') }}{{ uploadItem.last_error.slice(0, 60) || tr('未知错误') }}</span>
      </template>
      <span v-else class="muted">{{ tr('未上传') }}</span>
      <!-- 云端对象地址（done 后出现）：整段即上传目的地，一键拷贝带走查阅。 -->
      <template v-if="uploadRemoteUrl">
        <code class="remote-url" :title="uploadRemoteUrl">{{ uploadRemoteUrl }}</code>
        <button class="ctl" @click="copyRemoteUrl">{{ tr('复制地址') }}</button>
      </template>
      <div class="spacer" />
      <span v-if="uploadMsg" :class="uploadMsgErr ? 'err-text' : 'muted'">{{ uploadMsg }}</span>
      <!-- 本任务上传控制（用户 2026-09-18 定调，与「一键上传」同排）：只针对
           当前任务。在传 = 暂停 + 取消两个按钮；排队/已暂停/失败 = 取消；
           已暂停/失败另有继续上传/重试。队列级开关不在此页（任务历史页有）。 -->
      <template v-if="uploadItem && uploadControlItem">
        <button class="ctl" :class="`is-${uploadControlItem.cls}`" :disabled="uploadControlItem.disabled"
                :title="uploadControlItem.title" @click="uploadControlItemAction">{{ uploadControlItem.label }}</button>
      </template>
      <template v-if="uploadItem && uploadDiscardItem">
        <button class="ctl is-red" :disabled="uploadDiscardItem.disabled"
                :title="uploadDiscardItem.title" @click="uploadDiscardAction">{{ uploadDiscardItem.label }}</button>
      </template>
      <button class="ctl primary" :disabled="uploadBusy || uploadItem?.state === 'uploading'" @click="uploadStandardBag">
        {{ uploadItem?.state === 'uploading' ? tr('上传中…') : uploadItem?.state === 'done' ? tr('重新上传') : tr('一键上传') }}
      </button>
    </div>

    <div v-if="loading" class="placeholder">{{ tr('正在读取回放数据…') }}</div>
    <div v-else-if="loadError" class="placeholder err-text">{{ loadError }}</div>

    <template v-else>
      <!-- 录制健康档（2026-09）：异常才出一行（丢帧/采样跟不上源/源侧偏慢/
           hub 不可用）；健康时留空不占版面，数字在下方详情面板对账。 -->
      <div v-if="healthHint" class="rv-health" :title="healthRows.map((r) => `${r.label}：${r.value}`).join('\n')">
        <span class="rv-health-dot" />{{ healthHint }}
      </div>
      <!-- 顶部三视图：与 CameraWall 一致的 3fr/4fr/3fr 栅格，三路同步回放 -->
      <div class="rv-videos">
        <figure
          v-for="cam in CAMERAS"
          :key="cam.id"
          class="rv-tile"
          :class="{ face: cam.id === 'front' }"
        >
          <div class="frame">
            <!-- 帧级视图（F6）：有视频锚点 → 按帧号从 mp4 抽帧（像素单源，
                 包内不再重复存样本 JPEG）；无锚点的老包 → 包内 JPEG 兜底。
                 退出即回视频轨道继续播。 -->
            <template v-if="frameMode">
              <template v-if="hasVideoAnchor">
                <img
                  v-if="f6Extracted[cam.id]"
                  class="frame-img"
                  :src="f6Extracted[cam.id]!"
                  :alt="tr('视频帧 {0} {1}', { '0': currentFrame ? currentFrame.name : '', '1': cam.id })"
                />
                <div v-else class="no-video">
                  {{ !currentFrame
                    ? tr('无帧样本（该任务未录制帧表）')
                    : f6Extracted[cam.id] === null
                      ? tr('该路视频抽帧失败（文件缺失或无法解码）')
                      : tr('抽帧中…') }}
                </div>
              </template>
              <template v-else>
                <img
                  v-if="currentFrame && !deadFrameCams.has(cam.id)"
                  class="frame-img"
                  :src="frameImgUrl(cam.id)"
                  :alt="tr('帧样本 {0} {1}', { '0': currentFrame.name, '1': cam.id })"
                  @error="markFrameImgDead(cam.id)"
                />
                <div v-else class="no-video">
                  {{ currentFrame ? tr('该路样本帧缺失（包内无此 JPEG）') : tr('无帧样本（该任务未录制帧表）') }}
                </div>
              </template>
            </template>
            <template v-else>
              <template v-if="viewTimeline?.videos?.[cam.id] && !deadCams.has(cam.id)">
                <!-- a 槽：常驻在播元素。off = 已换到 b 槽（隐藏但仍在跑？不——换槽
                     即暂停，隐藏只为让 b 槽的画面上屏）。 -->
                <video
                  class="rv-slot"
                  :class="{ off: skipMode && activeSlot[cam.id] !== 'a' }"
                  :src="client.recordingVideoUrl(taskId, cam.id)"
                  :ref="(el) => setSlot(el, cam.id, 'a')"
                  preload="auto"
                  playsinline
                  muted
                  @loadedmetadata="applyVideos(playSec)"
                  @error="markCamDead(cam.id)"
                  @ended="onVideoEnded"
                  @seeked="skipPump.noteReady(cam.id, 'a')"
                  @canplay="skipPump.noteReady(cam.id, 'a')"
                ></video>
                <!-- b 槽（预滚槽）：只在连贯跳过时挂载——提前滚到下一个切点之后
                     把数据备好；换槽只是互换两槽可见性，切点零等待。 -->
                <video
                  v-if="skipMode"
                  class="rv-slot standby"
                  :class="{ off: activeSlot[cam.id] !== 'b' }"
                  :src="client.recordingVideoUrl(taskId, cam.id)"
                  :ref="(el) => setSlot(el, cam.id, 'b')"
                  preload="auto"
                  playsinline
                  muted
                  @error="skipPump.noteError(cam.id, 'b')"
                  @loadedmetadata="skipPump.noteLoaded(cam.id, 'b')"
                  @seeked="skipPump.noteReady(cam.id, 'b')"
                  @canplay="skipPump.noteReady(cam.id, 'b')"
                ></video>
              </template>
              <div v-else class="no-video">{{ videoPlaceholder(cam.id) }}</div>
            </template>
            <div v-if="frameMode && currentFrame" class="frame-badge">
              {{ tr('帧') }} {{ frameIdx + 1 }}/{{ frames.length }} · {{ fmtClock(relSec(currentFrame.at_ms)) }}
            </div>
            <!-- F8 轨迹叠加（仅 face 视图）：开关 + 投影层。视频 object-fit
                 contain 在 tile 的 16:9 框里会 letterbox，所以投影层不放满
                 .frame，而是单独锁一段「内容宽高比 = 标定宽高比」的居中盒，
                 坐标系与画面像素严格重合；标定宽高比与视频不符时投影层不画。 -->
            <button
              v-if="cam.id === 'front'"
              class="traj-toggle"
              :class="{ on: overlayOn && !!overlayCalib }"
              :title="overlayTip"
              @click="toggleOverlay"
            >{{ overlayCalib ? tr('✦ 轨迹') : tr('✦ 轨迹（未标定）') }}</button>
            <div
              v-if="cam.id === 'front' && overlayOn && overlayCalib && overlayDrawable
                && aspectAligned(viewTimeline?.videos?.front, overlayCalib)"
              class="traj-overlay"
              :style="{ aspectRatio: `${overlayCalib!.width} / ${overlayCalib!.height}` }"
            >
              <svg
                :viewBox="`0 0 ${overlayCalib!.width} ${overlayCalib!.height}`"
                preserveAspectRatio="none"
              >
                <template v-if="overlaySeries!.left">
                  <path :d="overlaySeries!.left!.ghost" class="tjo ghost arm-left" />
                  <path :d="overlaySeries!.left!.live" class="tjo live arm-left" />
                  <circle
                    v-if="overlaySeries!.left!.play"
                    :cx="overlaySeries!.left!.play!.x"
                    :cy="overlaySeries!.left!.play!.y" r="7"
                    class="tjd arm-left"
                  />
                </template>
                <template v-if="overlaySeries!.right">
                  <path :d="overlaySeries!.right!.ghost" class="tjo ghost arm-right" />
                  <path :d="overlaySeries!.right!.live" class="tjo live arm-right" />
                  <circle
                    v-if="overlaySeries!.right!.play"
                    :cx="overlaySeries!.right!.play!.x"
                    :cy="overlaySeries!.right!.play!.y" r="7"
                    class="tjd arm-right"
                  />
                </template>
              </svg>
            </div>
          </div>
          <figcaption>
            <span>{{ tr(cam.label) }}</span>
            <code v-if="frameMode">
              {{ currentFrame ? `样本帧 · ${currentFrame.name}` : '无帧样本' }}
            </code>
            <code v-else-if="viewTimeline?.videos?.[cam.id]">
              {{ viewTimeline.videos[cam.id]!.frames }}帧@{{ (viewTimeline.videos[cam.id]!.fps ?? 0).toFixed(1) }}fps
            </code>
            <code v-else>无录像</code>
          </figcaption>
        </figure>
      </div>

      <!-- 视频抽帧隐藏解码器（像素单源）：所有「某一帧的画面」按需从 mp4
           解出——帧级视图 / 详情绑定帧共用；与主三视图播放互不相干。 -->
      <video
        v-for="cam in CAMERAS"
        :key="`extract-${cam.id}`"
        v-show="false"
        class="rv-extractor"
        :src="extractorSrc(cam.id)"
        :ref="(el) => setExtractEl(el, cam.id)"
        preload="metadata"
        playsinline
        muted
      ></video>

      <!-- 统一控制条，两行：第一行 = 播放/暂停 · 时钟 · 倍速；第二行 = 进度条。
           进度条与下方时间轴严格 1:1 对齐——margin-left 72px（= .tl-labels 64 +
           tl-body gap 8）、margin-right 8px（= tl-body 右内边距），像素级镜像
           轨道坐标系；凡是同行向右占位（时钟/倍速）都会把进度条压短、与刻度对
           不上，所以它们全部挪到第一行。对齐依赖只此两处注释，时间轴布局改动
           时同步。 -->
      <div class="rv-controls">
        <div class="rv-row-ctl">
          <button class="ctl primary" :disabled="!usable" @click="togglePlay">
            {{ playing ? tr('❙❙ 暂停') : tr('▶ 播放') }}
          </button>
          <!-- 帧级导航（F6）：←/→ 键同款；帧表为空（无录制包）时禁用。 -->
          <button
            class="ctl"
            :disabled="!usable || !frames.length"
            :title="tr('上一帧（←）')"
            @click="stepFrames(-1)"
          >{{ tr('⏮ 上一帧') }}</button>
          <button
            class="ctl"
            :disabled="!usable || !frames.length"
            :title="tr('下一帧（→）')"
            @click="stepFrames(1)"
          >{{ tr('下一帧 ⏭') }}</button>
          <button
            class="ctl"
            :class="{ primary: frameMode }"
            :disabled="!frames.length"
            :title="frameMode ? tr('回到视频轨道') : tr('帧精确回放——按帧号从视频抽取（暂停播放）')"
            @click="toggleFrameMode"
          >
            {{ frameMode ? tr('退出帧级') : tr('帧级视图') }}
          </button>
          <span class="clock">{{ fmtClock(playSec) }} / {{ fmtClock(durationS) }}</span>
          <span v-if="timeline?.recording_clock" class="chip simulation-clock"
            :title="tr('此回放位置最近的原生仿真时钟读数，与录制包同源；视频保留采集时间，不代表原生曝光同步')">
            {{ tr('仿真') }} {{ simulationCounter == null ? '--:--' : fmtClock(simulationCounter) }} / {{ timeline.recording_clock.status === 'ready' ? fmtClock(timeline.recording_clock.elapsed_s) : '--:--' }}
          </span>
          <span
            v-if="skipHolding"
            class="chip skip-note"
            :title="tr('连贯动作：切点到了，下一段还在预缓冲——暂停等它就绪再换槽（画面停在剪切前最后一帧，不做原地 seek 硬跳，所以不会「跳过就卡」）')"
          >
            {{ tr('预缓冲…') }}
          </span>
          <span
            v-else-if="skippedFlashMs > 0"
            class="chip skip-note"
            :title="tr('连贯动作：已剪掉 {0}s 无动作内容，播放从剪切后接着走（预缓冲槽无缝接管）', { '0': (skippedFlashMs / 1000).toFixed(1) })"
          >
            {{ tr('⏭ 已跳过') }} {{ (skippedFlashMs / 1000).toFixed(1) }}s
          </span>
          <span
            v-if="skipFallbackCount > 0"
            class="chip skip-warn"
            :title="tr('预缓冲超时 {0} 次（这网速确实跟不上）：这几处退回原地 seek 跳过，画面会顿一下——其余剪切仍是零等待换槽', { '0': skipFallbackCount })"
          >
            {{ tr('预缓冲超时 ×') }}{{ skipFallbackCount }}
          </span>
          <select class="rate" :value="rate" @change="onRateChange">
            <option v-for="r in RATES" :key="r" :value="r">{{ r }}x</option>
          </select>
          <button
            class="ctl"
            :class="{ primary: effectiveMode }"
            :disabled="!baseTimeline"
            :title="hiddens.length
              ? (effectiveMode
                ? tr('切回审计模式（显示全部：含被回退作废的动作、回放调整段与无动作空闲）——当前连贯动作已剪掉 {0} 段共 {1}', { '0': cutStats.count, '1': fmtClock(cutStats.totalMs / 1000) })
                : tr('有效动作模式：直接剪掉被回退作废的动作段、回放调整段与无动作空闲（模型推理延迟/弹窗输入等待等）共 {0} 段 {1}——切点前预缓冲下一段、切点整拍换槽，不卡顿；时间轴上的窄标记就是剪切处', { '0': cutStats.count, '1': fmtClock(cutStats.totalMs / 1000) }))
              : tr('本任务无需额外剪切；仍可切换连贯动作与完整时间轴')"
            @click="toggleEffectiveMode"
          >
            {{ effectiveMode ? tr('连贯动作 ✓') : tr('连贯动作') }}
          </button>
        </div>
        <div
          ref="progressEl"
          class="rv-progress"
          :class="{ disabled: !usable }"
          @pointerdown="onProgressDown"
          @pointermove="onProgressMove"
          @pointerup="onProgressUp"
          @pointercancel="onProgressUp"
        >
          <div class="buffered" :style="{ width: `${bufferedPct}%` }"></div>
          <div class="fill" :style="{ width: `${progressPct}%` }"></div>
          <span class="knob" :style="{ left: `${progressPct}%` }"></span>
        </div>
      </div>

      <!-- 底部时间轴：刻度尺 + 五轨道（指令/运动/Watcher/语音/帧样本） -->
      <ReplayTimelineTracks
        v-if="viewTimeline"
        :timeline="viewTimeline"
        :play-sec="playSec"
        :duration-s="durationS"
        :cut-bands="cutBands"
        :skip-cuts="skipCutBands"
        :video-skip-ranges="frameVideoSkipRanges"
        :events="systemEvents"
        @seek="seek"
        @select="selection = $event"
      />

      <!-- 时间对齐自检（2026-10-26）：每条轨道用的什么钟、误差多大，直接摆出来
           ——能不能「真的对上」是数据证明，不靠肉眼猜。 -->
      <details v-if="alignmentRows.length" class="rv-align" :open="alignOpen"
        @toggle="alignOpen = ($event.target as HTMLDetailsElement).open">
        <summary>
          {{ tr('时间对齐自检') }}
          <span class="align-summary">{{ alignmentSummary }}</span>
        </summary>
        <div class="align-rows">
          <div v-for="row in alignmentRows" :key="row.label" class="align-row">
            <span class="align-dot" :class="{ ok: row.ok, warn: !row.ok }"></span>
            <span class="align-label">{{ row.label }}</span>
            <span class="align-value">{{ row.value }}</span>
          </div>
          <p class="align-note">
            {{ tr('时钟基准：') }}{{ timeline?.alignment?.clock?.events }}。{{ timeline?.alignment?.clock?.motion }}{{ tr('。 视频定位：') }}{{ timeline?.alignment?.clock?.video }}。<br>
            {{ tr('时间轴/播放头是回放坐标（任务相对秒；有效动作模式为压缩坐标），不是统一硬件时钟； 各轨道按各自源/接收时间戳落点，不保证同一时刻严格落在同一根竖线上。 执行窗口只有「实测（measured）」是命令下发时钟直读，「推算（estimated）」不是实测。') }}
          </p>
        </div>
      </details>

      <!-- 帧级状态面板（F6）：当前帧 sample.json 的多钟对照 + 双臂底层真实读数。 -->
      <section v-if="frameMode" class="rv-framestate">
        <div class="detail-head">
          <strong>{{ tr('帧样本状态') }}</strong>
          <span class="muted small">{{ tr('sample.json 与帧同拍落盘——底层真实读数，非推算') }}</span>
          <div class="spacer" />
          <span v-if="currentFrame" class="muted small">{{ currentFrame.name }}</span>
        </div>
        <div v-if="frameStateLoading" class="muted small">{{ tr('读取 sample.json…') }}</div>
        <div v-else-if="frameStateError" class="muted small">
          {{ tr('无 sample.json（') }}{{ frameStateError }}{{ tr('）——帧图仍可回放，仅状态缺档。') }}
        </div>
        <template v-else-if="frameState">
          <div class="kv-grid">
            <div v-for="r in frameClockRows" :key="r.label" class="kv">
              <span>{{ r.label }}</span><code>{{ r.value }}</code>
            </div>
          </div>
          <div class="arms">
            <div v-for="arm in armRows" :key="arm.side" class="arm-col">
              <h4>
                {{ arm.side === 'left' ? tr('左臂') : tr('右臂') }}
                <span class="chip">{{ frameState.state.backend }}</span>
              </h4>
              <div v-for="r in arm.rows" :key="r.label" class="kv">
                <span>{{ r.label }}</span><code>{{ r.value }}</code>
              </div>
            </div>
          </div>
        </template>
      </section>

      <!-- 详情面板：时间轴选中项的完整信息 -->
      <section class="rv-detail">
        <div class="detail-head">
          <strong>{{ tr('详情') }}</strong>
          <span v-if="selection" class="muted">{{ tr('已同步跳转到该时刻') }}</span>
          <div class="spacer" />
          <button v-if="selection" class="ctl" @click="selection = null">{{ tr('关闭') }}</button>
        </div>

        <div v-if="!selection" class="placeholder">{{ emptySelectionHint() }}</div>

        <!-- Mails 详情（F12）：按真实邮件形态展开完整信封（信头/抄送/正文/
             子步台账/线程引用/原始信封）——正文与字段一律不可信文本插值。 -->
        <div v-else-if="selection.kind === 'mail'" class="detail-body">
          <MailEnvelopeView :node="selection.item" :rel-label="fmtClock(relSec(selection.item.at_ms))" />
        </div>

        <!-- 系统事件详情：统一事件流的一条（来源 / 等级 / 类型 / 对象 / 正文） -->
        <div v-else-if="selection.kind === 'system-event'" class="detail-body">
          <div class="detail-title">
            {{ tr('系统事件') }}
            <span class="chip">{{ selection.item.source }}</span>
            <span class="chip">{{ selection.item.level }}</span>
          </div>
          <p class="instruction-text">{{ selection.item.text }}</p>
          <div class="kv">
            <span>{{ tr('时刻') }}</span>
            <code>@{{ fmtClock(relSec(selection.item.at_ms ?? 0)) }} · {{ fmtWallMs(selection.item.at_ms ?? 0) }}</code>
          </div>
          <div class="kv"><span>{{ tr('类型') }}</span><code>{{ selection.item.kind }}</code></div>
          <div class="kv"><span>{{ tr('对象') }}</span><code>{{ selection.item.actor }}</code></div>
        </div>

        <!-- 指令详情：完整文本 / verdict / 纠偏次数 / 时间范围 -->
        <div v-else-if="selection.kind === 'instruction'" class="detail-body">
          <div class="detail-title">
            {{ tr('指令') }} {{ selection.item.index + 1 }}
            <span class="chip" :class="selection.item.verdict ?? 'unknown'">
              {{ selection.item.verdict ?? tr('未判定') }}
            </span>
            <span v-if="selection.item.corrections > 0" class="chip warn">{{ tr('纠偏') }} {{ selection.item.corrections }} {{ tr('次') }}</span>
          </div>
          <p class="instruction-text">{{ selection.item.text }}</p>
          <div class="kv">
            <span>{{ tr('范围') }}</span>
            <code>@{{ fmtClock(relSec(selection.item.start_ms)) }} – {{ fmtClock(relSec(selection.item.end_ms)) }}
              （{{ fmtSpanMs(selection.item.end_ms - selection.item.start_ms) }}）</code>
          </div>
          <div class="kv"><span>{{ tr('开始墙钟') }}</span><code>{{ fmtWallMs(selection.item.start_ms) }}</code></div>
        </div>

        <!-- 指令变更详情：请求 / 设备 ACK / 实测首条命令三个时刻分开呈现；
             旧/新原文与分类、竞态物理顺序、事件序列全部可见。 -->
        <div v-else-if="selection.kind === 'instruction-change'" class="detail-body change-detail">
          <div class="detail-title">
            {{ tr('指令变更') }}
            <span class="chip">{{ instructionChangeCategoryLabel(selection.item.category) }}</span>
            <span class="chip" :class="selection.item.status">
              {{ instructionChangeStatusLabel(selection.item.status) }}
            </span>
            <span v-if="selection.item.subtype" class="chip">
              {{ selection.item.subtype === 'enter' ? tr('进入纠偏') : selection.item.subtype === 'update' ? tr('纠偏更新') : tr('返回父任务') }}
            </span>
          </div>
          <div class="change-diff">
            <div class="kv"><span>{{ tr('旧指令') }}</span><code>{{ selection.item.old_text ?? '（旧记录未留存原文）' }}</code></div>
            <div class="kv"><span>{{ tr('新指令') }}</span><code>{{ selection.item.new_text ?? '（未记录/等待输入）' }}</code></div>
          </div>
          <div class="kv">
            <span>{{ tr('请求时刻') }}</span>
            <code>{{ instructionChangeTime(selection.item.requested_ms, selection.item.requested_time_source) }}</code>
          </div>
          <div class="kv">
            <span>{{ tr('设备 ACK') }}</span>
            <code>{{ instructionChangeTime(selection.item.applied_ms, selection.item.applied_time_source) }}</code>
          </div>
          <div class="kv">
            <span>{{ tr('实测生效') }}</span>
            <code>{{ instructionChangeTime(selection.item.effective_ms, selection.item.effective_time_source) }}</code>
          </div>
          <div v-if="selection.item.effective_end_ms != null" class="kv">
            <span>{{ tr('生效至') }}</span>
            <code>@{{ fmtClock(relSec(selection.item.effective_end_ms)) }} · {{ fmtWallMs(selection.item.effective_end_ms) }}</code>
          </div>
          <div v-if="selection.item.race" class="kv">
            <span>{{ tr('竞态物理顺序') }}</span>
            <code>
              {{ selection.item.race.physical_ms != null
                ? `旧候选命令 @${fmtClock(relSec(selection.item.race.physical_ms))}`
                  + (selection.item.race.physical_end_ms != null ? ` – ${fmtClock(relSec(selection.item.race.physical_end_ms))}` : '')
                : '旧候选提交与更新请求重叠，物理时刻未测得' }}
              · {{ selection.item.race.time_source
                ? instructionChangeTimeSourceLabel(selection.item.race.time_source) : '来源未知' }}
            </code>
          </div>
          <div v-if="selection.item.revision != null" class="kv">
            <span>Plan revision</span><code>{{ selection.item.revision }}</code>
          </div>
          <div v-if="selection.item.correction_episode != null" class="kv">
            <span>{{ tr('纠偏轮次') }}</span><code>{{ selection.item.correction_episode }}</code>
          </div>
          <div v-if="selection.item.parent_goal_id" class="kv">
            <span>{{ tr('父目标') }}</span><code>{{ selection.item.parent_goal_id }}</code>
          </div>
          <div v-if="selection.item.session_id" class="kv">
            <span>{{ tr('RTC 会话') }}</span><code>{{ selection.item.session_id }}</code>
          </div>
          <div v-if="selection.item.request_id" class="kv">
            <span>{{ tr('装载 request') }}</span><code>{{ selection.item.request_id }}</code>
          </div>
          <div class="kv"><span>{{ tr('来源') }}</span><code>{{ selection.item.source ?? '未知' }}{{ selection.item.reason ? ` · ${selection.item.reason}` : '' }}</code></div>
          <div v-if="selection.item.category_basis" class="kv">
            <span>{{ tr('分类依据') }}</span><code>{{ selection.item.category_basis }}</code>
          </div>
          <div class="kv"><span>{{ tr('生效计时') }}</span><code>{{ selection.item.timing === 'measured' ? '实测命令窗口' : '未知（未测得首条命令）' }}</code></div>
          <div v-if="selection.item.events.length" class="change-events">
            <div class="change-events-head">{{ tr('事件序列') }}</div>
            <div v-for="(event, index) in selection.item.events" :key="index" class="change-event-row">
              <span class="chip">{{ instructionChangeEventLabel(event.type) }}</span>
              <code>{{ instructionChangeTime(event.at_ms, event.time_source) }}</code>
              <span v-if="instructionChangeEventDetail(event)" class="muted">{{ instructionChangeEventDetail(event) }}</span>
            </div>
          </div>
        </div>

        <!-- Action 详情：字段 + 时间戳徽标 + 接管点级轨迹 + 回滚分叉树（主线 → 分叉点 → 人工段 → 模型恢复段 + 被放弃侧枝） -->
        <div v-else-if="selection.kind === 'action'" class="detail-body">
          <div class="detail-title">
            {{ selection.item.label }}
            <span class="chip" :class="selection.item.scheme">
              {{ selection.item.scheme === 'manual'
                 ? tr('人工遥操')
                 : selection.item.scheme === 'replay' ? tr('回放调整')
                 : selection.item.scheme === 'handoff' ? tr('人工处理（未操控）') : tr('模型驱动') }}
            </span>
            <span v-if="selection.item.rolled_back" class="chip warn">{{ tr('已否定·回退作废') }}</span>
            <!-- F3 徽标：轨迹时间戳的成色——底层实测 vs 请求时刻估算；
                 RTC 连续带部分实测/部分推算时明确标成 mixed，不冒充整段估算。 -->
            <span
              v-if="selection.item.timing"
              class="chip"
              :class="selection.item.timing === 'measured' ? 'complete' : 'warn'"
            >
              {{ selection.item.timing === 'measured'
                 ? tr('时间戳·底层实测')
                 : selection.item.timing === 'mixed'
                   ? tr('时间戳·混合（实测+推算）')
                   : tr('时间戳·估算') }}
            </span>
          </div>
          <div class="kv-grid">
            <div v-for="r in actionRows" :key="r.label" class="kv">
              <span>{{ r.label }}</span><code>{{ r.value }}</code>
            </div>
          </div>
          <div v-if="selection.item.rtc_chunks?.length" class="action-chunk-sources">
            <div class="detail-title sub">{{ tr('逐拍模型服务 URL') }}</div>
            <div v-for="(chunk, index) in selection.item.rtc_chunks" :key="index" class="kv">
              <span>Chunk {{ chunk.cycle ?? index + 1 }}</span>
              <code>{{ chunk.vla_uri ?? tr('未记录') }}</code>
            </div>
          </div>
          <!-- F13 人工处理（交接）段：这段时间操作员在说/写接管理由，理由点就
               落在段内——直接列出来，不用再去语音轨里翻。 -->
          <div v-if="actionHandoffReasons.length" class="voice-entry">
            <div class="detail-title sub">
              {{ tr('本段提交的接管理由') }}
              <span class="muted">{{ tr('接管受理 → 交权之间，机械臂原地悬停等理由') }}</span>
            </div>
            <div v-for="r in actionHandoffReasons" :key="r.key">
              <div class="kv-grid">
                <div class="kv">
                  <span>{{ tr('理由文本') }}</span><code>{{ r.text ?? '（无文本——仅录音留存）' }}</code>
                </div>
                <div class="kv">
                  <span>{{ tr('时刻') }}</span>
                  <code>{{ fmtWallMs(r.at_ms) }} · @{{ fmtClock(relSec(r.at_ms)) }}</code>
                </div>
              </div>
              <audio
                v-if="r.src"
                class="voice-audio"
                controls
                preload="metadata"
                :src="r.src"
              ></audio>
            </div>
          </div>
          <!-- F7 运动轨迹：全程双臂末端 XYZ 多通道大图（跟播放头，点击 seek）
               + 基座坐标系轨迹投影（俯视 X-Y / 正视 X-Z × 左/右臂，播放头亮点）。 -->
          <div v-if="motionCharts" class="motion-block">
            <div class="motion-head">
              <strong>{{ tr('运动轨迹 · 双臂末端 XYZ（基座坐标系）') }}</strong>
              <span class="muted small">
                {{ motionTotal }} {{ tr('点全程轨迹') }}{{ motionTotal > motionPoints.length ? tr(' · 显示抽样 {0} 点', { '0': motionPoints.length }) : '' }}
                {{ tr('（模型段 = 指令级轨迹 · 人工段 = 实测状态）') }}
              </span>
              <span v-if="motionReadout" class="chip motion-readout">
                ▶ @{{ fmtClock(playSec) }} {{ tr('左') }} {{ motionReadout.left }} {{ tr('· 右') }} {{ motionReadout.right }} m
              </span>
            </div>
            <div
              v-for="arm in motionCharts"
              :key="arm.key"
              class="motion-chart"
              :title="tr('{0}末端 XYZ 全程波形（点击图面 seek）', { '0': arm.label })"
              @click="onMotionChartClick"
            >
              <span class="mc-label">{{ tr(arm.label) }}</span>
              <svg class="mc-svg" viewBox="0 0 1 1" preserveAspectRatio="none">
                <path v-if="arm.x" :d="arm.x" class="mc-path ax-x" />
                <path v-if="arm.y" :d="arm.y" class="mc-path ax-y" />
                <path v-if="arm.z" :d="arm.z" class="mc-path ax-z" />
                <line
                  :x1="motionPlayFrac" :x2="motionPlayFrac" y1="0" y2="1"
                  class="mc-playhead"
                />
              </svg>
            </div>
            <div class="motion-legend">
              <span class="ax-x">x</span>
              <span class="ax-y">y</span>
              <span class="ax-z">z</span>
              <span class="muted small">
                0:00 → {{ fmtClock(durationS) }}{{ tr('（时间 →，纵轴每轴按全段范围归一、双臂共享；点击图面 seek）') }}
              </span>
            </div>
            <div v-if="motionPathPanels.length" class="path-grid">
              <div v-for="panel in motionPathPanels" :key="panel.key" class="path-panel">
                <span class="pp-label">{{ panel.label }}</span>
                <svg class="pp-svg" viewBox="0 0 1 1">
                  <path :d="panel.plot.d" class="pp-traj" vector-effect="non-scaling-stroke" />
                  <circle
                    v-if="panel.plot.start"
                    :cx="panel.plot.start.x" :cy="panel.plot.start.y" r="0.018"
                    class="pp-mark start"
                  />
                  <circle
                    v-if="panel.plot.end"
                    :cx="panel.plot.end.x" :cy="panel.plot.end.y" r="0.018"
                    class="pp-mark end"
                  />
                  <circle
                    v-if="panel.plot.play"
                    :cx="panel.plot.play.x" :cy="panel.plot.play.y" r="0.026"
                    class="pp-mark play"
                  />
                </svg>
                <span class="pp-range">
                  x {{ fmtMeters(panel.plot.aMin) }} ~ {{ fmtMeters(panel.plot.aMax) }} ·
                  {{ panel.key.startsWith('side') ? 'z' : 'y' }}
                  {{ fmtMeters(panel.plot.bMin) }} ~ {{ fmtMeters(panel.plot.bMax) }}
                </span>
              </div>
            </div>
            <div v-if="motionPathPanels.length" class="motion-legend">
              <span><i class="pp-dot start" />{{ tr('轨迹起点') }}</span>
              <span><i class="pp-dot end" />{{ tr('终点') }}</span>
              <span><i class="pp-dot play" />{{ tr('播放头位置（随播放移动）') }}</span>
              <span class="muted small">{{ tr('等比方格（米级比例不失真）') }}</span>
            </div>
          </div>
          <div class="tree">
            <div
              v-for="(row, i) in treeRows"
              :key="row.node.key"
              class="tree-row"
              :class="[row.node.kind, { dashed: row.node.dashed }]"
              :style="{ paddingLeft: `${row.depth * 20 + 8}px` }"
            >
              <span class="connector">{{ row.depth === 0 ? '' : row.last ? '└' : '├' }}</span>
              <span class="tree-label">{{ row.node.label }}</span>
              <span v-if="row.node.detail" class="tree-detail">{{ row.node.detail }}</span>
              <span v-if="i === 0" class="tree-hint">{{ tr('（树状分支：任务主线 → 分叉 → 接管 → 恢复）') }}</span>
            </div>
          </div>
        </div>

        <!-- Watcher 密集簇：胶囊点开后的成员清单（每行可再点开单事件详情） -->
        <div v-else-if="selection.kind === 'watcher-cluster'" class="detail-body">
          <div class="detail-title">
            {{ tr('Watcher 密集簇') }}
            <span class="chip">{{ selection.items.length }} {{ tr('个判定') }}</span>
            <span class="muted">@{{ fmtClock(relSec(selection.at_ms)) }} {{ tr('起') }}</span>
          </div>
          <p class="muted small">{{ tr('同一像素邻域内的') }} {{ selection.items.length }} {{ tr('次判定聚成一簇；点击任意一行跳到该时刻并展开单事件详情。') }}</p>
          <div class="cluster-list">
            <button
              v-for="r in clusterRows"
              :key="r.key"
              class="cluster-row"
              @click="openClusterMember(r.item)"
            >
              <span
                class="dot-mini"
                :class="[r.item.state ?? 'unknown', { human: r.item.judge === 'human_assist' || r.item.judge === 'human' }]"
              ></span>
              <code>{{ r.time }}</code>
              <span class="phase">{{ r.item.phase }}</span>
              <span class="state">{{ r.item.state ?? tr('未知') }}</span>
              <span class="reason">{{ r.item.reason ?? r.item.instruction ?? '' }}</span>
            </button>
          </div>
          <p class="muted small">{{ tr('状态分布：') }}{{ clusterDist || '—' }}</p>
        </div>

        <!-- Watcher 详情：图像行保持左腕 / Face / 右腕主轴；有 INITIAL 时与
             Face 上下对齐；文字行只承载结构化输出和必要元数据。（404 优雅隐藏） -->
        <div v-else-if="selection.kind === 'watcher'" class="detail-body">
          <!-- 结构化输出是判定摘要，置于标题下方作为横向摘要带；详细字段
               放到图片之后，避免左侧窄栏挤压四视图。 -->
          <div class="watcher-output-top">
            <div class="watcher-output-title">
              <span class="dt-title">{{ tr('结构化输出') }}</span>
              <span class="chip" :class="selection.item.state ?? 'unknown'">
                {{ selection.item.state ?? tr('未知 state') }}
              </span>
              <span v-if="selection.item.phase === 'watcher_stop' && selection.item.enforced === false" class="chip warn">{{ tr('影子模式') }}</span>
            </div>
            <div class="watcher-output-content">
              <template v-if="watcherOutputRows.length">
                <div v-for="r in watcherOutputRows" :key="r.label" class="kv">
                  <span>{{ r.label }}</span><code>{{ r.value }}</code>
                </div>
              </template>
              <span v-else class="muted small">{{ tr('无结构化输出') }}</span>
            </div>
          </div>
          <!-- 图像行 = 喂给模型判断的输入图像：有哪些显示哪些，不双重显示。
               CURRENT 三路（左腕/正面/右腕，与现场摆位一致）：判帧落盘
               （seqNNNN）在 → 模型看到的原图；没开 → 按绑定视频帧从 mp4
               抽（同一物理帧，像素单源）；再否则老包样本 JPEG。源内互斥，
               同一路只出一张；404/抽帧失败优雅隐藏。 -->
          <div
            class="dt-frames"
            :class="{
              'has-initial': initialFeed() && initialFeed() !== 'dead',
              'has-prev': prevFeed() && prevFeed() !== 'dead',
            }"
          >
            <template v-for="cam in CAM_ORDER" :key="`cur-${cam}`">
              <figure
                v-if="currentFeed(cam) && currentFeed(cam) !== 'dead'"
                :class="['dt-frame-card', `dt-frame-${cam}`]"
              >
                <div v-if="currentFeed(cam) === 'pending'" class="muted small frame-pending">{{ tr('抽帧中…') }}</div>
                <template v-else>
                  <img
                    :src="(currentFeed(cam) as { src: string }).src"
                    :alt="`CURRENT ${cam}`"
                    loading="lazy"
                    @error="(currentFeed(cam) as { via: string }).via === 'dump' ? markFrameFailed(`cur-dump-${cam}`) : markFrameFailed('bound-sample')"
                  />
                  <figcaption :title="`${feedCaption(cam)} · ${tr(FEED_SOURCE_TEXT[(currentFeed(cam) as FeedImage).via])}`">
                    {{ feedCaption(cam) }}
                  </figcaption>
                </template>
              </figure>
            </template>
            <!-- PREVIOUS 上一判定帧：本次判定真带了才显示（Link 2026-09-19
                 起固定携带，琥珀标签那张——读 PREVIOUS→CURRENT 的位移方向与
                 落定）。绑定帧抽帧为主（与模型快照同一物理帧），dump 兜底。 -->
            <figure
              v-if="prevFeed() && prevFeed() !== 'dead'"
              class="dt-frame-card dt-prev-card"
            >
              <div v-if="prevFeed() === 'pending'" class="muted small frame-pending">{{ tr('抽帧中…') }}</div>
              <template v-else>
                <img
                  :src="(prevFeed() as { src: string }).src"
                  :alt="tr('PREVIOUS 上一判定帧')"
                  loading="lazy"
                  @error="markFrameFailed('prev-dump')"
                />
                <figcaption
                  :title="tr('Face · PREVIOUS · 上一判定帧（一个判定周期前的参考，非当前画面） · {0}{1}{2}', { '0': tr(FEED_SOURCE_TEXT[(prevFeed() as FeedImage).via]), '1': selection.item.prev_video_binding ? tr(' · 绑定 {0}', { '0': selection.item.prev_video_binding }) : '', '2': selection.item.prev_binding_skew_ms != null ? tr(' · 偏差 ±{0}ms', { '0': selection.item.prev_binding_skew_ms }) : '' })"
                >
                  <span>{{ tr('Face · PREVIOUS · 上一判定帧') }}</span>
                  <button
                    v-if="prevAux && prevAux.sec != null"
                    class="ctl mini"
                    :title="tr('seek 到上一判定帧的中心时刻')"
                    @click="seekVideoFrameSec(prevAux.sec)"
                  >{{ tr('跳到上帧') }}</button>
                </figcaption>
              </template>
            </figure>
            <!-- INITIAL 目标起点参考：本次判定真带了才显示（Link 等方案的目标
                 face 对照，prompt 措辞「HISTORY,绝不代表当前画面」）——原
                 图优先，缺失回退视频同一物理帧抽帧。 -->
            <figure
              v-if="initialFeed() && initialFeed() !== 'dead'"
              class="dt-frame-card dt-initial-card"
            >
              <div v-if="initialFeed() === 'pending'" class="muted small frame-pending">{{ tr('抽帧中…') }}</div>
              <template v-else>
                <img
                  :src="(initialFeed() as { src: string }).src"
                  :alt="tr('INITIAL 起点参考帧')"
                  loading="lazy"
                  @error="markFrameFailed('initial-dump')"
                />
                <figcaption
                  :title="tr('Face · INITIAL · 起点参考/历史对照（非当前画面） · {0}', { '0': tr(FEED_SOURCE_TEXT[(initialFeed() as FeedImage).via]) })"
                >
                  <span>{{ tr('Face · INITIAL · 起点参考') }}</span>
                  <button
                    v-if="initialAux && initialAux.sec != null"
                    class="ctl mini"
                    :title="tr('seek 到首帧的中心时刻（播放头与三路视频同步跳到任务起点）')"
                    @click="seekVideoFrameSec(initialAux.sec)"
                  >{{ tr('跳到首帧') }}</button>
                </figcaption>
              </template>
            </figure>
            <div v-if="watcherFeedEmpty" class="muted small frames-empty">
              {{ tr('该判定没有可视的输入图像（未开启判帧落盘，且无可绑定的视频帧——时刻与指令仍为真值）。') }}
            </div>
          </div>
          <!-- 文字行：只保留 watcher_judge 字段，结构化输出已移到上方摘要带。 -->
          <div class="dt-text">
            <div class="dt-col">
              <h4>
                {{ selection.item.phase }}
                <span class="muted">@{{ fmtClock(relSec(selection.item.at_ms)) }}</span>
              </h4>
              <!-- 判定帧绑定/INITIAL/跳帧：独立徽标行（标题行只留状态，防止
                   窄栏时标题被挤成竖排单字）。档位的悬停释义见 bindingTitle。 -->
              <div class="meta-chips">
                <span
                  v-if="selection.item.video_binding && selection.item.video_binding !== 'none'"
                  class="chip complete"
                  :title="bindingTitle(selection.item.video_binding)"
                >
                  {{ tr('帧绑定') }} {{ selection.item.video_binding }}{{ selection.item.binding_skew_ms != null ? ` ±${selection.item.binding_skew_ms}ms` : '' }}
                </span>
                <span v-else-if="selection.item.video_binding === 'none'" class="chip warn" :title="bindingTitle('none')">{{ tr('帧未绑定') }}</span>
                <span
                  v-if="initialAux"
                  class="chip"
                  :title="tr('本判定带了目标起点参考帧（INITIAL，仅历史对照）——{0}', { '0': initialAux.item.initial_video_binding ? tr('绑定 {0}', { '0': initialAux.item.initial_video_binding }) : tr('未绑视频帧（尝试判帧落盘原图）') })"
                >{{ tr('带 INITIAL 首帧') }}</span>
                <span
                  v-if="prevAux"
                  class="chip"
                  :title="tr('本判定带了上一判定帧（PREVIOUS，读运动方向与落定）——{0}{1}', { '0': selection.item.prev_video_binding ? tr('绑定 {0}', { '0': selection.item.prev_video_binding }) : tr('未绑视频帧（尝试判帧落盘原图）'), '1': selection.item.prev_binding_skew_ms != null ? tr('，偏差 ±{0}ms', { '0': selection.item.prev_binding_skew_ms }) : '' })"
                >{{ tr('带 PREVIOUS 上帧') }}</span>
                <button
                  v-if="boundFrameAux"
                  class="ctl mini"
                  :title="tr('seek 到绑定帧的中心时刻（播放头与三路视频同步过去看图）')"
                  @click="seekBoundFrame(boundFrameAux)"
                >{{ tr('⏏ 跳到这一帧') }}</button>
              </div>
              <div class="kv-grid">
                <div v-for="r in watcherRows" :key="r.label" class="kv">
                  <span>{{ r.label }}</span><code>{{ r.value }}</code>
                </div>
              </div>
            </div>
          </div>
          <!-- 完整判定指令（prompt）：「模型当时被问了什么」——逐判文本落盘
               （seqNNNN_prompt.txt，模板代入终稿，含纠错状态行与过程记忆）；
               旧 run / 非 kimi 判定 = 404 隐藏。 -->
          <details v-if="judgePrompt" class="judge-prompt">
            <summary>{{ tr('完整判定指令（prompt）·') }} {{ judgePrompt.name }}</summary>
            <pre>{{ judgePrompt.text }}</pre>
          </details>
        </div>

        <!-- 语音详情（简化版：窗口交互）：窗口墙钟 + 归属条目（识别文本/时长），
             留存原始音频逐条直听（旧档无留存 = 不渲染播放器） -->
        <div v-else-if="selection.kind === 'voice'" class="detail-body">
          <div class="detail-title">
            {{ tr('语音') }}
            <span class="chip">{{ selection.segment.synthetic ? tr('语音记录') : tr('录音窗口') }}</span>
            <span v-if="voiceSummary" class="chip">{{ voiceSummary }}</span>
          </div>
          <div class="kv-grid">
            <div v-for="r in voiceRows" :key="r.label" class="kv">
              <span>{{ r.label }}</span><code>{{ r.value }}</code>
            </div>
          </div>
          <!-- 本窗口录音：按「实际录了几段」列——接管理由文本与同批留存 WAV 已配对
               成一条（原本一份录音在台账里占两行），重复上送合并但仍如实计数 -->
          <div v-for="e in voiceEntries" :key="e.key" class="voice-entry">
            <div class="detail-title sub">
              {{ e.title }}
              <span class="muted">{{ e.at }}</span>
            </div>
            <div class="kv-grid">
              <div v-for="r in e.rows" :key="r.label" class="kv">
                <span>{{ r.label }}</span><code>{{ r.value }}</code>
              </div>
            </div>
            <audio
              v-for="a in e.audios"
              :key="a.src"
              class="voice-audio"
              controls
              preload="metadata"
              :title="a.name"
              :src="a.src"
            ></audio>
          </div>
        </div>
      </section>
    </template>
  </section>
</template>

<style scoped>
.simulation-clock { color: var(--xr-info); background: var(--xr-surface-soft); border-color: var(--xr-info-line); }
.replay {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
  overflow-y: auto;
  padding: 10px 12px 14px;
  background: var(--xr-surface-soft);
  /* 内嵌页签区（替换而非浮层）：读作一整块「回看页」，与上方直播三视图留缝。 */
  border: 1px solid var(--xr-line-soft);
  border-radius: 8px;
}
.rv-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
/* 时间轴参与 .replay 纵向 flex 时禁止 shrink：详情面板撑高会把 lanes 压成
   0 高（坍塌后的刻度尺漂下去叠在详情「关闭」按钮上——点击被 tl-ruler 吃掉、
   seek 乱跳，而不是关详情）。内容总高超过面板时整页滚动已够用
   （.replay overflow-y auto），时间轴保持原高谁也不压。 */
.replay > .tl {
  flex-shrink: 0;
}
/* 语音详情：留存原始音频的播放器（一整行，紧贴字段格下） */
.voice-audio {
  display: block;
  width: 100%;
  margin-top: 8px;
  height: 32px;
}
/* 返回主按钮：居左且与界面其他小号控件拉开档位（指引性诉求「返回明显一点」）。 */
.ctl.back {
  background: var(--xr-action-fill);
  color: #fff;
  border-color: var(--xr-action);
  font-size: var(--xr-fs-title);
  font-weight: 700;
  padding: 6px 16px;
  border-radius: 7px;
}
.ctl.back:hover {
  background: var(--xr-action-strong);
  border-color: var(--xr-action-strong);
}
h3 {
  margin: 0;
  font-size: var(--xr-fs-title);
  color: var(--xr-text-soft);
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.task {
  font-size: var(--xr-fs-caption);
  color: var(--xr-action);
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-soft);
  border-radius: 4px;
  padding: 1px 6px;
}
.chip {
  font-size: var(--xr-fs-micro);
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--xr-line-strong);
  color: var(--xr-text-soft);
  white-space: nowrap;
}
.chip.playlist {
  color: var(--xr-action-strong);
  border-color: var(--xr-info-line);
  background: var(--xr-surface-soft);
}
.chip.complete { color: var(--xr-ok-strong); border-color: var(--xr-ok-line); background: var(--xr-surface-soft); }
.chip.error { color: var(--xr-danger); border-color: var(--xr-danger-line); background: var(--xr-danger-surface); }
.chip.incomplete, .chip.mistake, .chip.warn { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
.chip.ongoing { color: var(--xr-action-strong); border-color: var(--xr-info-line); background: var(--xr-surface-soft); }
.chip.unknown { color: var(--xr-text-2); }
.chip.model { color: var(--xr-action-strong); border-color: var(--xr-info-line); background: var(--xr-info-surface); }
.chip.manual { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
/* F8：回放调整段徽标（青灰，与时间轴 replay 段同色） */
.chip.replay { color: var(--xr-accent-teal); border-color: var(--xr-teal-line); background: var(--xr-teal-surface); }
/* F9：有效动作模式提示（隐藏段计数 + 压缩坐标声明） */
.chip.compact-note { color: var(--xr-accent-teal); border-color: var(--xr-teal-line); background: var(--xr-teal-surface); }
/* 人工处理（交接）段徽标：与回放调整段同款青绿（非人工操控数据）。 */
.chip.handoff { color: var(--xr-accent-teal); border-color: var(--xr-teal-line); background: var(--xr-teal-surface); }
/* 连贯跳过徽标：预缓冲等待 / 刚跳过一段（青=正常，橙=兜底告警）。 */
.chip.skip-note { color: var(--xr-accent-teal); border-color: var(--xr-teal-line); background: var(--xr-teal-surface); }
.chip.skip-warn { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
.muted {
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-caption);
}
.small { font-size: var(--xr-fs-caption); }
.spacer { flex: 1; }
.dl {
  color: var(--xr-action);
  font-size: var(--xr-fs-caption);
  padding: 2px 6px;
}
.ctl {
  background: var(--xr-surface);
  border: 1px solid var(--xr-line-control);
  border-radius: 6px;
  padding: 4px 10px;
  color: var(--xr-text-soft);
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.ctl:hover:not(:disabled) { border-color: var(--xr-text-3); }
.ctl:disabled { opacity: 0.45; cursor: default; }
.ctl.primary {
  color: var(--xr-action-strong);
  border-color: var(--xr-info-line);
  background: var(--xr-surface-soft);
}
.ctl.small {
  padding: 2px 8px;
  font-size: var(--xr-fs-caption);
}
.rv-segnav {
  display: flex;
  align-items: center;
  gap: 8px;
}
/* 厂商 bag 条：数采主档的完整性/上传操作行 */
.rv-vendor {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 8px;
  background: var(--xr-surface-2);
  font-size: var(--xr-fs-body);
}
.rv-vendor code { font-size: var(--xr-fs-caption); color: var(--xr-text-soft); }
.rv-vendor .spacer { flex: 1; }

/* 云端对象地址（done 后出现）：等宽截断展示，title 悬浮全文，复制按钮带走。 */
.remote-url {
  max-width: 340px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  direction: rtl;   /* 截尾但露出对象名一头 */
  text-align: left;
}

/* 上传进度条（固定标准轨道）：填充宽=百分比，≥500ms 数据跳变由 transition
 * 补间成连续动画；颜色随状态（绿=完 / 蓝条纹=传中 / 琥珀=排队 / 红=失败）。 */
.up-track {
  position: relative;
  width: 180px;
  height: 10px;
  border-radius: var(--xr-radius-xs);
  background: var(--xr-line-soft);
  overflow: hidden;
  flex: none;
}
.up-bar {
  height: 100%;
  width: 0;
  border-radius: var(--xr-radius-xs);
  background: var(--xr-text-3);
  transition: width 0.8s ease;
}
.up-done .up-bar { background: var(--xr-ok); }
.up-uploading .up-bar {
  background: repeating-linear-gradient(45deg, rgba(37, 99, 235, 0.85) 0 6px, rgba(37, 99, 235, 0.45) 6px 12px);
}
.up-pending .up-bar { background: #d97706; }
.up-failed .up-bar { background: var(--xr-danger-strong); }

/* 本任务上传控制 + 队列暂停按钮（2026-09-18，与一键上传同排）：
 * 取消=琥珀、续传=琥珀描边、重试=蓝、取消排队=灰；paused 态压暗。 */
.rv-vendor .ctl.is-orange {
  border-color: var(--xr-warn-line);
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
}
.rv-vendor .ctl.is-blue {
  border-color: var(--xr-info-line);
  background: var(--xr-surface-soft);
  color: var(--xr-action-strong);
}
.rv-vendor .ctl.is-gray {
  border-color: var(--xr-line);
  background: var(--xr-surface-soft);
  color: var(--xr-text-soft);
}
.rv-vendor .ctl.is-red {
  border-color: var(--xr-danger-line);
  background: var(--xr-surface-soft);
  color: var(--xr-danger);
}
.placeholder {
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-body);
  padding: 24px 0;
  text-align: center;
}
.err-text { color: var(--xr-danger); }

/* ── 三视图（与 CameraWall 同款几何：3fr/4fr/3fr；4:3/16:9/4:3） ── */
.rv-videos {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 4fr) minmax(0, 3fr);
  gap: 10px;
}
/* 录制健康档提示行（2026-09）：只在异常时出现，一行内可换行；悬停给全量数字。 */
.rv-health {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin: 0 0 8px;
  padding: 5px 9px;
  border: 1px solid var(--xr-warn-line);
  border-radius: 6px;
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  font-size: var(--xr-fs-body);
  line-height: 1.5;
}
.rv-health-dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #f59e0b;
}
.rv-tile {
  margin: 0;
  min-width: 0;
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.rv-tile video {
  width: 100%;
  display: block;
  aspect-ratio: 4 / 3;
  object-fit: contain;
  background: #0f172a;
}
.rv-tile.face video { aspect-ratio: 16 / 9; }
/* 帧级视图（F6）：样本 JPEG 与视频同几何（4:3/16:9、letterbox），frame 容器
   供帧号徽标做定位坐标系。 */
.rv-tile .frame { position: relative; }
.rv-tile .frame-img {
  width: 100%;
  display: block;
  aspect-ratio: 4 / 3;
  object-fit: contain;
  background: #0f172a;
}
.rv-tile.face .frame-img { aspect-ratio: 16 / 9; }
/* 连贯跳过的 A/B 双槽：a 槽在文档流里撑起画面尺寸（off 时用 visibility 隐藏，
   布局不塌），b 槽绝对定位叠在同一 .frame 上——换槽只是互换两槽可见性，零等待。 */
.rv-tile .frame .rv-slot.off { visibility: hidden; }
.rv-tile .frame .rv-slot.standby {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: contain;
}
.frame-badge {
  position: absolute;
  left: 6px;
  bottom: 6px;
  padding: 2px 7px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.72);
  color: var(--xr-line-soft);
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-micro);
  line-height: 1.4;
  pointer-events: none;
}
.no-video {
  aspect-ratio: 4 / 3;
  display: grid;
  place-items: center;
  padding: 0 12px;
  text-align: center;
  color: var(--xr-text-3);
  font-size: var(--xr-fs-caption);
  background: repeating-linear-gradient(45deg, var(--xr-surface), var(--xr-surface) 8px, var(--xr-surface-soft) 8px, var(--xr-surface-soft) 16px);
  border-bottom: 1px solid var(--xr-line-soft);
}
.rv-tile.face .no-video { aspect-ratio: 16 / 9; }
figcaption {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 8px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-soft);
}
figcaption code {
  color: var(--xr-text-2);
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-micro);
}

/* ── 统一控制条 ── */
.rv-controls {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.rv-row-ctl {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
/* 进度条与下方时间轴轨道严格 1:1 对齐：左 72px = .tl-labels(64) + tl-body
   gap(8)；右 8px = tl-body 右内边距。任何同行向右占位的控件（时钟/倍速）
   都会把进度条压短对不上刻度——故全部放第一行。时间轴布局改动需同步。 */
.rv-progress {
  position: relative;
  min-width: 200px;
  height: 8px;
  margin-left: 72px;
  margin-right: 8px;
  border-radius: 999px;
  background: var(--xr-line-soft);
  cursor: pointer;
  touch-action: none;
}
.rv-progress.disabled { cursor: default; }
/* 预缓冲阴影：轨道灰(#e2e8f0)与已播蓝之间的浅蓝层；DOM 序在 fill 之前，
 *  不抢已播段与 knob 的层级。远程打开页面时它就是「网络预取到哪儿」的读数。 */
.rv-progress .buffered {
  position: absolute;
  inset: 0 auto 0 0;
  border-radius: 999px;
  background: rgba(37, 99, 235, 0.22);
}
.rv-progress .fill {
  position: absolute;
  inset: 0 auto 0 0;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--xr-action), var(--xr-action-strong));
}
.rv-progress .knob {
  position: absolute;
  top: 50%;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: #fff;
  border: 2px solid var(--xr-action-strong);
  transform: translate(-50%, -50%);
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.25);
}
.clock {
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-soft);
  white-space: nowrap;
}
.rate {
  border: 1px solid var(--xr-line-control);
  border-radius: 6px;
  padding: 3px 6px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-soft);
  background: var(--xr-surface);
}

/* ── 详情面板 ── */
.rv-detail {
  border: 1px solid var(--xr-line-strong);
  border-radius: 6px;
  background: var(--xr-surface);
  padding: 8px 10px 10px;
}
.detail-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
}
.detail-head strong {
  font-size: var(--xr-fs-body);
  color: var(--xr-text-soft);
}
.detail-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  color: var(--xr-text-strong);
  margin-bottom: 6px;
  flex-wrap: wrap;
}
/* 语音详情：窗口下逐条归属条目（识别/接管录音）的子标题，与窗口主标题拉开档位 */
.detail-title.sub {
  font-weight: 600;
  margin-bottom: 4px;
}
.voice-entry {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--xr-line);
}
.instruction-text {
  margin: 0 0 8px;
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  line-height: 1.6;
  word-break: break-all;
  white-space: pre-wrap;
}
.kv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 2px 16px;
}
.kv {
  display: flex;
  gap: 8px;
  font-size: var(--xr-fs-caption);
  line-height: 1.7;
  min-width: 0;
}
.kv > span {
  flex: none;
  width: 72px;  /* 「直接放置证据」5 字不折行 */
  color: var(--xr-text-3);
}
.kv code {
  color: var(--xr-text-strong);
  word-break: break-all;
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-caption);
}
.action-chunk-sources {
  margin-top: 10px;
}
/* 指令变更详情：旧/新原文并排，事件序列按发生顺序列出（请求 → 竞态 →
   ACK → 实测首个命令窗口）。 */
.change-diff {
  margin: 4px 0 6px;
  padding: 6px 8px;
  border: 1px dashed var(--xr-violet-line);
  border-radius: 6px;
  background: var(--xr-surface);
}
.change-events {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--xr-line);
}
.change-events-head {
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-3);
  margin-bottom: 4px;
}
.change-event-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  padding: 2px 0;
  font-size: var(--xr-fs-caption);
}
.change-event-row code { color: var(--xr-text-strong); font-family: ui-monospace, monospace; }
.chip.applied { color: var(--xr-ok-strong); border-color: var(--xr-ok-line); background: var(--xr-surface-soft); }
.chip.pending { color: var(--xr-warn); border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
.chip.cancelled, .chip.degraded { color: var(--xr-danger); border-color: var(--xr-danger-line); background: var(--xr-danger-surface); }
/* ── Watcher 详情：三视图保持 Face 中置；有 INITIAL 时，首帧与 CURRENT
   Face 上下叠放在同一中轴，两侧腕视跨两行对齐。图片是主视觉，说明收敛为
   轻量字幕，详细来源放在 title/元数据里。 ── */
.dt-frames {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 4fr) minmax(0, 3fr);
  gap: 8px;
  margin: 2px 0 10px;
  align-items: stretch;
}
.dt-frame-card {
  margin: 0;
  display: flex;
  flex-direction: column;
  height: auto;
  min-width: 0;
  padding: 0;
  background: transparent;
  overflow: visible;
}
.dt-frame-card img {
  display: block;
  width: 100%;
  height: auto;
  flex: 0 0 auto;
  max-width: 100%;
  object-fit: contain;
  background: transparent;
  border: 1px solid var(--xr-line);
  border-radius: 8px;
}
.dt-frame-card figcaption {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 22px;
  padding: 3px 2px 0;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-micro);
  line-height: 1.2;
  text-align: center;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.dt-frame-card figcaption span {
  overflow: hidden;
  text-overflow: ellipsis;
}
.dt-frames .dt-frame-left { grid-column: 1; }
.dt-frames .dt-frame-front { grid-column: 2; }
.dt-frames .dt-frame-right { grid-column: 3; }
.dt-frames.has-initial {
  grid-template-rows: repeat(2, minmax(112px, 1fr));
}
.dt-frames.has-initial .dt-frame-card {
  height: auto;
}
.dt-frames.has-initial .dt-frame-left,
.dt-frames.has-initial .dt-frame-right {
  grid-row: 1 / span 2;
  align-self: center;
}
.dt-frames.has-initial .dt-frame-front {
  grid-column: 2;
  grid-row: 1;
}
.dt-frames.has-initial .dt-initial-card {
  grid-column: 2;
  grid-row: 2;
}
.dt-initial-card img {
  border-color: var(--xr-pink-100);
}
/* PREVIOUS 上一判定帧（琥珀）：前视列、CURRENT 与 INITIAL 之间。 */
.dt-frames .dt-prev-card {
  grid-column: 2;
  grid-row: 2;
}
.dt-frames.has-prev:not(.has-initial) {
  grid-template-rows: repeat(2, minmax(112px, 1fr));
}
.dt-frames.has-prev:not(.has-initial) .dt-frame-left,
.dt-frames.has-prev:not(.has-initial) .dt-frame-right {
  grid-row: 1 / span 2;
  align-self: center;
}
.dt-frames.has-prev.has-initial {
  grid-template-rows: repeat(3, minmax(96px, 1fr));
}
.dt-frames.has-prev.has-initial .dt-frame-left,
.dt-frames.has-prev.has-initial .dt-frame-right {
  grid-row: 1 / span 3;
}
.dt-frames.has-prev.has-initial .dt-initial-card {
  grid-row: 3;
}
.dt-prev-card img {
  border-color: var(--xr-warn-line);
}
.dt-frame-card .ctl.mini {
  flex: none;
  font-size: var(--xr-fs-micro);
  padding: 2px 6px;
}
.frames-empty {
  grid-column: 1 / -1;
}
/* 绑定帧抽帧中的占位（与图同格，不跳版式） */
.frame-pending {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 1 1 auto;
  min-height: 0;
  background: var(--xr-surface-soft);
  border: 1px dashed var(--xr-info-line);
  border-radius: 8px;
}
/* 帧绑定/INITIAL/跳帧徽标行（md 小字号，窄栏自然折两行） */
.meta-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin: 0 0 8px;
}
.dt-col h4 .dt-title {
  white-space: nowrap;
}
/* 「跳到这一帧」内嵌于徽标行的小按钮 */
.ctl.mini {
  font-size: var(--xr-fs-caption);
  padding: 1px 8px;
  border: 1px solid var(--xr-info-line);
  background: var(--xr-surface-soft);
  color: var(--xr-action-strong);
  border-radius: 999px;
  cursor: pointer;
  white-space: nowrap;
}
.ctl.mini:hover {
  background: var(--xr-info-surface);
}
/* 完整判定指令（prompt）：整宽折叠块，等宽 + 自动换行 */
.judge-prompt {
  margin-top: 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface-2);
}
.judge-prompt summary {
  cursor: pointer;
  padding: 6px 10px;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  color: var(--xr-text-soft);
  user-select: none;
}
.judge-prompt pre {
  margin: 0;
  padding: 8px 12px 10px;
  max-height: 320px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--xr-text-strong);
  border-top: 1px dashed var(--xr-line-soft);
}
.dt-text {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
  align-items: start;
}
.watcher-output-top {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
  margin: 0 0 10px;
  padding: 8px 12px;
  border: 1px solid var(--xr-info-line);
  border-left: 3px solid #2f6bff;
  border-radius: var(--xr-radius-sm);
  background: linear-gradient(100deg, var(--xr-surface), var(--xr-surface));
}
.watcher-output-title {
  display: flex;
  align-items: center;
  gap: 7px;
  flex: none;
  color: var(--xr-info);
  font-size: var(--xr-fs-caption);
  font-weight: 800;
  white-space: nowrap;
}
.watcher-output-content {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 16px;
  min-width: 0;
  flex: 1;
}
.watcher-output-content .kv {
  line-height: 1.45;
  font-size: 10.5px;
}
.watcher-output-content .kv > span {
  width: auto;
  color: var(--xr-info);
}
.watcher-output-content .kv code {
  max-width: 30ch;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--xr-info);
  font-size: 10.5px;
}
.dt-col {
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  padding: 8px 10px 10px;
  min-width: 0;
}
.dt-col h4 {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 6px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  white-space: nowrap;
}
.dt-col h4 .muted {
  font-weight: 400;
  letter-spacing: 0;
  text-transform: none;
}
@media (max-width: 720px) {
  .dt-frames { gap: 5px; }
  .dt-frames.has-initial { grid-template-rows: repeat(2, minmax(88px, 1fr)); }
  .dt-frames.has-prev.has-initial { grid-template-rows: repeat(3, minmax(76px, 1fr)); }
  .dt-frame-card figcaption { font-size: var(--xr-fs-micro); }
  .dt-text { grid-template-columns: 1fr; }
  .watcher-output-top { align-items: flex-start; flex-direction: column; gap: 5px; }
}

/* ── 画面轨迹叠加（F8）：face 视图开关 + 手眼投影层 ── */
.traj-toggle {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 6;
  padding: 2px 8px;
  border: 1px solid rgba(148, 163, 184, 0.55);
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.62);
  color: var(--xr-line-control);
  font-size: var(--xr-fs-caption);
  cursor: pointer;
}
.traj-toggle:hover { background: rgba(15, 23, 42, 0.8); }
.traj-toggle.on {
  background: rgba(29, 78, 216, 0.85);
  border-color: var(--xr-info-line);
  color: #eff6ff;
}
.traj-overlay {
  position: absolute;
  inset: 0;
  margin: auto;          /* 内容宽高比锁盒在 letterbox 容器里居中 */
  max-width: 100%;
  max-height: 100%;
  z-index: 5;
  pointer-events: none; /* 叠加层不挡视频 hover/进度操作 */
}
.traj-overlay svg { width: 100%; height: 100%; display: block; }
.tjo {
  fill: none;
  vector-effect: non-scaling-stroke;
  stroke-linejoin: round;
  stroke-linecap: round;
}
.tjo.ghost { stroke-width: 1.4; opacity: 0.35; stroke-dasharray: 1 4; }
.tjo.live { stroke-width: 2.6; opacity: 0.95; }
.tjo.arm-left { stroke: #3b82f6; }
.tjo.arm-right { stroke: #ef4444; }
.tjd { stroke: #fff; stroke-width: 2; vector-effect: non-scaling-stroke; }
.tjd.arm-left { fill: #3b82f6; }
.tjd.arm-right { fill: #ef4444; }

/* ── 帧级状态面板（F6）：多钟对照 + 双臂底层读数（与详情面板同款卡片语言） ── */
.rv-framestate {
  border: 1px solid var(--xr-line-soft);
  border-radius: 8px;
  background: var(--xr-surface);
  padding: 8px 10px 10px;
}
.rv-framestate .detail-head { margin-bottom: 6px; }
.arms {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
  gap: 10px;
  margin-top: 8px;
}
.arm-col {
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  padding: 8px 10px 10px;
  min-width: 0;
}
.arm-col h4 {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 6px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-2);
}

/* ── 运动轨迹可视化（F7）：全程多通道大图 + 基座系轨迹投影 ── */
.motion-block {
  margin: 4px 0 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  padding: 8px 10px;
}
.motion-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-soft);
  flex-wrap: wrap;
}
.chip.motion-readout {
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-micro);
  background: var(--xr-surface-soft);
  border: 1px solid var(--xr-info-line);
  color: var(--xr-action-strong);
  border-radius: 4px;
  padding: 1px 6px;
}
.motion-chart {
  position: relative;
  display: flex;
  align-items: stretch;
  gap: 6px;
  margin: 2px 0;
  cursor: pointer;
}
.mc-label {
  flex: none;
  width: 28px;
  align-self: center;
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  color: var(--xr-text-2);
}
.mc-svg {
  display: block;
  flex: 1;
  height: 64px;
  background:
    linear-gradient(var(--xr-surface-soft) 1px, transparent 1px) 0 0 / 100% 16px,
    var(--xr-surface);
  border: 1px solid var(--xr-line-soft);
  border-radius: 4px;
}
.mc-path {
  fill: none;
  stroke-width: 1;
  vector-effect: non-scaling-stroke;
}
.mc-path.ax-x { stroke: var(--xr-action); }
.mc-path.ax-y { stroke: #d97706; }
.mc-path.ax-z { stroke: var(--xr-ok); }
.mc-playhead {
  stroke: var(--xr-action-strong);
  stroke-width: 1.2;
  vector-effect: non-scaling-stroke;
  pointer-events: none;
}
.motion-legend {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 3px 0 6px;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-2);
  flex-wrap: wrap;
}
.motion-legend .ax-x { color: var(--xr-action); font-weight: 700; }
.motion-legend .ax-y { color: var(--xr-warn); font-weight: 700; }
.motion-legend .ax-z { color: var(--xr-ok); font-weight: 700; }
/* 轨迹投影 2×2（俯视/正视 × 左/右臂）：正方形 svg，等比缩放由
   motionPathPlot 内部做完——viewBox 0..1 直接吃。 */
.path-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 180px), 1fr));
  gap: 8px;
  margin: 4px 0 2px;
}
.path-panel {
  display: flex;
  flex-direction: column;
  gap: 2px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface);
  padding: 6px;
}
.pp-label {
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  color: var(--xr-text-soft);
}
.pp-svg {
  display: block;
  width: 100%;
  aspect-ratio: 1 / 1;
  background:
    linear-gradient(var(--xr-surface-soft) 1px, transparent 1px) 0 0 / 100% 25%,
    linear-gradient(90deg, var(--xr-surface-soft) 1px, transparent 1px) 0 0 / 25% 100%,
    var(--xr-surface);
  border: 1px solid var(--xr-line-soft);
  border-radius: 4px;
}
.pp-traj {
  fill: none;
  stroke: #475569;
  stroke-width: 1.1;
  opacity: 0.85;
}
.pp-mark { stroke: #fff; stroke-width: 0.008; }
.pp-mark.start { fill: var(--xr-ok); }
.pp-mark.end { fill: #d97706; }
.pp-mark.play { fill: var(--xr-action); }
.pp-range {
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  font-family: ui-monospace, monospace;
}
.pp-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-right: 3px;
  vertical-align: -1px;
}
.pp-dot.start { background: var(--xr-ok); }
.pp-dot.end { background: #d97706; }
.pp-dot.play { background: var(--xr-action); }

/* ── Watcher 密集簇成员清单（胶囊点开后的可点行） ── */
.cluster-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 4px 0 6px;
}
.cluster-row {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 4px;
  background: var(--xr-surface);
  padding: 3px 8px;
  font-size: var(--xr-fs-caption);
  cursor: pointer;
  text-align: left;
  min-width: 0;
}
.cluster-row:hover {
  border-color: var(--xr-info-line);
  background: var(--xr-surface-2);
}
.cluster-row code {
  flex: none;
  font-size: var(--xr-fs-micro);
}
.cluster-row .phase {
  flex: none;
  color: var(--xr-text-strong);
}
.cluster-row .state {
  flex: none;
  color: var(--xr-text-2);
}
.cluster-row .reason {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--xr-text-3);
}
.dot-mini {
  flex: none;
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.dot-mini.ongoing { background: var(--xr-action); }
.dot-mini.complete { background: var(--xr-ok); }
.dot-mini.mistake { background: #d97706; }
.dot-mini.error { background: var(--xr-danger-strong); }
.dot-mini.unknown { background: var(--xr-text-3); }
/* 簇成员行里的人工判定点同样菱形化（与时间轴轨道同一读法）。 */
.dot-mini.human {
  border-radius: var(--xr-radius-xs);
  transform: rotate(45deg);
}

/* Action 分叉树 */
.tree {
  margin-top: 8px;
  padding: 6px 4px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 6px;
  background: var(--xr-surface-2);
}
.tree-row {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: var(--xr-fs-caption);
  line-height: 1.9;
  flex-wrap: wrap;
}
.tree-row .connector {
  color: var(--xr-text-3);
  flex: none;
}
.tree-label {
  font-weight: 700;
  white-space: nowrap;
}
.tree-detail {
  color: var(--xr-text-2);
  word-break: break-all;
}
.tree-hint {
  color: var(--xr-text-3);
  font-size: var(--xr-fs-micro);
}
.tree-row.mainline .tree-label { color: var(--xr-action-strong); }
.tree-row.fork .tree-label { color: var(--xr-warn); }
.tree-row.manual .tree-label { color: var(--xr-warn); }
.tree-row.replay .tree-label { color: var(--xr-accent-teal); }
.tree-row.resumed .tree-label { color: var(--xr-ok-strong); }
.tree-row.abandoned .tree-label { color: var(--xr-text-3); font-weight: 400; }
/* 虚线节点：被放弃的原始轨迹侧枝（点级数据未归档） */
.tree-row.dashed {
  border: 1px dashed var(--xr-line-control);
  border-radius: 4px;
  background: var(--xr-surface);
  margin: 2px 0 2px 20px;
  padding-right: 6px;
}

/* 时间对齐自检面板 */
.rv-align { margin: 8px 0 2px; border: 1px solid var(--xr-line-soft); border-radius: 6px; background: var(--xr-surface); }
.rv-align > summary { display: flex; align-items: center; gap: 8px; padding: 6px 10px; color: var(--xr-text-2); font-size: 12px; font-weight: 600; cursor: pointer; }
.rv-align > summary::marker { color: var(--xr-text-3); }
.align-summary { font-weight: 400; color: var(--xr-text-3); font-size: 11px; }
.align-rows { padding: 2px 10px 8px; display: flex; flex-direction: column; gap: 4px; }
.align-row { display: flex; align-items: baseline; gap: 8px; font-size: 11px; color: var(--xr-text-2); }
.align-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; transform: translateY(-1px); }
.align-dot.ok { background: var(--xr-ok); }
.align-dot.warn { background: #d97706; }
.align-label { flex: none; width: 74px; color: var(--xr-text-3); }
.align-value { color: var(--xr-text-strong); }
.align-note { margin: 6px 0 0; color: var(--xr-text-3); font-size: 10px; line-height: 1.5; }
</style>
