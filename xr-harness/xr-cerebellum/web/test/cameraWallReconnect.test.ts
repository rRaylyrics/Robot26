import { mount, flushPromises } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import CameraWall from '../src/components/CameraWall.vue';
import type { CerebellumClient, System0StatePayload } from '../src/api';

vi.mock('../src/whep', async (original) => ({...await original<typeof import('../src/whep')>(),
  whepOffer: vi.fn().mockResolvedValue('offer')}));

afterEach(() => {vi.useRealTimers();vi.unstubAllGlobals();vi.restoreAllMocks();});

it('reconnects an ended camera and releases previews while the page is hidden', async () => {
  vi.useFakeTimers();
  const peers: any[] = [];
  vi.stubGlobal('RTCPeerConnection', class {
    connectionState = 'connected'; ontrack?: (event: unknown) => void;
    track = {stop: vi.fn(), onended: undefined as (() => void) | undefined};
    constructor() {peers.push(this);}
    addTransceiver() {} close = vi.fn();
    getStats = vi.fn().mockResolvedValue(new Map());
    setRemoteDescription = vi.fn().mockImplementation(async () => {
      this.ontrack?.({track: this.track, streams: [new MediaStream()]});
    });
  });
  vi.stubGlobal('EventSource', class {close() {}});
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async (_url, args) => args?.method === 'DELETE'
    ? {ok: true} : {ok: true, headers: new Headers({location: '/session'}), text: async () => 'answer'}));
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  const system0 = {selected: 'sim', camera_streams: [
    {id: 'camera_front', stream_id: 'front', role: 'head', whep_url: '/media/front'},
    {id: 'camera_left', stream_id: 'left', role: 'left_wrist', whep_url: '/media/left'},
  ], selected_profile: {id: 'sim', status: 'deployed', connection: {motion_addr: 'sim:123'}}} as unknown as System0StatePayload;
  const client = {observationStreamUrl: () => '/observation/stream'} as CerebellumClient;
  const wrapper = mount(CameraWall, {props: {system0, client, busy: false}});
  try {
    await flushPromises();
    expect(peers).toHaveLength(2);
    await wrapper.setProps({busy:true, activeTaskId:'running-task', recording:true,
      system0:{...system0, selected_scene:'new-scene',
        scene_runtime:{operation_id:'reset-status-only'}} as unknown as System0StatePayload});
    await flushPromises();
    expect(peers).toHaveLength(2);
    expect(peers.every(peer=>peer.close.mock.calls.length===0)).toBe(true);
    peers[0].track.onended();
    await vi.advanceTimersByTimeAsync(199);
    expect(peers).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(peers).toHaveLength(3);
    expect(peers[0].close).toHaveBeenCalledOnce();
    expect(peers[1].close).not.toHaveBeenCalled();

    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    document.dispatchEvent(new Event('visibilitychange'));
    await flushPromises();
    expect(peers[1].close).toHaveBeenCalledOnce();
    expect(peers[2].close).toHaveBeenCalledOnce();
    expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === 'DELETE'))
      .toHaveLength(3);
    await vi.advanceTimersByTimeAsync(3000);
    expect(peers).toHaveLength(3);

    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    await flushPromises();
    expect(peers).toHaveLength(5);

    const front = wrapper.get('[data-camera-id="camera_front"] video').element;
    await wrapper.setProps({ cameraIds: ['camera_front', 'camera_left'] });
    expect(wrapper.findAll('[data-camera-id]').map(tile => tile.attributes('data-camera-id'))).toEqual(['camera_front', 'camera_left']);
    expect(wrapper.get('[data-camera-id="camera_front"] video').element).toBe(front);
    expect(peers).toHaveLength(5);
    await wrapper.setProps({ cameraIds: ['camera_front'] });
    await flushPromises();
    expect(peers[3].close).toHaveBeenCalledOnce();
    expect(peers[4].close).not.toHaveBeenCalled();
    expect(wrapper.get('video').element).toBe(front);
  } finally {wrapper.unmount();}
});

it('switches preview cameras, binds new video elements, and releases retired device sessions', async () => {
  const peers: any[] = [];
  vi.stubGlobal('RTCPeerConnection', class {
    connectionState = 'connected'; ontrack?: (event: unknown) => void;
    stream = new MediaStream();
    constructor() { peers.push(this); }
    addTransceiver() {} close = vi.fn();
    getStats = vi.fn().mockResolvedValue(new Map());
    setRemoteDescription = vi.fn().mockImplementation(async () => {
      this.ontrack?.({ track: { stop: vi.fn() }, streams: [this.stream] });
    });
  });
  const source = vi.fn(); vi.stubGlobal('EventSource', source);
  const fetcher = vi.fn().mockImplementation(async (url, args) => args?.method === 'DELETE'
    ? { ok: true } : { ok: true, headers: new Headers({ location: `/sessions/${String(url).split('/')[3]}` }), text: async () => 'answer' });
  vi.stubGlobal('fetch', fetcher);
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  const camera = (id: string, slot: string) => ({ id, label: id, address: `${id}:50055`, online: true,
    camera_streams: [{ id: slot, stream_id: slot, label: slot, role: 'head', whep_url: `/media/whep/${id}/${slot}` }] }) as any;
  const client = { observationStreamUrl: () => '/obs/stream', captureGrounding: vi.fn() } as unknown as CerebellumClient;
  const wrapper = mount(CameraWall, { props: { client, busy: false, active: false, compact: true } });
  try {
    await flushPromises();
    expect(peers).toHaveLength(0);
    await wrapper.setProps({ active: true, preview: camera('one', 'camera_front') });
    await flushPromises();
    expect(fetcher).toHaveBeenCalledWith('/media/whep/one/camera_front', expect.objectContaining({ method: 'POST' }));
    expect((wrapper.get('video').element as HTMLVideoElement).srcObject).toBe(peers[0].stream);
    expect(wrapper.find('.capture').exists()).toBe(false);
    await wrapper.setProps({ preview: camera('two', 'camera_right') });
    await flushPromises();
    expect(peers[0].close).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenCalledWith('http://localhost:3000/sessions/one', { method: 'DELETE' });
    expect((wrapper.get('video').element as HTMLVideoElement).srcObject).toBe(peers[1].stream);
    expect(wrapper.get('video').attributes('title')).toContain('/media/whep/two/camera_right');
    expect(source).not.toHaveBeenCalled();
    await wrapper.setProps({ active: false });
    expect(peers[1].close).toHaveBeenCalledOnce();
    expect((wrapper.get('video').element as HTMLVideoElement).srcObject).toBe(null);
  } finally { wrapper.unmount(); }
});
