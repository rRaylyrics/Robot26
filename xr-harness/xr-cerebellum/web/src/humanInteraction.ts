export type HumanJudgeAction = 'complete' | 'error' | 'mistake';
export type DialogKind = 'correction' | 'error' | 'complete_reason' | 'takeover';
export type DialogButtonAction = 'confirm' | 'cancel';

/** One canonical order/label table for the human judgment surface. */
export const HUMAN_ACTIONS = [
  { id: 'complete', label: '✓ 完成', className: 'judge-ok' },
  { id: 'error', label: '✗ 失败', className: 'judge-fail' },
  { id: 'mistake', label: '⚠ 纠偏', className: 'judge-correct' },
] as const satisfies ReadonlyArray<{
  id: HumanJudgeAction;
  label: string;
  className: string;
}>;

/** 「覆盖理由必填」矩阵四行的前端缺省（与后端 human_interaction.REASON_DEFAULTS
 * 一一对应：只有纠偏默认必填）。缺键快照按矩阵缺省解析，不再有旧行为分叉。 */
export const REASON_DEFAULTS = {
  takeover: false,
  error: false,
  complete: false,
  correction: true,
} as const satisfies Record<'takeover' | 'error' | 'complete' | 'correction', boolean>;

/** 从快照读矩阵一行：active_<category>_reason_required > 裸 settings 键 >
 * 矩阵缺省（非布尔值视同缺键）。与后端 reason_required 同语义。参数收
 * unknown（Snapshot 接口无索引签名），非对象输入直接落矩阵缺省。 */
export function reasonRequired(
  snapshot: unknown,
  category: keyof typeof REASON_DEFAULTS,
): boolean {
  const record = (snapshot ?? {}) as Record<string, unknown>;
  const active = record[`active_${category}_reason_required`];
  if (typeof active === 'boolean') return active;
  const raw = record[`${category}_reason_required`];
  if (typeof raw === 'boolean') return raw;
  return REASON_DEFAULTS[category];
}

/** 「接管等效判定」的快照读数（与 reasonRequired 同款三态回退：active_* 键
 *  → 裸 settings 键 → 前端缺省 false/'mistake'）。供接管弹窗文案（等效开且
 *  目标已知才按「等效『X』的人工覆盖」说明）及其他消费方复用。 */
export function takeoverJudgeEquivalent(snapshot: unknown): {
  on: boolean; state: string | null;
} {
  const record = (snapshot ?? {}) as Record<string, unknown>;
  const onRaw = record.active_takeover_judge_equivalent
    ?? record.takeover_judge_equivalent;
  const on = typeof onRaw === 'boolean' ? onRaw : false;
  const stateRaw = record.active_takeover_judge_equivalent_state
    ?? record.takeover_judge_equivalent_state;
  const state = typeof stateRaw === 'string'
    && ['complete', 'mistake', 'error'].includes(stateRaw)
    ? stateRaw : null;
  return { on, state };
}

/** 接管「并行补录理由」面板的快照可见口径——与服务端同一个真值表：
 *  弹窗的唯一触发源是「接管理由必填」（服务端 awaiting_reason 扣门，前端的
 *  modal 弹窗由它驱动）；并行补录面板只在「接管回放调整相位」出现，且要求
 *  并行补录开（缺省 true）× 理由非必填 × 无扣门。非必填 + 非回放 =
 *  弹窗根本不触发，点接管直接交权。 */
export function shouldShowTakeoverReasonPane(snapshot: unknown): boolean {
  const record = (snapshot ?? {}) as Record<string, unknown>;
  const takeover = (record.takeover ?? {}) as Record<string, unknown>;
  return record.busy === true
    && record.active_takeover_parallel_reason !== false
    && record.active_takeover_reason_required !== true
    && takeover.phase === 'replay'
    && takeover.awaiting_reason !== true;
}

/** Translate a modal-local physical action into the semantic UI handler. */
export function dialogCommand(kind: DialogKind, action: DialogButtonAction):
  'confirmCorrection' | 'cancelCorrection' | 'confirmError' | 'cancelError'
  | 'confirmComplete' | 'cancelComplete' | 'confirmTakeover' | 'cancelTakeover' {
  const confirmTable: Record<DialogKind,
    'confirmCorrection' | 'confirmError' | 'confirmComplete' | 'confirmTakeover'> = {
    correction: 'confirmCorrection',
    error: 'confirmError',
    complete_reason: 'confirmComplete',
    takeover: 'confirmTakeover',
  };
  const cancelTable: Record<DialogKind,
    'cancelCorrection' | 'cancelError' | 'cancelComplete' | 'cancelTakeover'> = {
    correction: 'cancelCorrection',
    error: 'cancelError',
    complete_reason: 'cancelComplete',
    takeover: 'cancelTakeover',
  };
  return action === 'confirm' ? confirmTable[kind] : cancelTable[kind];
}
