/** Browser-visible transfer for one console tab. Each transport owns its bytes. */
import { readonly, ref } from 'vue';

const kinds = ['http', 'control', 'video', 'harness'] as const;
type TrafficKind = typeof kinds[number];
const RATE_SECONDS = 6;
const LATENCY_WINDOW_MS = 60_000;
const MAX_LATENCY_SAMPLES = 512;

interface Bytes { down: number; up: number }
interface TrafficRow {
  kind: TrafficKind;
  downBps: number;
  upBps: number;
  downTotal: number;
  upTotal: number;
}

export interface NetSnapshot {
  rttMs: number | null;
  rttAvgMs: number | null;
  rttP95Ms: number | null;
  rttSamples: number;
  videoRttMs: number | null;
  videoLinks: number;
  downBps: number;
  upBps: number;
  downTotal: number;
  upTotal: number;
  rows: readonly TrafficRow[];
  degraded: boolean;
}

export function emptyNetStats(): NetSnapshot {
  return {
    rttMs: null, rttAvgMs: null, rttP95Ms: null, rttSamples: 0, videoRttMs: null, videoLinks: 0,
    downBps: 0, upBps: 0, downTotal: 0, upTotal: 0, rows: [], degraded: false,
  };
}

function counters(): Record<TrafficKind, Bytes> {
  return {
    http: { down: 0, up: 0 }, control: { down: 0, up: 0 },
    video: { down: 0, up: 0 }, harness: { down: 0, up: 0 },
  };
}

const snapshot = ref(emptyNetStats());
let totals = counters();
// Fixed one-second buckets. Throughput divides by window duration even when
// several HTTP responses finish together or a single large frame arrives.
const buckets = Array.from({ length: RATE_SECONDS }, () => ({ second: -1, bytes: counters() }));
const latency: { time: number; ms: number }[] = [];
const video = new Map<symbol, { time: number; rttMs: number | null }>();
let started = false;
let degraded = false;

const nowMs = () => performance.now();
const bytes = (n: number | undefined) => typeof n === 'number' && Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;

export function addTraffic(kind: TrafficKind, down: number, up = 0, at = nowMs()): void {
  down = bytes(down);
  up = bytes(up);
  if (!down && !up) return;
  totals[kind].down += down;
  totals[kind].up += up;
  const second = Math.floor(at / 1000);
  const age = Math.floor(nowMs() / 1000) - second;
  if (age < 0 || age >= RATE_SECONDS || second < 0) return;
  const bucket = buckets[second % RATE_SECONDS]!;
  if (bucket.second !== second) {
    bucket.second = second;
    bucket.bytes = counters();
  }
  bucket.bytes[kind].down += down;
  bucket.bytes[kind].up += up;
}

/** Count UTF-8 without copying a large base64 camera event or upload body. */
export function payloadBytes(value: unknown): number {
  if (typeof value === 'string') {
    let result = value.length;
    for (const match of value.matchAll(/[^\x00-\x7f]/gu)) {
      result += match[0].length === 2 || match[0].charCodeAt(0) > 0x7ff ? 2 : 1;
    }
    return result;
  }
  if (typeof Blob !== 'undefined' && value instanceof Blob) return value.size;
  if (typeof ArrayBuffer !== 'undefined' && (value instanceof ArrayBuffer || ArrayBuffer.isView(value))) {
    return value.byteLength;
  }
  if (typeof URLSearchParams !== 'undefined' && value instanceof URLSearchParams) return payloadBytes(value.toString());
  if (typeof FormData !== 'undefined' && value instanceof FormData) {
    let size = 0;
    value.forEach((part, name) => { size += payloadBytes(name) + payloadBytes(part); });
    return size;
  }
  return 0;
}

function platformPath(input: string): string | null {
  if (typeof window === 'undefined') return null;
  try {
    const url = new URL(input, window.location.href);
    return url.origin === window.location.origin ? url.pathname : null;
  } catch {
    return null;
  }
}

const harnessPath = (path: string) => path === '/xxrh' || path.startsWith('/xxrh/');
const liveHttpPath = (path: string) => /\/(?:cache|obs)\/stream$/.test(path) || path.includes('/media/mjpeg/');

export function recordHttpUpload(url: string, body: unknown): void {
  const path = platformPath(url);
  if (path) addTraffic(harnessPath(path) ? 'harness' : 'http', 0, payloadBytes(body));
}

function ingest(entry: PerformanceEntry): void {
  const resource = entry as PerformanceResourceTiming;
  const path = platformPath(resource.name);
  if (!path || liveHttpPath(path)) return;
  const at = resource.responseEnd || entry.startTime + entry.duration;
  // Zero transfer with a populated encoded body usually means a browser cache
  // hit. Charging the body again would inflate both cold/warm comparisons.
  addTraffic(harnessPath(path) ? 'harness' : 'http', resource.transferSize, 0, at);
  if (harnessPath(path) || !['fetch', 'xmlhttprequest'].includes(resource.initiatorType)
      || /\.[a-z0-9]{1,6}$/i.test(path) || resource.transferSize <= 0) return;
  latency.push({ time: at, ms: Math.max(0, entry.duration) });
  if (latency.length > MAX_LATENCY_SAMPLES) latency.shift();
}

