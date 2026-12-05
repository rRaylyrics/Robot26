import { describe, expect, it } from 'vitest';
import {
  HUMAN_ACTIONS,
  REASON_DEFAULTS,
  dialogCommand,
  reasonRequired,
  shouldShowTakeoverReasonPane,
  takeoverJudgeEquivalent,
} from '../src/humanInteraction';

describe('human interaction mapping', () => {
  it('keeps the human buttons in complete/failure/correction order', () => {
    expect(HUMAN_ACTIONS.map((item) => item.id)).toEqual(['complete', 'error', 'mistake']);
  });

  it('maps modal confirm/cancel according to the active dialog', () => {
    expect(dialogCommand('correction', 'confirm')).toBe('confirmCorrection');
    expect(dialogCommand('correction', 'cancel')).toBe('cancelCorrection');
    expect(dialogCommand('error', 'confirm')).toBe('confirmError');
    expect(dialogCommand('error', 'cancel')).toBe('cancelError');
  });

  it('maps the complete-reason and takeover modals onto their own handlers', () => {
    expect(dialogCommand('complete_reason', 'confirm')).toBe('confirmComplete');
    expect(dialogCommand('complete_reason', 'cancel')).toBe('cancelComplete');
    expect(dialogCommand('takeover', 'confirm')).toBe('confirmTakeover');
    expect(dialogCommand('takeover', 'cancel')).toBe('cancelTakeover');
  });
});

describe('reason-required matrix', () => {
  it('defaults to only the correction row being required', () => {
    expect(REASON_DEFAULTS).toEqual({
      takeover: false,
      error: false,
      complete: false,
      correction: true,
    });
    expect(reasonRequired(null, 'correction')).toBe(true);
    expect(reasonRequired(undefined, 'error')).toBe(false);
  });

  it('reads active_* snapshot keys first, then raw settings keys', () => {
    expect(reasonRequired({ active_error_reason_required: true }, 'error')).toBe(true);
    expect(reasonRequired({ error_reason_required: true }, 'error')).toBe(true);
    // active_ 显式 false 赢过裸键 true。
    expect(reasonRequired(
      { active_error_reason_required: false, error_reason_required: true },
      'error',
    )).toBe(false);
  });

  it('treats non-boolean values as missing (matrix default applies)', () => {
    expect(reasonRequired(
      { active_takeover_reason_required: null, takeover_reason_required: 'yes' },
      'takeover',
    )).toBe(false);
    expect(reasonRequired(
      { active_correction_reason_required: undefined },
      'correction',
    )).toBe(true);
  });
});

describe('takeover parallel reason pane visibility', () => {
  const replaySnapshot = {
    busy: true,
    active_takeover_parallel_reason: true,
    active_takeover_reason_required: false,
    takeover: { phase: 'replay', awaiting_reason: false },
  };

  it('只在「回放调整相位 × 并行补录开 × 理由非必填 × 无扣门」时出现', () => {
    expect(shouldShowTakeoverReasonPane(replaySnapshot)).toBe(true);
    // 快照缺键按展示缺省解析（老服务器无 parallel_reason 键按开处理）。
    expect(shouldShowTakeoverReasonPane({
      busy: true,
      takeover: { phase: 'replay' },
    })).toBe(true);
    expect(shouldShowTakeoverReasonPane(null)).toBe(false);
  });

  it('非必填 + 非回放 = 弹窗根本不触发（直接接管）', () => {
    for (const phase of ['requested', 'active', 'failed', 'idle']) {
      expect(shouldShowTakeoverReasonPane({
        ...replaySnapshot,
        takeover: { phase, awaiting_reason: false },
      })).toBe(false);
    }
    expect(shouldShowTakeoverReasonPane({
      ...replaySnapshot,
      takeover: null,
    })).toBe(false);
    expect(shouldShowTakeoverReasonPane({ ...replaySnapshot, busy: false })).toBe(false);
  });

  it('必填 = 弹窗走 awaiting_reason 扣门，并行补录面板让位', () => {
    expect(shouldShowTakeoverReasonPane({
      ...replaySnapshot,
      active_takeover_reason_required: true,
    })).toBe(false);
    expect(shouldShowTakeoverReasonPane({
      ...replaySnapshot,
      takeover: { phase: 'replay', awaiting_reason: true },
    })).toBe(false);
  });

  it('并行补录显式关掉（false）= 不出面板', () => {
    expect(shouldShowTakeoverReasonPane({
      ...replaySnapshot,
      active_takeover_parallel_reason: false,
    })).toBe(false);
  });
});

describe('takeover judge equivalent（接管等效判定快照读数）', () => {
  it('active_* 键优先于裸 settings 键，再落缺省 false/\'mistake\'', () => {
    // 缺键 → 缺省关 + 目标未知（老服务器口径：按等效关文案）。
    expect(takeoverJudgeEquivalent(null)).toEqual({ on: false, state: null });
    expect(takeoverJudgeEquivalent({})).toEqual({ on: false, state: null });
    // 裸 settings 键兜底。
    expect(takeoverJudgeEquivalent({
      takeover_judge_equivalent: true,
      takeover_judge_equivalent_state: 'error',
    })).toEqual({ on: true, state: 'error' });
    // active_* 本 run 值覆盖 settings 键。
    expect(takeoverJudgeEquivalent({
      takeover_judge_equivalent: false,
      active_takeover_judge_equivalent: true,
      active_takeover_judge_equivalent_state: 'complete',
    })).toEqual({ on: true, state: 'complete' });
  });

  it('非法/未知目标判定 → state null（按等效关文案）', () => {
    expect(takeoverJudgeEquivalent({
      active_takeover_judge_equivalent: true,
      active_takeover_judge_equivalent_state: 'bogus',
    })).toEqual({ on: true, state: null });
    expect(takeoverJudgeEquivalent({
      active_takeover_judge_equivalent: true,
    })).toEqual({ on: true, state: null });
  });
});
