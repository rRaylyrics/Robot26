import { effectScope } from 'vue';
import { flushPromises } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import type { CerebellumClient } from '../src/api';
import { useVoiceInput } from '../src/voiceInput';
import { transcribeWithBrain } from '../src/brainSpeech';

vi.mock('../src/brainSpeech', () => ({ transcribeWithBrain: vi.fn().mockResolvedValue('把杯子放进托盘') }));
vi.mock('../src/asr', async importOriginal => ({
  ...await importOriginal<typeof import('../src/asr')>(),
  recordingToWavDetailed: vi.fn().mockResolvedValue({ wav: new Blob(['wav']), peak: 0.5 }),
}));

afterEach(() => vi.unstubAllGlobals());

it('dictates task text through Brain without attaching audio or markers to the active robot run', async () => {
  const stopTrack = vi.fn();
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: stopTrack }] }) } });
  vi.stubGlobal('MediaRecorder', class {
    mimeType = 'audio/webm';
    ondataavailable?: (event: { data: Blob }) => void;
    onstop?: () => void;
    start() {}
    stop() { this.ondataavailable?.({ data: new Blob(['speech']) }); this.onstop?.(); }
  });
  const client = { config: vi.fn().mockResolvedValue({}), asrMarker: vi.fn(), asrAudio: vi.fn() };
  const onText = vi.fn();
  const scope = effectScope();
  const voice = scope.run(() => useVoiceInput(client as unknown as CerebellumClient, onText, undefined, { recognitionOnly: true }))!;
  try {
    voice.begin();
    await flushPromises();
    expect(voice.recording.value).toBe(true);
    voice.toggle();
    await flushPromises();
    expect(transcribeWithBrain).toHaveBeenCalledOnce();
    expect(onText).toHaveBeenCalledWith('把杯子放进托盘', {});
    expect(client.asrMarker).not.toHaveBeenCalled();
    expect(client.asrAudio).not.toHaveBeenCalled();
    expect(stopTrack).toHaveBeenCalledOnce();
  } finally {
    scope.stop();
  }
});
