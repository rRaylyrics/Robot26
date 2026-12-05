<script setup lang="ts">
import { addTraffic, payloadBytes, videoTrafficMeter } from '../netStats';
import { t as tr } from '../i18n';
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import type {
  CerebellumClient,
  GroundingCamera,
  GroundingCapture,
  GroundingDocument,
  GroundingLatest,
  GroundingView,
  GroundingViewSubmission,
  System0StatePayload,
  System0Machine,
  Snapshot,
} from '../api';
import { useDocumentVisible, usePoller } from '../polling';
import { resolveWhepSessionUrl, whepOffer } from '../whep';
import { useRapPreview } from '../rapPreview';
import type { FlowState } from '../flowState';
import GroundingDialog from './GroundingDialog.vue';
import RunStatusStrip from './RunStatusStrip.vue';
import { system0Cameras, mediaSelectionKey } from '../system0Media';
import { system0ExecutionProfile } from '../system0Execution';
import { cameraViewLabel, orderedCameraViews, type CameraLayout, type CameraView } from '../cameraViews';
import { useCameraTileDrag } from '../cameraTileDrag';

const props = withDefaults(defineProps<{
  client: CerebellumClient; // retained for the parent component API
  busy: boolean;
  layout?: CameraLayout;
  cameraIds?: string[];
  reorderable?: boolean;
  showCameraNames?: boolean;
  showCameraFps?: boolean;
  showAnnotationButton?: boolean;
  statusTarget?: HTMLElement | string;
  composerStatusTarget?: HTMLElement;
  /** Explicit device inspector: read-only media, independent of the executor. */
  preview?: System0Machine | null;
  /** Release media subscriptions while another source is loading or hidden. */
  active?: boolean;
  /** 冻结标注结果（GroundingCapture → GroundingDocument 流程），随 /run 以 grounding_id 绑定。 */
  grounding?: GroundingDocument | null;
  /** The exact command currently sent to the VLA, shown in the camera header. */
  activeInstruction?: string | null;
  /** Live task id (snapshot.active_task_id) — the SAM3 grounding overlay only
   *  follows the RUNNING task; reviewing a finished task shows no overlay. */
  activeTaskId?: string | null;
  /** Selected execution layer owns both motion/obs and the optional WHEP base. */
  system0?: System0StatePayload | null;
  /** 录制计时（头部「当前录制时间」大号绿色计时器）：run 进行中 = 数据包录制
   *  进行中（快照 active_recording；老服务器缺键时 App 按 busy 推导）。 */
  recording?: boolean;
  recordingClock?: Snapshot['recording_clock'];
  /** 本 run 勾选「录制视频」（数据包外还落视频媒体那一路；悬停提示用）。
   *  null = 老服务器无此键，视频路状态未知（不误报「未勾选」）。 */
  recordVideo?: boolean | null;
  /** run 起点（unix 秒，快照 started_at）——计时从 00:00 起算。 */
  startedAt?: number | null;
  /** 本 run 勾了「跳过任务暂停」（快照 active_record_skip_pause；null = 老
   *  服务器无此键）。勾了 → 暂停期间不计入录制时长，计时器随之冻结。 */
  recordSkipPause?: boolean | null;
  /** 暂停哨兵（快照 paused）。仅在 recordSkipPause 为真时影响计时。 */
  paused?: boolean;
  /** 系统状态提示牌（录制时间旁）：流程状态由 flowState.ts 从快照推导。 */
  flow?: FlowState | null;
}>(), { active: true, showCameraNames: true, showCameraFps: true });

const emit = defineEmits<{
  (e: 'grounding', grounding: GroundingDocument | null): void;
  (e: 'reorder', source: string, target: string): void;
}>();

const mediaSource = computed(() => props.preview ? {
  execution: props.preview.id, motion_addr: props.preview.address,
  camera_streams: props.preview.camera_streams ?? [],
} : props.system0);
const CAMERAS = computed(() => system0Cameras(mediaSource.value));
const visibleCameras = computed(() => {
  const ids = props.cameraIds;
  if (!ids) return orderedCameraViews(CAMERAS.value, [], props.layout ?? 'single');
  const byId = new Map(CAMERAS.value.map(camera => [camera.id, camera]));
  return ids.flatMap(id => {
    const camera = byId.get(id);
    byId.delete(id);
    return camera ? [camera] : [];
  });
});
const featuredRows = computed(() => props.layout === 'square' && visibleCameras.value.length === 3);
const cameraRows = computed(() => {
  const cameras = visibleCameras.value;
  if (!cameras.length) return [];
  if (featuredRows.value) return [cameras.slice(0, 1), cameras.slice(1)];
  const rowCount = Math.min(cameras.length, props.layout === 'triple' ? 3 : props.layout === 'square' ? 2 : 1);
  const base = Math.floor(cameras.length / rowCount);
  const extra = cameras.length % rowCount;
  return Array.from({ length: rowCount }, (_, row) => {
    const start = row * base + Math.min(row, extra);
    return cameras.slice(start, start + base + Number(row < extra));
  });
});
const columnCount = computed(() => Math.max(1, ...cameraRows.value.map(row => row.length)));
// The head is 16:9 and the other views are 4:3. Their widths are in a
// 4:3 proportion when their frame heights match.
const cameraWeight = (camera: CameraView) => camera.role === 'head' ? 4 : 3;
const cameraTiles = computed(() => cameraRows.value.flatMap((row, rowIndex) => {
  const total = row.reduce((sum, camera) => sum + cameraWeight(camera), 0);
  let before = 0;
  return row.map((camera, index) => {
    const size = cameraWeight(camera);
    const style = {
      gridRow: rowIndex + 1,
      '--camera-row-size': row.length,
      '--camera-width-share': size / total,
      '--camera-before-share': before / total,
      '--camera-in-row': index,
    };
    before += size;
    return { camera, style };
  });
}));
const grid = ref<HTMLElement | null>(null);
const canReorder = computed(() => props.reorderable && visibleCameras.value.length > 1);
const { preview: cameraDrag, press: holdCamera, cancel: cancelCameraDrag } = useCameraTileDrag(
  grid, (source, target) => emit('reorder', source, target),
);
const whepFailed = reactive<Record<number, boolean>>({});
const fallbackEligible = computed(() => Boolean(
  system0ExecutionProfile(props.system0)?.status === 'deployed'
  && props.system0?.camera_streams?.length));
