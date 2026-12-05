/** Capture an utterance, retain the run audio, and transcribe through XR Brain. */
import { computed, ref, shallowRef, onScopeDispose, type Ref } from 'vue';
import type { CerebellumClient } from './api';
import { transcribeWithBrain } from './brainSpeech';
import {
  SILENT_PEAK_THRESHOLD,
  asrAutoStopMinMs,
  asrAutoStopRmsThreshold,
  asrAutoStopSilenceMs,
  asrEnabled,
  asrRecognize,
  recordingToWavDetailed,
} from './asr';

export interface VoiceInput {
  /** 「语音输入」开关开着即显示语音入口（识别与否由 asrRecognize × 地址
   *  决定——两者不齐 = 只录字不出的「留存」模式，原始音频照样进平台档案）。 */
  active: Ref<boolean>;
  recording: Ref<boolean>;
  streaming: Ref<boolean>;
  recognizing: Ref<boolean>;
  hint: Ref<string | null>;
  liveMic: Ref<MediaStream | null>;
  /** 弹窗打开：直接开始识别（批量录音或流式会话，跟随 RunForm 子开关）。 */
  begin: () => void;
  /** 🎤 按钮：录音中 = 停止并识别；否则开始。 */
  toggle: () => void;
  /** 弹窗关闭：丢弃录音/流式会话，不上传。 */
  cancel: () => void;
}

/** 语音「说完自动收尾」可调参数（系统设置 ASR「高级」三控件；浏览器 localStorage
 *  里操作员改过的值优先，平台 asr_auto_stop_* 持久默认只水合本机空缺——见
 *  asr.ts 的同名 refs）。 */
export interface AutoStopConfig {
  /** 静音多久判「说完」（ms）。 */
  silenceMs: number;
  /** 最短录音时长（ms）——不足此长度即使静音也不收尾。 */
  minMs: number;
  /** 帧能量有声阈值（RMS，0..1，越小越灵敏）。 */
  rmsThreshold: number;
  /** 帧内高幅值采样的占比阈值（0..1，配 AUTO_STOP_HOT_SAMPLE 判稀疏峰）。 */
  hotFraction: number;
}

/** 缺省（2026-08 二次校准，比首版更抗噪——用户实测「最短 3 秒等了 4 秒也没自动
 *  结束」的两类根因都吃这里 + 时钟改造）：
 *  - rms 0.035→0.045：AGC 抬过的底噪（风扇/电机环境常态 ~0.02+）在 0.035 档
 *    仍会零星过阈，lastVoiceAt 被不断刷新、永远等不到「连续静音」；
 *  - hotSample 0.12→0.18 / hotFraction 0.02→0.03：稀疏峰判定同上调，避免底噪
 *    毛刺单独被判成说话；
 *  - silence 1200→1500ms：阈值放宽后留给句间正常停顿的余量。
 *  min 3000 / max 60000 维持不变。 */
export const AUTO_STOP_DEFAULTS: AutoStopConfig = {
  silenceMs: 1500,
  minMs: 3000,
  rmsThreshold: 0.045,
  hotFraction: 0.03,
};
/** 高幅值采样的绝对电平（0..1）：帧内越过它的采样占比 ≥ hotFraction 即认为
 *  「有说话的稀疏峰」（辅音/爆破音）。不进设置——和 rmsThreshold 是同一判据
 *  的两条腿，拆开调没意义。 */
const AUTO_STOP_HOT_SAMPLE = 0.18;
// 兜底：无论如何 60 秒强制收尾——环境判断全失效时录音也不会挂死到无界。
const AUTO_STOP_MAX_MS = 60000;

/** 单帧「有声」判定（纯函数）：能量过阈，或帧内有足够比例的高幅值采样（说话
 *  辅音/爆破音的稀疏峰——均匀底噪两个条件都过不了）。 */
export function frameIsVoice(rms: number, hotFraction: number, cfg: AutoStopConfig): boolean {
  return rms >= cfg.rmsThreshold || hotFraction >= cfg.hotFraction;
}

/** 自动收尾决策（纯函数，三个时间戳同一时钟、单位 ms）：
 *  - 'stop' = 已过最短时长且连续静音满 silenceMs；
 *  - 'max'  = 已达 60s 硬上限（优先报——提示语不同）；
 *  - null   = 继续录。 */
