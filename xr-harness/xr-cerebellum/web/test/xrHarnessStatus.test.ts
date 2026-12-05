import { describe, expect, it } from 'vitest';
import { xrHarnessReloadStatusText } from '../src/xrHarnessStatus';

/** 保存回执 reload 块的三态文案(auto_launch=开时服务端打拉起器 /reload)。
 *  纯函数:文案与 kind 决定面板状态条的颜色与措辞,失败路径绝不误报生效。 */
describe('xrHarnessReloadStatusText', () => {
  it('缺席/空 = null:auto_launch=关不打 reload,调用方走常规「已保存」', () => {
    expect(xrHarnessReloadStatusText(undefined)).toBeNull();
    expect(xrHarnessReloadStatusText(null)).toBeNull();
  });

  it('ok + 大脑/桥双 running = 已重启生效(ok 态)', () => {
    const out = xrHarnessReloadStatusText({ ok: true, brain_running: true, bridge_running: true });
    expect(out?.kind).toBe('ok');
    expect(out?.text).toContain('已重启生效');
  });

  it('v2 settings 同步回执不误报进程重启', () => {
    const out = xrHarnessReloadStatusText({
      ok: true,
      mode: 'v2-settings',
      brain_running: true,
      bridge_running: true,
    });
    expect(out).toEqual({ kind: 'ok', text: '已保存，XR-Harness v2 运行时配置已同步生效' });
  });

  it('ok 但有未起 = warn:重载发生了,状态不齐不误报生效', () => {
    for (const reload of [
      { ok: true, brain_running: false, bridge_running: true },
      { ok: true, brain_running: true, bridge_running: false },
      { ok: true }, // 拉起器老版本没回 running 位:按未知处理,同样不误报
    ]) {
      const out = xrHarnessReloadStatusText(reload);
      expect(out?.kind).toBe('warn');
      expect(out?.text).toContain('未在跑');
    }
  });

  it('!ok = warn:下次启动生效 + 原因(不可达/超时/拒绝都在 error 里)', () => {
    const out = xrHarnessReloadStatusText({ ok: false, error: '拉起器不可达: timed out' });
    expect(out?.kind).toBe('warn');
    expect(out?.text).toContain('下次启动生效');
    expect(out?.text).toContain('timed out');
    // error 缺席也有兜底文案,不出「失败:undefined」。
    expect(xrHarnessReloadStatusText({ ok: false })?.text).toContain('未知原因');
  });
});
