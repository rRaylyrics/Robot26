/** ASR 纠偏语音输入（§4.2 人工纠偏弹窗）的前端侧支撑：
 *  - 偏好开关（localStorage 持久化）：RunForm「人工」选项里勾选，HumanJudgePanel
 *    纠偏弹窗据此显示「语音识别」按钮；两档拆分——「语音输入」（asr_enabled，
 *    开 = 弹窗出麦克风，可录音代替打字）与「识别为文字」（asr_recognize，
 *    开 = 录完送 ASR 出字；关 = 只把原始录音提交平台留存，不出字——音频
 *    留存两条路都恒发生，与识别开关解耦，事后可离线再处理）；
 *  - PCM → 16 kHz 单声道 16-bit：实时路径把 200ms PCM 帧交给平台的
 *    FunASRNano SDK bridge；无 AudioWorklet 时才以 WAV 走批量降级。
 */

import { computed, ref, watch } from 'vue';

const ASR_PREF_KEY = 'cerebellum.asr.enabled';
const ASR_RECOGNIZE_KEY = 'cerebellum.asr.recognize';
const ASR_URL_KEY = 'cerebellum.asr.url';
const ASR_STREAMING_KEY = 'cerebellum.asr.streaming';
const ASR_DELIVERY_KEY = 'cerebellum.asr.deliveryMode';
const ASR_PARTIAL_KEY = 'cerebellum.asr.partialMode';
const ASR_VAD_BACKEND_KEY = 'cerebellum.asr.vadBackend';
const ASR_VAD_MAX_END_KEY = 'cerebellum.asr.vad.maxEndSilenceTime';
const ASR_VAD_MAX_START_KEY = 'cerebellum.asr.vad.maxStartSilenceTime';
const ASR_VAD_MAX_SEGMENT_KEY = 'cerebellum.asr.vad.maxSingleSegmentTime';
const ASR_VAD_NOISE_KEY = 'cerebellum.asr.vad.speechNoiseThres';
const ASR_VAD_START_CONFIRM_KEY = 'cerebellum.asr.vad.silToSpeechTimeThres';
const ASR_VAD_END_CONFIRM_KEY = 'cerebellum.asr.vad.speechToSilTimeThres';

/** FunASRNano 实例地址。卡片/操作员值写 localStorage；新浏览器无本地值时
 *  再由平台 settings/env 默认水合。 */
export const DEFAULT_ASR_URL = '';

export const asrUrl = ref<string>(loadAsrUrl());

function loadAsrUrl(): string {
  try {
    return (window.localStorage.getItem(ASR_URL_KEY) ?? '').trim();
  } catch {
    return '';
  }
}

watch(asrUrl, (url) => {
  try {
    window.localStorage.setItem(ASR_URL_KEY, url);
  } catch {
    // 隐私模式等写不进去时静默——地址仍在本次会话内生效。
  }
});

/** 实例根、/demo/#/、/v1/capabilities 和 ws(s) /v1/ws 都折成 HTTP(S)
 *  实例根；旧 /asr 卡片继续兼容。无法解析 → null。 */
export function normalizeAsrUrl(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const withScheme = trimmed.includes('://') ? trimmed : `http://${trimmed}`;
  let parsed: URL;
  try {
    parsed = new URL(withScheme);
  } catch {
    return null;
  }
  if (!['http:', 'https:', 'ws:', 'wss:'].includes(parsed.protocol)) return null;
  if (!parsed.hostname) return null;
  // Demo、capabilities、typed-v1 websocket 都折回同一个 HTTP(S) 实例根。
  const protocol = parsed.protocol === 'wss:' ? 'https:'
    : parsed.protocol === 'ws:' ? 'http:' : parsed.protocol;
  const path = parsed.pathname.replace(/\/+$/, '')
    .replace(/\/(?:demo|v1\/ws|v1\/capabilities)$/i, '')
    .replace(/\/asr$/i, '');
  return `${protocol}//${parsed.host}${path}`;
}

/** 归一化后的服务根地址；null = 未填写/非法——ASR 开关据此禁用。 */
export const asrUrlNormalized = computed(() => normalizeAsrUrl(asrUrl.value));

/** 人工纠偏语音输入开关（跨刷新持久化）。 */
export const asrEnabled = ref<boolean>(loadAsrPref());

