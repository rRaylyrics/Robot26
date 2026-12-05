/**
 * Shared channel between the submission form (RunForm) and the control card
 * (CurrentTaskCard): the form REGISTERS its run-state getters/submit callback
 * here, the control card renders the unified 运行 / 暂停·继续 / 终止 button row
 * and the form's result note. One reactive object passed down to both, so the
 * two cards can sit in any order in the rail without cross-component refs.
 */
export interface RunControls {
  /** Whether the form currently has enough content to submit a run. */
  canRun?: () => boolean;
  /** An ongoing local operation that temporarily blocks a new run. */
  blockedReason?: () => string | null;
  /** If canRun is false, explain the first blocking form condition inline. */
  validation?: () => string | null;
  /** Whether the form is mid-submit (POST /run in flight). */
  sending?: () => boolean;
  /** Submit the form (POST /run). */
  submit?: () => Promise<void>;
  /** Latest form-side feedback (submit result / settings feedback). */
  note?: () => { ok: boolean; text: string } | null;
  /** 提交回执一次性消化：卡片在 run 真起跑（busy 上升沿）调用——回执是 /run
   *  应答的静态快照，起跑后由卡片运行状态接管叙事，不再回跳。 */
  clearNote?: () => void;
}

export interface ActiveTaskControls {
  paused: boolean;
  pausePending: boolean;
  pauseDisabled: boolean;
  terminationLabel: string;
  terminateDisabled: boolean;
  togglePause: () => Promise<void>;
  terminate: () => Promise<void>;
  note: string | null;
}
