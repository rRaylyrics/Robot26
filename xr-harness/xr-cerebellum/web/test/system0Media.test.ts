import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { effectScope, nextTick, reactive } from 'vue';
import { browserWhepUrl, system0Cameras, mediaSelectionKey, rpcCameraFrames } from '../src/system0Media';
import CameraWall from '../src/components/CameraWall.vue';
import type { System0StatePayload, ObservationPayload } from '../src/api';

vi.mock('../src/polling', () => ({ useDocumentVisible: () => ({ value: true }), usePoller: () => ({ lastError: { value: null, __v_isRef: true } }) }));
vi.mock('vue', async (original) => ({
  ...await original<typeof import('vue')>(),
  onMounted: vi.fn(), onUnmounted: vi.fn(),
  useSSRContext: () => ({ modules: new Set() }),
}));
let scope = effectScope();
beforeEach(() => { vi.stubGlobal('EventSource', class { close() {} }); });
afterEach(() => { scope.stop(); vi.clearAllTimers(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const selection = (selected = 'custom-a') => ({ selected, selected_profile: { id: selected, status: 'deployed' }, options: [], motion_addr: 'adapter:5500',
  camera_streams: [
    { id: 'camera_front', stream_id: 'front_rgb', label: '顶视', role: 'head', whep_url: 'https://adapter:5009/roof/whep' },
    { id: 'camera_right', stream_id: 'right_wrist_rgb', label: '工具', role: 'tool', whep_url: 'https://adapter:5009/tool/42/whep' },
  ] } as unknown as System0StatePayload);

describe('adapter-owned media', () => {
  it('accepts only the actual slave fallback when the settings anchor differs', () => {
    const current = {...selection('desktop-anchor'),execution:'selected-g',updated_at:2};
    const observation = {cache:{source_key:['selected-g','adapter:5500',2]},
      images:[{stream_id:'front_rgb',media_type:'image/jpeg',base64:'source-g'}]} as unknown as ObservationPayload;
    expect(rpcCameraFrames(observation,current)).toEqual({camera_front:'data:image/jpeg;base64,source-g'});
    observation.cache!.source_key![0]='desktop-anchor';
    expect(rpcCameraFrames(observation,current)).toEqual({});
  });
  it.each(['127.0.0.1:50054', 'localhost:50054', '[::1]:50054'])(
    'uses the platform host for local motion %s', (motion) => {
      vi.stubGlobal('location', { href: 'http://192.0.2.65:5006/', hostname: '192.0.2.65' });
      for (const host of ['127.0.0.1', 'localhost', '[::1]']) {
        expect(browserWhepUrl(`http://${host}:25938/live/1/whep`, motion))
          .toBe('http://192.0.2.65:25938/live/1/whep');
      }
    },
  );
  it.each([
    ['192.0.2.42:50054', '192.0.2.42'],
    ['remote-adapter:50054', 'remote-adapter'],
    ['[2001:db8::242]:50054', '[2001:db8::242]'],
  ])('keeps loopback streams on remote adapter %s', (motion, host) => {
    vi.stubGlobal('location', { href: 'http://192.0.2.65:5006/', hostname: '192.0.2.65' });
    expect(browserWhepUrl('http://127.0.0.1:25938/live/1/whep', motion))
      .toBe(`http://${host}:25938/live/1/whep`);
  });
  it('passes the selected motion endpoint to camera URL resolution', () => {
    vi.stubGlobal('location', { href: 'http://192.0.2.65:5006/', hostname: '192.0.2.65' });
    const remote = selection();
    remote.motion_addr = '192.0.2.42:50054';
    remote.camera_streams = [...(remote.camera_streams ?? [])];
    remote.camera_streams[0]!.whep_url = 'http://localhost:25938/live/1/whep';
    expect(system0Cameras(remote)[0]!.whepUrl).toBe('http://192.0.2.42:25938/live/1/whep');
  });
  it('preserves explicit media URLs even when motion uses another host', () => {
    vi.stubGlobal('location', { href: 'http://192.0.2.65:5006/', hostname: '192.0.2.65' });
    const url = 'https://media.example:5009/roof/whep?quality=high';
    expect(browserWhepUrl(url, '192.0.2.42:50054')).toBe(url);
  });
  it('keeps platform-relative WHEP paths same-origin instead of rewriting to the adapter', () => {
    vi.stubGlobal('location', { href: 'http://127.0.0.1:5006/', hostname: '127.0.0.1' });
    expect(browserWhepUrl('/media/whep/desktop/camera_front', '192.0.2.42:50054'))
      .toBe('/media/whep/desktop/camera_front');
    expect(browserWhepUrl('media/whep/desktop/camera_front', '192.0.2.42:50054'))
      .toBe('media/whep/desktop/camera_front');
  });
  it('supports an IPv6 platform host and preserves a local browser URL', () => {
    vi.stubGlobal('location', { href: 'http://[2001:db8::65]:5006/', hostname: '[2001:db8::65]' });
    expect(browserWhepUrl('http://localhost:25938/live/1/whep', '[::1]:50054'))
      .toBe('http://[2001:db8::65]:25938/live/1/whep');
    vi.stubGlobal('location', { href: 'http://127.0.0.1:5006/', hostname: '127.0.0.1' });
    expect(browserWhepUrl('http://127.0.0.1:25938/live/1/whep', 'localhost:50054'))
      .toBe('http://127.0.0.1:25938/live/1/whep');
    vi.stubGlobal('location', { href: 'http://[2001:db8::65]:5006/', hostname: '2001:db8::65' });
    expect(browserWhepUrl('http://localhost:25938/live/1/whep', '[::1]:50054'))
      .toBe('http://[2001:db8::65]:25938/live/1/whep');
  });
  it('keeps legacy media resolution when motion is missing and fails closed for malformed motion', () => {
    vi.stubGlobal('location', { href: 'http://192.0.2.65:5006/', hostname: '192.0.2.65' });
    const url = 'http://127.0.0.1:25938/live/1/whep';
    expect(browserWhepUrl(url)).toBe('http://192.0.2.65:25938/live/1/whep');
    expect(browserWhepUrl(url, 'invalid address')).toBe(url);
  });
  it('preserves custom WHEP URLs and labels without numeric channel assumptions', () => {
    const cameras = system0Cameras(selection());
    expect(cameras.map(c => c.id)).toEqual(['camera_front','camera_right']);
    expect(cameras[1]!.whepUrl).toBe('https://adapter:5009/tool/42/whep');
    expect(cameras[1]!.label).toBe('工具');
  });
  it.each([
    [0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0],
  ])('keeps left/head/right slots for adapter order %s/%s/%s', (a, b, c) => {
    const declared: System0StatePayload['camera_streams'] = [
      { id: 'camera_front', stream_id: 'front_rgb', label: 'Head Cam', role: 'head', whep_url: 'https://adapter/roof/whep' },
      { id: 'camera_left', stream_id: 'left_wrist_rgb', label: 'Left wrist', role: 'left_wrist', whep_url: 'https://adapter/wrist-left/whep' },
      { id: 'camera_right', stream_id: 'right_wrist_rgb', label: 'Right wrist', role: 'right_wrist', whep_url: 'https://adapter/wrist-right/whep' },
    ];
    const input = [declared[a]!, declared[b]!, declared[c]!];
    const original = [...input];
    const cameras = system0Cameras({ ...selection(), camera_streams: input });
    expect(cameras.map(camera => [camera.id, camera.streamId, camera.whepUrl])).toEqual([
      ['camera_left', 'left_wrist_rgb', 'https://adapter/wrist-left/whep'],
      ['camera_front', 'front_rgb', 'https://adapter/roof/whep'],
      ['camera_right', 'right_wrist_rgb', 'https://adapter/wrist-right/whep'],
    ]);
    expect(cameras.map(camera => camera.channel)).toEqual([0, 1, 2]);
    expect(cameras[1]!.label).toBe('Head Cam');
    expect(input).toEqual(original);
  });
  it('distinguishes two adapters even when they advertise the same video URL', () => {
    expect(mediaSelectionKey(selection('a'))).not.toBe(mediaSelectionKey(selection('b')));
  });
  it('retains video sessions across scene status and display-only updates, but detects URL changes', () => {
    const current = selection();
    const updated = {...current, selected_scene:'another-scene', updated_at:42,
      scene_runtime:{operation_id:'new-reset-operation'},
      camera_streams:current.camera_streams!.map(camera=>({...camera,label:'updated caption'}))} as unknown as System0StatePayload;
    expect(mediaSelectionKey(updated)).toBe(mediaSelectionKey(current));
    updated.camera_streams![0]!.whep_url = 'https://adapter/another-camera/whep';
    expect(mediaSelectionKey(updated)).not.toBe(mediaSelectionKey(current));
  });
  it('keeps a failed WHEP camera on WHEP and retries without opening an image stream', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('window', globalThis);
    const sources: Array<{ url: string; close: ReturnType<typeof vi.fn> }> = [];
    class Source {
      close = vi.fn();
      constructor(public url: string) { sources.push(this); }
    }
    vi.stubGlobal('EventSource', Source);
    const peers: Array<{ connectionState: string; index: number }> = [];
    class Peer {
      iceGatheringState = 'complete';
      localDescription = { sdp: 'gathered-offer' };
      connectionState = 'connected';
      index = peers.length;
      constructor() { peers.push(this as unknown as { connectionState: string; index: number }); }
      addTransceiver() { /* receive-only offer */ }
      async createOffer() { return { sdp: 'offer' }; }
      async setLocalDescription() { /* accepted */ }
      async setRemoteDescription() { /* accepted */ }
      async getStats() {
        const decoded = this.index === 0 ? 0 : this.index === 1 ? 10 : 20;
        return new Map([['video', { type: 'inbound-rtp', mediaType: 'video', framesDecoded: decoded }]]);
      }
      close() { this.connectionState = 'closed'; }
    }
    vi.stubGlobal('RTCPeerConnection', Peer);
    let frontFails = true;
    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: { method?: string }) => {
      if (options?.method === 'POST' && frontFails && String(url).includes('/roof/')) {
        throw new Error('whep down');
      }
      return { ok: true, headers: { get: () => null }, text: async () => 'answer' };
    }));
    scope = effectScope();
    const controller = scope.run(() => (CameraWall as any).setup(
      reactive({ client: { observationStreamUrl: () => '/obs/stream' }, system0: selection(), grounding: null }),
      { expose: () => {}, emit: vi.fn() },
    ));
    await controller.connectCamera(0);
    await controller.connectCamera(1);
    await vi.advanceTimersByTimeAsync(2000);
    await nextTick();
    const cameras = controller.CAMERAS.value;
    // Both cameras retain their WHEP transport; the failed one reconnects.
    expect(controller.hasVideo.value).toBe(true);
    expect(controller.whepFailed[0]).toBe(true);
    expect(controller.whepFailed[1]).toBe(false);
    expect(controller.usesFallback(cameras[0])).toBe(false);
    expect(controller.usesFallback(cameras[1])).toBe(false);
    expect(controller.rpcVideo.value).toBe(false);
    expect(sources).toHaveLength(0);
    // Retry restores decoded-frame progress on the same transport policy.
    frontFails = false;
    await vi.advanceTimersByTimeAsync(3000);
    await vi.advanceTimersByTimeAsync(2000);
    await nextTick();
    expect(controller.whepFailed[0]).toBe(false);
    expect(controller.loaded[0]).toBe(true);
    expect(controller.usesFallback(cameras[0])).toBe(false);
    expect(controller.rpcVideo.value).toBe(false);
    expect(sources).toHaveLength(0);
  });
  it('resolves a relative session Location against a relative WHEP request', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('window', globalThis);
    vi.stubGlobal('location', { href: 'http://platform.example:5006/console/', hostname: 'platform.example' });
    class Peer {
      iceGatheringState = 'complete';
      localDescription = { sdp: 'gathered-offer' };
      connectionState = 'new';
      onconnectionstatechange?: () => void;
      addTransceiver() { /* receive-only offer */ }
      async createOffer() { return { sdp: 'offer' }; }
      async setLocalDescription() { /* accepted */ }
      async setRemoteDescription() { /* accepted */ }
      async getStats() { return new Map(); }
      close() { this.connectionState = 'closed'; }
    }
    vi.stubGlobal('RTCPeerConnection', Peer);
    const session = '/media/sessions/' + 'a'.repeat(32);
    const fetchMock = vi.fn(async (_url: string, options?: { method?: string }) => ({
      ok: true,
      headers: { get: (name: string) => name.toLowerCase() === 'location' ? session : null },
      text: async () => 'answer',
      status: 201,
      method: options?.method,
    }));
    vi.stubGlobal('fetch', fetchMock);
    const relative = { ...selection(), camera_streams: [{
      id: 'camera_front', stream_id: 'front_rgb', label: '前视', role: 'head',
      whep_url: '/media/whep/custom-a/camera_front',
    }] } as System0StatePayload;
    scope = effectScope();
    const controller = scope.run(() => (CameraWall as any).setup(
      reactive({ client: { observationStreamUrl: () => '/obs/stream' }, system0: relative, grounding: null }),
      { expose: () => {}, emit: vi.fn() },
    ));
    await controller.connectCamera(0);
    expect(fetchMock).toHaveBeenCalledWith('/media/whep/custom-a/camera_front',
      expect.objectContaining({ method: 'POST' }));
    controller.players[0].close();
    await Promise.resolve();
    expect(fetchMock).toHaveBeenCalledWith('http://platform.example:5006' + session,
      expect.objectContaining({ method: 'DELETE' }));
  });
  it.each(['timeout', 'closed'])('releases a late successful offer after %s', async (reason) => {
    vi.useFakeTimers();
    vi.stubGlobal('window', globalThis);
    vi.stubGlobal('location', { href: 'http://platform.example:5006/' });
    vi.stubGlobal('EventSource', class { close() {} });
    const remote = vi.fn(async () => undefined);
    class Peer {
      iceGatheringState = 'complete'; localDescription = { sdp: 'offer' };
      connectionState = 'new';
      addTransceiver() {} async createOffer() { return this.localDescription; }
      async setLocalDescription() {} setRemoteDescription = remote;
      async getStats() { return new Map(); }
      close() { this.connectionState = 'closed'; }
    }
    vi.stubGlobal('RTCPeerConnection', Peer);
    let finish!: (response: any) => void;
    let signal: AbortSignal | undefined;
    const fetchMock = vi.fn((_url: string, options?: RequestInit) => {
      if (options?.method === 'DELETE') return Promise.resolve({ ok: true });
      signal = options?.signal as AbortSignal;
      // A response delivered by the network can race close; release it too.
      return new Promise(resolve => { finish = resolve; });
    });
    vi.stubGlobal('fetch', fetchMock);
    scope = effectScope();
    const controller = scope.run(() => (CameraWall as any).setup(
      reactive({ client: { observationStreamUrl: () => '/obs/stream' }, system0: selection() }),
      { expose: () => {}, emit: vi.fn() },
    ));
    const pending = controller.connectCamera(0);
    await vi.advanceTimersByTimeAsync(0);
    if (reason === 'timeout') {
      await vi.advanceTimersByTimeAsync(20000);
      expect(controller.whepFailed[0]).toBe(true);
      expect(controller.rpcVideo.value).toBe(false);
    }
    controller.players[0].close();
    expect(signal?.aborted).toBe(true);
    finish({ ok: true, headers: { get: () => '/media/sessions/late' }, text: async () => 'answer' });
    await pending;
    expect(remote).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledWith('https://adapter:5009/media/sessions/late',
      expect.objectContaining({ method: 'DELETE' }));
  });
  it('reconnects WHEP after the peer disconnects', async () => {
    vi.useFakeTimers();
    const peers: Array<{ connectionState: string; onconnectionstatechange?: () => void }> = [];
    class Peer {
      iceGatheringState = 'complete';
      localDescription = { sdp: 'gathered-offer' };
      connectionState = 'new';
      onconnectionstatechange?: () => void;
      constructor() { peers.push(this); }
      addTransceiver() { /* receive-only offer */ }
      async createOffer() { return { sdp: 'offer' }; }
      async setLocalDescription() { /* accepted */ }
      async setRemoteDescription() { /* accepted */ }
      async getStats() { return new Map(); }
      close() { this.connectionState = 'closed'; }
    }
    vi.stubGlobal('window', globalThis);
    vi.stubGlobal('RTCPeerConnection', Peer);
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, headers: { get: () => null }, text: async () => 'answer',
    })));
    const props = reactive({ client: { observation: vi.fn(), observationStreamUrl: () => '/obs/stream' }, system0: selection(), grounding: null });
    scope = effectScope();
    const controller = scope.run(() => (CameraWall as any).setup(props, { expose: () => {}, emit: vi.fn() }));
    await controller.connectCamera(0);
    expect(peers).toHaveLength(1);
    peers[0]!.connectionState = 'disconnected';
    peers[0]!.onconnectionstatechange?.();
    await vi.advanceTimersByTimeAsync(3000);
    expect(peers).toHaveLength(2);
  });
  it('reconnects WHEP after the peer closes', async () => {
    vi.useFakeTimers();
    const peers: Array<{ connectionState: string; onconnectionstatechange?: () => void }> = [];
    class Peer {
      iceGatheringState = 'complete';
      localDescription = { sdp: 'gathered-offer' };
      connectionState = 'new';
      onconnectionstatechange?: () => void;
      constructor() { peers.push(this); }
      addTransceiver() { /* receive-only offer */ }
      async createOffer() { return { sdp: 'offer' }; }
      async setLocalDescription() { /* accepted */ }
      async setRemoteDescription() { /* accepted */ }
      async getStats() { return new Map(); }
      close() { this.connectionState = 'closed'; }
    }
    vi.stubGlobal('window', globalThis);
    vi.stubGlobal('RTCPeerConnection', Peer);
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, headers: { get: () => null }, text: async () => 'answer',
    })));
    scope = effectScope();
    const controller = scope.run(() => (CameraWall as any).setup(
      reactive({ client: { observation: vi.fn(), observationStreamUrl: () => '/obs/stream' }, system0: selection(), grounding: null }),
      { expose: () => {}, emit: vi.fn() },
    ));
    await controller.connectCamera(0);
    peers[0]!.connectionState = 'closed';
    peers[0]!.onconnectionstatechange?.();
    await vi.advanceTimersByTimeAsync(3000);
    expect(peers).toHaveLength(2);
  });
  it('reconnects a connected peer when decoded frames stop advancing', async () => {
    vi.useFakeTimers();
    const peers: Array<{ connectionState: string }> = [];
    class Peer {
      iceGatheringState = 'complete';
      localDescription = { sdp: 'gathered-offer' };
      connectionState = 'connected';
      constructor() { peers.push(this); }
      addTransceiver() { /* receive-only offer */ }
      async createOffer() { return { sdp: 'offer' }; }
      async setLocalDescription() { /* accepted */ }
      async setRemoteDescription() { /* accepted */ }
      async getStats() { return new Map([['video', { type: 'inbound-rtp', mediaType: 'video', framesDecoded: 10 }]]); }
      close() { this.connectionState = 'closed'; }
    }
    vi.stubGlobal('window', globalThis);
    vi.stubGlobal('RTCPeerConnection', Peer);
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, headers: { get: () => null }, text: async () => 'answer',
    })));
    scope = effectScope();
    const controller = scope.run(() => (CameraWall as any).setup(
      reactive({ client: { observation: vi.fn(), observationStreamUrl: () => '/obs/stream' }, system0: selection(), grounding: null }),
      { expose: () => {}, emit: vi.fn() },
    ));
    await controller.connectCamera(0);
    await vi.advanceTimersByTimeAsync(2000);
    expect(controller.loaded[0]).toBe(true);
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/whep'),
      expect.objectContaining({ method: 'POST', body: 'gathered-offer' }));
    await vi.advanceTimersByTimeAsync(13000);
    expect(peers).toHaveLength(2);
  });
});

