<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
import { computed, nextTick, onMounted, ref } from 'vue';
import {
  bboxCoord1000,
  canvasPosition,
  pointCoord1000,
  type GroundingAnnotation,
  type GroundingAnnotationType,
  type GroundingCapture,
  type GroundingPointRole,
  type GroundingViewSubmission,
} from '../grounding';

const props = defineProps<{
  capture: GroundingCapture;
  saving?: boolean;
}>();

const emit = defineEmits<{
  (e: 'cancel'): void;
  (e: 'save', views: GroundingViewSubmission[]): void;
}>();

interface ViewState {
  stream_id: string;
  frame_id: string;
  timestamp_unix_ms: number;
  image: HTMLImageElement;
  width: number;
  height: number;
  annotations: GroundingAnnotation[];
  loaded: boolean;
}

const ORDER = ['camera_left', 'camera_front', 'camera_right'];
const LABELS: Record<string, string> = {
  camera_left: '左臂',
  camera_front: 'Face',
  camera_right: '右臂',
};
const views = ref<ViewState[]>([]);
const mode = ref<GroundingAnnotationType>('point');
const pointRole = ref<GroundingPointRole>('interaction_point');
const targetId = ref('target-1');
const label = ref('');
const error = ref('');
const canvasEls = new Map<string, HTMLCanvasElement>();
const dragging = new Map<string, [number, number]>();
const previews = new Map<string, [number, number]>();

const total = computed(() => views.value.reduce((sum, view) => sum + view.annotations.length, 0));

function setCanvas(streamId: string, element: unknown): void {
  if (element instanceof HTMLCanvasElement) canvasEls.set(streamId, element);
}

