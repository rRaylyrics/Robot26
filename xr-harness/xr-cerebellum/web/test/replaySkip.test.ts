// 连贯动作「直接跳过」的预缓冲引擎：A/B 双槽乒乓 + 就绪换槽 + 等待/兜底。
// 纯状态机单测（假媒体元素），不需要 DOM 环境。

import { describe, expect, it } from 'vitest';
import {
  SKIP_HOLD_MAX_MS,
  SKIP_READY_SLACK_S,
  SkipPump,
  otherSlot,
  type SkipMedia,
  type SkipMediaView,
  type SkipRange,
} from '../src/replaySkip';

/** 假媒体元素：currentTime/readyState/paused 可写，play/pause 记流水。 */
class FakeMedia implements SkipMedia {
  currentTime = 0;
  readyState = 4;
  paused = true;
  constructor(readonly name: string, private readonly log: string[]) {}
  play(): void {
    this.paused = false;
    this.log.push(`play:${this.name}`);
  }
  pause(): void {
    this.paused = true;
    this.log.push(`pause:${this.name}`);
  }
}

/** 隐藏段视图：坐标直接用毫秒当秒（toSec 恒等除 1000），便于人读断言。 */
function makeView(ranges: SkipRange[]): SkipMediaView {
  return {
    rangeAt: (ms) => ranges.find((r) => ms >= r.start_ms && ms < r.end_ms) ?? null,
    nextRangeAfter: (ms) => ranges.find((r) => r.start_ms > ms) ?? null,
    toSec: (ms) => ms / 1000,
  };
}

function harness(cams: readonly string[] = ['front', 'left', 'right'], holdMaxMs?: number) {
  const log: string[] = [];
  const media: Record<string, { a: FakeMedia; b: FakeMedia | null }> = {};
  const pump = new SkipPump(
    {
      seek: (m, sec) => {
        const el = m as FakeMedia;
        el.currentTime = sec;
        el.readyState = 1; // 已下 seek、数据未到（要等 settle = seeked/canplay）
        log.push(`seek:${el.name}@${sec}`);
      },
      play: (m) => (m as FakeMedia).play(),
      pause: (m) => (m as FakeMedia).pause(),
    },
    holdMaxMs == null ? {} : { holdMaxMs },
  );
  for (const cam of cams) {
    const el = new FakeMedia(`${cam}:a`, log);
    media[cam] = { a: el, b: null };
    pump.setMedia(cam, 'a', el);
  }
  return {
    pump,
    log,
    media,
    /** 挂上预滚槽（等价于组件在连贯模式挂载 b 槽）。 */
    mountStandby(cam: string): FakeMedia {
      const el = new FakeMedia(`${cam}:b`, log);
      media[cam]!.b = el;
      pump.setMedia(cam, 'b', el);
      return el;
    },
    /** 模拟浏览器把预滚数据备好（seeked/canplay）。 */
    settle(cam: string, slot: 'a' | 'b' = 'b'): void {
      const el = media[cam]?.[slot];
      if (el) el.readyState = 4;
      pump.noteReady(cam, slot);
    },
    settleAll(slot: 'a' | 'b' = 'b'): void {
      for (const cam of cams) {
        const el = media[cam]?.[slot];
        if (el) el.readyState = 4;
        pump.noteReady(cam, slot);
      }
    },
  };
}

const RANGES: SkipRange[] = [{ start_ms: 10_000, end_ms: 25_000 }];