function loadAsrPref(): boolean {
  try {
    return window.localStorage.getItem(ASR_PREF_KEY) === '1';
  } catch {
    return false;
  }
}

watch(asrEnabled, (on) => {
  try {
    window.localStorage.setItem(ASR_PREF_KEY, on ? '1' : '0');
  } catch {
    // 隐私模式等写不进去时静默——开关仍在本次会话内生效。
  }
});

/** 「识别为文字」开关（缺省 true = 录完送 ASR 出字）：关掉 = 录音照常提交
 *  平台留存（<run>/audio/），但不调识别服务、不出字——没部署 ASR 或想攒
 *  语料以后离线处理时用。是「语音输入」的子开关：主开关开着它才有意义，
 *  录音文件的留存与它的取值完全解耦。 */
export const asrRecognize = ref<boolean>(loadRecognizePref());

function loadRecognizePref(): boolean {
  try {
    const raw = window.localStorage.getItem(ASR_RECOGNIZE_KEY);
    return raw === null ? true : raw === '1';
  } catch {
    return true;
  }
}

watch(asrRecognize, (on) => {
  try {
    window.localStorage.setItem(ASR_RECOGNIZE_KEY, on ? '1' : '0');
  } catch {
    // 同上：静默降级。
  }
});

/** 旧版流式开关（兼容存量设置/卡片）。FunASRNano 识别主路径恒走实时流，
 *  由服务端 VAD 给出 segment_final；不识别时仍只留存整段录音。 */
export const asrStreaming = ref<boolean>(loadStreamingPref());

function loadStreamingPref(): boolean {
  try {
    return window.localStorage.getItem(ASR_STREAMING_KEY) === '1';
  } catch {
    return false;
  }
}

watch(asrStreaming, (on) => {
  try {
    window.localStorage.setItem(ASR_STREAMING_KEY, on ? '1' : '0');
  } catch {
    // 同上：静默降级。
  }
});

export type AsrDeliveryMode = 'realtime' | 'offline';
export type AsrPartialMode = 'ed' | 'ctc' | 'off';
export type AsrVadBackend = 'fsmn' | 'tenvad' | 'none';

function loadChoice<T extends string>(
  key: string,
  allowed: readonly T[],
  fallback: T,
): T {
  try {
    const value = window.localStorage.getItem(key) as T | null;
    return value && allowed.includes(value) ? value : fallback;
  } catch {
    return fallback;
  }
}

function persistValue(key: string): (value: string | number) => void {
  return (value) => {
    try {
      window.localStorage.setItem(key, String(value));
    } catch {
      // 本次页面内仍生效。
    }
  };
}

/** FunASRNano typed-v1 会话选项；服务端在 start 时冻结这一份配置。 */
export const asrDeliveryMode = ref<AsrDeliveryMode>(
  loadChoice(ASR_DELIVERY_KEY, ['realtime', 'offline'], 'realtime'));
export const asrPartialMode = ref<AsrPartialMode>(
  loadChoice(ASR_PARTIAL_KEY, ['ed', 'ctc', 'off'], 'ed'));
export const asrVadBackend = ref<AsrVadBackend>(
  loadChoice(ASR_VAD_BACKEND_KEY, ['fsmn', 'tenvad', 'none'], 'fsmn'));
watch(asrDeliveryMode, persistValue(ASR_DELIVERY_KEY));
watch(asrPartialMode, persistValue(ASR_PARTIAL_KEY));
watch(asrVadBackend, persistValue(ASR_VAD_BACKEND_KEY));

export const asrVadMaxEndSilenceTime = ref(
  loadClampedNumber(ASR_VAD_MAX_END_KEY, 800, 0, 10000));
export const asrVadMaxStartSilenceTime = ref(
  loadClampedNumber(ASR_VAD_MAX_START_KEY, 3000, 0, 60000));
export const asrVadMaxSingleSegmentTime = ref(
  loadClampedNumber(ASR_VAD_MAX_SEGMENT_KEY, 60000, 0, 300000));
export const asrVadSpeechNoiseThres = ref(
  loadClampedNumber(ASR_VAD_NOISE_KEY, 0.5, 0, 1));