/** An advertised WHEP stream remains WHEP while reconnecting. Legacy image
 *  preview is used only for cameras that do not declare a video stream. */
function usesFallback(camera: { channel: number; whepUrl: string }): boolean {
  return !camera.whepUrl && (props.preview
    ? /^https?:\/\//.test(CAMERAS.value.find(item => item.channel === camera.channel)?.mjpegUrl || '')
    : fallbackEligible.value);
}
const hasVideo = computed(() => visibleCameras.value.some((camera) =>
  !!camera.whepUrl));
const selectionKey = computed(() => mediaSelectionKey(mediaSource.value));
const pageVisible = useDocumentVisible();
watch([canReorder, pageVisible, selectionKey, () => props.active, () => props.layout,
  () => JSON.stringify(visibleCameras.value.map(camera => camera.id))], cancelCameraDrag);
let mediaGeneration = 0;
const loaded = reactive<Record<number, boolean>>({});
const fps = reactive<Record<number, number | null>>({});

const frozenFrames = reactive<Record<number, string>>({});
function videoFrameImage(video: HTMLVideoElement | null, maxWidth = Infinity): string | undefined {
  if (!video || video.readyState < 2 || !video.videoWidth || !video.videoHeight) return;
  try {
    const canvas = document.createElement('canvas');
    canvas.width = Math.min(maxWidth, video.videoWidth);
    canvas.height = Math.max(1, Math.round(video.videoHeight * canvas.width / video.videoWidth));
    const context = canvas.getContext('2d');
    if (!context) return;
    context.drawImage(video, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/jpeg', .8);
  } catch { /* A cross-origin track may be unavailable for a display snapshot. */ }
}

// Display-only last frame. Never feed this frozen image to models or recordings.
function rememberFrame(channel: number, video: HTMLVideoElement | null) {
  const image = videoFrameImage(video);
  if (image) frozenFrames[channel] = image;
}
const videoEls: Record<number, HTMLVideoElement | null> = {};
const players: Record<number, { close(): void } | null> = {};

function setVideoRef(el: unknown, channel: number): void {
  videoEls[channel] = el instanceof HTMLVideoElement ? el : null;
}

function pressCamera(event: PointerEvent, camera: CameraView): void {
  if (!canReorder.value) return;
  const tile = event.currentTarget as HTMLElement;
  holdCamera(event, camera.id, cameraViewLabel(camera), () =>
    tile.querySelector<HTMLImageElement>('img.live-video')?.currentSrc
    || videoFrameImage(videoEls[camera.channel] ?? null, 240));
}

function suppressDragMenu(event: MouseEvent): void {
  if (cameraDrag.value) event.preventDefault();
}

function preventDragScroll(event: TouchEvent): void {
  // Let an ordinary swipe scroll. After the hold, the gesture owns the grid.
  if (cameraDrag.value && event.cancelable) event.preventDefault();
}

/** One WHEP read session: complete ICE offer → POST → answer → stats loop. */
async function connectCamera(channel: number): Promise<void> {
  // A direct retry may race the switch/unmount path. Retire the previous peer
  // and its session before creating another one for this channel.
  const previous = players[channel];
  if (previous) previous.close();
  const whepUrl = visibleCameras.value.find((camera) => camera.channel === channel)?.whepUrl;
  if (!whepUrl || props.active === false || disposed) return;
  const generation = mediaGeneration;
  const pc = new RTCPeerConnection({ iceServers: [] });
  const traffic = videoTrafficMeter();
  let closed = false;
  let sessionUrl: string | null = null;
  let statsTimer: number | undefined;
  let reconnectTimer: number | undefined;
  let videoFrameRequest: number | undefined;
  let boundVideo: HTMLVideoElement | null = null;
  let lastFramesDecoded = 0;
  let lastStatsAt = 0;
  let lastFrameAt = performance.now();
  let sessionReleased = false;
  const offerAbort = new AbortController();
  let negotiationTimer: number | undefined;

  const releaseSession = (): void => {
    if (!sessionUrl || sessionReleased) return;
    sessionReleased = true;
    const url = sessionUrl;
    void fetch(url, { method: 'DELETE' }).catch(() => undefined);
  };

  const current = (): boolean => !closed && generation === mediaGeneration;

  const markVideoPlaying = (): void => {
    if (!current()) return;
    lastFrameAt = performance.now();
    loaded[channel] = true;
    whepFailed[channel] = false;
  };

  const watchVideoFrames: VideoFrameRequestCallback = (now) => {
    if (!current() || !boundVideo) return;
    lastFrameAt = now;
    loaded[channel] = true;
    whepFailed[channel] = false;
    videoFrameRequest = boundVideo.requestVideoFrameCallback(watchVideoFrames);
  };

  const scheduleReconnect = (definitive = false): void => {
    if (!current() || reconnectTimer !== undefined) return;
    rememberFrame(channel, boundVideo);
    loaded[channel] = false;
    fps[channel] = null;
    whepFailed[channel] = true;
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = undefined;
      if (!current()) return;
      if (pc.connectionState === 'connected' && loaded[channel]) return;
      controls.close();
      void connectCamera(channel);
    }, definitive ? 200 : 3000);
  };

  const controls = {
    close(): void {
      if (closed) return;
      closed = true;
      traffic.close();
      offerAbort.abort();
      if (negotiationTimer !== undefined) window.clearTimeout(negotiationTimer);
      if (statsTimer !== undefined) window.clearInterval(statsTimer);
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      if (videoFrameRequest !== undefined && boundVideo?.cancelVideoFrameCallback) {
        boundVideo.cancelVideoFrameCallback(videoFrameRequest);
      }
      boundVideo?.removeEventListener('playing', markVideoPlaying);
      if (boundVideo) boundVideo.srcObject = null;
      loaded[channel] = false;
      fps[channel] = null;
      try {
        pc.close();
      } catch { /* already closed */ }
      releaseSession();
      if (players[channel] === controls) delete players[channel];
    },
  };
  players[channel] = controls;

  pc.ontrack = (event) => {
    if (!current()) {
      event.track.stop();
      return;
    }
    event.track.onended = () => scheduleReconnect(true);
    const video = videoEls[channel];
    if (video) {
      boundVideo = video;
      video.srcObject = event.streams[0] ?? new MediaStream([event.track]);
      video.addEventListener('playing', markVideoPlaying);
      if (video.requestVideoFrameCallback) {
        videoFrameRequest = video.requestVideoFrameCallback(watchVideoFrames);
      }
      video.play().catch(() => undefined);
    }
  };
  pc.onconnectionstatechange = () => {
    if (!current()) return;
    if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected'
        || pc.connectionState === 'closed') {
      whepFailed[channel] = true;
      scheduleReconnect(pc.connectionState === 'failed' || pc.connectionState === 'closed');
    }
  };

  try {
    negotiationTimer = window.setTimeout(() => {
      offerAbort.abort();
      scheduleReconnect();
    }, 20000);
    pc.addTransceiver('video', { direction: 'recvonly' });
    const offer = await whepOffer(pc);
    if (!current()) return;
    addTraffic('video', 0, payloadBytes(offer));
    const response = await fetch(whepUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/sdp' },
      body: offer,
      signal: offerAbort.signal,
    });
    if (!response.ok) {
      throw new Error(`whep ${response.status}`);
    }
    const location = response.headers.get('location');
    // Relative Location is valid for both default same-origin signaling and an
    // explicit public origin. Resolve it against the actual request URL.
    sessionUrl = resolveWhepSessionUrl(location, whepUrl);
    if (!current()) {
      releaseSession();
      return;
    }
    const answer = await response.text();
    if (!current()) {
      releaseSession();
      return;
    }
    await pc.setRemoteDescription({ type: 'answer', sdp: answer });
    if (!current()) {
      releaseSession();
      return;
    }
    lastFrameAt = performance.now();
  } catch {
    releaseSession();
    if (current()) {
      loaded[channel] = false;
      // Reconnect this WHEP camera without opening a parallel image transport.
      whepFailed[channel] = true;
      scheduleReconnect();
    }
    return;
  } finally {
    if (negotiationTimer !== undefined) window.clearTimeout(negotiationTimer);
  }

  // fps chip: prefer the receiver-reported framesPerSecond; fall back to a
  // framesDecoded delta when the browser leaves it unset (some builds do).
  if (!current()) return;
  statsTimer = window.setInterval(() => {
    if (!current()) return;
    // A publisher can disappear while ICE still reports "connected". Detect
    // actual decoded-frame progress, not just the peer connection state.
    if (performance.now() - lastFrameAt > 8000) scheduleReconnect();
    pc.getStats()
      .then((stats) => {
        if (closed || generation !== mediaGeneration) return;
        traffic.sample(stats);
        stats.forEach((report) => {
          if (report.type !== 'inbound-rtp'
              || (report.kind ?? report.mediaType) !== 'video') return;
          const now = performance.now();
          const decoded = (report.framesDecoded as number | undefined) ?? 0;
          if (decoded > lastFramesDecoded) {
            lastFrameAt = now;
            loaded[channel] = true;
            whepFailed[channel] = false;
          }
          const declared = (report as { framesPerSecond?: number }).framesPerSecond;
          if (decoded > lastFramesDecoded && typeof declared === 'number' && declared > 0) {
            fps[channel] = declared;
          } else if (lastStatsAt > 0 && now > lastStatsAt && decoded >= lastFramesDecoded) {
            fps[channel] = ((decoded - lastFramesDecoded) * 1000) / (now - lastStatsAt);
          }
          lastFramesDecoded = decoded;
          lastStatsAt = now;
        });
      })
      .catch(() => undefined);
  }, 2000);
}

