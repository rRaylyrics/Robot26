import { describe, expect, it } from 'vitest';
import { normalizeTaskAssistSuggestion } from '../src/taskAssist';
import type { TaskAssistSuggestion } from '../src/taskCard';

function makeSuggestion(overrides: Partial<TaskAssistSuggestion> = {}): TaskAssistSuggestion {
  return {
    schema_version: 1,
    source: 'xr-harness-ai',
    mode: 'single',
    instruction: '',
    task: '',
    detail: '',
    steps: [],
    title: '测试任务',
    summary: '测试摘要',
    collector_notes: '',
    purpose: 'collection',
    warnings: [],
    ...overrides,
  };
}

describe('normalizeTaskAssistSuggestion', () => {
  it('keeps single mode even when an old/model response returns Plan steps', () => {
    const result = normalizeTaskAssistSuggestion(makeSuggestion({
      mode: 'instruction-list',
      steps: ['拿起红杯', '放入抽屉'],
      recommendations: {
        mode: { value: 'instruction-list', label: 'Plan', reason: 'legacy' },
        instruction_hint: 'legacy',
        settings: [],
        references: [],
      },
    }), 'single');

    expect(result.mode).toBe('single');
    expect(result.instruction).toBe('拿起红杯；放入抽屉');
    expect(result.steps).toEqual([]);
    expect(result.recommendations).toBeUndefined();
  });

  it('keeps Plan mode and splits a single fallback into ordered steps', () => {
    const result = normalizeTaskAssistSuggestion(makeSuggestion({
      mode: 'single',
      instruction: '先观察桌面；再把红杯放进抽屉。确认放稳',
    }), 'instruction-list');

    expect(result.mode).toBe('instruction-list');
    expect(result.instruction).toBe('');
    expect(result.detail).toBe('');
    expect(result.steps).toEqual(['先观察桌面', '再把红杯放进抽屉', '确认放稳']);
  });

  it('flattens delimited strings returned inside a Plan steps array', () => {
    const result = normalizeTaskAssistSuggestion(makeSuggestion({
      mode: 'instruction-list',
      steps: ['观察桌面；拿起红杯', '放入抽屉。确认放稳'],
    }), 'instruction-list');
    expect(result.steps).toEqual(['观察桌面', '拿起红杯', '放入抽屉', '确认放稳']);
  });

  it('uses the user brief when a Plan response has no usable fields', () => {
    const result = normalizeTaskAssistSuggestion(makeSuggestion(), 'instruction-list', '完成桌面整理');
    expect(result.steps).toEqual(['完成桌面整理']);
  });
});
