import { onScopeDispose, ref, watch, type Ref } from 'vue';
import type { ObservationPayload, System0MediaSource } from './api';
import { mediaSelectionKey, rpcCameraFrames, system0Cameras } from './system0Media';
import { connectMjpeg } from './mjpeg';
import { useDocumentVisible } from './polling';
import { addTraffic, payloadBytes } from './netStats';

/** One connection for all cameras; hidden pages and retired selections release it. */
export function useRapPreview(url: () => string, system0: () => System0MediaSource | null | undefined,
  active: Ref<boolean>) {
  const frames = ref<Record<string, string>>({});
  const fps = ref(0);
  const error = ref('');
  const loading = ref(false);
  const visible = useDocumentVisible();
  const stop = watch([() => active.value && visible.value, () => mediaSelectionKey(system0())],
    ([enabled], _, cleanup) => {
      frames.value = {};
      fps.value = 0;
      error.value = ''; loading.value = false;
      if (!enabled) return;
      const selected = system0();
      if (!selected) return;
      const cameras = system0Cameras(selected);
      if (cameras.length && cameras.every(camera => camera.mjpegUrl)) {
        let received = 0;
        let measuredAt = performance.now();
        const errors: Record<string, string> = {};
        const stops = cameras.map(camera => connectMjpeg(camera.mjpegUrl, src => {
          frames.value = { ...frames.value, [camera.id]: src };
          received += 1;
          delete errors[camera.id];
          error.value = Object.values(errors).join('；');
        }, message => {
          errors[camera.id] = `${camera.label}: ${message}`;
          error.value = Object.values(errors).join('；');
        }));
        const timer = setInterval(() => {
          const now = performance.now();
          fps.value = received * 1000 / Math.max(1, now - measuredAt) / cameras.length;
          measuredAt = now; received = 0;
        }, 1000);
        cleanup(() => { stops.forEach(stop => stop()); clearInterval(timer); });
        return;
      }
      const stream = new EventSource(url());
      let closed = false;
      let received = 0;
      let lastFrame = performance.now();
      let measuredAt = lastFrame;
      let sequence: number | undefined;
      let epoch = 0;
      let pending: Record<string, string> | null = null;
      let decoding = false;
      // Decode a complete camera set before swapping it into the DOM. Keep only
      // the latest queued set; a slow browser must not accumulate video latency.
      const display = async () => {
        if (decoding) return;
        decoding = true;
        try {
          while (pending && !closed) {
            const next = pending;
            const frameEpoch = epoch;
            pending = null;
            await Promise.all(Object.values(next).map(async src => {
              const image = new Image();
              image.src = src;
              await image.decode();
            }));
            if (closed) return;
            if (frameEpoch !== epoch) continue;
            frames.value = next;
            loading.value = false;
            error.value = '';
            received += 1;
            lastFrame = performance.now();
          }
        } catch (e) {
          if (!closed && !loading.value) error.value = `图像解码失败，保留上一帧：${String(e)}`;
        } finally {
          decoding = false;
        }
      };
      stream.onmessage = event => {
        if (closed) return;
        addTraffic('video', payloadBytes(event.data));
        try {
          const observation: ObservationPayload = JSON.parse(event.data);
          const current = system0();
          if (!current) return;
          if (observation.state === 'loading' && observation.code === 'environment_reset') {
            epoch += 1;
            loading.value = true; fps.value = 0; received = 0; pending = null;
            error.value = observation.detail || '仿真正在切换场景，当前画面非实时';
            return;
          }
          loading.value = false;
          const next = rpcCameraFrames(observation, current);
          if (!Object.keys(next).length) return;
          if (observation.cache?.sequence !== undefined && observation.cache.sequence === sequence) return;
          sequence = observation.cache?.sequence;
          pending = next;
          void display();
        } catch (e) {
          fps.value = 0;
          received = 0;
          error.value = e instanceof Error ? e.message : String(e);
        }
      };
      stream.onerror = () => {
        if (closed || loading.value) return;
        fps.value = 0;
        received = 0;
        error.value = '图像连接中断，保留上一帧，正在重连…';
      };
      const timer = setInterval(() => {
        const now = performance.now();
        fps.value = received * 1000 / Math.max(1, now - measuredAt);
        received = 0;
        measuredAt = now;
        if (!loading.value && now - lastFrame > 2000) {
          error.value ||= '等待新的 RAP 图像，当前显示上一帧…';
        }
      }, 1000);
      cleanup(() => { closed = true; pending = null; stream.close(); clearInterval(timer); });
    }, { immediate: true });
  onScopeDispose(stop);
  return { frames, fps, error, loading };
}