let disposed = false;
// Only legacy cameras without WHEP use the shared image preview. A failed
// WHEP connection never starts a second SSE/JPEG source.
const rpcVideo = computed(() => props.active !== false && visibleCameras.value.some((camera) => usesFallback(camera)));
// Explicit previews may use their own MJPEG URLs, never the executor's SSE.
const rpcSource = computed(() => props.preview ? {
  ...mediaSource.value,
  camera_streams: props.preview.camera_streams?.filter(camera => !camera.whep_url && /^https?:\/\//.test(camera.mjpeg_url || '')),
} : props.system0);
const rpcPreview = useRapPreview(() => props.client.observationStreamUrl(), () => rpcSource.value, rpcVideo);
const rpcFrames = rpcPreview.frames;
const mediaMode = computed(() => {
  if (visibleCameras.value.some((camera) => usesFallback(camera))) {
    return visibleCameras.value.every((camera) => camera.mjpegUrl) ? 'mjpeg' : 'rap';
  }
  return hasVideo.value ? 'whep' : 'unavailable';
});
function cameraMediaTitle(camera: { channel: number; whepUrl: string }): string {
  if (usesFallback(camera)) {
    return rpcPreview.error.value
      ? tr('平台兼容预览（{0}）', { '0': rpcPreview.error.value })
      : tr('平台兼容预览（共享 SSE，WHEP 不可用）');
  }
  return camera.whepUrl || (rpcVideo.value ? tr('平台连续预览') : tr('未提供视频流'));
}
function frameRate(target: number | { channel: number; whepUrl: string }): number {
  const camera = typeof target === 'number'
    ? CAMERAS.value.find((item) => item.channel === target)
    : target;
  if (!camera) return 0;
  // A fallback tile displays the shared SSE image, so its rate must come from
  // that stream; a WebRTC tile keeps its own receiver statistics.
  return (usesFallback(camera) ? rpcPreview.fps.value : fps[camera.channel]) || 0;
}


function syncVisibleCameras(): void {
  if (disposed || !pageVisible.value || props.active === false) return;
  const channels = new Set(visibleCameras.value.filter(camera => camera.whepUrl).map(camera => camera.channel));
  for (const [key, player] of Object.entries(players)) {
    const channel = Number(key);
    if (!channels.has(channel)) {
      player?.close();
      delete frozenFrames[channel];
      delete whepFailed[channel];
    }
  }
  for (const channel of channels) if (!players[channel]) void connectCamera(channel);
}

function reconnectCameras(): void {
  mediaGeneration += 1;
  rpcFrames.value = {};
  for (const player of Object.values(players)) player?.close();
  for (const video of Object.values(videoEls)) if (video) video.srcObject = null;
  for (const state of [loaded, fps, whepFailed, frozenFrames]) {
    for (const key of Object.keys(state)) delete (state as Record<string, unknown>)[key];
  }
  syncVisibleCameras();
}

onMounted(reconnectCameras);
watch([selectionKey, pageVisible, () => props.active], reconnectCameras, { flush: 'post' });
// Reordering tiles leaves each visible camera's peer and frame attached.
watch(() => visibleCameras.value.map(camera => camera.channel).sort().join(','), syncVisibleCameras, { flush: 'post' });

onUnmounted(() => {
  disposed = true;
  for (const player of Object.values(players)) {
    player?.close();
  }
});
const capture = ref<GroundingCapture | null>(null);
watch(selectionKey, () => { capture.value = null; groundingError.value = ''; });
const capturing = ref(false);
const saving = ref(false);
const groundingError = ref('');
const groundingCount = computed(
  () => props.grounding?.views.reduce((sum, view) => sum + view.annotations.length, 0) ?? 0,
);

async function startGrounding(): Promise<void> {
  if (capturing.value || props.preview || props.active === false) return;
  capturing.value = true;
  groundingError.value = '';
  try {
    capture.value = await props.client.captureGrounding();
  } catch (error) {
    groundingError.value = error instanceof Error ? error.message : String(error);
  } finally {
    capturing.value = false;
  }
}

async function saveGrounding(views: GroundingViewSubmission[]): Promise<void> {
  if (!capture.value || saving.value) return;
  saving.value = true;
  groundingError.value = '';
  try {
    const document = await props.client.saveGrounding(capture.value.grounding_id, views);
    emit('grounding', document);
    capture.value = null;
  } catch (error) {
    groundingError.value = error instanceof Error ? error.message : String(error);
  } finally {
    saving.value = false;
  }
}
// ── SAM3 grounding overlay ─────────────────────────────────────────────────
// The motion loop writes <run>/grounding/latest.json after every cycle when the
// run's grounding option is on; we poll it once a second and paint each view's
// top-1 box over its own live tile as a percentage-geometry div (cross-origin
// iframe pixels are unreachable, but absolutely-positioned sibling overlays are
// not). Wrist tiles render 4:3 and Face 16:9 — every view carries its own
// image_size, so the percentage math is per-camera correct.
// 冻结标注 prop 叫 props.grounding（标注已绑定 chip 读它）——SAM3 每拍叠加层的
// latest.json 缓存必须另外命名，否则在模板/脚本里都盖过前者。
const groundingLive = ref<GroundingLatest | null>(null);
// Ticks re-evaluate staleness even when the payload stops changing (run ended
// mid-cycle, loop died) — the boxes fade out instead of freezing on screen.
const overlayNow = ref(Date.now());

const groundingActive = computed(() => !props.preview && props.active !== false && props.busy && !!props.activeTaskId);

async function pollGrounding(): Promise<void> {
  overlayNow.value = Date.now();
  if (!props.activeTaskId) {
    groundingLive.value = null;
    return;
  }
  try {
    groundingLive.value = await props.client.groundingLatest(props.activeTaskId);
  } catch {
    // Transient read failure — keep the last good payload (staleness hides it).
  }
}

usePoller(pollGrounding, 1000, { active: groundingActive });

watch(groundingActive, (on) => {
  if (!on) groundingLive.value = null;
});

/** SAM3 payloads older than this no longer describe the live frame. */
const GROUNDING_STALE_MS = 4000;

function freshView(tileId: string): GroundingView | null {
  if (props.preview || props.active === false) return null;
  const g = groundingLive.value;
  if (!g) return null;
  const stamp = g.updated_unix_ms ?? 0;
  if (!stamp || overlayNow.value - stamp > GROUNDING_STALE_MS) return null;
  return g.views?.[tileId as GroundingCamera] ?? null;
}

function boxStyle(tileId: string): Record<string, string> | null {
  const view = freshView(tileId);
  if (!view?.found || !view.box || !view.image_size) return null;
  const [width, height] = view.image_size;
  if (!width || !height) return null;
  const [x0, y0, x1, y1] = view.box;
  return {
    '--box-x': String(x0 / width),
    '--box-y': String(y0 / height),
    '--box-width': String((x1 - x0) / width),
    '--box-height': String((y1 - y0) / height),
    '--box-aspect': String(width / height),
  };
}

/* ---- 当前录制时间：秒级走时的大号计时器 ------------------------------ */
// 本地 250ms 走针（显示 floor 到秒）：轮询快照只给 run 起点，逐秒数字靠本地
// 墙钟补；快照迟到/提前只影响起跑时刻，不影响每秒翻转的观感。
const nowTick = ref(Date.now());
let recTimer: number | undefined;
watch(
  () => props.recording,
  (on) => {
    if (on && recTimer === undefined) {
      recTimer = window.setInterval(() => { nowTick.value = Date.now(); }, 250);
    } else if (!on && recTimer !== undefined) {
      window.clearInterval(recTimer);
      recTimer = undefined;
    }
  },
  { immediate: true },
);
onUnmounted(() => { if (recTimer !== undefined) window.clearInterval(recTimer); });

// 「跳过任务暂停」勾了 → 暂停期间不计入录制时长：计时器在暂停时冻结。
// 与收尾裁剪同口径（后端 replay_timeline._pause_windows 以 run.pause /
// run.resume 为边界）；暂停哨兵在 takeover/dialog 交接时也会落，所以只在
// 本 run 确实勾了该开关时才认它。
const skipPause = computed(() => props.recordSkipPause === true);
// 累计暂停毫秒 + 本轮暂停起点（null = 此刻未暂停）。
const pauseAccumMs = ref(0);
const pauseSince = ref<number | null>(null);

watch(
  () => (skipPause.value && props.recording && props.paused),
  (pausedNow) => {
    if (pausedNow && pauseSince.value === null) {
      pauseSince.value = Date.now();
    } else if (!pausedNow && pauseSince.value !== null) {
      pauseAccumMs.value += Math.max(0, Date.now() - pauseSince.value);
      pauseSince.value = null;
    }
  },
  { immediate: true },
);

// 新 run（起点变了）或不再录制 → 清账，避免上一轮的暂停累计带过来。
watch(
  () => [props.startedAt, props.recording] as const,
  () => {
    pauseAccumMs.value = 0;
    pauseSince.value = skipPause.value && props.recording && props.paused ? Date.now() : null;
  },
);

const recElapsedS = computed(() => {
  if (props.recordingClock?.kind === 'simulation') {
    return Math.floor(Math.max(0, props.recordingClock.elapsed_s));
  }
  const startedAt = props.startedAt;
  if (!props.recording || typeof startedAt !== 'number' || startedAt <= 0) return 0;
  // 暂停中：冻结在本轮暂停起点，不再随走针增长。
  const pausedNow = pauseSince.value !== null;
  const at = pausedNow ? pauseSince.value! : nowTick.value;
  const pausedMs = skipPause.value ? pauseAccumMs.value : 0;
  return Math.max(0, Math.floor((at - startedAt * 1000 - pausedMs) / 1000));
});

/** mm:ss（超 1 小时升 h:mm:ss）——以秒计时，从 00:00 起。 */
function fmtClock(total: number): string {
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(s).padStart(2, '0');
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

const recClock = computed(() => props.recordingClock?.status === 'unavailable' && !props.recordingClock.holding_last_sample
  ? '--:--' : fmtClock(recElapsedS.value));
const runStatus = computed(() => ({
  recClock: recClock.value,
  recording: props.recording,
  recordingClock: props.recordingClock,
  recordVideo: props.recordVideo,
  activeInstruction: props.activeInstruction,
  flow: props.flow,
  mediaMode: mediaMode.value,
}));


function labelText(tileId: string): string {
  const g = groundingLive.value;
  const view = freshView(tileId);
  if (!g || !view) return '';
  return view.score != null ? `${g.prompt} ${view.score.toFixed(2)}` : g.prompt;
}

/** Recent miss on this tile (grounding on, object not in the last sample). */
function missTag(tileId: string): boolean {
  const view = freshView(tileId);
  return !!view && !view.found && !view.error;
}

</script>

<template>
  <section class="wall">
    <Teleport :to="statusTarget ?? 'body'" :disabled="!statusTarget">
      <RunStatusStrip v-if="!preview" v-bind="runStatus">
        <div v-if="grounding" class="grounding-controls">
          <span class="grounding-chip">{{ tr('目标标注') }} {{ groundingCount }}</span>
          <button class="clear-grounding" @click="emit('grounding', null)">{{ tr('移除') }}</button>
        </div>
      </RunStatusStrip>
    </Teleport>
    <Teleport v-if="composerStatusTarget && !preview" :to="composerStatusTarget">
      <RunStatusStrip v-bind="runStatus" compact />
    </Teleport>
    <div v-if="groundingError" class="grounding-error">{{ groundingError }}</div>
    <div v-if="!hasVideo && !rpcVideo" class="camera-error">
      {{ tr('这台设备尚未提供摄像头画面') }}
    </div>

    <div v-if="rpcVideo && rpcPreview.error.value" class="camera-error" :class="{ 'camera-loading': rpcPreview.loading.value }">{{ rpcPreview.error.value }}</div>
    <div ref="grid" class="grid" :class="{ 'grid-1': columnCount === 1, 'grid-wide': columnCount > 3, 'grid-square': featuredRows,
      'camera-reorderable': canReorder, 'camera-reordering': cameraDrag }"
      :style="{ '--camera-column-count': columnCount, '--camera-row-count': cameraRows.length }" @touchmove="preventDragScroll">
      <figure
        v-for="{ camera, style } in cameraTiles"
        :key="camera.id"
        :data-camera-id="camera.id"
        class="tile"
        :style="style"
        :class="{ face: camera.role === 'head',
          'camera-drag-source': cameraDrag?.source === camera.id, 'camera-drop-target': cameraDrag?.target === camera.id }"
        :title="canReorder ? tr('长按拖动画面以换位') : undefined"
        @pointerdown="pressCamera($event, camera)"
        @contextmenu="suppressDragMenu"
      >
        <div class="frame">
          <img v-if="usesFallback(camera) && rpcFrames[camera.id]" class="live-video" draggable="false"
            :src="rpcFrames[camera.id]" :alt="tr('{0} 平台兼容预览', { '0': camera.label })" />
          <img v-if="frozenFrames[camera.channel] && (usesFallback(camera) ? !rpcFrames[camera.id] : !loaded[camera.channel])"
            class="live-video" draggable="false" :src="frozenFrames[camera.channel]" :alt="tr('{0} 重连中·上一帧', { '0': camera.label })" />
          <video
            :ref="(el) => setVideoRef(el, camera.channel)"
            v-show="!usesFallback(camera) && loaded[camera.channel]"
            class="live-video"
            draggable="false"
            autoplay
            muted
            playsinline
            :title="tr('{0}实时画面 · {1}', { '0': cameraViewLabel(camera), '1': cameraMediaTitle(camera) })"
          />
          <div
            v-if="!frozenFrames[camera.channel] && (usesFallback(camera) ? !rpcFrames[camera.id] : !loaded[camera.channel])"
            class="camera-placeholder live-video"
          >
            {{ usesFallback(camera)
              ? tr('正在连接 {0} 平台兼容预览…', { 0: cameraViewLabel(camera) })
              : !camera.whepUrl ? tr('未提供摄像头画面')
              : whepFailed[camera.channel] ? tr('{0} 暂不可用，正在重连…', { 0: cameraViewLabel(camera) })
              : tr('正在连接 {0}…', { 0: cameraViewLabel(camera) }) }}
          </div>
          <span v-if="frozenFrames[camera.channel] && (usesFallback(camera) ? !rpcFrames[camera.id] : !loaded[camera.channel])"
            class="fallback-tag">{{ tr('重连中·上一帧') }}</span>
          <span v-else-if="usesFallback(camera)" class="fallback-tag"
            :title="cameraMediaTitle(camera)">{{ tr('图片降级') }}</span>
          <!-- SAM3 grounding: each tile paints its own view's box/label. -->
          <div v-if="boxStyle(camera.id)" class="grounding-box" :style="boxStyle(camera.id)!">
            <span class="grounding-label">{{ labelText(camera.id) }}</span>
          </div>
          <span v-else-if="missTag(camera.id)" class="grounding-miss">{{ tr('grounding 未检出') }}</span>
        </div>
        <!-- 主视角的左右侧翼让标注按钮保持居中。 -->
        <figcaption v-if="camera.role === 'head' && (showCameraNames || showCameraFps || (!preview && showAnnotationButton))" class="camera-caption face-fig">
          <span class="fig-side" :title="cameraMediaTitle(camera)">
            <span v-if="showCameraNames" class="camera-name">{{ cameraViewLabel(camera) }}</span>
          </span>
          <button v-if="!preview && showAnnotationButton" class="capture" :disabled="capturing || busy" @click="startGrounding">
            {{ capturing ? tr('标注中…') : grounding ? tr('重新标注') : tr('标注') }}
          </button>
          <span class="fig-side fig-right">
            <span
              v-if="showCameraFps"
              class="fps-chip"
              :class="{ idle: frameRate(camera) <= 0 }"
            >
              {{ frameRate(camera) > 0 ? `${frameRate(camera).toFixed(1)} fps` : '— fps' }}
            </span>
          </span>
        </figcaption>

        <figcaption v-else-if="showCameraNames || showCameraFps" class="camera-caption wrist-fig">
          <span v-if="showCameraNames" class="fig-side" :title="cameraMediaTitle(camera)">
            <span class="camera-name">{{ cameraViewLabel(camera) }}</span>
          </span>
          <span
            v-if="showCameraFps"
            class="fps-chip"
            :class="{ idle: frameRate(camera) <= 0 }"
          >
            {{ frameRate(camera) > 0 ? `${frameRate(camera).toFixed(1)} fps` : '— fps' }}
          </span>
        </figcaption>
      </figure>
    </div>
    <Teleport v-if="cameraDrag?.moving" to="body">
      <div class="camera-drag-preview" aria-hidden="true"
        :style="{ left: `clamp(8px, ${cameraDrag.x + 14}px, calc(100vw - 168px))`,
          top: `clamp(8px, ${cameraDrag.y + 14}px, calc(100dvh - 142px))` }">
        <img v-if="cameraDrag.image" :src="cameraDrag.image" alt="" />
        <span>{{ cameraDrag.label }}</span>
      </div>
    </Teleport>
    <GroundingDialog
      v-if="capture && !preview"
      :capture="capture"
      :saving="saving"
      @cancel="capture = null"
      @save="saveGrounding"
    />
  </section>
