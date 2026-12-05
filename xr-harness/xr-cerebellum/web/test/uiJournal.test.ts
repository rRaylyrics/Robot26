// @vitest-environment happy-dom
/** 控制台点击「本地权威账」（uiJournal.ts + uiEvents 接线）。
 *
 * 守的是 2026-09-15 生产站点 事故里缺失的那条证据链：每一次按钮/键盘动作
 * 先落本地（queued），响应回来补记 ok/error——事后能明确回答
 * 「我的按钮到底有没有到后台」。同时守住 best-effort：本地账绝不影响原动作。
 */
import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it } from 'vitest';
import {
  appendEntry,
  clearJournal,
  loadJournal,
  newJournalId,
  summarizeJournal,
  UI_JOURNAL_MAX,
  updateEntry,
} from '../src/uiJournal';
import { reportUiButton, reportUiEvent } from '../src/uiEvents';

beforeEach(() => {
  clearJournal();
});

describe('uiJournal · 本地账', () => {
  it('追加/读取/更新/汇总', () => {
    const id = newJournalId();
    appendEntry({ id, t_client: 1, kind: 'ui.button', text: '点击 停止', phase: 'queued' });
    expect(loadJournal()).toHaveLength(1);
    updateEntry(id, { phase: 'ok', t_server: 2 });
    const summary = summarizeJournal();
    expect(summary.total).toBe(1);
    expect(summary.delivered).toBe(1);
    expect(summary.undelivered).toBe(0);
    expect(summary.last?.phase).toBe('ok');
  });

  it('环形有界：超过上限只保留最后 N 条', () => {
    for (let i = 0; i < UI_JOURNAL_MAX + 50; i += 1) {
      appendEntry({ id: `e${i}`, t_client: i, kind: 'ui.key', text: 'x', phase: 'queued' });
    }
    const entries = loadJournal();
    expect(entries).toHaveLength(UI_JOURNAL_MAX);
    expect(entries[entries.length - 1]!.id).toBe(`e${UI_JOURNAL_MAX + 49}`);
  });

  it('坏 JSON / 空存储不抛', () => {
    localStorage.setItem('xr.ui.journal', '{not json');
    expect(loadJournal()).toEqual([]);
  });

  it('未确认的条目计入 undelivered', () => {
    appendEntry({ id: 'a', t_client: 1, kind: 'ui.button', text: 'a', phase: 'queued' });
    appendEntry({ id: 'b', t_client: 2, kind: 'ui.button', text: 'b', phase: 'error' });
    expect(summarizeJournal().undelivered).toBe(2);
  });
});

describe('uiJournal · 与 uiEvents 接线', () => {
  it('按钮先落 queued，后端确认后变 ok', async () => {
    const client = { postEvent: () => Promise.resolve({ ok: true }) };
    reportUiButton(client, '运行');
    const queued = loadJournal();
    expect(queued).toHaveLength(1);
    expect(queued[0]!.phase).toBe('queued');
    expect(queued[0]!.text).toBe('点击 运行');
    await flushPromises();
    expect(loadJournal()[0]!.phase).toBe('ok');
  });

  it('上报失败：本地账记 error，不抛也不产生未处理拒绝', async () => {
    const client = { postEvent: () => Promise.reject(new Error('network: down')) };
    expect(() => reportUiButton(client, '停止')).not.toThrow();
    await flushPromises();
    const entry = loadJournal()[0]!;
    expect(entry.phase).toBe('error');
    expect(entry.error).toContain('network');
  });

  it('stub 没有 postEvent：不发明本地记录', () => {
    reportUiEvent({} as never, { kind: 'ui.button', text: '点击 运行' });
    expect(loadJournal()).toHaveLength(0);
  });
});