export const asrVadSilToSpeechTimeThres = ref(
  loadClampedNumber(ASR_VAD_START_CONFIRM_KEY, 150, 0, 1000));
export const asrVadSpeechToSilTimeThres = ref(
  loadClampedNumber(ASR_VAD_END_CONFIRM_KEY, 150, 0, 1000));
watch(asrVadMaxEndSilenceTime, persistClampedNumber(ASR_VAD_MAX_END_KEY, 0, 10000));
watch(asrVadMaxStartSilenceTime, persistClampedNumber(ASR_VAD_MAX_START_KEY, 0, 60000));
watch(asrVadMaxSingleSegmentTime, persistClampedNumber(ASR_VAD_MAX_SEGMENT_KEY, 0, 300000));
watch(asrVadSpeechNoiseThres, persistClampedNumber(ASR_VAD_NOISE_KEY, 0, 1));
watch(asrVadSilToSpeechTimeThres, persistClampedNumber(ASR_VAD_START_CONFIRM_KEY, 0, 1000));
watch(asrVadSpeechToSilTimeThres, persistClampedNumber(ASR_VAD_END_CONFIRM_KEY, 0, 1000));

export interface FunAsrConfig {
  asr_delivery_mode: AsrDeliveryMode;
  asr_partial_mode: AsrPartialMode;
  asr_vad_backend: AsrVadBackend;
  asr_vad_max_end_silence_time: number;
  asr_vad_max_start_silence_time: number;
  asr_vad_max_single_segment_time: number;
  asr_vad_speech_noise_thres: number;
  asr_vad_sil_to_speech_time_thres: number;
  asr_vad_speech_to_sil_time_thres: number;
}

function bounded(value: unknown, fallback: number, lo: number, hi: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.min(hi, Math.max(lo, parsed)) : fallback;
}

export function currentFunAsrConfig(): FunAsrConfig {
  return {
    asr_delivery_mode: asrDeliveryMode.value,
    asr_partial_mode: asrPartialMode.value,
    asr_vad_backend: asrVadBackend.value,
    asr_vad_max_end_silence_time: bounded(
      asrVadMaxEndSilenceTime.value, 800, 0, 10000),
    asr_vad_max_start_silence_time: bounded(
      asrVadMaxStartSilenceTime.value, 3000, 0, 60000),
    asr_vad_max_single_segment_time: bounded(
      asrVadMaxSingleSegmentTime.value, 60000, 0, 300000),
    asr_vad_speech_noise_thres: bounded(
      asrVadSpeechNoiseThres.value, 0.5, 0, 1),
    asr_vad_sil_to_speech_time_thres: bounded(
      asrVadSilToSpeechTimeThres.value, 150, 0, 1000),
    asr_vad_speech_to_sil_time_thres: bounded(
      asrVadSpeechToSilTimeThres.value, 150, 0, 1000),
  };
}

/** localStorage 里这个键是否**存过**值（关掉 '0' 也算存过——水合只填完全没写过的键）。 */
function hasStoredPref(key: string): boolean {
  try {
    return window.localStorage.getItem(key) !== null;
  } catch {
    // 存储不可用（隐私模式等）→ 当作已存过，内存态本次会话内的选择不被覆盖。
    return true;
  }
}

/** 平台持久默认（系统设置「保存为默认」的 asr_url/asr_enabled/asr_streaming 三键）
 *  水合本机空缺——RunForm 加载 /settings(saved_settings) 时调用：
 *  localStorage 已填的 per-browser 值永远优先，服务端默认只填空缺：
 *   - 地址：本机为空（未填）即空缺；布尔开关只要 localStorage 存过（含用户显式
 *     关掉）都不算空缺。
 *   - 写入走既有 ref → 照常回写 localStorage，之后即作为本机值参与 per-browser 优先。 */
