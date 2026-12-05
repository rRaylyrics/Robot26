import { afterEach, expect, it, vi } from 'vitest';
import { effectScope, nextTick, ref } from 'vue';
import { useRapPreview } from '../src/rapPreview';
import { connectMjpeg } from '../src/mjpeg';
vi.mock('../src/mjpeg', () => ({ connectMjpeg: vi.fn(() => vi.fn()) }));

let scope: ReturnType<typeof effectScope>;
afterEach(() => { scope?.stop(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it('uses discovered MJPEG URLs without SSE and retires them on selection change', async () => {
  vi.useFakeTimers();
  vi.mocked(connectMjpeg).mockClear();
  const source = vi.fn();
  vi.stubGlobal('EventSource', source);
  const selected = ref<any>({ selected: 'worker2', motion_addr: 'localhost:53157',
    camera_streams: ['front', 'left', 'right'].map(id => ({ id, stream_id: id, role: id,
      whep_url: '', mjpeg_url: `http://worker2:53158/rgb/${id}.mjpg` })) });
  const active = ref(true);
  scope = effectScope();
  const preview = scope.run(() => useRapPreview(() => '/obs/stream', () => selected.value, active))!;
  expect(source).not.toHaveBeenCalled();
  expect(connectMjpeg).toHaveBeenCalledTimes(3);
  for (const [url, onFrame] of vi.mocked(connectMjpeg).mock.calls) onFrame(`blob:${url}`);
  await vi.advanceTimersByTimeAsync(1000);
  expect(Object.keys(preview.frames.value)).toHaveLength(3);
  expect(preview.fps.value).toBe(1);
  const stops = vi.mocked(connectMjpeg).mock.results.map(result => result.value);
  selected.value = { ...selected.value, selected: 'other' };
  await nextTick();
  stops.forEach(stop => expect(stop).toHaveBeenCalledOnce());
  expect(preview.frames.value).toEqual({});
  expect(connectMjpeg).toHaveBeenCalledTimes(6);
});

it('streams fresh frames, measures rate, releases old selections and reconnects without polling', async () => {
  vi.useFakeTimers();
  const connections: any[] = [];
  class Source {
    close = vi.fn();
    onmessage?: (event: any) => void;
    onerror?: () => void;
    constructor(public url: string) { connections.push(this); }
  }
  vi.stubGlobal('EventSource', Source);
  vi.stubGlobal('Image', class { src = ''; decode = () => Promise.resolve(); });
  const selected = ref<any>({ selected: 'a', motion_addr: 'localhost:1', updated_at: 1,
    camera_streams: [{ id: 'camera_front', stream_id: 'front', role: 'head', label: 'front', whep_url: '' }] });
  const active = ref(true);
  scope = effectScope();
  const preview = scope.run(() => useRapPreview(() => '/obs/stream', () => selected.value, active))!;
  const emit = (source: any, sequence: number, selectedId = 'a', stale = false) => source.onmessage({ data: JSON.stringify({
    images: [{ stream_id: 'front', media_type: 'image/jpeg', base64: 'YWJj' }],
    cache: { sequence, source_key: [selectedId, 'localhost:1', 1], stale },
  }) });
  for (let i = 0; i < 10; i++) { emit(connections[0], i); await vi.advanceTimersByTimeAsync(100); }
  expect(preview.fps.value).toBeCloseTo(10);
  expect(preview.frames.value.camera_front).toContain('YWJj');
  selected.value = { ...selected.value };
  await nextTick();
  expect(connections).toHaveLength(1);
  emit(connections[0], 9); // duplicate is not another video frame
  await vi.advanceTimersByTimeAsync(1000);
  expect(preview.fps.value).toBe(0);
  selected.value = { ...selected.value, updated_at: 2 };
  await nextTick();
  expect(connections).toHaveLength(1);
  emit(connections[0], 10); // old source-generation frame must still be rejected
  expect(preview.frames.value.camera_front).toContain('YWJj');
  selected.value = { ...selected.value, updated_at: 1 };
  await nextTick();
  emit(connections[0], 10, 'a', true);
  expect(preview.frames.value.camera_front).toContain('YWJj');
  expect(preview.error.value).toContain('过期');
  selected.value = { ...selected.value, selected: 'b' };
  await nextTick();
  expect(connections[0].close).toHaveBeenCalledOnce();
  emit(connections[0], 11); // late message from old robot
  emit(connections[1], 12, 'a'); // new connection still carries old cached data
  expect(preview.frames.value).toEqual({});
  emit(connections[1], 13, 'b');
  await vi.advanceTimersByTimeAsync(0);
  expect(preview.frames.value.camera_front).toContain('YWJj');
  connections[1].onerror();
  expect(preview.frames.value.camera_front).toContain('YWJj');
  emit(connections[1], 14, 'b'); // EventSource reconnects itself
  await vi.advanceTimersByTimeAsync(0);
  expect(preview.error.value).toBe('');
  Object.defineProperty(document, 'hidden', { configurable: true, value: true });
  document.dispatchEvent(new Event('visibilitychange'));
  await nextTick();
  expect(connections[1].close).toHaveBeenCalledOnce();
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  document.dispatchEvent(new Event('visibilitychange'));
  await nextTick();
  expect(connections).toHaveLength(3);
  active.value = false;
  await nextTick();
  expect(connections[1].close).toHaveBeenCalledOnce();
  expect(preview.frames.value).toEqual({});
  active.value = true;
  await nextTick();
  scope.stop();
  expect(connections[3].close).toHaveBeenCalledOnce();
});


it('swaps all cameras after decoding, bounds the queue and discards retired decodes', async () => {
  const sources: any[] = [];
  vi.stubGlobal('EventSource', class {
    close = vi.fn();
    constructor() { sources.push(this); }
  });
  const decodes: (() => void)[] = [];
  vi.stubGlobal('Image', class {
    src = '';
    decode = () => new Promise<void>(resolve => decodes.push(resolve));
  });
  const active = ref(true);
  const selected: any = { selected: 'a', motion_addr: 'localhost:1', updated_at: 1,
    camera_streams: ['front', 'left', 'right'].map(id => ({ id, stream_id: id, whep_url: '' })) };
  scope = effectScope();
  const preview = scope.run(() => useRapPreview(() => '/', () => selected, active))!;
  const emit = (sequence: number) => sources[0].onmessage({ data: JSON.stringify({
    images: ['front', 'left', 'right'].map(stream_id => ({ stream_id, media_type: 'image/png', base64: String(sequence) })),
    cache: { sequence, source_key: ['a', 'localhost:1', 1] },
  }) });
  emit(1);
  expect(decodes).toHaveLength(3);
  emit(2);
  emit(3);
  decodes.splice(0, 2).forEach(resolve => resolve());
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(preview.frames.value).toEqual({});
  decodes.splice(0).forEach(resolve => resolve());
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(Object.values(preview.frames.value).every(src => src.endsWith('1'))).toBe(true);
  expect(decodes).toHaveLength(3); // only frame 3, never frame 2
  active.value = false;
  await nextTick();
  decodes.splice(0).forEach(resolve => resolve());
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(preview.frames.value).toEqual({});
});

it('keeps reset loading visible when an old frame finishes decoding', async () => {
  const sources: any[] = [];
  vi.stubGlobal('EventSource', class {
    close = vi.fn();
    constructor() { sources.push(this); }
  });
  let finishDecode!: () => void;
  vi.stubGlobal('Image', class {
    src = '';
    decode = () => new Promise<void>(resolve => { finishDecode = resolve; });
  });
  const selected: any = { selected: 'a', motion_addr: 'localhost:1', updated_at: 1,
    camera_streams: [{ id: 'front', stream_id: 'front', whep_url: '' }] };
  scope = effectScope();
  const preview = scope.run(() => useRapPreview(() => '/', () => selected, ref(true)))!;
  const emit = (payload: unknown) => sources[0].onmessage({ data: JSON.stringify(payload) });
  emit({ images: [{ stream_id: 'front', media_type: 'image/jpeg', base64: 'YWJj' }],
    cache: { sequence: 1, source_key: ['a', 'localhost:1', 1] } });
  emit({ state: 'loading', code: 'environment_reset', detail: '场景切换中，上一帧非实时' });
  finishDecode();
  await new Promise(resolve => setTimeout(resolve, 0));
  sources[0].onerror();
  expect(preview.frames.value).toEqual({});
  expect(preview.loading.value).toBe(true);
  expect(preview.error.value).toContain('上一帧非实时');
  expect(preview.fps.value).toBe(0);
  emit({ images: [{ stream_id: 'front', media_type: 'image/jpeg', base64: 'ZGVm' }],
    cache: { sequence: 2, source_key: ['a', 'localhost:1', 1] } });
  finishDecode();
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(preview.loading.value).toBe(false);
  expect(preview.error.value).toBe('');
  expect(preview.frames.value.front).toContain('ZGVm');
});