function recompute(): void {
  const now = nowMs();
  const second = Math.floor(now / 1000);
  const rows: TrafficRow[] = kinds.map(kind => {
    const rate = { down: 0, up: 0 };
    for (const bucket of buckets) {
      if (bucket.second < 0 || second - bucket.second >= RATE_SECONDS) continue;
      rate.down += bucket.bytes[kind].down;
      rate.up += bucket.bytes[kind].up;
    }
    return {
      kind, downBps: rate.down / RATE_SECONDS, upBps: rate.up / RATE_SECONDS,
      downTotal: totals[kind].down, upTotal: totals[kind].up,
    };
  });
  const recent = latency.filter(item => now - item.time < LATENCY_WINDOW_MS);
  const latencies = recent.map(item => item.ms).sort((a, b) => a - b);
  const links = [...video.values()].filter(item => now - item.time < RATE_SECONDS * 1000);
  const rtts = links.flatMap(link => link.rttMs == null ? [] : [link.rttMs]);
  snapshot.value = {
    rttMs: recent.at(-1)?.ms ?? null,
    rttAvgMs: latencies.length ? latencies.reduce((sum, n) => sum + n, 0) / latencies.length : null,
    rttP95Ms: latencies.length ? latencies[Math.ceil(latencies.length * .95) - 1]! : null,
    rttSamples: latencies.length, videoRttMs: rtts.length ? Math.max(...rtts) : null,
    videoLinks: links.length, degraded, rows,
    downBps: rows.reduce((sum, row) => sum + row.downBps, 0),
    upBps: rows.reduce((sum, row) => sum + row.upBps, 0),
    downTotal: rows.reduce((sum, row) => sum + row.downTotal, 0),
    upTotal: rows.reduce((sum, row) => sum + row.upTotal, 0),
  };
}

export function useNetStats() {
  if (!started && typeof window !== 'undefined') {
    started = true;
    try {
      for (const entry of performance.getEntriesByType('navigation')) ingest(entry);
      new PerformanceObserver(list => {
        for (const entry of list.getEntries()) ingest(entry);
      }).observe({ type: 'resource', buffered: true });
    } catch {
      degraded = true;
    }
    const timer = setInterval(recompute, 1000);
    if (typeof timer === 'object' && 'unref' in timer) timer.unref();
    recompute();
  }
  return { net: readonly(snapshot) };
}

type Report = RTCStats & {
  bytesReceived?: number;
  bytesSent?: number;
  headerBytesReceived?: number;
  currentRoundTripTime?: number;
  selectedCandidatePairId?: string;
  kind?: string;
  mediaType?: string;
  nominated?: boolean;
  state?: string;
};

/** Reuse the camera's existing getStats call. Count exactly one layer per peer. */
export function videoTrafficMeter() {
  const peer = Symbol();
  const previous = new Map<string, Bytes>();
  let level: 'transport' | 'candidate-pair' | 'inbound-rtp' | undefined;
  return {
    sample(report: RTCStatsReport) {
      const transports: Report[] = [], candidates: Report[] = [], streams: Report[] = [];
      report.forEach((entry: Report) => {
        if (entry.type === 'transport') transports.push(entry);
        if (entry.type === 'candidate-pair') candidates.push(entry);
        if (entry.type === 'inbound-rtp' && (entry.kind ?? entry.mediaType) === 'video') streams.push(entry);
      });
      const selected = new Set(transports.flatMap(value => value.selectedCandidatePairId ? [value.selectedCandidatePairId] : []));
      const pairs = candidates.filter(value => selected.size
        ? selected.has(value.id) : value.nominated && value.state === 'succeeded');
      const transportRows = transports.filter(value => value.bytesReceived !== undefined);
      const pairRows = pairs.filter(value => value.bytesReceived !== undefined);
      const streamRows = streams.filter(value => value.bytesReceived !== undefined);
      if (!level) {
        if (transportRows.some(value => bytes(value.bytesReceived) > 0)) level = 'transport';
        else if (pairRows.some(value => bytes(value.bytesReceived) > 0)) level = 'candidate-pair';
        else if (streamRows.some(value => bytes(value.bytesReceived) > 0)) level = 'inbound-rtp';
      }
      const rows = level === 'transport' ? transportRows : level === 'candidate-pair' ? pairRows : streamRows;
      let down = 0, up = 0;
      for (const row of rows) {
        const received = bytes(row.bytesReceived) + (level === 'inbound-rtp' ? bytes(row.headerBytesReceived) : 0);
        const sent = bytes(row.bytesSent);
        const old = previous.get(row.id);
        down += received >= (old?.down ?? 0) ? received - (old?.down ?? 0) : received;
        up += sent >= (old?.up ?? 0) ? sent - (old?.up ?? 0) : sent;
        previous.set(row.id, { down: received, up: sent });
      }
      const rtts = pairs.flatMap(({ currentRoundTripTime: seconds }) =>
        typeof seconds === 'number' && Number.isFinite(seconds) && seconds >= 0 ? [seconds * 1000] : []);
      if (streams.length && rows.length) video.set(peer, { time: nowMs(), rttMs: rtts.length ? Math.max(...rtts) : null });
      addTraffic('video', down, up);
    },
    close() { video.delete(peer); },
  };
}

export function formatBps(bps: number): string {
  const value = Math.max(0, bps);
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB/s`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB/s`;
  return `${value.toFixed(1)} B/s`;
}

export function formatBytes(count: number): string {
  const value = Math.max(0, count);
  if (value >= 1024 * 1024 * 1024) return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`;
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${Math.round(value)} B`;
}

export function resetNetStats(): void {
  totals = counters();
  for (const bucket of buckets) bucket.second = -1;
  latency.length = 0;
  video.clear();
  recompute();
}