export function hydrateAsrFromSettings(defaults: {
  asr_url?: string;
  asr_enabled?: boolean;
  asr_recognize?: boolean;
  asr_streaming?: boolean;
  asr_delivery_mode?: AsrDeliveryMode;
  asr_partial_mode?: AsrPartialMode;
  asr_vad_backend?: AsrVadBackend;
  asr_vad_max_end_silence_time?: number;
  asr_vad_max_start_silence_time?: number;
  asr_vad_max_single_segment_time?: number;
  asr_vad_speech_noise_thres?: number;
  asr_vad_sil_to_speech_time_thres?: number;
  asr_vad_speech_to_sil_time_thres?: number;
}): void {
  if (typeof defaults.asr_url === 'string' && defaults.asr_url.trim() && !asrUrl.value.trim()) {
    asrUrl.value = defaults.asr_url.trim();
  } else if (!asrUrl.value.trim()) {
    // 本地没存、平台也没配 → 用缺省实例（用户可随时改）。
    asrUrl.value = DEFAULT_ASR_URL;
  }
  if (typeof defaults.asr_enabled === 'boolean' && !hasStoredPref(ASR_PREF_KEY)) {
    asrEnabled.value = defaults.asr_enabled;
  }
  if (typeof defaults.asr_recognize === 'boolean' && !hasStoredPref(ASR_RECOGNIZE_KEY)) {
    asrRecognize.value = defaults.asr_recognize;
  }
  if (typeof defaults.asr_streaming === 'boolean' && !hasStoredPref(ASR_STREAMING_KEY)) {
    asrStreaming.value = defaults.asr_streaming;
  }
  if (['realtime', 'offline'].includes(defaults.asr_delivery_mode ?? '')
      && !hasStoredPref(ASR_DELIVERY_KEY)) {
    asrDeliveryMode.value = defaults.asr_delivery_mode!;
  }
  if (['ed', 'ctc', 'off'].includes(defaults.asr_partial_mode ?? '')
      && !hasStoredPref(ASR_PARTIAL_KEY)) {
    asrPartialMode.value = defaults.asr_partial_mode!;
  }
  if (['fsmn', 'tenvad', 'none'].includes(defaults.asr_vad_backend ?? '')
      && !hasStoredPref(ASR_VAD_BACKEND_KEY)) {
    asrVadBackend.value = defaults.asr_vad_backend!;
  }
  const numericDefaults: Array<[
    keyof typeof defaults,
    typeof asrVadMaxEndSilenceTime,
    string,
    number,
    number,
  ]> = [
    ['asr_vad_max_end_silence_time', asrVadMaxEndSilenceTime, ASR_VAD_MAX_END_KEY, 0, 10000],
    ['asr_vad_max_start_silence_time', asrVadMaxStartSilenceTime, ASR_VAD_MAX_START_KEY, 0, 60000],
    ['asr_vad_max_single_segment_time', asrVadMaxSingleSegmentTime, ASR_VAD_MAX_SEGMENT_KEY, 0, 300000],
    ['asr_vad_speech_noise_thres', asrVadSpeechNoiseThres, ASR_VAD_NOISE_KEY, 0, 1],
    ['asr_vad_sil_to_speech_time_thres', asrVadSilToSpeechTimeThres, ASR_VAD_START_CONFIRM_KEY, 0, 1000],
    ['asr_vad_speech_to_sil_time_thres', asrVadSpeechToSilTimeThres, ASR_VAD_END_CONFIRM_KEY, 0, 1000],
  ];
  for (const [field, target, storageKey, lo, hi] of numericDefaults) {
    const value = defaults[field];
    if (typeof value === 'number' && Number.isFinite(value)
        && !hasStoredPref(storageKey)) {
      target.value = Math.min(hi, Math.max(lo, value));
    }
  }
}

/** Apply values carried by a task card. Missing keys deliberately leave the
 * current browser configuration untouched; refs persist through localStorage. */
