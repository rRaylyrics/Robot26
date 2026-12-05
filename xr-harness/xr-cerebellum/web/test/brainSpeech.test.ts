import { afterEach, describe, expect, it, vi } from 'vitest';
import { brainSpeechReady, transcribeWithBrain } from '../src/brainSpeech';

afterEach(() => vi.unstubAllGlobals());

describe('DSH Voice Input', () => {
  it('checks the selected local provider through the embedded Brain', async () => {
    const fetch = vi.fn(async (path: string, init: RequestInit) => {
      expect(path).toBe('/xxrh/api/speech/catalog');
      const request = JSON.parse(init.body as string);
      expect(request.payload).toEqual({ args: {} });
      return Response.json({ type: 'server-response', rpcId: request.rpcId, result: {
        ok: true, value: {
          providers: [{ id: 'sensevoice-local', preparation: { phase: 'standby' } }],
          selection: { providerId: 'sensevoice-local' },
        },
      } });
    });
    vi.stubGlobal('fetch', fetch);
    await expect(brainSpeechReady()).resolves.toBe(true);
  });

  it('restores embedded authentication and sends a single WAV as canonical base64', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(new Response(null))
      .mockImplementationOnce(async (path: string, init: RequestInit) => {
        expect(path).toBe('/xxrh/api/speech/transcribe');
        const request = JSON.parse(init.body as string);
        expect(request.payload.args.request).toEqual({ audioBase64: 'UklGRg==' });
        return Response.json({ type: 'server-response', rpcId: request.rpcId, result: {
          ok: true, value: { text: ' ready ' },
        } });
      });
    vi.stubGlobal('fetch', fetch);
    await expect(transcribeWithBrain(new Blob(['RIFF']))).resolves.toBe('ready');
    expect(fetch).toHaveBeenNthCalledWith(2, '/xxrh/', { signal: undefined });
    expect(fetch).toHaveBeenCalledTimes(3);
  });
});
