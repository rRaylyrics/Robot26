<script setup lang="ts">
/** 麦克风实时波形：给「录到没录到？」一个肉眼答案。挂在任何已授权的 MediaStream
 *  上（只消费、不拥有——轨道的 start/stop 由调用方管）：
 *  语音输入测试按钮（RunForm）与纠偏弹窗录音（HumanJudgePanel）共用。
 *  上半屏是时域波形，底部一条音量条；说话时波形应明显起伏，
 *  一直一条直线 = 麦克风没采到声音（设备选错 / 系统静音）。 */
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';

const props = defineProps<{ stream: MediaStream }>();
const canvas = ref<HTMLCanvasElement | null>(null);

let audioCtx: AudioContext | null = null;
let source: MediaStreamAudioSourceNode | null = null;
let analyser: AnalyserNode | null = null;
let raf = 0;
let data: Uint8Array<ArrayBuffer> = new Uint8Array(0);

function start(): void {
  stop();
  const Ctor: typeof AudioContext | undefined =
    window.AudioContext
    ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!Ctor || !props.stream.getAudioTracks().length) return;
  audioCtx = new Ctor();
  // 被自动播放策略挂起（不在用户手势链里创建）时尽力恢复——恢复不了只是没画面，
  // 不影响录音本身。
  if (audioCtx.state === 'suspended') void audioCtx.resume().catch(() => undefined);
  source = audioCtx.createMediaStreamSource(props.stream);
  analyser = audioCtx.createAnalyser();
  analyser.fftSize = 2048;
  source.connect(analyser);
  data = new Uint8Array(analyser.fftSize);
  draw();
}

function stop(): void {
  cancelAnimationFrame(raf);
  raf = 0;
  source?.disconnect();
  source = null;
  analyser = null;
  if (audioCtx) {
    void audioCtx.close().catch(() => undefined);
    audioCtx = null;
  }
}

/** Canvas 绘制色从 :root 的 token 读（var() 在 fillStyle 里无效）。每帧读一次
 *  计算样式代价可忽略：波形本身就在 rAF 里，且颜色要跟随主题变化。 */
function canvasTones(): { bg: string; line: string; ok: string; quiet: string } {
  const css = getComputedStyle(document.documentElement);
  const read = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback;
  return {
    bg: read('--xr-surface-2', '#f8fafc'),
    line: read('--xr-action', '#2563eb'),
    ok: read('--xr-ok', '#16a34a'),
    quiet: read('--xr-line-control', '#cbd5e1'),
  };
}

function draw(): void {
  const el = canvas.value;
  if (!el || !analyser) return;
  analyser.getByteTimeDomainData(data);
  const view = el.getContext('2d');
  if (!view) return;
  const w = el.width;
  const h = el.height;
  const waveH = h - 6; // 底部 6px 留给音量条
  // Canvas 取不到 var()，从计算样式读 token（token 改了波形跟着改）。
  const tone = canvasTones();
  view.fillStyle = tone.bg;
  view.fillRect(0, 0, w, h);

  // 波形线
  view.strokeStyle = tone.line;
  view.lineWidth = 1.5;
  view.beginPath();
  const step = w / data.length;
  for (let i = 0; i < data.length; i++) {
    const v = (data[i] ?? 128) / 128 - 1; // -1..1
    const x = i * step;
    const y = waveH / 2 - v * (waveH / 2 - 1);
    if (i === 0) view.moveTo(x, y);
    else view.lineTo(x, y);
  }
  view.stroke();

  // 音量条（RMS 放大 3 倍显示——语音 RMS 通常远小于峰值）
  let sum = 0;
  for (let i = 0; i < data.length; i++) {
    const v = (data[i] ?? 128) / 128 - 1;
    sum += v * v;
  }
  const rms = Math.min(1, Math.sqrt(sum / data.length) * 3);
  view.fillStyle = rms > 0.05 ? tone.ok : tone.quiet; // 有声绿 / 安静灰
  view.fillRect(0, h - 4, w * rms, 4);

  raf = requestAnimationFrame(draw);
}

onMounted(start);
watch(() => props.stream, start);
onBeforeUnmount(stop);
</script>

<template>
  <canvas ref="canvas" class="mic-wave" width="480" height="46" />
</template>

<style scoped>
.mic-wave {
  display: block;
  width: 100%;
  height: 46px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-xs);
  box-sizing: border-box;
}
</style>
