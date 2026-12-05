// @vitest-environment happy-dom
/** 邮件等级/抄送展示助手（Monitor 方案 2026-09）：直播流按信封**显式声明**
 *  的等级打戳，不替发送方推导——「重要」必须是发送方自己说的。 */
import { describe, expect, it } from 'vitest';
import { MAIL_LEVEL_NOTES, mailCcText, mailDeclaredLevel } from '../src/events';

describe('mailDeclaredLevel', () => {
  it('三级声明各自返回，词表齐全', () => {
    expect(mailDeclaredLevel({ level: 1 })).toBe(1);
    expect(mailDeclaredLevel({ level: 2 })).toBe(2);
    expect(mailDeclaredLevel({ level: 3 })).toBe(3);
    expect(MAIL_LEVEL_NOTES[1]).toBe('重要');
    expect(MAIL_LEVEL_NOTES[3]).toBe('常态');
  });

  it('未声明 / 非法值一律 undefined（不推导、不臆造）', () => {
    expect(mailDeclaredLevel(undefined)).toBeUndefined();
    expect(mailDeclaredLevel({})).toBeUndefined();
    expect(mailDeclaredLevel({ level: 0 })).toBeUndefined();
    expect(mailDeclaredLevel({ level: 4 })).toBeUndefined();
    expect(mailDeclaredLevel({ level: '1' })).toBeUndefined();
    expect(mailDeclaredLevel({ level: true })).toBeUndefined();
  });
});

describe('mailCcText', () => {
  it('昵称与地址都有时按 昵称<地址> 渲染，其余退化到有的那一侧', () => {
    expect(mailCcText({ cc: [{ name: '小脑监视·自留', address: 'self' }] }))
      .toBe('小脑监视·自留<self>');
    expect(mailCcText({ cc: [{ address: 'http://127.0.0.1:5057/mail' }] }))
      .toBe('http://127.0.0.1:5057/mail');
    expect(mailCcText({ cc: [{ name: '审计', address: 'audit' }, 'raw-addr'] }))
      .toBe('审计<audit>、raw-addr');
  });

  it('无抄送 / 坏形状返回 undefined，不产空串', () => {
    expect(mailCcText(undefined)).toBeUndefined();
    expect(mailCcText({})).toBeUndefined();
    expect(mailCcText({ cc: [] })).toBeUndefined();
    expect(mailCcText({ cc: 'self' })).toBeUndefined();
    expect(mailCcText({ cc: [null, 3, {}] })).toBeUndefined();
  });
});