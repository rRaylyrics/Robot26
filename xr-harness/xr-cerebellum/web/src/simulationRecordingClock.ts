import type { ReplayTimeline } from './replayTimeline';

/** Last measured world counter at a transport replay position. No extrapolation
 *  and no claim that an independently received WHEP image exposes at that time. */
export function simulationCounterAtReceipt(
  clock: ReplayTimeline['recording_clock'], atMs: number,
): number | null {
  if (!clock || clock.status !== 'ready' || !Number.isFinite(atMs)) return null;
  const rows = clock.anchors;
  let lo = 0, hi = rows.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (rows[mid]![0] <= atMs) lo = mid + 1;
    else hi = mid;
  }
  return lo ? rows[lo - 1]![1] / 1000 : 0;
}
