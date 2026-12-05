import { describe, expect, it } from 'vitest';
import {
  AUTO_STOP_DEFAULTS,
  decideAutoStop,
  frameIsVoice,
} from '../src/voiceInput';

describe('auto-stop frame voice detection', () => {
  it('keeps the recalibrated 2026-08 defaults (more noise-tolerant)', () => {
    expect(AUTO_STOP_DEFAULTS).toEqual({
      silenceMs: 1500,
      minMs: 3000,
      rmsThreshold: 0.045,
      hotFraction: 0.03,
    });
  });

  it('flags speech by either energy or sparse peaks, rejects flat noise floor', () => {
    const cfg = AUTO_STOP_DEFAULTS;
    // 说话：帧能量过阈。
    expect(frameIsVoice(0.06, 0, cfg)).toBe(true);
    // 说话：辅音/爆破音的稀疏峰（能量低但占比过阈）。
    expect(frameIsVoice(0.01, 0.04, cfg)).toBe(true);
    // 均匀底噪（AGC 抬过的 ~0.03 RMS、无高幅值采样）：两条腿都过不了。
    expect(frameIsVoice(0.03, 0.001, cfg)).toBe(false);
  });

  it('honors a custom rms threshold from settings', () => {
    const cfg = { ...AUTO_STOP_DEFAULTS, rmsThreshold: 0.02 };
    expect(frameIsVoice(0.03, 0, cfg)).toBe(true);
    expect(frameIsVoice(0.015, 0, cfg)).toBe(false);
  });
});



describe('auto-stop decision', () => {
  const cfg = AUTO_STOP_DEFAULTS;
  const startedAt = 0;

  it('never stops before the minimum duration even in full silence', () => {
    // 2.9s 处、已静音 2.9s——仍差 100ms 到最短时长，继续录。
    expect(decideAutoStop(startedAt, 0, 2900, cfg)).toBeNull();
    // 刚过 3s 且静音满足 silenceMs。
    expect(decideAutoStop(startedAt, 0, 3000, cfg)).toBe('stop');
  });

  it('requires the full silence window after the last voiced frame', () => {
    // 说话说到 2s，3.4s 时静音才 1.4s（< 1500ms）——继续。
    expect(decideAutoStop(startedAt, 2000, 3400, cfg)).toBeNull();
    // 3.5s 时静音满 1.5s——收。
    expect(decideAutoStop(startedAt, 2000, 3500, cfg)).toBe('stop');
  });

  it('caps at the 60s hard limit and reports it as max', () => {
    // 一直有声（lastVoiceAt 追平 now）：静音路径永不触发，60s 强制收尾。
    expect(decideAutoStop(startedAt, 59000, 59000, cfg)).toBeNull();
    expect(decideAutoStop(startedAt, 60000, 60000, cfg)).toBe('max');
  });

  it('prefers max over stop when both hold at the boundary', () => {
    expect(decideAutoStop(startedAt, 0, 60000, cfg)).toBe('max');
  });

  it('honors custom silence/min settings', () => {
    const tuned = { ...cfg, silenceMs: 300, minMs: 1000 };
    expect(decideAutoStop(startedAt, 700, 1000, tuned)).toBe('stop');
    expect(decideAutoStop(startedAt, 700, 999, tuned)).toBeNull();
  });
});