it('retains scene video addresses and sessions while a reset operation changes status', () => {
  const ready = { ...selection(), selected_scene:'a', scene_runtime:{scene_state:'ready' as const, operation_id:'one'} };
  const loading = { ...ready, selected_scene:'b', scene_runtime:{scene_state:'loading' as const, operation_id:'two'} };
  // 场景加载中仍保留 WHEP 地址：CameraWall 靠它保持/重连视频，而不是黑屏。
  expect(system0Cameras(loading).every(camera => camera.whepUrl !== '')).toBe(true);
  expect(mediaSelectionKey(loading)).toBe(mediaSelectionKey(ready));
  const completed = { ...loading, scene_runtime:{...loading.scene_runtime, scene_state:'ready' as const} };
  expect(system0Cameras(completed)[0]!.whepUrl).toContain('/roof/whep');
  expect(mediaSelectionKey(completed)).toBe(mediaSelectionKey(loading));
});


it('routes RAP images by stream ID and rejects stale or switched observations', async () => {
  const { rpcCameraFrames } = await import('../src/system0Media');
  const system0 = { selected: 'sim', motion_addr: 'localhost:53056', updated_at: 1,
    camera_streams: [{ id: 'camera_front', stream_id: 'camera.front', role: 'head', label: 'front', whep_url: '' }] } as any;
  const observation = { cache: { source_key: ['sim', 'localhost:53056', 1] }, error: '',
    images: [{ stream_id: 'camera.front', media_type: 'image/jpeg', base64: 'YWJj' }] } as any;
  expect(rpcCameraFrames(observation, system0)).toEqual({ camera_front: 'data:image/jpeg;base64,YWJj' });
  expect(rpcCameraFrames(observation, { ...system0, selected: 'other' })).toEqual({});
  expect(() => rpcCameraFrames({ ...observation, error: 'unavailable' }, system0)).toThrow('unavailable');
  expect(() => rpcCameraFrames({ ...observation, cache: { ...observation.cache, stale: true } }, system0)).toThrow('过期');
});

it('keeps healthy media connections across run admission/config timestamp changes', () => {
  const state = selection('g');
  expect(mediaSelectionKey({ ...state, updated_at: 1 })).toBe(mediaSelectionKey({ ...state, updated_at: 2 }));
  expect(mediaSelectionKey({ ...state, motion_addr: 'other:19605' })).not.toBe(mediaSelectionKey(state));
});


it('treats an explicit reset wait as loading without exposing previous frames', () => {
  const observation = {observation_id:null,captured_at_unix_ms:0,state:'loading',code:'environment_reset',error:'',images:[],
    cache:{stale:true}} as ObservationPayload;
  expect(rpcCameraFrames(observation,selection())).toEqual({});
  expect(() => rpcCameraFrames({...observation,state:undefined,error:'real failure'},selection())).toThrow('real failure');
});
