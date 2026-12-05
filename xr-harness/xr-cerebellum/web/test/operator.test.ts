import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  clearOperatorId,
  isValidOperatorId,
  loadOperatorId,
  saveOperatorId,
} from '../src/operator';
import { makeBrokenStorage, makeStorage } from './helpers/storage';

/**
 * operator.ts 单测：操作人员 ID 的白名单与 localStorage 纪律
 * （^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$，与服务端 task_cards.OPERATOR_RE 同源）。
 */

beforeEach(() => {
  vi.unstubAllGlobals();
});

describe('isValidOperatorId', () => {
  it('accepts alphanumeric-leading ids with . _ - up to 64 chars', () => {
    expect(isValidOperatorId('zhang.san')).toBe(true);
    expect(isValidOperatorId('a')).toBe(true);
    expect(isValidOperatorId('a1-_.' + 'x'.repeat(58))).toBe(true); // 64 字整
  });

  it('rejects empty / bad-leading / overlong / illegal chars', () => {
    expect(isValidOperatorId('')).toBe(false);
    expect(isValidOperatorId(null)).toBe(false);
    expect(isValidOperatorId(undefined)).toBe(false);
    expect(isValidOperatorId('.hidden')).toBe(false); // 符号开头
    expect(isValidOperatorId('-dash')).toBe(false);
    expect(isValidOperatorId('张三')).toBe(false);
    expect(isValidOperatorId('a b')).toBe(false);
    expect(isValidOperatorId('a'.repeat(65))).toBe(false);
  });
});

describe('load / save / clear roundtrip', () => {
  it('roundtrips a valid id through storage (trimmed)', () => {
    const storage = makeStorage();
    vi.stubGlobal('localStorage', storage);
    expect(saveOperatorId('  lin.hai  ')).toBe(true);
    expect(loadOperatorId()).toBe('lin.hai');
  });

  it('save rejects invalid input without touching storage', () => {
    const storage = makeStorage({ 'xr.operatorId': 'keep.me' });
    vi.stubGlobal('localStorage', storage);
    expect(saveOperatorId('非法')).toBe(false);
    expect(loadOperatorId()).toBe('keep.me');
  });

  it('clear removes the stored id; load then returns null', () => {
    const storage = makeStorage({ 'xr.operatorId': 'lin.hai' });
    vi.stubGlobal('localStorage', storage);
    clearOperatorId();
    expect(loadOperatorId()).toBeNull();
  });

  it('load ignores stored garbage (null instead of invalid value)', () => {
    vi.stubGlobal('localStorage', makeStorage({ 'xr.operatorId': '***' }));
    expect(loadOperatorId()).toBeNull();
  });

  it('storage unavailable: load → null, save → false, clear → no throw', () => {
    vi.stubGlobal('localStorage', makeBrokenStorage());
    expect(loadOperatorId()).toBeNull();
    expect(saveOperatorId('lin.hai')).toBe(false);
    expect(() => clearOperatorId()).not.toThrow();
  });
});