export function decideAutoStop(
  startedAt: number,
  lastVoiceAt: number,
  now: number,
  cfg: AutoStopConfig,
): 'stop' | 'max' | null {
  if (now - startedAt >= AUTO_STOP_MAX_MS) return 'max';
  if (now - startedAt >= cfg.minMs && now - lastVoiceAt >= cfg.silenceMs) return 'stop';
  return null;
}

export function useVoiceInput(
  client: CerebellumClient,
  /** 识别文本到达（部分识别也会滚动到达）：填入宿主输入框。返回的字符串会
   *  作为完成提示显示在 hint 位置（如「已填入——可修改后提交」）。 */
  onText: (text: string, filled: { language?: string }) => string | void,
  /** F5.3：本次录音归属的任务 id（打录音窗口标记用）。getter 形式——弹窗
   *  生命周期内活动任务可能切换；返回空 = 无任务上下文，平台落档时自取
   *  活动 run。 */
  taskId?: () => string | null | undefined,
  options: { recognitionOnly?: boolean } = {},
): VoiceInput {
  function markAsr(phase: 'begin' | 'end'): void {
    if (!options.recognitionOnly) void client.asrMarker(phase, taskId?.() ?? null);
  }

  const active = computed(() => options.recognitionOnly || asrEnabled.value);
  const recognizeOnStop = computed(() => options.recognitionOnly || asrRecognize.value);
  const recording = ref(false);
  const streaming = computed(() => false);
  const recognizing = ref(false);
  const hint = ref<string | null>(null);
  const liveMic = shallowRef<MediaStream | null>(null);
  const asrHttpsPort = ref(0);

  void client.config().then((cfg) => {
    asrHttpsPort.value = cfg.https_port ?? 0;
  }).catch(() => {
    asrHttpsPort.value = 0;
  });

  // ---- 批量路径状态 ----
  let mediaRecorder: MediaRecorder | null = null;
  let recordChunks: Blob[] = [];
  let micStream: MediaStream | null = null;
  let discardRecording = false;
  // 开工令牌（与流式 streamStartToken 同款）：入口 ++ 即作废前一次仍在
  // await getUserMedia 的挂起开工——连击/重挂载时旧挂起完工后自行收尾还麦，
  // 否则会变成无人认领的僵尸录音：再补一组 begin/end marker，回放语音轨
  // 凭空多窗（「小尾巴」的历史来源之一）。
  let batchStartToken = 0;

  // ---- 自动收尾（静音检测）状态 ----
  let silenceTimer: number | null = null;
  let meterCtx: AudioContext | null = null;
  let meterSource: MediaStreamAudioSourceNode | null = null;
  let meterAnalyser: AnalyserNode | null = null;
  let meterData: Uint8Array<ArrayBuffer> | null = null;
  // meterCtx 是本监测自建（要关）还是借来的（流式路径的 streamCtx，由
  // teardownStreamCapture 负责关）——单 AudioContext 纪律。
  let ownsMeterCtx = false;
  // 60s 硬上限的墙钟锚点（performance.now()）：后台标签页 AudioContext 可能被
  // 系统挂起（音频时钟停走），静音判定的音频时钟届时不走，但墙钟照走——回到
  // 前台/下一次（被节流的）tick 时用它强制收尾。
  let recordingStartedWall = 0;
  // 静音判定走音频时钟（AudioContext.currentTime ×1000）：setInterval 在后台
  // 标签页会被节流成分钟级，但音频渲染线程照跑、currentTime 照走表——用音频
  // 时钟算「连续静音」不会被节流骗成「才过了 0.1 秒」。
  let startedAudioMs = 0;
  let lastVoiceAudioMs = 0;
  let visibilityAutoStop: (() => void) | null = null;

  /** 每次评估时从设置 refs 现读——系统设置里改灵敏度/时长对进行中的录音即时生效。 */
  function autoStopConfig(): AutoStopConfig {
    return {
      silenceMs: asrAutoStopSilenceMs.value,
      minMs: asrAutoStopMinMs.value,
      rmsThreshold: asrAutoStopRmsThreshold.value,
      hotFraction: AUTO_STOP_DEFAULTS.hotFraction,
    };
  }

  let transcription: AbortController | null = null;

  function audioCtor(): typeof AudioContext | undefined {
    return window.AudioContext
      ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  }

  function stopSilenceMonitor(): void {
    if (silenceTimer != null) window.clearInterval(silenceTimer);
    silenceTimer = null;
    if (visibilityAutoStop != null) {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      visibilityAutoStop = null;
    }
    try { meterSource?.disconnect(); } catch { /* best effort */ }
    if (ownsMeterCtx) {
      // 借来的 analyser（流式路径）不 disconnect / 不关 ctx——那是
      // teardownStreamCapture 的职责；只拆自建的。
      try { meterAnalyser?.disconnect(); } catch { /* best effort */ }
    }
    meterSource = null;
    meterAnalyser = null;
    meterData = null;
    if (meterCtx && ownsMeterCtx) {
      void meterCtx.close().catch(() => undefined);
    }
    meterCtx = null;
    ownsMeterCtx = false;
  }

  function evaluateAutoStopOnce(onAutoStop: () => void): void {
    const ctx = meterCtx;
    const analyser = meterAnalyser;
    const data = meterData;
    if (!recording.value || !ctx || !analyser || !data) return;
    analyser.getByteTimeDomainData(data);
    let sum = 0;
    let hot = 0;
    for (const sample of data) {
      const centered = (sample - 128) / 128;
      sum += centered * centered;
      if (Math.abs(centered) >= AUTO_STOP_HOT_SAMPLE) hot++;
    }
    const rms = Math.sqrt(sum / data.length);
    const cfg = autoStopConfig();
    const audioNow = ctx.currentTime * 1000;
    if (frameIsVoice(rms, hot / data.length, cfg)) lastVoiceAudioMs = audioNow;
    const decision = decideAutoStop(startedAudioMs, lastVoiceAudioMs, audioNow, cfg);
    if (decision) {
      hint.value = decision === 'max'
        ? '已达最长录音时长，自动收尾识别…'
        : '检测到连续静音，正在自动收尾识别…';
      stopSilenceMonitor();
      onAutoStop();
      return;
    }
    // 墙钟兜底：音频时钟被挂起（后台标签被系统暂停音频渲染）时 decideAutoStop
    // 永远拿不到进展——用 performance.now() 的 60s 强制收尾接住。
    if (performance.now() - recordingStartedWall >= AUTO_STOP_MAX_MS) {
      hint.value = '已达最长录音时长，自动收尾识别…';
      stopSilenceMonitor();
      onAutoStop();
    }
  }

  function onVisibilityChange(): void {
    // 回前台立即评估一次：后台标签的 interval 被节流成分钟级，操作员切回来的
    // 那一刻静音多半早已满足——不等下一个 100ms tick。
    if (document.visibilityState === 'visible' && visibilityAutoStop) {
      evaluateAutoStopOnce(visibilityAutoStop);
    }
  }

  function startSilenceMonitor(
    stream: MediaStream,
    onAutoStop: () => void,
    /** 流式路径把已建的 analyser/ctx 借进来（单 AudioContext，不再另开
     *  meterCtx）；批量路径不传、自建一套。 */
    reuse?: { analyser: AnalyserNode; ctx: AudioContext },
  ): void {
    stopSilenceMonitor();
    if (reuse) {
      meterCtx = reuse.ctx;
      meterAnalyser = reuse.analyser;
      ownsMeterCtx = false;
    } else {
      const Ctor = audioCtor();
      if (!Ctor) return;
      try {
        meterCtx = new Ctor();
        // 非用户手势链上创建的 ctx 可能初始为 suspended——音频时钟停走会让
        // 静音判定永不触发，显式 resume 拉起来（best effort）。
        void meterCtx.resume().catch(() => undefined);
        meterSource = meterCtx.createMediaStreamSource(stream);
        meterAnalyser = meterCtx.createAnalyser();
        meterAnalyser.fftSize = 1024;
        meterSource.connect(meterAnalyser);
        ownsMeterCtx = true;
      } catch {
        stopSilenceMonitor();
        return;
      }
    }
    meterData = new Uint8Array(meterAnalyser.fftSize);
    recordingStartedWall = performance.now();
    startedAudioMs = meterCtx.currentTime * 1000;
    lastVoiceAudioMs = startedAudioMs;
    visibilityAutoStop = onAutoStop;
    document.addEventListener('visibilitychange', onVisibilityChange);
    silenceTimer = window.setInterval(() => evaluateAutoStopOnce(onAutoStop), 100);
  }

  function releaseMic(): void {
    stopSilenceMonitor();
    liveMic.value = null;
    micStream?.getTracks().forEach((track) => track.stop());
    micStream = null;
  }

  async function acquireMic(): Promise<MediaStream | null> {
    if (!navigator.mediaDevices?.getUserMedia) {
      const host = window.location.hostname;
      hint.value = asrHttpsPort.value > 0
        ? `当前 http://${host}:${window.location.port} 不是安全上下文，浏览器禁用了麦克风——请改用 https://${host}:${asrHttpsPort.value} 打开本页面（首次接受一次自签证书警告），再重试语音输入。`
        : '当前页面不是安全上下文，浏览器禁用了麦克风——请用 localhost（或启用平台 https 端口）打开本页面后重试。';
      return null;
    }
    try {
      return await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
      hint.value = '麦克风不可用——请允许浏览器麦克风权限后重试。';
      return null;
    }
  }

  /* ===== 批量：录一段 → 转 wav → /asr ===== */

  function stopRecording(): void {
    if (!recording.value) return;
    recording.value = false;
    markAsr('end');
    try {
      mediaRecorder?.stop();
    } catch {
      mediaRecorder = null;
      releaseMic();
    }
  }

  async function handleRecordingStop(): Promise<void> {
    const recorder = mediaRecorder;
    const chunks = recordChunks;
    mediaRecorder = null;
    recordChunks = [];
    releaseMic();
    if (discardRecording) {
      discardRecording = false;
      return;
    }
    if (!recorder || chunks.length === 0) {
      hint.value = '没有录到声音，请重试。';
      return;
    }
    const controller = new AbortController();
    transcription = controller;
    recognizing.value = true;
    const recognize = recognizeOnStop.value;
    hint.value = recognize ? '识别中…' : '留存录音中…';
    try {
      const { wav, peak } = await recordingToWavDetailed(
        new Blob(chunks, { type: recorder.mimeType || undefined }));
      controller.signal.throwIfAborted();
      const retained = options.recognitionOnly ? Promise.resolve(null) : client.asrAudio(wav, { retainOnly: true, taskId: taskId?.() ?? null })
        .catch(() => null);
      if (recognize) {
        const text = await transcribeWithBrain(wav, controller.signal);
        controller.signal.throwIfAborted();
        if (text) {
          hint.value = onText(text, {}) || null;
        } else {
          hint.value = peak < SILENT_PEAK_THRESHOLD
            ? '麦克风几乎没有录到声音，请检查输入设备。'
            : '识别未返回文字，请重试。';
        }
      } else {
        const result = await retained;
        controller.signal.throwIfAborted();
        hint.value = result?.retained ? '录音已留存到任务档案。' : '未能留存录音。';
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        hint.value = error instanceof Error ? error.message : String(error);
      }
    } finally {
      transcription = null;
      recognizing.value = false;
    }
  }

  async function startRecording(): Promise<void> {
    if (recording.value || recognizing.value) return;
    const startToken = ++batchStartToken;
    hint.value = null;
    const stream = await acquireMic();
    if (!stream) return;
    // await 期间弹窗关闭/取消（cancel 涨令牌）或更新的开工已夺权：麦克即取
    // 即还，绝不开工——挂起完工不问去向就是僵尸会话与重复 marker 的来源。
    if (startToken !== batchStartToken || !active.value) {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    micStream = stream;
    liveMic.value = stream;
    recordChunks = [];
    discardRecording = false;
    mediaRecorder = new MediaRecorder(stream);
    mediaRecorder.ondataavailable = (e) => {
      if (e.data.size > 0) recordChunks.push(e.data);
    };
    mediaRecorder.onstop = () => {
      void handleRecordingStop();
    };
    mediaRecorder.start();
    recording.value = true;
    markAsr('begin');
    startSilenceMonitor(stream, stopRecording);
  }

  /** 弹窗关闭/取消录音：只释放设备，不上传识别。 */
  function cancelRecording(): void {
    // 流式路径的「end」打点与收尾归 stopStreaming(false)——不拦这条，取消
    // 一次会连打两个 end marker（批量路径一个 + 流式路径一个），回放语音轨
    // 上多出一个假的零宽窗口点。
    if (!recording.value) return;
    discardRecording = true;
    stopRecording();
  }

  function begin(): void {
    hint.value = null;
    if (!active.value) return;
    void startRecording();
  }

  function toggle(): void {
    if (recording.value) stopRecording();
    else void startRecording();
  }

  function cancel(): void {
    batchStartToken += 1;
    cancelRecording();
    transcription?.abort();
    hint.value = null;
  }

  onScopeDispose(() => {
    cancel();
  });

  return {
    active,
    recording,
    streaming,
    recognizing,
    hint,
    liveMic,
    begin,
    toggle,
    cancel,
  };
}
