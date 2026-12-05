/** recordingStatus.ts —— 录制包收尾状态的前端分档（run-212953592991：编码窗口内
 *  打开回看，旧占位「录制视频未生成（无帧样本）」是谎言，必须按 manifest 状态机
 *  诚实分档并给「会自动刷新」的预期）。 */
import { describe, expect, it } from 'vitest';
import {
  cameraInboundHz,
  recordingEffectiveHz,
  recordingHealthHint,
  recordingHealthRows,
  recordingPackagePending,
  videoPlaceholderText,
  type ManifestStatusView,
  type RecordingHealthView,
} from '../src/recordingStatus';

const base = {
  camDead: false,
  hasVideo: false,
  manifestMissing: false,
};

function text(cam: 'front' | 'left' | 'right', manifest: ManifestStatusView | null, extra: Partial<typeof base> = {}) {
  return videoPlaceholderText({ cam, ...base, ...extra, manifest });
}

describe('recordingPackagePending', () => {
  it('treats only recording/finalizing as unsettled', () => {
    expect(recordingPackagePending('recording')).toBe(true);
    expect(recordingPackagePending('finalizing')).toBe(true);
    for (const s of ['ready', 'error', '', null, undefined]) {
      expect(recordingPackagePending(s)).toBe(false);
    }
  });
});

describe('videoPlaceholderText', () => {
  it('keeps dead-cam messages first (front degrades the master clock)', () => {
    expect(text('front', { status: 'finalizing' }, { camDead: true })).toContain('主视图视频加载失败');
    expect(text('left', { status: 'finalizing' }, { camDead: true })).toContain('该路视频加载失败');
  });

  it('returns empty when the camera video exists', () => {
    expect(text('right', { status: 'ready' }, { hasVideo: true })).toBe('');
  });

  it('reports a missing package before touching the manifest', () => {
    expect(text('front', null, { manifestMissing: true })).toContain('没有录制包');
  });

  it('reports the unchecked recording flag', () => {
    expect(text('front', { status: 'ready', record_video: false })).toContain('未勾选');
  });

  it('says the task is still running during status=recording', () => {
    const msg = text('front', { status: 'recording', record_video: true });
    expect(msg).toContain('任务仍在进行');
    expect(msg).toContain('自动刷新');
  });

  it('says encoding is in progress during status=finalizing', () => {
    const msg = text('front', { status: 'finalizing', record_video: true });
    expect(msg).toContain('编码打包');
    expect(msg).toContain('自动刷新');
    // 旧文案在这个窗口里是谎言——绝不再出现。
    expect(msg).not.toContain('无帧样本');
  });

  it('surfaces encode errors with details on terminal failure', () => {
    const msg = text('front', { status: 'error', errors: ['platform restarted during package finalization (stale status: finalizing)'] });
    expect(msg.startsWith('视频编码失败：')).toBe(true);
    expect(msg).toContain('platform restarted');
  });

  it('has an honest fallback for error status without details', () => {
    expect(text('front', { status: 'error' })).toContain('录制打包失败');
  });

  it('keeps the legacy no-samples message only for settled manifests', () => {
    expect(text('front', { status: 'ready' })).toBe('录制视频未生成（无帧样本）');
    expect(text('front', null)).toBe('无录制视频');
  });
});

// ── 录制健康档（2026-09）：实测帧率 / 丢帧 / 源侧偏慢 的读法与告警判据 ──────────

