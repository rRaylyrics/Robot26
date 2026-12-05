// @vitest-environment happy-dom
/** pressFeedback：按下→受理账本 + 连击计数 + uiJournal 双写。
 *  「按了好几下才生效」从此是页面上可量的事实。 */
import { beforeEach, describe, expect, it } from 'vitest';
import {
  clearPressLedger, lastPress, pendingPresses, pressAck, pressBegin, recentPresses,
} from '../src/pressFeedback';
import { clearJournal, loadJournal } from '../src/uiJournal';

describe('pressFeedback 账本', () => {
  beforeEach(() => {
    clearPressLedger();
    clearJournal();
  });

  it('begin 落账即 pending，ack 补齐耗时与成败', () => {
    const id = pressBegin('取消接管');
    expect(id).not.toBe('');
    expect(pendingPresses.value).toBe(1);
    const pending = lastPress.value!;
    expect(pending.label).toBe('取消接管');
    expect(pending.ms).toBeNull();
    expect(pending.count).toBe(1);

    pressAck(id, true, null, 42);
    const done = lastPress.value!;
    expect(pendingPresses.value).toBe(0);
    expect(done.ok).toBe(true);
    expect(done.ms).toBeGreaterThanOrEqual(0);
    expect(done.serverMs).toBe(42);
  });

  it('失败回执同样视为「受理过」：ok=false + note', () => {
    const id = pressBegin('停止');
    pressAck(id, false, '厂商遥操退出失败，请重试');
    const done = lastPress.value!;
    expect(done.ok).toBe(false);
    expect(done.note).toContain('请重试');
    expect(pendingPresses.value).toBe(0);
  });

  it('5 秒窗内同名按钮连击计数递增；异名按钮独立计数', () => {
    pressAck(pressBegin('接管'), true);
    expect(lastPress.value!.count).toBe(1);
    pressAck(pressBegin('接管'), true);
    expect(lastPress.value!.count).toBe(2);
    pressAck(pressBegin('暂停'), true);
    expect(lastPress.value!.count).toBe(1);
    expect(recentPresses.value).toHaveLength(3);
  });

  it('双写 uiJournal：begin 记 queued、ack 翻面 ok/error 与耗时', () => {
    const id = pressBegin('终止');
    let entry = loadJournal().find((item) => item.id === id);
    expect(entry?.phase).toBe('queued');
    expect(entry?.kind).toBe('ui.control');
    pressAck(id, true);
    entry = loadJournal().find((item) => item.id === id);
    expect(entry?.phase).toBe('ok');
    expect(typeof entry?.duration_ms).toBe('number');
  });

  it('账本有界（50 条环形，最新在最前）', () => {
    for (let i = 0; i < 60; i += 1) pressAck(pressBegin('接管'), true);
    expect(recentPresses.value.length).toBeLessThanOrEqual(50);
    clearPressLedger();
    expect(lastPress.value).toBeNull();
  });
});
