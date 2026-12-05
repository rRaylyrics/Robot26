import { describe, expect, it } from 'vitest';
import { actionStopNotice } from '../src/actionStop';

const stopped = {phase: 'stopping', reason: 'environment_terminal', cycles: 6,
  environment: {episode_id: 'episode', done: true, success: false, truncated: true,
    step_limit_enabled: true, step_limit: 200, steps: 200}};
describe('native environment terminal evidence', () => {
  it('explains the native step limit separately from model cycles', () => {
    const notice = actionStopNotice(JSON.stringify(stopped));
    expect(notice?.tone).toBe('warn');
    expect(notice?.text).toContain('200/200 步');
    expect(notice?.text).toContain('6 轮');
    expect(notice?.text).toContain('未达成目标');
    expect(notice?.text).not.toContain('重置设置');
  });
  it('does not label native success or other truncation as a budget failure', () => {
    const success = actionStopNotice(JSON.stringify({...stopped, environment: {
      ...stopped.environment, success: true, truncated: false}}));
    expect(success?.tone).toBe('info');
    expect(success?.text).toContain('环境报告成功');
    const other = actionStopNotice(JSON.stringify({...stopped, environment: {
      ...stopped.environment, step_limit_enabled: false}}));
    expect(other?.text).not.toContain('达到回合步数上限');
  });
  it('requires explicit native terminal evidence and rejects malformed logs', () => {
    for (const line of ['x', 'null', JSON.stringify({...stopped, reason: 'stop_file'}),
      JSON.stringify({...stopped, environment: {...stopped.environment, done: 'true'}})]) {
      expect(actionStopNotice(line)).toBeNull();
    }
  });
});
