/**
 * 录制包收尾状态（manifest.status）的前端纯函数：回看页占位文案 + 自动刷新判据。
 *
 * 背景（run-212953592991 反馈）：任务结束后厂商停 bag/视频编码要数分钟，这段
 * 窗口内 manifest 旧状态恒为 recording、无视频，回看页却写死「录制视频未生成
 * （无帧样本）」——用户无从分辨「还没编码完」与「永远不会有了」。录制域由此
 * 引入中间态 finalizing（recordings.py：freeze/finish 翻牌、启动清扫滞留态
 * →error），占位文案按状态机诚实分档，本组件在收尾态期间轮询自动刷新。
 *
 * 状态机：recording（任务中）
 *        → finalizing（任务终局已定，收尾/编码进行中，分钟级）
 *        → ready / error（终态；error 一般带 errors 明细：编码失败/进程重启中断）。
 */

import type { ReplayCameraId } from './replayTimeline';

/** manifest.status 的两个「未收口」值；其余（含 404/无包）都不算「会自己变好」。 */
export const RECORDING_PACKAGE_PENDING_STATUSES = ['recording', 'finalizing'] as const;

/** 看包是否仍在收尾（录制中/编码中）——回看页据此启动轮询自动刷新。 */
export function recordingPackagePending(status: string | null | undefined): boolean {
  return (RECORDING_PACKAGE_PENDING_STATUSES as readonly string[]).includes(status ?? '');
}

/** 占位文案只需 manifest 的三个键——结构化类型，不绑死 api.ts 的完整 wire。 */
export interface ManifestStatusView {
  status?: string | null;
  record_video?: boolean | null;
  errors?: string[] | null;
}

/** 回看页单路无视频的占位文案：判死 > 有视频 > 无包 > 未勾录制 > 收尾中 > 失败 > 未生成。 */
export function videoPlaceholderText(args: {
  cam: ReplayCameraId;
  /** 该路 mp4 已判死（404/解码失败/play 被拒）。 */
  camDead: boolean;
  /** 时间线 videos 里有该路（正常出片，占位应为空串）。 */
  hasVideo: boolean;
  /** manifest 404：任务早于回放包版本。 */
  manifestMissing: boolean;
  manifest: ManifestStatusView | null;
  /** 收尾窗口里已先落地的路数（manifest.videos_partial）：>0 表示其余视图可播。 */
  partialReady?: number;
}): string {
  // 该路判死（mp4 404/解码失败/play 被拒）→ 显式占位提示，主路同时已降级虚拟时钟。
  if (args.camDead) {
    return args.cam === 'front'
      ? '主视图视频加载失败（文件缺失或无法解码）——已降级虚拟时钟，时间轴照常回放'
      : '该路视频加载失败（文件缺失或无法解码），其余视图照常';
  }
  if (args.hasVideo) return '';
  if (args.manifestMissing) return '该任务没有录制包（早于回放包版本），时间轴为日志级回放';
  const mf = args.manifest;
  if (mf?.record_video === false) return '该任务未勾选「录制视频」';
  // 收尾中间态：旧文案「录制视频未生成（无帧样本）」在这个窗口里是谎言——
  // 视频正在编码，明示等待 + 本页自动刷新（回放持有人守在页面上就能等到）。
  if (mf?.status === 'recording') {
    return '任务仍在进行——视频在任务结束收割后开始编码，就绪后本页自动刷新';
  }
  if (mf?.status === 'finalizing') {
    // 2026-09-12 回看提速：编码三路并行 + 每路分段，front 常在开编几秒内就落地
    //（manifest.videos_partial），整包收尾（native 索引/标准 bag/zip）还要一会儿。
    // 已经有路可播时文案就不再笼统说「正在编码打包」，如实说明该路状态。
    if ((args.partialReady ?? 0) > 0) {
      return '该路视频仍在编码（其余视图已可播）——就绪后本页自动刷新';
    }
    return '任务已结束，录制视频正在编码打包（通常不到 1 分钟）——就绪后本页自动刷新';
  }
  const errors = mf?.errors ?? [];
  if (errors.length) return `视频编码失败：${errors.join('；')}`;
  // error 无明细（理论上 sweep/rollback 都会留明细，这里兜底不留悬案）。
  if (mf?.status === 'error') return '录制打包失败（manifest 未留错误明细）';
  return mf ? '录制视频未生成（无帧样本）' : '无录制视频';
}