describe('SkipPump 预缓冲乒乓', () => {
  it('可见段里预滚下一个切点：在播槽位不动，预滚槽 seek 到剪切后', () => {
    const h = harness(['front']);
    const b = h.mountStandby('front');
    const step = h.pump.step(makeView(RANGES), 5_000, 0);
    expect(step).toEqual({ kind: 'visible', armedTargetWallMs: 25_000 });
    expect(b.currentTime).toBe(25);
    expect(b.paused).toBe(true); // 预滚槽滚动时必须停着
    expect(h.media.front!.a.currentTime).toBe(0); // 在播槽位一个字节没动
    // 同一拍重复调用幂等：不重下 seek。
    h.pump.step(makeView(RANGES), 5_100, 20);
    expect(h.log.filter((l) => l.startsWith('seek:front:b')).length).toBe(1);
  });

  it('切点整拍换槽：新槽起播、旧槽暂停，跳过秒数=隐藏段时长', () => {
    const h = harness(['front']);
    const b = h.mountStandby('front');
    h.pump.step(makeView(RANGES), 5_000, 0);
    h.settle('front');
    expect(b.paused).toBe(true);
    const step = h.pump.step(makeView(RANGES), 10_000, 100);
    expect(step).toEqual({ kind: 'skipped', skippedMs: 15_000, targetWallMs: 25_000 });
    expect(h.pump.activeSlot('front')).toBe('b');
    expect(b.paused).toBe(false); // 新在播槽位已起播
    expect(h.media.front!.a.paused).toBe(true); // 旧槽位退成预滚槽待用
    expect(h.pump.armedTarget).toBeNull();
  });

  it('三路同一拍换槽（一个切点，三条视频必须一起切）', () => {
    const h = harness(['front', 'left', 'right']);
    for (const cam of ['front', 'left', 'right']) h.mountStandby(cam);
    h.pump.step(makeView(RANGES), 5_000, 0);
    h.settleAll();
    const step = h.pump.step(makeView(RANGES), 10_000, 50);
    expect(step.kind).toBe('skipped');
    for (const cam of ['front', 'left', 'right']) {
      expect(h.pump.activeSlot(cam)).toBe('b');
    }
  });

  it('切点到了预滚没就绪：暂停等（不原地 seek），备好即换槽', () => {
    const h = harness(['front']);
    const b = h.mountStandby('front');
    h.pump.step(makeView(RANGES), 5_000, 0); // 预滚中（没 settle：数据未到）
    const hold = h.pump.step(makeView(RANGES), 10_010, 100);
    expect(hold.kind).toBe('holding');
    expect(h.media.front!.a.paused).toBe(true); // 画面停在切点前最后一帧
    expect(h.log.some((l) => l.startsWith('seek:front:a'))).toBe(false); // 绝不原地 seek
    const still = h.pump.step(makeView(RANGES), 10_010, 400);
    expect(still).toMatchObject({ kind: 'holding', waitedMs: 300 });
    h.settle('front');
    const done = h.pump.step(makeView(RANGES), 10_010, 500);
    expect(done.kind).toBe('skipped');
    expect(b.paused).toBe(false);
  });

  it('等超时兜底：退回原地 seek（唯一的例外路径），随后恢复正常预滚', () => {
    const h = harness(['front'], 1_000);
    h.mountStandby('front');
    h.pump.step(makeView(RANGES), 5_000, 0);
    expect(h.pump.step(makeView(RANGES), 10_000, 100).kind).toBe('holding');
    const fallback = h.pump.step(makeView(RANGES), 10_000, 1_100);
    expect(fallback).toMatchObject({ kind: 'fallback', waitedMs: 1_000 });
    expect(h.media.front!.a.currentTime).toBe(25); // 原地 seek 到剪切后
    expect(h.media.front!.a.paused).toBe(false);
    expect(h.pump.armedTarget).toBeNull();
    // 兜底后回到可见段：重新预滚下一刀。
    const again = h.pump.step(
      makeView([...RANGES, { start_ms: 40_000, end_ms: 42_000 }]), 25_100, 1_200);
    expect(again).toEqual({ kind: 'visible', armedTargetWallMs: 42_000 });
  });

  it('没有预滚槽（b 未挂载/该路无视频）：单槽退化为原地 seek，不卡等待', () => {
    const h = harness(['front']);
    const step = h.pump.step(makeView(RANGES), 10_000, 0);
    expect(step.kind).toBe('skipped');
    expect(h.log).toContain('seek:front:a@25');
  });

  it('预滚槽报错：不阻塞换槽，换过去后补一次位置对账 seek', () => {
    const h = harness(['front']);
    const b = h.mountStandby('front');
    h.pump.step(makeView(RANGES), 5_000, 0);
    b.currentTime = 0; // 出错元素没滚到目标
    h.pump.noteError('front', 'b');
    const step = h.pump.step(makeView(RANGES), 10_000, 100);
    expect(step.kind).toBe('skipped');
    expect(h.pump.activeSlot('front')).toBe('b');
    expect(b.currentTime).toBe(25); // 对账 seek
  });

  it('容差内不重复 seek：槽位已在目标位置（半帧内）直接判就绪', () => {
    const h = harness(['front']);
    const b = h.mountStandby('front');
    b.currentTime = 25 + SKIP_READY_SLACK_S / 2; // 已经在目标附近
    expect(h.pump.step(makeView(RANGES), 5_000, 0)).toEqual(
      { kind: 'visible', armedTargetWallMs: 25_000 });
    expect(h.log.some((l) => l.startsWith('seek:front:b'))).toBe(false);
    expect(h.pump.step(makeView(RANGES), 10_000, 20).kind).toBe('skipped');
  });

  it('晚挂载的预滚槽：作废旧的预滚标记，下一拍滚到当前切点（不走兜底）', () => {
    const h = harness(['front']);
    // 先在没有 b 槽时预滚（组件挂载顺序：模式切换的下一拍先 arm，b 才挂上）。
    expect(h.pump.step(makeView(RANGES), 5_000, 0)).toEqual(
      { kind: 'visible', armedTargetWallMs: 25_000 });
    const b = h.mountStandby('front');
    expect(h.pump.armedTarget).toBeNull(); // 新槽位没滚过 → 标记作废
    const step = h.pump.step(makeView(RANGES), 5_100, 20);
    expect(step).toEqual({ kind: 'visible', armedTargetWallMs: 25_000 });
    expect(b.currentTime).toBe(25);
    h.settle('front');
    expect(h.pump.step(makeView(RANGES), 10_100, 40).kind).toBe('skipped');
  });

  it('reset：用户拖进度条后预滚作废，下一拍按新位置重滚', () => {
    const h = harness(['front']);
    h.mountStandby('front');
    h.pump.step(makeView(RANGES), 5_000, 0);
    expect(h.pump.armedTarget).toBe(25_000);
    h.pump.reset();
    expect(h.pump.armedTarget).toBeNull();
    const step = h.pump.step(makeView(RANGES), 5_100, 1_000);
    expect(step).toEqual({ kind: 'visible', armedTargetWallMs: 25_000 });
  });

  it('forceActive：切回 a 槽（模式切换/收尾），不自动起播', () => {
    const h = harness(['front']);
    h.mountStandby('front');
    h.pump.step(makeView(RANGES), 5_000, 0);
    h.settle('front');
    h.pump.step(makeView(RANGES), 10_000, 100); // 换到 b
    expect(h.pump.activeSlot('front')).toBe('b');
    h.log.length = 0;
    h.pump.forceActive('front', 'a');
    expect(h.pump.activeSlot('front')).toBe('a');
    expect(h.log).toEqual(['pause:front:b']); // 只暂停，不起播（由组件贴好位置再播）
    expect(h.pump.activeMedia('front')).toBe(h.media.front!.a);
  });

  it('otherSlot / 常量：对偶与默认等待上限', () => {
    expect(otherSlot('a')).toBe('b');
    expect(otherSlot('b')).toBe('a');
    expect(SKIP_HOLD_MAX_MS).toBe(4_000);
  });

  it('后面没有切点：armedTarget 清空，不空转预滚', () => {
    const h = harness(['front']);
    h.mountStandby('front');
    expect(h.pump.step(makeView([]), 5_000, 0)).toEqual(
      { kind: 'visible', armedTargetWallMs: null });
    expect(h.log.some((l) => l.startsWith('seek:'))).toBe(false);
  });
});
