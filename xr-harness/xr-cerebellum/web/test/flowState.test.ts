/** 相机头「系统状态」提示牌（flowState）的行为锁定：快照多状态同时为真时的
 *  优先级、各相位文案/色调/脉冲、次行细节。改显示语义先改这里再看 UI。 */
import { describe, expect, it } from 'vitest';
import type { Snapshot } from '../src/api';
import { flowStateFromSnapshot } from '../src/flowState';

function snap(overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    ok: true,
    busy: true,
    paused: false,
    active_instruction: '把绿色积木放到桌子上',
    active_task_id: 'run-x',
    started_at: 1000,
    ...overrides,
  } as Snapshot;
}

describe('flowStateFromSnapshot 空闲', () => {
  it('无快照 → 空闲', () => {
    const s = flowStateFromSnapshot(null);
    expect(s.key).toBe('idle');
    expect(s.text).toBe('空闲');
    expect(s.tone).toBe('idle');
    expect(s.pulse).toBeFalsy();
  });
  it('非 busy → 空闲', () => {
    expect(flowStateFromSnapshot(snap({ busy: false })).key).toBe('idle');
  });
});

describe('flowStateFromSnapshot 常规运行', () => {
  it('仅观察任务不声称模型正在驱动', () => {
    const s = flowStateFromSnapshot(snap({ active_execution_scheme: 'observe', active_run_mode: 'watcher' }));
    expect(s.key).toBe('observe');
    expect(s.text).toBe('仅观察中');
    expect(s.title).not.toContain('模型正在驱动');
  });

  it('旧版 watcher-only 快照保留仅观察语义，暂停仍优先', () => {
    expect(flowStateFromSnapshot(snap({ active_run_mode: 'watcher' })).key).toBe('observe');
    expect(flowStateFromSnapshot(snap({ active_execution_scheme: 'observe', paused: true })).key).toBe('paused');
  });

  it('模型 run → 模型执行中（blue，不闪）', () => {
    const s = flowStateFromSnapshot(snap());
    expect(s.key).toBe('model');
    expect(s.text).toBe('模型执行中');
    expect(s.tone).toBe('blue');
    expect(s.pulse).toBeFalsy();
  });

  it('人工遥操 run → 人工遥操中（violet）', () => {
    const s = flowStateFromSnapshot(snap({ active_execution_scheme: 'manual' }));
    expect(s.key).toBe('manual');
    expect(s.tone).toBe('violet');
  });

  it('启动相位 starting → 启动中（blue，脉冲）', () => {
    const s = flowStateFromSnapshot(snap({ startup_state: 'starting' }));
    expect(s.key).toBe('starting');
    expect(s.pulse).toBe(true);
  });

  it('启动失败 → red-soft 且带错误细节', () => {
    const s = flowStateFromSnapshot(
      snap({ startup_state: 'failed', startup_error: 'model service timeout' }),
    );
    expect(s.key).toBe('startup_failed');
    expect(s.tone).toBe('red-soft');
    expect(s.detail).toContain('model service');
  });

  it('已暂停（无接管）→ slate', () => {
    const s = flowStateFromSnapshot(snap({ paused: true }));
    expect(s.key).toBe('paused');
    expect(s.tone).toBe('slate');
  });
});

describe('flowStateFromSnapshot 接管相位', () => {
  it('requested → 接管交接中（orange，脉冲）', () => {
    const s = flowStateFromSnapshot(snap({ takeover: { phase: 'requested' } }));
    expect(s.key).toBe('takeover_requested');
    expect(s.text).toBe('接管交接中');
    expect(s.tone).toBe('orange');
    expect(s.pulse).toBe(true);
  });

  it('replay → 回放调整中，次行带轨迹游标', () => {
    const s = flowStateFromSnapshot(snap({
      takeover: {
        phase: 'replay',
        cursor_index: 12,
        cursor_total: 35,
        direction: 'backward',
        at_earliest: false,
        at_latest: false,
      },
    }));
    expect(s.key).toBe('takeover_replay');
    expect(s.text).toBe('回放调整中');
    expect(s.detail).toBe('轨迹 12/34·回退');
  });

  it('replay 到接管点 → 边缘标注', () => {
    const s = flowStateFromSnapshot(snap({
      takeover: { phase: 'replay', cursor_index: 34, cursor_total: 35, direction: 'forward', at_latest: true },
    }));
    expect(s.detail).toContain('已到接管点');
  });

  it('active → 已接管（red，脉冲）', () => {
    const s = flowStateFromSnapshot(snap({ takeover: { phase: 'active' } }));
    expect(s.key).toBe('takeover_active');
    expect(s.text).toBe('已接管');
    expect(s.tone).toBe('red');
    expect(s.pulse).toBe(true);
  });

  it('failed → 接管失败（red-soft），错误进 title', () => {
    const s = flowStateFromSnapshot(snap({ takeover: { phase: 'failed', error: '遥操拉起失败' } }));
    expect(s.key).toBe('takeover_failed');
    expect(s.detail).toBe('模型已恢复驱动');
    expect(s.title).toContain('遥操拉起失败');
  });

  it('awaiting_reason 覆盖 requested/replay → 等接管理由（amber）', () => {
    for (const phase of ['requested', 'replay'] as const) {
      const s = flowStateFromSnapshot(
        snap({ takeover: { phase, awaiting_reason: true } }),
      );
      expect(s.key).toBe('takeover_reason');
      expect(s.tone).toBe('amber');
    }
  });

  it('接管相位优先于暂停', () => {
    const s = flowStateFromSnapshot(snap({ paused: true, takeover: { phase: 'active' } }));
    expect(s.key).toBe('takeover_active');
  });
});

describe('flowStateFromSnapshot 人工输入', () => {
  it('human_hold 最高优先（盖过接管相位）', () => {
    const s = flowStateFromSnapshot(snap({ human_hold: true, takeover: { phase: 'active' } }));
    expect(s.key).toBe('human_hold');
    expect(s.tone).toBe('amber');
    expect(s.pulse).toBe(true);
  });

  it('纠偏弹窗 → 人工处理中·纠偏弹窗', () => {
    const s = flowStateFromSnapshot(snap({
      active_human_dialog: { open: true, kind: 'correction' },
    }));
    expect(s.key).toBe('dialog');
    expect(s.detail).toBe('纠偏弹窗');
  });

  it('失败弹窗 → 人工处理中·失败理由弹窗', () => {
    const s = flowStateFromSnapshot(snap({
      active_human_dialog: { open: true, kind: 'error' },
    }));
    expect(s.detail).toBe('失败理由弹窗');
  });

  it('弹窗让位于接管相位', () => {
    const s = flowStateFromSnapshot(snap({
      active_human_dialog: { open: true, kind: 'takeover' },
      takeover: { phase: 'replay' },
    }));
    expect(s.key).toBe('takeover_replay');
  });
});