// ── 录制健康档（2026-09）：manifest.recording_health 的读法与告警判据 ──────────

/** 「明显偏低」的判据比例（默认 0.8 = 掉了两成）。 */
export const RECORDING_HEALTH_RATIO = 0.8;
/** 相机源是 30fps 档；超过这个上限通常是旧包把进程累计 pushed
 * 误除以单次 run 时长，不能拿来判定采样丢帧。 */
export const RECORDING_SOURCE_HZ_MAX = 240;

/** 健康档的最小读取面（结构化类型，不绑死 api.ts 的完整 wire）。 */
export interface RecordingHealthView {
  sample_hz?: number | null;
  sample_count?: number | null;
  buffered_s?: number | null;
  attempt_count?: number | null;
  capture_count?: number | null;
  duplicate_skipped?: number | null;
  write_dropped?: number | null;
  write_errors?: number | null;
  last_error?: string | null;
  cadence?: { effective_hz?: number | null } | null;
  camera_hub?: {
    available?: boolean;
    reason?: string;
    streams?: Record<string, { pushed?: number }>;
    waits?: number;
    config?: Record<string, number>;
  } | null;
}

/** 实测录制帧率：cadence.effective_hz 优先；缺档时用 样本数/缓冲时长 现算
 *  （与后端 recordings._recording_health 的兜底同一口径）。取不到 → null。 */
export function recordingEffectiveHz(health: RecordingHealthView | null | undefined): number | null {
  if (!health) return null;
  const declared = health.cadence?.effective_hz;
  if (typeof declared === 'number' && Number.isFinite(declared) && declared > 0) return declared;
  const samples = health.sample_count;
  const buffered = health.buffered_s;
  if (typeof samples === 'number' && typeof buffered === 'number' && buffered > 0) {
    return samples / buffered;
  }
  return null;
}

/** 相机线某路的真实入流帧率（pushed ÷ 缓冲时长）。
 *
 *  **这是「源慢还是采样慢」的唯一判据**：`sample_hz` 是采样轮询标称（部署 60），
 *  而实际入库样本数受「主相机帧沿去重」限制 ≈ 相机帧率（~30）——拿实测帧率去
 *  比标称采样率会永远「偏低」，那是正常形态。要比的是**源侧入流**。 */
export function cameraInboundHz(
  health: RecordingHealthView | null | undefined,
  stream: string,
): number | null {
  const pushed = health?.camera_hub?.streams?.[stream]?.pushed;
  const buffered = health?.buffered_s;
  if (typeof pushed !== 'number' || typeof buffered !== 'number' || buffered <= 0) return null;
  const hz = pushed / buffered;
  return Number.isFinite(hz) && hz > 0 && hz <= RECORDING_SOURCE_HZ_MAX ? hz : null;
}

/** 健康档 → 异常提示行（**空串 = 无异常/无健康档**，不占版面）。
 *
 *  只看健康档自己报的数字，不发明判据：
 *  - 写队列真丢过样本 / 落盘真失败过 → 直接报数（最严重）；
 *  - 实测入库帧率明显低于**前视源入流** → 采样跟不上源（丢帧）；
 *  - 某一路源入流明显低于前视 → **源侧偏慢**（现场「左右臂根本没有 30FPS」
 *    的可对账形态：左右腕源本身慢，或该路帧被复用）；
 *  - 相机 hub 不可用（SDK 兜底）→ 帧身份缺失、对齐只能退最近邻。 */