</template>

<style scoped>
.wall {
  width: 100%;
  min-width: 0;
  container: camera-wall / inline-size;
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex: none;
}
/* 目标标注时的两个小控件不能被拉成和状态牌一样大的空盒子。 */
.grounding-controls { display: flex; grid-column: 1 / -1; justify-content: end; gap: 8px; align-items: center; }
.capture,
.clear-grounding {
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-sm);
  padding: 4px 9px;
  background: var(--xr-surface);
  color: var(--xr-text-soft);
  font-size: 11px;
  cursor: pointer;
}
.capture { padding: 1px 8px; border-color: var(--xr-info-line); color: var(--xr-action-strong); background: var(--xr-surface-soft); }
.capture:disabled { opacity: .45; cursor: default; }
.clear-grounding { padding: 3px 6px; color: var(--xr-text-2); }
.grounding-chip { padding: 2px 7px; border: 1px solid var(--xr-teal-line); border-radius: var(--xr-radius-pill); color: var(--xr-accent-teal); background: var(--xr-surface-soft); font-size: 11px; }
.grounding-error { padding: 6px 8px; border: 1px solid var(--xr-danger-line); border-radius: var(--xr-radius-sm); color: var(--xr-danger); background: var(--xr-danger-surface); font-size: 11px; }
.camera-error { padding: 6px 8px; border: 1px solid var(--xr-danger-line); border-radius: var(--xr-radius-sm); color: var(--xr-danger); background: var(--xr-danger-surface); font-size: 11px; }
.grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  overflow-x: auto;
  row-gap: var(--xr-camera-gap);
}
.grid.grid-wide {
  grid-template-columns: minmax(calc(var(--camera-column-count) * 136px), 1fr);
}
.grid.grid-1 { width: min(100%, 980px); margin: 0 auto; }
.tile {
  /* Each row uses one grid column so moving a tile across rows can keep the
     same video element. Numbered offsets reserve one pair of borders per tile. */
  --camera-room: calc(100% - (var(--camera-row-size) - 1) * var(--xr-camera-gap) - var(--camera-row-size) * 2px);
  position: relative;
  grid-column: 1 / -1;
  justify-self: start;
  box-sizing: border-box;
  width: calc(var(--camera-room) * var(--camera-width-share) + 2px);
  margin: 0;
  margin-inline-start: calc(var(--camera-room) * var(--camera-before-share) + var(--camera-in-row) * (var(--xr-camera-gap) + 2px));
  min-width: 0;
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.camera-reorderable .tile { cursor: grab; user-select: none; }
.camera-reorderable .frame { -webkit-touch-callout: none; }
.camera-reordering, .camera-reordering .tile { cursor: grabbing; }
.camera-drag-source {
  border-color: var(--xr-action);
  opacity: .55;
}
.camera-drop-target { position: relative; }
.camera-drop-target::after {
  position: absolute;
  inset: 0;
  z-index: 3;
  border: 2px solid var(--xr-action);
  border-radius: inherit;
  background: color-mix(in srgb, var(--xr-action) 13%, transparent);
  content: '';
  pointer-events: none;
}
.camera-drag-preview {
  position: fixed;
  z-index: 106;
  display: grid;
  width: 152px;
  overflow: hidden;
  border: 1px solid var(--xr-action);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
  color: var(--xr-text);
  box-shadow: var(--xr-menu-shadow);
  font-size: var(--xr-fs-caption);
  pointer-events: none;
}
.camera-drag-preview img { display: block; width: 100%; max-height: 102px; object-fit: contain; background: #1e1e1e; }
.camera-drag-preview span { padding: 4px 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.frame {
  position: relative;
  container-type: size;
  width: 100%;
  aspect-ratio: 4 / 3;
}
.tile.face .frame { aspect-ratio: 16 / 9; }
.live-video {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
  border: 0;
  background: #1e1e1e;
}
.camera-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  color: #b8b5bf;
  font-size: 12px;
}
.fps-chip {
  margin-left: auto;
  font-size: 10px;
  padding: 0 6px;
  border-radius: var(--xr-radius-pill);
  border: 1px solid var(--xr-ok-line);
  background: var(--xr-surface-soft);
  color: var(--xr-ok-strong);
  font-family: ui-monospace, monospace;
  white-space: nowrap;
}
.fps-chip.idle {
  border-color: var(--xr-line);
  background: transparent;
  color: var(--xr-text-3);
}
.grounding-box {
  /* Match the centered cover crop applied to the camera image. */
  --fit-width: max(100cqw, calc(100cqh * var(--box-aspect)));
  --fit-height: max(100cqh, calc(100cqw / var(--box-aspect)));
  position: absolute;
  border: 2px solid var(--xr-danger-line);
  border-radius: var(--xr-radius-xs);
  box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.35);
  pointer-events: none;
  z-index: 2;
  left: calc((100cqw - var(--fit-width)) / 2 + var(--fit-width) * var(--box-x));
  top: calc((100cqh - var(--fit-height)) / 2 + var(--fit-height) * var(--box-y));
  width: calc(var(--fit-width) * var(--box-width));
  height: calc(var(--fit-height) * var(--box-height));
}
.grounding-label {
  position: absolute;
  left: -2px;
  top: -22px;
  background: #ff4040;
  color: #fff;
  font-size: 11px;
  line-height: 18px;
  padding: 0 6px;
  border-radius: var(--xr-radius-xs);
  white-space: nowrap;
  font-family: ui-monospace, monospace;
}
.grounding-miss {
  position: absolute;
  right: 6px;
  top: 6px;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: var(--xr-radius-pill);
  background: rgba(100, 116, 139, 0.85);
  color: #fff;
  pointer-events: none;
  z-index: 2;
}
/* Per-tile fallback marker: this image is the platform's multiplexed preview,
 * not the robot's direct WebRTC track. It must stay visible while that tile is
 * waiting for or showing fallback frames. */
.fallback-tag {
  position: absolute;
  left: 6px;
  top: 6px;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: var(--xr-radius-pill);
  background: rgba(180, 83, 9, 0.9);
  color: #fff;
  pointer-events: none;
  z-index: 2;
}
.camera-caption {
  position: absolute;
  z-index: 3;
  inset: auto 0 0;
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 2px 6px;
  min-height: 24px;
  padding: 3px 8px;
  background: linear-gradient(180deg, rgb(16 19 24 / .42), rgb(16 19 24 / .72));
  color: #fff;
  font-size: 11px;
  pointer-events: none;
}
.camera-caption .fig-side { flex: 1; min-width: 0; display: flex; align-items: center; }
.camera-caption .fig-right { justify-content: flex-end; }
.camera-caption .capture { flex: none; pointer-events: auto; }
.camera-caption .fps-chip { flex: none; padding: 0; color: inherit; border: 0; background: transparent; }
.camera-caption .fps-chip.idle { opacity: .78; }
.camera-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

.wall .grid-square {
  align-items: stretch;
  width: 100%;
  height: 100cqi;
  min-height: 0;
  flex: none;
  grid-template-rows: minmax(0, 3fr) minmax(0, 2fr);
}
.grid-square .tile { min-height: 0; }
.grid-square .tile .frame { flex: 1; min-height: 0; aspect-ratio: auto; }

@container dock-camera (height >= 0px) {
  .wall { flex: 1; min-height: 0; }
  .wall .grid {
    flex: 1 0 0;
    min-height: calc(var(--camera-row-count) * 62px + max(0, var(--camera-row-count) - 1) * var(--xr-camera-gap));
    height: auto;
    grid-template-rows: repeat(var(--camera-row-count), minmax(0, 1fr));
  }
  .wall .grid.grid-wide {
    grid-template-columns: minmax(calc(var(--camera-column-count) * 120px), 1fr);
  }
  .wall .grid-square { grid-template-rows: minmax(0, 3fr) minmax(0, 2fr); }
  .tile { min-height: 0; }
  .tile .frame { flex: 1; min-height: 0; aspect-ratio: auto; }
}

.camera-error.camera-loading { color: var(--xr-info); background: var(--xr-surface-soft); border-color: var(--xr-info-line); }
</style>
