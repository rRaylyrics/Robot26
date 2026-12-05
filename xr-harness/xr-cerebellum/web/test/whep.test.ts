import { afterEach, describe, expect, it, vi } from 'vitest';
import { resolveWhepSessionUrl, whepOffer } from '../src/whep';

class Peer extends EventTarget {
  iceGatheringState = 'gathering';
  connectionState = 'new';
  localDescription = { sdp: 'offer-without-candidates' };
  createOffer = async () => this.localDescription;
  setLocalDescription = async () => undefined;
  complete(): void {
    this.localDescription = { sdp: 'offer-with-candidates' };
    this.iceGatheringState = 'complete';
    this.dispatchEvent(new Event('icegatheringstatechange'));
  }
}
afterEach(() => vi.useRealTimers());
describe('WHEP offer', () => {
  it('sends gathered candidates, not the original incomplete offer', async () => {
    const peer = new Peer();
    const result = whepOffer(peer as unknown as RTCPeerConnection);
    await Promise.resolve(); await Promise.resolve();
    peer.complete();
    expect(await result).toBe('offer-with-candidates');
  });
  it('rejects a stalled ICE gather so the existing player can reconnect', async () => {
    vi.useFakeTimers();
    const result = whepOffer(new Peer() as unknown as RTCPeerConnection);
    const failed = expect(result).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(5000);
    await failed;
  });
});

describe('WHEP session Location', () => {
  it('resolves a relative Location against a relative signaling URL', () => {
    expect(resolveWhepSessionUrl('/media/sessions/abc',
      '/media/whep/desktop/camera_front', 'http://platform.example:5006/console/'))
      .toBe('http://platform.example:5006/media/sessions/abc');
    // Relative Location without a leading slash resolves in the signaling URL's
    // directory, not the page's directory.
    expect(resolveWhepSessionUrl('sessions/abc',
      '/media/whep/desktop/camera_front', 'http://platform.example:5006/console/'))
      .toBe('http://platform.example:5006/media/whep/desktop/sessions/abc');
  });
  it('keeps an absolute Location and tolerates a missing header', () => {
    expect(resolveWhepSessionUrl('https://media.example/sessions/abc',
      '/media/whep/desktop/camera_front', 'http://platform.example:5006/'))
      .toBe('https://media.example/sessions/abc');
    expect(resolveWhepSessionUrl(null, '/media/whep/desktop/camera_front',
      'http://platform.example:5006/')).toBeNull();
  });
});