export function recordingHealthHint(health: RecordingHealthView | null | undefined): string {
  if (!health) return '';
  const reasons: string[] = [];
  const dropped = health.write_dropped ?? 0;
  if (dropped > 0) reasons.push(`写队列丢帧 ${dropped} 个样本（该 run 帧数不完整）`);
  const writeErrors = health.write_errors ?? 0;
  if (writeErrors > 0) reasons.push(`落盘失败 ${writeErrors} 次`);
  const frontHz = cameraInboundHz(health, 'camera_front');
  const effective = recordingEffectiveHz(health);
  if (frontHz != null && effective != null && effective < frontHz * RECORDING_HEALTH_RATIO) {
    reasons.push(`采样跟不上源：入库 ${effective.toFixed(1)}fps / 前视源 ${frontHz.toFixed(1)}fps`);
  }
  const hub = health.camera_hub;
  if (hub && hub.available === false) {
    reasons.push('相机 hub 不可用（SDK 兜底：帧身份缺失、对齐退最近邻）');
  } else if (hub?.streams && frontHz != null) {
    const slow = (['camera_left', 'camera_right'] as const)
      .map((name) => [name, cameraInboundHz(health, name)] as const)
      .filter((pair): pair is readonly ['camera_left' | 'camera_right', number] => pair[1] != null)
      .filter(([, hz]) => hz < frontHz * RECORDING_HEALTH_RATIO);
    if (slow.length) {
      reasons.push(`源侧偏慢：${slow.map(([name, hz]) => `${name === 'camera_left' ? '左臂' : '右臂'} ${hz.toFixed(1)}fps`).join('、')}（前视 ${frontHz.toFixed(1)}fps）`);
    }
  }
  if (!reasons.length) return '';
  return `录制健康：${reasons.join(' · ')}`;
}

/** 健康档 → 详情面板的字段行（健康时也给出数字，便于「看着不对」时对账）。 */
export function recordingHealthRows(
  health: RecordingHealthView | null | undefined,
): Array<{ label: string; value: string }> {
  if (!health) return [];
  const rows: Array<{ label: string; value: string }> = [];
  const effective = recordingEffectiveHz(health);
  if (effective != null) rows.push({ label: '实测录制帧率', value: `${effective.toFixed(2)} fps` });
  if (typeof health.sample_hz === 'number' && health.sample_hz > 0) {
    rows.push({ label: '标称采样率', value: `${health.sample_hz.toFixed(0)} Hz（轮询；入库受主相机帧沿去重限制）` });
  }
  if (typeof health.sample_count === 'number') {
    rows.push({ label: '入库样本数', value: String(health.sample_count) });
  }
  const frontHz = cameraInboundHz(health, 'camera_front');
  if (frontHz != null) {
    const left = cameraInboundHz(health, 'camera_left');
    const right = cameraInboundHz(health, 'camera_right');
    const parts = [`前视 ${frontHz.toFixed(1)}`];
    if (left != null) parts.push(`左臂 ${left.toFixed(1)}`);
    if (right != null) parts.push(`右臂 ${right.toFixed(1)}`);
    rows.push({ label: '相机源入流', value: `${parts.join(' / ')} fps` });
  }
  if (typeof health.duplicate_skipped === 'number') {
    rows.push({ label: '同帧跳过', value: `${health.duplicate_skipped} 拍（主相机未出新帧，正常态占多数）` });
  }
  if (typeof health.write_dropped === 'number') {
    rows.push({ label: '写队列丢帧', value: String(health.write_dropped) });
  }
  if (typeof health.camera_hub?.waits === 'number') {
    rows.push({ label: '同步等待', value: `${health.camera_hub.waits} 次（三视角凑不齐同步三元组）` });
  }
  const config = health.camera_hub?.config;
  if (config && typeof config.sync_tolerance_ms === 'number') {
    rows.push({ label: '三视角容差', value: `${config.sync_tolerance_ms} ms` });
  }
  if (health.camera_hub && health.camera_hub.available === false && health.camera_hub.reason) {
    rows.push({ label: '相机 hub', value: `不可用：${health.camera_hub.reason}` });
  }
  if (health.last_error) rows.push({ label: '最近错误', value: health.last_error });
  return rows;
}
