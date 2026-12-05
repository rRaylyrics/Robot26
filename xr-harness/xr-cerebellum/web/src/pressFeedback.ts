/**
 * 按钮按下 → 指令受理的即时反馈与账本（「我到底有没有按下去」的答案层）。
 *
 * 2026-10 现场事故谱系：接管/取消接管「按了好几下才生效」、其它按钮「卡卡的」。
 * 服务端后来查明是交接链秒级 + 全局写请求串行闸门排队——但操作员按下那一刻
 * 毫无反馈，只能盲按。本模块给每次按下三件装备：
 *
 *   1. 即时回执：pressBegin 落账的瞬间顶栏/按钮即可显示「已按下，等待受理…」，
 *      不等 500ms 轮询、不等 HTTP 往返；
 *   2. 连击计数：5 秒窗内同名按钮第 N 次按下会记进账本——「要按三下」从此
 *      是页面上看得见的事实，不是回忆；
 *   3. 本地持久账：同一笔写进 uiJournal（localStorage 环形账），事后可与
 *      服务端 http-timing 的 X-Request-Id 两端对账（按下时刻/受理耗时/成败）。
 *
 * 纪律与 uiEvents 相同：纯数据、不依赖 DOM；落账任何异常静默，绝不影响按钮
 * 本体动作。
 */
import { computed, shallowRef } from 'vue';
import { appendEntry, newJournalId, updateEntry } from './uiJournal';

export interface PressRecord {
  id: string;
  /** 按钮中文名（「取消接管」「停止」…）。 */
  label: string;
  /** 按下时刻（墙钟 epoch ms）。 */
  atUnixMs: number;
  /** 受理/失败时刻；null = 还在等回执。 */
  ackUnixMs: number | null;
  /** 按下→回执耗时 ms；null = 未完成。 */
  ms: number | null;
  /** 回执成败；null = 未完成。 */
  ok: boolean | null;
  /** 简短结果注记（如同服端 error）。 */
  note: string | null;
  /** 5 秒窗内同名按钮连击计数（含本次）——「这一下是第几按」。 */
  count: number;
  /** 服务端自报处理耗时（回执带 server_ms 时）。 */
  serverMs: number | null;
}

/** 内存环形账上限——够看一阵子的连击，又不长驻占内存。 */
const PRESS_LEDGER_MAX = 50;
/** 连击窗：同 label 两次按下间隔 ≤ 该值视为同一次「反复按」。 */
const COMBO_WINDOW_MS = 5000;

const records = shallowRef<PressRecord[]>([]);

function patchRecord(id: string, patch: Partial<PressRecord>): void {
  records.value = records.value.map((item) => (
    item.id === id ? { ...item, ...patch } : item
  ));
}

/** 按下即调：返回记录 id（供 pressAck 配对）。任何异常返回空串等价降级。 */
export function pressBegin(label: string): string {
  const now = Date.now();
  try {
    const previous = records.value
      .filter((item) => item.label === label)
      .filter((item) => now - item.atUnixMs <= COMBO_WINDOW_MS);
    const record: PressRecord = {
      id: newJournalId(),
      label,
      atUnixMs: now,
      ackUnixMs: null,
      ms: null,
      ok: null,
      note: null,
      count: previous.length + 1,
      serverMs: null,
    };
    records.value = [...records.value.slice(-(PRESS_LEDGER_MAX - 1)), record];
    appendEntry({
      id: record.id,
      t_client: now,
      kind: 'ui.control',
      text: `按下 ${label}`,
      actor: 'operator',
      data: { label, count: record.count },
      phase: 'queued',
    });
    return record.id;
  } catch {
    return '';
  }
}

/** 回执即调（成功/失败都算受理——用户关心的是「按下去有没有被处理」）。 */
export function pressAck(
  id: string,
  ok: boolean,
  note?: string | null,
  serverMs?: number | null,
): void {
  if (!id) return;
  try {
    const now = Date.now();
    const found = records.value.find((item) => item.id === id);
    const ms = found ? now - found.atUnixMs : null;
    patchRecord(id, {
      ackUnixMs: now,
      ms,
      ok,
      note: note ?? null,
      serverMs: serverMs ?? null,
    });
    updateEntry(id, {
      phase: ok ? 'ok' : 'error',
      duration_ms: ms ?? undefined,
      t_server: now,
      ...(note ? { error: ok ? undefined : note } : {}),
    });
  } catch {
    /* 落账失败静默 */
  }
}

/** 最近一次按下（顶栏「已按下 · 受理 187ms」行）。 */
export const lastPress = computed<PressRecord | null>(() => (
  records.value.length ? (records.value[records.value.length - 1] ?? null) : null
));

/** 近→远排列的账本（顶栏详情面板列表）。 */
export const recentPresses = computed<PressRecord[]>(() => (
  [...records.value].reverse()
));

/** 仍在等回执的按下数（>0 时顶栏可显示「有指令在飞」）。 */
export const pendingPresses = computed<number>(() => (
  records.value.filter((item) => item.ms === null && item.ok === null).length
));

/** 测试/调试用复位。 */
export function clearPressLedger(): void {
  records.value = [];
}
