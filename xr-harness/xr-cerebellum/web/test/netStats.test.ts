// @vitest-environment happy-dom
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  addTraffic, formatBps, formatBytes, payloadBytes, recordHttpUpload,
  resetNetStats, useNetStats, videoTrafficMeter,
} from '../src/netStats';

describe('traffic formatting', () => {
  it('keeps rates stable across unit boundaries', () => {
    expect(formatBps(0)).toBe('0.0 B/s');
    expect(formatBps(85)).toBe('85.0 B/s');
    expect(formatBps(2048)).toBe('2.0 KB/s');
    expect(formatBps(1.5 * 1024 * 1024)).toBe('1.5 MB/s');
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(3 * 1024 * 1024)).toBe('3.0 MB');
  });

  it('counts UTF-8 and binary bodies', () => {
    expect(payloadBytes('A中🙂ñ')).toBe(10);
    expect(payloadBytes(new Uint8Array(45))).toBe(45);
    expect(payloadBytes(new Blob(['ABC']))).toBe(3);
  });
});

describe('visit traffic', () => {
  let observe: (entries: PerformanceEntry[]) => void;
  beforeAll(() => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'performance'] });
    vi.stubGlobal('PerformanceObserver', class {
      constructor(callback: (list: { getEntries: () => PerformanceEntry[] }) => void) {
        observe = entries => callback({ getEntries: () => entries });
      }
      observe() {}
    });
    useNetStats();
  });
  afterAll(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });
  beforeEach(resetNetStats);

  function timing(path: string, transferSize: number, initiatorType = 'fetch'): PerformanceEntry {
    const responseEnd = performance.now();
    return { name: new URL(path, window.location.href).toString(),
      responseEnd, duration: 12, startTime: responseEnd - 12,
      initiatorType, transferSize, encodedBodySize: 70_000,
    } as unknown as PerformanceEntry;
  }

  it('joins same-origin HTTP, control, video and harness without charging cached or already metered bodies', () => {
    const { net } = useNetStats();
    vi.advanceTimersByTime(500);
    observe([
      timing('/cerebellum/state', 600),
      timing('/assets/app.js', 0, 'script'),
      timing('/cerebellum/cache/stream', 9000, 'other'),
      timing('/media/mjpeg/camera_front', 90_000),
      timing('/xxrh/', 3000, 'iframe'),
    ]);
    recordHttpUpload('/cerebellum/plan-draft', '你好');
    addTraffic('control', 60, 40);
    addTraffic('video', 600_000);
    addTraffic('harness', 300, 30);

    vi.advanceTimersByTime(500);
    expect(net.value.downTotal).toBe(603_960);
    expect(net.value.upTotal).toBe(76);
    expect(net.value.downBps).toBe(100_660);
    expect(net.value.rttP95Ms).toBe(12);
    expect(net.value.rttSamples).toBe(1);
    expect(net.value.rows.map(row => [row.kind, row.downTotal])).toEqual([
      ['http', 600], ['control', 60], ['video', 600_000], ['harness', 3300],
    ]);

    vi.advanceTimersByTime(7000);
    expect(net.value.downBps).toBe(0);
    expect(net.value.downTotal).toBe(603_960);
  });

  it('takes cumulative transport deltas once and reports selected-pair RTT across peers', () => {
    const { net } = useNetStats();
    const peer = videoTrafficMeter();
    const report = (down: number, up: number) => new Map([
      ['transport', { id: 't', type: 'transport', bytesReceived: down, bytesSent: up, selectedCandidatePairId: 'p' }],
      ['pair', { id: 'p', type: 'candidate-pair', bytesReceived: down, bytesSent: up, currentRoundTripTime: .03 }],
      ['video', { id: 's', type: 'inbound-rtp', kind: 'video', bytesReceived: down }],
    ]) as unknown as RTCStatsReport;
    peer.sample(report(6000, 60));
    peer.sample(report(9000, 85));
    vi.advanceTimersByTime(1000);
    expect(net.value.downTotal).toBe(9000);
    expect(net.value.upTotal).toBe(85);
    expect(net.value.videoRttMs).toBe(30);
    expect(net.value.videoLinks).toBe(1);

    peer.close();
    vi.advanceTimersByTime(1000);
    expect(net.value.videoLinks).toBe(0);
    expect(net.value.downTotal).toBe(9000);
  });
});