export function applyAsrConfigValues(values: Record<string, unknown>): boolean {
  let changed = false;
  const url = values.asr_url;
  if (typeof url === 'string' && url.trim()) {
    const normalized = normalizeAsrUrl(url);
    if (normalized) {
      asrUrl.value = normalized;
      persistValue(ASR_URL_KEY)(normalized);
      changed = true;
    }
  }
  if (typeof values.asr_enabled === 'boolean') {
    asrEnabled.value = values.asr_enabled;
    persistValue(ASR_PREF_KEY)(values.asr_enabled ? '1' : '0');
    changed = true;
  }
  if (typeof values.asr_recognize === 'boolean') {
    asrRecognize.value = values.asr_recognize;
    persistValue(ASR_RECOGNIZE_KEY)(values.asr_recognize ? '1' : '0');
    changed = true;
  }
  if (typeof values.asr_streaming === 'boolean') {
    // Legacy cards keep loading cleanly; FunASRNano recognition itself is
    // always live-streamed by voiceInput.
    asrStreaming.value = values.asr_streaming;
    persistValue(ASR_STREAMING_KEY)(values.asr_streaming ? '1' : '0');
    changed = true;
  }
  if (values.asr_delivery_mode === 'realtime' || values.asr_delivery_mode === 'offline') {
    asrDeliveryMode.value = values.asr_delivery_mode;
    persistValue(ASR_DELIVERY_KEY)(values.asr_delivery_mode);
    changed = true;
  }
  if (values.asr_partial_mode === 'ed' || values.asr_partial_mode === 'ctc'
      || values.asr_partial_mode === 'off') {
    asrPartialMode.value = values.asr_partial_mode;
    persistValue(ASR_PARTIAL_KEY)(values.asr_partial_mode);
    changed = true;
  }
  if (values.asr_vad_backend === 'fsmn' || values.asr_vad_backend === 'tenvad'
      || values.asr_vad_backend === 'none') {
    asrVadBackend.value = values.asr_vad_backend;
    persistValue(ASR_VAD_BACKEND_KEY)(values.asr_vad_backend);
    changed = true;
  }
  const numbers: Array<[string, typeof asrVadMaxEndSilenceTime, number, number]> = [
    ['asr_vad_max_end_silence_time', asrVadMaxEndSilenceTime, 0, 10000],
    ['asr_vad_max_start_silence_time', asrVadMaxStartSilenceTime, 0, 60000],
    ['asr_vad_max_single_segment_time', asrVadMaxSingleSegmentTime, 0, 300000],
    ['asr_vad_speech_noise_thres', asrVadSpeechNoiseThres, 0, 1],
    ['asr_vad_sil_to_speech_time_thres', asrVadSilToSpeechTimeThres, 0, 1000],
    ['asr_vad_speech_to_sil_time_thres', asrVadSpeechToSilTimeThres, 0, 1000],
  ];
  for (const [key, target, lo, hi] of numbers) {
    const value = values[key];
    if (typeof value === 'number' && Number.isFinite(value) && value >= lo && value <= hi) {
      target.value = value;
      const storageKeys: Record<string, string> = {
        asr_vad_max_end_silence_time: ASR_VAD_MAX_END_KEY,
        asr_vad_max_start_silence_time: ASR_VAD_MAX_START_KEY,
        asr_vad_max_single_segment_time: ASR_VAD_MAX_SEGMENT_KEY,
        asr_vad_speech_noise_thres: ASR_VAD_NOISE_KEY,
        asr_vad_sil_to_speech_time_thres: ASR_VAD_START_CONFIRM_KEY,
        asr_vad_speech_to_sil_time_thres: ASR_VAD_END_CONFIRM_KEY,
      };
      persistValue(storageKeys[key]!)(value);
      changed = true;
    }
  }
  return changed;
}

// —— 语音「说完自动收尾」三参数（localStorage 持久化，与后端 asr_auto_stop_* 平台
//    默认同一套水合纪律：本机存过（含手改过）的值优先，服务端默认只填空缺）——

const ASR_AUTOSTOP_SILENCE_KEY = 'cerebellum.asr.autoStop.silenceMs';
const ASR_AUTOSTOP_MIN_KEY = 'cerebellum.asr.autoStop.minMs';
const ASR_AUTOSTOP_RMS_KEY = 'cerebellum.asr.autoStop.rmsThreshold';

/** localStorage 数值读取 + 钳带：没存过/存坏（NaN/Inf）回落缺省，越界钳回带内
 *  （与后端 settings_store 的带校验同带，双保险）。 */
function loadClampedNumber(key: string, def: number, lo: number, hi: number): number {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw == null) return def;
    const parsed = Number(raw);
    if (!Number.isFinite(parsed)) return def;
    return Math.min(hi, Math.max(lo, parsed));
  } catch {
    return def;
  }
}

function persistClampedNumber(key: string, lo: number, hi: number): (n: number) => void {
  return (n: number) => {
    try {
      window.localStorage.setItem(key, String(Math.min(hi, Math.max(lo, n))));
    } catch {
      // 隐私模式等写不进去时静默——值仍在本次会话内生效。
    }
  };
}