function draw(view: ViewState): void {
  const canvas = canvasEls.get(view.stream_id);
  if (!canvas || !view.loaded) return;
  if (canvas.width !== view.width || canvas.height !== view.height) {
    canvas.width = view.width;
    canvas.height = view.height;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(view.image, 0, 0);
  const renderedWidth = canvas.getBoundingClientRect().width || canvas.width;
  const scale = renderedWidth / canvas.width;
  ctx.lineWidth = Math.max(2, 3 / scale);
  ctx.font = `${Math.max(12, 13 / scale)}px sans-serif`;
  view.annotations.forEach((annotation, index) => {
    if (annotation.type === 'point') {
      const [x = 0, y = 0] = annotation.pixel;
      ctx.strokeStyle = '#d97706';
      ctx.fillStyle = 'rgba(245, 158, 11, .22)';
      ctx.beginPath();
      ctx.arc(x, y, 8 / scale, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(x - 13 / scale, y);
      ctx.lineTo(x + 13 / scale, y);
      ctx.moveTo(x, y - 13 / scale);
      ctx.lineTo(x, y + 13 / scale);
      ctx.stroke();
    } else {
      const [x1 = 0, y1 = 0, x2 = 0, y2 = 0] = annotation.pixel;
      ctx.strokeStyle = '#0f766e';
      ctx.fillStyle = 'rgba(13, 148, 136, .12)';
      ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    }
    const [tx = 0, ty = 0] = annotation.pixel;
    ctx.fillStyle = annotation.type === 'point' ? '#d97706' : '#0f766e';
    ctx.fillText(`${index + 1} · ${annotation.target_id}`, tx + 7 / scale, Math.max(14 / scale, ty - 7 / scale));
  });
  const start = dragging.get(view.stream_id);
  const end = previews.get(view.stream_id);
  if (start && end) {
    const x1 = Math.min(start[0], end[0]);
    const y1 = Math.min(start[1], end[1]);
    const x2 = Math.max(start[0], end[0]);
    const y2 = Math.max(start[1], end[1]);
    ctx.setLineDash([8 / scale, 5 / scale]);
    ctx.strokeStyle = '#2563eb';
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    ctx.setLineDash([]);
  }
}

function pointerPosition(view: ViewState, event: PointerEvent) {
  const canvas = canvasEls.get(view.stream_id);
  if (!canvas) throw new Error('canvas unavailable');
  return canvasPosition(event.clientX, event.clientY, canvas.getBoundingClientRect(), view.width, view.height);
}

function currentIdentity(): { target_id: string; label?: string } | null {
  const id = targetId.value.trim();
  if (!id) {
    error.value = tr('请填写 target_id。');
    return null;
  }
  return { target_id: id, ...(label.value.trim() ? { label: label.value.trim() } : {}) };
}

function onPointerDown(view: ViewState, event: PointerEvent): void {
  error.value = '';
  const identity = currentIdentity();
  if (!identity) return;
  const canvas = canvasEls.get(view.stream_id);
  canvas?.setPointerCapture(event.pointerId);
  const position = pointerPosition(view, event);
  if (mode.value === 'point') {
    view.annotations.push({
      ...identity,
      type: 'point',
      role: pointRole.value,
      pixel: position.pointPixel,
      coord_1000: pointCoord1000(position.pointPixel, view.width, view.height),
    });
    draw(view);
    return;
  }
  dragging.set(view.stream_id, position.edgePixel);
  previews.set(view.stream_id, position.edgePixel);
  draw(view);
}

function onPointerMove(view: ViewState, event: PointerEvent): void {
  if (mode.value !== 'bbox' || !dragging.has(view.stream_id)) return;
  previews.set(view.stream_id, pointerPosition(view, event).edgePixel);
  draw(view);
}

function onPointerUp(view: ViewState, event: PointerEvent): void {
  if (mode.value !== 'bbox') return;
  const start = dragging.get(view.stream_id);
  if (!start) return;
  const identity = currentIdentity();
  const end = pointerPosition(view, event).edgePixel;
  dragging.delete(view.stream_id);
  previews.delete(view.stream_id);
  if (!identity) return;
  const pixel: [number, number, number, number] = [
    Math.min(start[0], end[0]), Math.min(start[1], end[1]),
    Math.max(start[0], end[0]), Math.max(start[1], end[1]),
  ];
  if (pixel[2] <= pixel[0] || pixel[3] <= pixel[1]) {
    error.value = tr('bbox 必须有实际宽度和高度。');
    draw(view);
    return;
  }
  view.annotations.push({
    ...identity,
    type: 'bbox',
    pixel,
    coord_1000: bboxCoord1000(pixel, view.width, view.height),
  });
  draw(view);
}

function undo(view: ViewState): void {
  view.annotations.pop();
  draw(view);
}

function save(): void {
  error.value = '';
  if (!total.value) {
    error.value = tr('请至少标注一个 point 或 bbox。');
    return;
  }
  emit('save', views.value.map((view) => ({
    stream_id: view.stream_id,
    frame_id: view.frame_id,
    width: view.width,
    height: view.height,
    annotations: view.annotations,
  })));
}

onMounted(async () => {
  views.value = props.capture.images
    .slice()
    .sort((a, b) => ORDER.indexOf(a.stream_id) - ORDER.indexOf(b.stream_id))
    .map((item) => ({
      stream_id: item.stream_id,
      frame_id: item.frame_id,
      timestamp_unix_ms: item.timestamp_unix_ms,
      image: new Image(),
      width: 0,
      height: 0,
      annotations: [],
      loaded: false,
    }));
  await nextTick();
  await Promise.all(views.value.map((view) => new Promise<void>((resolve, reject) => {
    const source = props.capture.images.find((item) => item.stream_id === view.stream_id)!;
    view.image.onload = () => {
      if (view.image.naturalWidth !== source.width || view.image.naturalHeight !== source.height) {
        reject(new Error(tr('{0} 原图尺寸与服务端冻结记录不一致', { '0': view.stream_id })));
        return;
      }
      view.width = view.image.naturalWidth;
      view.height = view.image.naturalHeight;
      view.loaded = true;
      draw(view);
      resolve();
    };
    view.image.onerror = () => reject(new Error(tr('{0} 图片解码失败', { '0': view.stream_id })));
    view.image.src = `data:${source.media_type};base64,${source.base64}`;
  }))).catch((reason: unknown) => {
    error.value = reason instanceof Error ? reason.message : String(reason);
  });
});
</script>

<template>
  <div class="backdrop" @click.self="emit('cancel')">
    <section class="dialog" role="dialog" aria-modal="true" :aria-label="tr('目标标注')">
      <header>
        <div>
          <h2>{{ tr('目标标注') }}</h2>
          <p>{{ tr('坐标按冻结帧的原始尺寸计算，页面缩放不会影响结果。') }}</p>
        </div>
        <button class="close" :aria-label="tr('关闭')" @click="emit('cancel')"><UiTooltip parent-trigger :label="tr('关闭')">×</UiTooltip></button>
      </header>

      <div class="controls">
        <div class="segmented">
          <button :class="{ on: mode === 'point' }" @click="mode = 'point'">● Point</button>
          <button :class="{ on: mode === 'bbox' }" @click="mode = 'bbox'">▱ Bbox</button>
        </div>
        <label>target_id<input v-model="targetId" maxlength="64" /></label>
        <label>{{ tr('标签（可选）') }}<input v-model="label" maxlength="80" placeholder="cup_handle" /></label>
        <label v-if="mode === 'point'">{{ tr('Point 角色') }}
          <select v-model="pointRole">
            <option value="interaction_point">interaction point</option>
            <option value="object_point">object point</option>
          </select>
        </label>
      </div>

      <div class="camera-grid">
        <article v-for="view in views" :key="view.stream_id" class="camera-card">
          <div class="camera-head">
            <strong>{{ LABELS[view.stream_id] ?? view.stream_id }}</strong>
            <span>{{ view.width }}×{{ view.height }}</span>
          </div>
          <div class="canvas-wrap">
            <canvas
              :ref="(element) => setCanvas(view.stream_id, element)"
              @pointerdown="onPointerDown(view, $event)"
              @pointermove="onPointerMove(view, $event)"
              @pointerup="onPointerUp(view, $event)"
            />
          </div>
          <div class="camera-foot">
            <code>{{ view.stream_id }}</code>
            <span>{{ view.annotations.length }} {{ tr('个标注') }}</span>
            <button :disabled="!view.annotations.length" @click="undo(view)">{{ tr('撤销') }}</button>
          </div>
          <div v-if="view.annotations.length" class="annotation-list">
            <div v-for="(annotation, index) in view.annotations" :key="`${index}-${annotation.type}`">
              <span>{{ index + 1 }}. {{ annotation.type }} · {{ annotation.target_id }}</span>
              <code>px [{{ annotation.pixel.join(', ') }}] · 1000 [{{ annotation.coord_1000.join(', ') }}]</code>
            </div>
          </div>
        </article>
      </div>

      <div class="formula">
        {{ tr('point：像素范围 [0,W−1]×[0,H−1]；bbox：边界范围 [0,W]×[0,H]；相对坐标 = round(原图坐标 ÷ 原图宽高 × 1000)。') }}
      </div>
      <div v-if="error" class="error">{{ error }}</div>
      <footer>
        <span>{{ tr('共') }} {{ total }} {{ tr('个标注 · 原点左上，x 向右，y 向下') }}</span>
        <div><button @click="emit('cancel')">{{ tr('取消') }}</button><button class="primary" :disabled="saving" @click="save">{{ saving ? tr('保存中…') : tr('应用到任务') }}</button></div>
      </footer>
    </section>
  </div>
</template>

<style scoped>
.backdrop { position: fixed; inset: 0; z-index: 100; display: grid; place-items: center; padding: 24px; background: rgba(15, 23, 42, .55); }
.dialog { width: min(1380px, 96vw); max-height: 94vh; overflow: auto; padding: 18px; border: 1px solid var(--xr-line-control); border-radius: var(--xr-radius-md); background: var(--xr-surface-2); box-shadow: 0 24px 70px rgba(15, 23, 42, .28); }
header, footer, .camera-head, .camera-foot { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
h2 { margin: 0; color: var(--xr-text-strong); font-size: 18px; }
header p { margin: 3px 0 0; color: var(--xr-text-2); font-size: 12px; }
button, input, select { font: inherit; }
button { border: 1px solid var(--xr-line-control); border-radius: 6px; padding: 6px 10px; color: var(--xr-text-soft); background: var(--xr-control-bg); cursor: pointer; }
button:disabled { opacity: .45; cursor: default; }
.close { border: 0; background: transparent; font-size: 25px; }
.controls { display: flex; align-items: end; gap: 10px; margin: 16px 0 12px; flex-wrap: wrap; }
.controls label { min-width: 150px; color: var(--xr-text-2); font-size: 11px; }
.controls input, .controls select { display: block; width: 100%; margin-top: 3px; padding: 6px 8px; border: 1px solid var(--xr-line-strong); border-radius: 6px; background: var(--xr-control-bg); color: var(--xr-text-strong); }
.segmented { display: flex; border: 1px solid var(--xr-line-control); border-radius: 6px; overflow: hidden; }
.segmented button { border: 0; border-radius: 0; }
.segmented button.on { color: #fff; background: var(--xr-action-fill); }
.camera-grid { display: grid; grid-template-columns: minmax(0,3fr) minmax(0,4fr) minmax(0,3fr); gap: 10px; align-items: start; }
.camera-card { min-width: 0; overflow: hidden; border: 1px solid var(--xr-line-strong); border-radius: 8px; background: var(--xr-surface); }
.camera-head, .camera-foot { padding: 7px 9px; color: var(--xr-text-soft); font-size: 11px; }
.camera-head strong { color: var(--xr-text-strong); font-size: 12px; }
.canvas-wrap { line-height: 0; background: var(--xr-line-soft); }
canvas { display: block; width: 100%; height: auto; cursor: crosshair; touch-action: none; }
.camera-foot button { margin-left: auto; padding: 3px 7px; font-size: 10px; }
code { color: var(--xr-text-2); font: 10px ui-monospace, SFMono-Regular, Menlo, monospace; }
.annotation-list { max-height: 130px; overflow: auto; border-top: 1px solid var(--xr-line-soft); padding: 6px 9px; }
.annotation-list div { display: flex; flex-direction: column; gap: 2px; padding: 4px 0; color: var(--xr-text-soft); font-size: 11px; }
.formula { margin-top: 12px; padding: 8px 10px; border-left: 3px solid var(--xr-action); background: var(--xr-surface-soft); color: var(--xr-text-soft); font-size: 11px; }
.error { margin-top: 8px; padding: 7px 9px; border: 1px solid var(--xr-danger-line); border-radius: 6px; color: var(--xr-danger); background: var(--xr-danger-surface); }
footer { margin-top: 12px; color: var(--xr-text-2); font-size: 11px; }
footer div { display: flex; gap: 8px; }
button.primary { border-color: var(--xr-action); color: #fff; background: var(--xr-action-fill); }
@media (max-width: 900px) { .backdrop { padding: 8px; } .camera-grid { grid-template-columns: 270px 360px 270px; overflow-x: auto; } .controls { align-items: stretch; } footer { align-items: flex-end; } }
</style>
