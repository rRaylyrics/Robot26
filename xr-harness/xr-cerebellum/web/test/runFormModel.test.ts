// harness 默认是 node 环境（没有 localStorage）；本文件直接测 storage 语义，
// 所以按文件声明 happy-dom（仓库已有该依赖），不影响其它测试文件。
// @vitest-environment happy-dom
import { describe, expect, it, vi, beforeEach } from 'vitest';
import {
  VLM_GOOD_MODEL_KEY,
  VLM_GOOD_URL_KEY,
  fmtIntervalS,
  intBandInput,
  loadLastGoodVlm,
  rememberGoodVlmEndpoint,
} from '../src/runFormModel';

describe('runFormModel — 本机判定接入记录', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("没记录时返回空串（Link 判定不该借服务端 env 起跑）", () => {
    expect(loadLastGoodVlm(VLM_GOOD_URL_KEY)).toBe('');
  });

  it("记录后按去空白读回", () => {
    localStorage.setItem(VLM_GOOD_URL_KEY, '  http://vlm:8000  ');
    expect(loadLastGoodVlm(VLM_GOOD_URL_KEY)).toBe('http://vlm:8000');
  });

  it("storage 不可用时安静回落空串，不抛", () => {
    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('denied');
    });
    expect(loadLastGoodVlm(VLM_GOOD_URL_KEY)).toBe('');
    spy.mockRestore();
  });

  it("起跑成功记下 url 与 model；model 为空时不覆盖旧值", () => {
    rememberGoodVlmEndpoint('http://vlm:8000', 'kimi-k3');
    expect(localStorage.getItem(VLM_GOOD_URL_KEY)).toBe('http://vlm:8000');
    expect(localStorage.getItem(VLM_GOOD_MODEL_KEY)).toBe('kimi-k3');
    rememberGoodVlmEndpoint('http://vlm:9000', '');
    expect(localStorage.getItem(VLM_GOOD_URL_KEY)).toBe('http://vlm:9000');
    expect(localStorage.getItem(VLM_GOOD_MODEL_KEY)).toBe('kimi-k3');
  });
});

describe('runFormModel — 显示与整数带', () => {
  it('fmtIntervalS 固定一位小数', () => {
    expect(fmtIntervalS(1)).toBe('1.0');
    expect(fmtIntervalS(0.25)).toBe('0.3');
  });

  it('intBandInput：空 = undefined；越界钳取；非法 = undefined', () => {
    expect(intBandInput('', 1, 10)).toBeUndefined();
    expect(intBandInput(0, 1, 10)).toBe(1);
    expect(intBandInput(99, 1, 10)).toBe(10);
    expect(intBandInput(3.6, 1, 10)).toBe(4);
    expect(intBandInput('x' as unknown as number, 1, 10)).toBeUndefined();
  });
});