/** 静音多久判「说完」自动停录识别（ms，[300,10000]，缺省 1500）。 */
export const asrAutoStopSilenceMs = ref(
  loadClampedNumber(ASR_AUTOSTOP_SILENCE_KEY, 1500, 300, 10000));
watch(asrAutoStopSilenceMs, persistClampedNumber(ASR_AUTOSTOP_SILENCE_KEY, 300, 10000));

/** 最短录音时长（ms，[1000,30000]，缺省 3000）——不足此时长即使静音也不收尾。 */
export const asrAutoStopMinMs = ref(
  loadClampedNumber(ASR_AUTOSTOP_MIN_KEY, 3000, 1000, 30000));
watch(asrAutoStopMinMs, persistClampedNumber(ASR_AUTOSTOP_MIN_KEY, 1000, 30000));

/** 帧能量有声阈值（RMS，[0.005,0.5]，缺省 0.045——越小越灵敏）。 */
export const asrAutoStopRmsThreshold = ref(
  loadClampedNumber(ASR_AUTOSTOP_RMS_KEY, 0.045, 0.005, 0.5));
watch(asrAutoStopRmsThreshold, persistClampedNumber(ASR_AUTOSTOP_RMS_KEY, 0.005, 0.5));

/** 平台持久默认（asr_auto_stop_* 三键）水合本机空缺——RunForm 加载
 *  /settings(saved_settings) 时随 hydrateAsrFromSettings 一起调用；本机
 *  localStorage 存过的值（操作员在「高级」里调过）永远优先。 */
export function hydrateAutoStopFromSettings(defaults: {
  asr_auto_stop_silence_ms?: number;
  asr_auto_stop_min_ms?: number;
  asr_auto_stop_rms_threshold?: number;
}): void {
  const silence = defaults.asr_auto_stop_silence_ms;
  if (typeof silence === 'number' && Number.isFinite(silence)
      && !hasStoredPref(ASR_AUTOSTOP_SILENCE_KEY)) {
    asrAutoStopSilenceMs.value = Math.min(10000, Math.max(300, Math.round(silence)));
  }
  const min = defaults.asr_auto_stop_min_ms;
  if (typeof min === 'number' && Number.isFinite(min)
      && !hasStoredPref(ASR_AUTOSTOP_MIN_KEY)) {
    asrAutoStopMinMs.value = Math.min(30000, Math.max(1000, Math.round(min)));
  }
  const rms = defaults.asr_auto_stop_rms_threshold;
  if (typeof rms === 'number' && Number.isFinite(rms)
      && !hasStoredPref(ASR_AUTOSTOP_RMS_KEY)) {
    asrAutoStopRmsThreshold.value = Math.min(0.5, Math.max(0.005, rms));
  }
}

export const ASR_TARGET_RATE = 16000;

/** Float32 PCM（单声道）→ 16 kHz 重采样 + Int16 量化的字节（±1 钳制，无 WAV
 *  头）：流式会话的切片直发这个；批量路径在 pcmToWav16k 里再加 44 字节 RIFF 头。 */
export function pcmToInt16k(samples: Float32Array, sampleRate: number): ArrayBuffer {
  const ratio = ASR_TARGET_RATE / sampleRate;
  const outLen = Math.max(1, Math.round(samples.length * ratio));
  const pcm = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const src = i / ratio;
    const lo = Math.floor(src);
    const hi = Math.min(lo + 1, samples.length - 1);
    const frac = src - lo;
    const v = (samples[lo] ?? 0) * (1 - frac) + (samples[hi] ?? 0) * frac;
    const clamped = Math.max(-1, Math.min(1, v));
    pcm[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
  }
  return pcm.buffer;
}

/** Float32 PCM（单声道）→ 16-bit WAV 字节，重采样到 16 kHz（线性插值；
 *  语音短指令场景足够，保持零依赖便于单测）。 */
