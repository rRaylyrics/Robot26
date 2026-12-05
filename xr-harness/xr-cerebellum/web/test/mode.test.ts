import { beforeEach, describe, expect, it, vi } from 'vitest';
import { makeBrokenStorage, makeStorage } from './helpers/storage';

/**
 * mode.ts 单测：逐机工作模式（agent/pro）的存储纪律。
 * 模块是导入期初始化的单例 ref——每个用例 vi.resetModules() 后动态重导入，
 * localStorage 用 stubGlobal 注入内存版（node 环境没有真的 localStorage）。
 */

async function importMode() {
  const mod = await import('../src/mode');
  return mod;
}

beforeEach(() => {
  vi.resetModules();
  vi.unstubAllGlobals();
});

describe('mode singleton', () => {
  it('defaults to agent when nothing is stored', async () => {
    vi.stubGlobal('localStorage', makeStorage());
    const { currentMode } = await importMode();
    expect(currentMode().value).toBe('agent');
  });

  it('opens a saved execution workspace in the unified debug workspace', async () => {
    const storage = makeStorage({ 'xr.mode': 'collector' });
    vi.stubGlobal('localStorage', storage);
    const { currentMode, setMode } = await importMode();
    expect(currentMode().value).toBe('pro');
    setMode('pro');
    expect(storage.getItem('xr.mode')).toBe('pro');
  });

  it('treats garbage stored values as agent', async () => {
    vi.stubGlobal('localStorage', makeStorage({ 'xr.mode': 'junk' }));
    const { currentMode } = await importMode();
    expect(currentMode().value).toBe('agent');
  });

  it('setMode coerces invalid input to agent but never throws', async () => {
    vi.stubGlobal('localStorage', makeStorage());
    const { currentMode, setMode } = await importMode();
    setMode('pro');
    // 非法值静默按 pro 处理（与 operator.ts 的白名单纪律同款）。
    setMode('nonsense' as 'pro');
    expect(currentMode().value).toBe('agent');
  });

  it('storage failure degrades to session-only switching', async () => {
    // 隐私模式/禁用存储：读抛异常 → 起 pro；写抛异常 → 本会话内切换仍生效。
    vi.stubGlobal('localStorage', makeBrokenStorage());
    const { currentMode, setMode } = await importMode();
    expect(currentMode().value).toBe('agent');
    expect(() => setMode('pro')).not.toThrow();
    expect(currentMode().value).toBe('pro');
  });
});

 it('preserves the previous debug workspace preference', async () => {
  vi.stubGlobal('localStorage', makeStorage({ 'xr.mode': 'pro' }));
  expect((await importMode()).currentMode().value).toBe('pro');
 });