describe('录制健康档（manifest.recording_health）', () => {
  /** 一份健康 run：前视源 30fps、左右腕 30fps、入库 30fps、无丢帧。 */
  function healthy() {
    return {
      sample_hz: 60,
      sample_count: 1500,
      buffered_s: 50,
      duplicate_skipped: 1500,
      write_dropped: 0,
      write_errors: 0,
      cadence: { effective_hz: 30 },
      camera_hub: {
        available: true,
        waits: 0,
        streams: {
          camera_front: { pushed: 1500 },
          camera_left: { pushed: 1500 },
          camera_right: { pushed: 1500 },
        },
        config: { sync_tolerance_ms: 20 },
      },
    };
  }

  it('健康 run：提示为空（不占版面），但详情行给出全部数字', () => {
    expect(recordingHealthHint(healthy())).toBe('');
    const rows = recordingHealthRows(healthy());
    expect(rows.map((r) => r.label)).toContain('实测录制帧率');
    expect(rows.map((r) => r.label)).toContain('相机源入流');
    expect(rows.find((r) => r.label === '实测录制帧率')!.value).toBe('30.00 fps');
    expect(rows.find((r) => r.label === '三视角容差')!.value).toBe('20 ms');
  });

  it('标称采样率（60）高于实测（30）不算异常——入库受主相机帧沿去重限制', () => {
    // 这是最容易写错的判据：拿实测去比标称会永远「偏低」，那是正常形态。
    const health = healthy();
    expect(recordingHealthHint(health)).toBe('');
    expect(recordingHealthHint({ ...health, sample_hz: 60 })).toBe('');
  });

  it('写队列真丢过样本：最严重，直接报数', () => {
    const hint = recordingHealthHint({ ...healthy(), write_dropped: 12 });
    expect(hint).toContain('写队列丢帧 12');
    expect(hint).toContain('帧数不完整');
  });

  it('落盘失败次数：如实报数', () => {
    expect(recordingHealthHint({ ...healthy(), write_errors: 3 })).toContain('落盘失败 3 次');
  });

  it('采样跟不上源：入库帧率明显低于前视源入流', () => {
    const hint = recordingHealthHint({ ...healthy(), cadence: { effective_hz: 12 } });
    expect(hint).toContain('采样跟不上源');
    expect(hint).toContain('12.0fps');
    expect(hint).toContain('30.0fps');
  });

  it('源侧偏慢：左右腕入流明显低于前视（现场「左右臂根本没有 30FPS」的形态）', () => {
    const health = healthy();
    health.camera_hub.streams.camera_left = { pushed: 750 };
    health.camera_hub.streams.camera_right = { pushed: 1500 };
    const hint = recordingHealthHint(health);
    expect(hint).toContain('源侧偏慢');
    expect(hint).toContain('左臂 15.0fps');
    expect(hint).not.toContain('右臂');
  });

  it('相机 hub 不可用（SDK 兜底）：如实说帧身份缺失、对齐退最近邻', () => {
    const hint = recordingHealthHint({
      ...healthy(),
      camera_hub: { available: false, reason: 'timed out waiting for a snapshot' },
    });
    expect(hint).toContain('相机 hub 不可用');
    expect(hint).toContain('帧身份缺失');
    const rows = recordingHealthRows({
      ...healthy(),
      camera_hub: { available: false, reason: 'timed out' },
    });
    expect(rows.find((r) => r.label === '相机 hub')!.value).toContain('timed out');
  });

  it('缺档（旧 motion 服务/异常收尾）：空提示、空详情，不发明数字', () => {
    expect(recordingHealthHint(null)).toBe('');
    expect(recordingHealthHint(undefined)).toBe('');
    expect(recordingHealthRows(null)).toEqual([]);
  });

  it('cadence 缺档时用 样本数/缓冲时长 现算实测帧率（与后端兜底同口径）', () => {
    const health: RecordingHealthView = healthy();
    health.cadence = {};
    expect(recordingEffectiveHz(health)).toBeCloseTo(30, 6);
    expect(cameraInboundHz(health, 'camera_front')).toBeCloseTo(30, 6);
    // 缓冲时长为 0（刚开窗）→ 不发明帧率。
    expect(recordingEffectiveHz({ ...health, buffered_s: 0 })).toBeNull();
    expect(cameraInboundHz({ ...health, buffered_s: 0 }, 'camera_front')).toBeNull();
  });
});