export function pcmToWav16k(samples: Float32Array, sampleRate: number): ArrayBuffer {
  const pcmBuf = pcmToInt16k(samples, sampleRate);
  const outLen = new Int16Array(pcmBuf).length;
  const header = new ArrayBuffer(44);
  const view = new DataView(header);
  const dataBytes = outLen * 2;
  writeStr(view, 0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  writeStr(view, 8, 'WAVE');
  writeStr(view, 12, 'fmt ');
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, ASR_TARGET_RATE, true);
  view.setUint32(28, ASR_TARGET_RATE * 2, true); // byte rate
  view.setUint16(32, 2, true); // block align
  view.setUint16(34, 16, true); // bits per sample
  writeStr(view, 36, 'data');
  view.setUint32(40, dataBytes, true);
  const wav = new Uint8Array(44 + dataBytes);
  wav.set(new Uint8Array(header), 0);
  wav.set(new Uint8Array(pcmBuf), 44);
  return wav.buffer;
}

/** 「测试连接」结果解读（RunForm 勾选 ASR 后的自检按钮）：把 /asr 的响应翻成
 *  一句人话——识别出文字才算真的通；空文本说明服务可达但没听出内容；业务错误
 *  （400/502/503 等随响应体回来的 error）原样透出方便定位（地址错、模型没起等）。 */
export interface AsrTestOutcome {
  ok: boolean;
  message: string;
}

/** 峰值电平低于这个值视为「基本没录到声音」（阈值取满量程的 1%；正常说话即使是
 *  笔记本内置麦也远超它）。配合测试按钮的实时波形：直线 + 低峰值 = 话筒侧问题。 */
export const SILENT_PEAK_THRESHOLD = 0.01;

export function describeAsrTestOutcome(resp: {
  ok: boolean;
  text?: string;
  error?: string;
}, peak?: number): AsrTestOutcome {
  if (!resp.ok) {
    return { ok: false, message: `识别失败：${resp.error ?? '服务返回异常'}` };
  }
  const text = resp.text?.trim() ?? '';
  if (text) return { ok: true, message: `连接正常 ✓ 识别结果：「${text}」` };
  // 识别服务活着但返回空——用录音峰值区分「话筒压根没声」和「说了但没听清」。
  if (peak !== undefined && peak < SILENT_PEAK_THRESHOLD) {
    return {
      ok: false,
      message: '录音期间几乎没检测到声音（波形基本是一条直线）——麦克风没选对、被系统静音或没插好；识别服务本身没问题，先调好系统输入设备再测。',
    };
  }
  return {
    ok: true,
    message: '服务可达、识别链路正常，但这次没听出内容——凑近麦克风大声说一句再测一次。',
  };
}

function writeStr(view: DataView, offset: number, text: string): void {
  for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
}

/** MediaRecorder 的 webm/opus 录音 → 16k 单声道 WAV Blob + 诊断信息。
 *  peak = 单声道混合后的峰值电平（0..1）：识别返回空文本时用它区分
 * 「话筒没录到声」（直线波形）和「说了但模型没听清」。 */
export interface RecordingWav {
  wav: Blob;
  peak: number;
  durationS: number;
}

export async function recordingToWavDetailed(blob: Blob): Promise<RecordingWav> {
  const Ctor: typeof AudioContext | undefined =
    window.AudioContext
    ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!Ctor) throw new Error('当前浏览器不支持 Web Audio（无法转码录音）');
  const ctx = new Ctor();
  try {
    const decoded = await ctx.decodeAudioData(await blob.arrayBuffer());
    const channels = decoded.numberOfChannels;
    // 多路混成单声道后编码。
    const mono = new Float32Array(decoded.length);
    let peak = 0;
    for (let c = 0; c < channels; c++) {
      const data = decoded.getChannelData(c);
      for (let i = 0; i < data.length; i++) mono[i] = (mono[i] ?? 0) + data[i]! / channels;
    }
    for (let i = 0; i < mono.length; i++) {
      const a = Math.abs(mono[i]!);
      if (a > peak) peak = a;
    }
    return {
      wav: new Blob([pcmToWav16k(mono, decoded.sampleRate)], { type: 'audio/wav' }),
      peak,
      durationS: decoded.duration,
    };
  } finally {
    void ctx.close().catch(() => undefined);
  }
}

/** MediaRecorder 的 webm/opus 录音 → 16k 单声道 WAV Blob。 */
export async function recordingToWav(blob: Blob): Promise<Blob> {
  return (await recordingToWavDetailed(blob)).wav;
}
