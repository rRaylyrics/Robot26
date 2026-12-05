/**
 * 连贯动作「直接跳过」的预缓冲播放引擎（2026-09-12 二版）。
 *
 * 背景：回看视频是「按需 Range 取流」的普通 mp4（平台只支持单区间 206，见
 * platform/tests/test_http_range.py）。第一版把隐藏段按倍速播过去（快进），操作员
 * 反馈不要快进、要「直接剪掉接着演」；而硬切若直接对同一个 <video> 赋值
 * currentTime，浏览器得为新位置重发 Range 请求——网络一慢就黑屏/冻住（远程回看
 * 尤其明显）。这正是「因为跳过而卡住」的来源，所以跳过必须配预缓冲。
 *
 * 做法：每路相机**两个槽位**（A/B 乒乓）。在播槽位演当前可见段时，另一槽位提前
 * 滚到下一个切点之后（currentTime = 剪切后时间戳），等它的 seeked/canplay 把
 * 数据备好；切点一到整拍换槽——换槽只是切两个 <video> 的可见性，零等待。切点到了
 * 预滚还没就绪：暂停等它（宁可停一拍，画面留在剪切前的最后一帧，也不原地 seek），
 * 超过 holdMaxMs 才退回原地 seek 兜底（网络确实跟不上时至少还能往下走）。
 *
 * 本文件只做「状态机 + 决策」，不碰 DOM：媒体元素以 SkipMedia 接口注入，单测用假
 * 元素驱动；真正的 seek/play/pause（含 play() 的 promise 吞异常）由调用方回调实现。
 */

/** 引擎需要的最小媒体面（HTMLVideoElement 结构兼容；单测用假对象）。 */
export interface SkipMedia {
  currentTime: number;
  /** 0..4；≥2 = 目标帧数据在手（HAVE_CURRENT_DATA）。 */
  readyState: number;
  paused: boolean;
  play(): unknown;
  pause(): void;
}

/** 槽位名：a = 常驻槽，b = 预滚槽（只在连贯模式下挂载）。 */
export type SkipSlot = 'a' | 'b';

export function otherSlot(slot: SkipSlot): SkipSlot {
  return slot === 'a' ? 'b' : 'a';
}

/** 隐藏区间（与 replayTimeline.HiddenRange 同形，避免循环依赖）。 */
export interface SkipRange {
  start_ms: number;
  end_ms: number;
}

/** 引擎每拍需要的只读视图（由组件用 TimelineMask + 视频锚点拼出来）。 */
export interface SkipMediaView {
  /** 墙钟毫秒落在哪个隐藏段（不在段内 = null）。 */
  rangeAt(wallMs: number): SkipRange | null;
  /** 墙钟毫秒之后（严格晚于）最近的一段隐藏区间（没有 = null）。 */
  nextRangeAfter(wallMs: number): SkipRange | null;
  /** 墙钟毫秒 → 该路视频的秒（锚点换算；三路共用同一 mp4 时间轴）。 */
  toSec(wallMs: number): number;
}

export type SkipStep =
  /** 在可见内容里正常播；armedTargetWallMs = 已预滚的切点（null = 后面没有剪切）。 */
  | { kind: 'visible'; armedTargetWallMs: number | null }
  /** 预滚就绪，已换槽跳过一段。 */
  | { kind: 'skipped'; skippedMs: number; targetWallMs: number }
  /** 切点在眼前但预滚没就绪：已暂停等待（waitedMs = 已等多久）。 */
  | { kind: 'holding'; targetWallMs: number; waitedMs: number }
  /** 等超时：退回原地 seek 兜底（调用方媒体已被 seek 到剪切后）。 */
  | { kind: 'fallback'; targetWallMs: number; waitedMs: number; skippedMs: number };

export interface SkipPumpIo {
  /** 写 media.currentTime（组件里包 try/catch：元数据未就绪时赋值会抛）。 */
  seek(media: SkipMedia, sec: number): void;
  /** 起播（组件里吞 play() 的 rejection）。 */
  play(media: SkipMedia): void;
  pause(media: SkipMedia): void;
  /** 换槽通知（组件据此更新 <video> 的可见性 class）。 */
  onSwap?(cam: string, slot: SkipSlot): void;
}

export interface SkipPumpOptions {
  /** 预滚没就绪时最多停多久（毫秒）；超时退回原地 seek。 */
  holdMaxMs?: number;
}

/** 预滚就绪的默认等待上限：超过即认为「这网确实跟不上」，改走兜底。 */
export const SKIP_HOLD_MAX_MS = 4000;
/** 判定「槽位已经在目标位置」的容差（秒）——小于半帧，避免无谓 seek。 */
export const SKIP_READY_SLACK_S = 0.25;

interface SlotState {
  media: SkipMedia | null;
  /** 预滚目标（视频秒）；null = 槽位空闲（在播或未用）。 */
  targetSec: number | null;
  /** idle = 空闲；seeking = 已下 seek 等数据；ready = 数据到位可无缝起播；
   *  failed = 元素出错（解码/网络），不再等它，换槽后补一次原地 seek。 */
  phase: 'idle' | 'seeking' | 'ready' | 'failed';
}

interface CamState {
  a: SlotState;
  b: SlotState;
  active: SkipSlot;
}

function blankSlot(): SlotState {
  return { media: null, targetSec: null, phase: 'idle' };
}

export class SkipPump {
  private readonly cams = new Map<string, CamState>();
  /** 已预滚的切点（墙钟毫秒）：与 range.end_ms 相同 = 这一刀已备好。 */
  private armedTargetWallMs: number | null = null;
  private holding: { targetWallMs: number; sinceMs: number } | null = null;
  private readonly holdMaxMs: number;

  constructor(private readonly io: SkipPumpIo, opts: SkipPumpOptions = {}) {
    this.holdMaxMs = opts.holdMaxMs ?? SKIP_HOLD_MAX_MS;
  }

  private slots(cam: string): CamState {
    let state = this.cams.get(cam);
    if (!state) {
      state = { a: blankSlot(), b: blankSlot(), active: 'a' };
      this.cams.set(cam, state);
    }
    return state;
  }

  /** 注册/注销某路某槽的媒体元素（组件 ref 回调，卸载时传 null）。 */
  setMedia(cam: string, slot: SkipSlot, media: SkipMedia | null): void {
    const state = this.slots(cam);
    const prev = state[slot];
    if (prev.media === media) return;
    prev.media = media;
    prev.targetSec = null;
    prev.phase = 'idle';
    // 新挂上的槽位一个字节都没滚过：作废「已预滚到当前切点」的标记，下一拍重滚
    // （否则抢在挂载前完成的 armAll 会让新元素永远停在 0 秒，切点只能走兜底）。
    if (media && slot !== state.active) this.armedTargetWallMs = null;
  }

  /** 槽位元数据就绪（loadedmetadata）：此前下的 seek 可能被丢弃，作废重来。 */
  noteLoaded(cam: string, slot: SkipSlot): void {
    const state = this.cams.get(cam);
    if (!state || state.active === slot) return;
    const st = state[slot];
    st.phase = 'idle';
    st.targetSec = null;
    this.armedTargetWallMs = null;
  }

  /** 当前在播槽位（组件画可见性用）。 */
  activeSlot(cam: string): SkipSlot {
    return this.slots(cam).active;
  }

  /** 当前在播媒体（组件取主钟/做 drift 校正用）。 */
  activeMedia(cam: string): SkipMedia | null {
    const state = this.slots(cam);
    return state[state.active].media;
  }

  /** 已预滚的切点（测试与调试用）。 */
  get armedTarget(): number | null {
    return this.armedTargetWallMs;
  }

  /** 正在等预缓冲（组件据此显示「预缓冲…」徽标）。 */
  get isHolding(): boolean {
    return this.holding != null;
  }

  /** 元素 seeked/canplay：预滚数据到位。 */
  noteReady(cam: string, slot: SkipSlot): void {
    const state = this.cams.get(cam);
    if (!state) return;
    this.promote(state[slot]);
  }

  /** 预滚槽出错（解码/网络）：不再等它，换槽时补原地 seek。 */
  noteError(cam: string, slot: SkipSlot): void {
    const state = this.cams.get(cam);
    if (!state) return;
    const target = state[slot];
    if (state.active === slot) return; // 在播槽位出错 = 该路整体死亡，由组件处理
    target.phase = 'failed';
    target.targetSec = null;
  }

  /** 强制把某路切到指定槽位（模式切换/收尾），不做位置对账、不自动起播。 */
  forceActive(cam: string, slot: SkipSlot): void {
    const state = this.slots(cam);
    if (state.active === slot) return;
    const prev = state[state.active];
    state.active = slot;
    if (prev.media) this.io.pause(prev.media);
    prev.phase = 'idle';
    prev.targetSec = null;
    this.io.onSwap?.(cam, slot);
  }

  /** 用户 seek / 切换模式：清空预滚与等待态（在播槽位不动，位置由调用方贴）。 */
  reset(): void {
    this.holding = null;
    this.armedTargetWallMs = null;
    for (const state of this.cams.values()) {
      for (const slot of ['a', 'b'] as const) {
        const st = state[slot];
        st.phase = 'idle';
        st.targetSec = null;
      }
    }
  }

  /** 每拍推进（可见段播着时调用；暂停时不要调用）。 */
  step(view: SkipMediaView, wallMs: number, nowMs: number): SkipStep {
    const hit = view.rangeAt(wallMs);
    if (hit) {
      if (this.armedTargetWallMs !== hit.end_ms) {
        // 没预滚到这一刀（用户刚拖到切点前 / 上一拍漏了）：现在补滚，然后等。
        this.armAll(view, hit.end_ms);
      }
      if (!this.holding) {
        this.holding = { targetWallMs: hit.end_ms, sinceMs: nowMs };
        this.pauseAll();
      }
      const waitedMs = nowMs - this.holding.sinceMs;
      if (this.everythingReady()) {
        this.holding = null;
        this.swapAll(view, hit.end_ms);
        return { kind: 'skipped', skippedMs: hit.end_ms - hit.start_ms, targetWallMs: hit.end_ms };
      }
      if (waitedMs >= this.holdMaxMs) {
        this.holding = null;
        this.hardSeekAll(view, hit.end_ms);
        return {
          kind: 'fallback',
          targetWallMs: hit.end_ms,
          waitedMs,
          skippedMs: hit.end_ms - hit.start_ms,
        };
      }
      return { kind: 'holding', targetWallMs: hit.end_ms, waitedMs };
    }
    if (this.holding) {
      // 主钟已经回到可见段（换槽后/用户拖回来）：恢复播放。
      this.holding = null;
      this.resumeAll();
    }
    const next = view.nextRangeAfter(wallMs);
    if (next) {
      if (this.armedTargetWallMs !== next.end_ms) this.armAll(view, next.end_ms);
      return { kind: 'visible', armedTargetWallMs: next.end_ms };
    }
    this.armedTargetWallMs = null;
    return { kind: 'visible', armedTargetWallMs: null };
  }

  // ── 内部：预滚 / 就绪判定 / 换槽 / 兜底 ─────────────────────────────────────

  /** 把每路**非在播**槽位预滚到 targetWallMs 对应的位置（幂等：同目标不重下 seek）。 */
  private armAll(view: SkipMediaView, targetWallMs: number): void {
    const sec = view.toSec(targetWallMs);
    for (const state of this.cams.values()) {
      const st = state[otherSlot(state.active)];
      if (!st.media) continue;
      if (st.phase === 'failed') continue;
      st.targetSec = sec;
      if (st.media.readyState >= 3 && Math.abs(st.media.currentTime - sec) <= SKIP_READY_SLACK_S) {
        st.phase = 'ready';
        continue;
      }
      st.phase = 'seeking';
      this.io.pause(st.media);
      this.io.seek(st.media, sec);
    }
    this.armedTargetWallMs = targetWallMs;
  }

  /** 每路都备好了才算 ready（没有预滚槽/预滚失败的相机不阻塞其它相机）。 */
  private everythingReady(): boolean {
    for (const state of this.cams.values()) {
      const st = state[otherSlot(state.active)];
      this.promote(st);
      if (!st.media || st.phase === 'failed') continue;
      if (st.phase !== 'ready') return false;
    }
    return true;
  }

  /** 轮询兜底：seeked/canplay 没来（旧内核/竞态）时，按位置+readyState 直接判定。 */
  private promote(st: SlotState): void {
    if (st.phase !== 'seeking' || st.targetSec == null || !st.media) return;
    if (st.media.readyState < 2) return;
    if (Math.abs(st.media.currentTime - st.targetSec) > SKIP_READY_SLACK_S) return;
    st.phase = 'ready';
  }

  /** 整拍换槽：新在播槽位起播、旧槽位暂停待用；没有预滚槽的路走原地 seek。 */
  private swapAll(view: SkipMediaView, targetWallMs: number): void {
    const sec = view.toSec(targetWallMs);
    for (const [cam, state] of this.cams) {
      const from = state.active;
      const to = otherSlot(from);
      const standby = state[to];
      const playing = state[from];
      if (!standby.media) {
        // 该路没有预滚槽（B 未挂载 / 预滚失败清空）：原地 seek 兜底。
        if (playing.media) this.io.seek(playing.media, sec);
        continue;
      }
      standby.phase = 'idle';
      standby.targetSec = null;
      state.active = to;
      this.io.play(standby.media);
      if (Math.abs(standby.media.currentTime - sec) > SKIP_READY_SLACK_S) {
        this.io.seek(standby.media, sec);
      }
      if (playing.media) this.io.pause(playing.media);
      playing.phase = 'idle';
      playing.targetSec = null;
      this.io.onSwap?.(cam, to);
    }
    this.armedTargetWallMs = null;
  }

  /** 兜底：等超时 —— 三路在播槽位各自原地 seek 到剪切后（会卡一下，但位置对）。
   *  这是唯一的例外路径：正常跳过绝不原地 seek（那正是「跳过就卡」的来源）。 */
  private hardSeekAll(view: SkipMediaView, targetWallMs: number): void {
    const sec = view.toSec(targetWallMs);
    for (const state of this.cams.values()) {
      for (const slot of ['a', 'b'] as const) {
        state[slot].phase = 'idle';
        state[slot].targetSec = null;
      }
      const st = state[state.active];
      if (!st.media) continue;
      this.io.seek(st.media, sec);
      this.io.play(st.media);
    }
    this.armedTargetWallMs = null;
  }

  private pauseAll(): void {
    for (const state of this.cams.values()) {
      const st = state[state.active];
      if (st.media) this.io.pause(st.media);
    }
  }

  private resumeAll(): void {
    for (const state of this.cams.values()) {
      const st = state[state.active];
      if (st.media) this.io.play(st.media);
    }
  }
}
