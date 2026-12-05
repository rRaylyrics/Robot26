/** 流程状态（flowState）——相机头「系统状态」提示牌的唯一真值源。
 *
 *  从 /status 快照推导「当前所处流程状态」：接管相位（交接中 / 回放调整 /
 *  已接管 / 失败）、判定悬停、人工弹窗、暂停、启动中、人工遥操 run、模型执行
 *  与空闲。文案术语与 CurrentTaskCard 的接管按钮/提示保持同源口径。
 *
 *  纯函数 + 单测锁定：CameraWall 只渲染，所有优先级取舍（多状态同时为真时
 *  先报哪个）集中在本文件，改一处全局一致。
 */
import type { Snapshot } from './api';

export type FlowTone =
  | 'idle'      // 空闲（灰）
  | 'blue'      // 模型执行 / 观察 / 启动中
  | 'violet'    // 人工遥操 run（执行方案=人工）
  | 'amber'     // 等人工输入：判定悬停 / 弹窗 / 接管理由
  | 'orange'    // 接管过渡：交接中 / 回放调整
  | 'red'       // 已接管（人在直接驱动机械臂——最高注意级）
  | 'red-soft'  // 接管失败 / 启动失败（提示级）
  | 'slate';    // 已暂停

export interface FlowState {
  /** 稳定 key（测试与样式锚点；不变文案结构时保持兼容）。 */
  key: string;
  /** 主状态文案（chip 大字）。 */
  text: string;
  /** 次行细节（chip 小字；缺省 = 单行）。 */
  detail?: string;
  tone: FlowTone;
  /** 圆点脉冲：过渡中 / 高危状态为 true，稳定状态不闪。 */
  pulse?: boolean;
  /** 悬停解释（title 属性，写清此刻机械臂归谁驱动、怎么退出本状态）。 */
  title: string;
}

const IDLE: FlowState = {
  key: 'idle',
  text: '空闲',
  tone: 'idle',
  title: '无活动任务——运行任务后这里实时显示所处流程状态',
};

/** The legacy watcher-only mode also starts no model or teleoperation. */
export function isObservationOnly(snap: Snapshot | null | undefined): boolean {
  return snap?.active_execution_scheme === 'observe'
    || (snap?.active_execution_scheme == null && snap?.active_run_mode === 'watcher');
}

/** 回放调整次行：与 CurrentTaskCard 的 replayCursorText 同口径。 */
function replayDetail(snap: Snapshot): string | undefined {
  const tk = snap.takeover;
  if (!tk || tk.cursor_index == null || tk.cursor_total == null) return undefined;
  const current = Math.round(tk.cursor_index);
  const total = Math.max(0, tk.cursor_total - 1);
  const direction = tk.direction === 'backward' ? '回退'
    : tk.direction === 'forward' ? '前进' : '保持';
  const edge = tk.at_earliest ? '·已到起点' : tk.at_latest ? '·已到接管点' : '';
  return `轨迹 ${current}/${total}·${direction}${edge}`;
}

export function flowStateFromSnapshot(snap: Snapshot | null | undefined): FlowState {
  if (!snap || !snap.busy) return IDLE;
  const tk = snap.takeover ?? null;

  // 1. 判定悬停：机械臂原地保持，等人工确认——最优先（等输入状态）。
  if (snap.human_hold) {
    return {
      key: 'human_hold',
      text: '判定悬停',
      detail: '等人工确认',
      tone: 'amber',
      pulse: true,
      title: '人工判 error 的临时悬停：机械臂已原地保持，等网页/手柄确认或取消',
    };
  }

  // 2. 接管相位（仅模型 run 存在；awaiting_reason 是 requested/replay 的子态）。
  if (tk) {
    if (tk.awaiting_reason === true && (tk.phase === 'requested' || tk.phase === 'replay')) {
      return {
        key: 'takeover_reason',
        text: '等接管理由',
        detail: '弹窗提交后交权',
        tone: 'amber',
        pulse: true,
        title: '机械臂已原地悬停，弹窗里提交非空理由才正式交权；取消立即回模型驱动',
      };
    }
    if (tk.phase === 'active') {
      return {
        key: 'takeover_active',
        text: '已接管',
        detail: '人工遥操中',
        tone: 'red',
        pulse: true,
        title: '人工遥操正在直接驱动机械臂（观测/判定继续）；取消接管无缝回模型',
      };
    }
    if (tk.phase === 'requested') {
      return {
        key: 'takeover_requested',
        text: '接管交接中',
        detail: '模型悬停交权',
        tone: 'orange',
        pulse: true,
        title: '主臂映射到从臂当前位置，模型与判定暂停；到位后立即交权',
      };
    }
    if (tk.phase === 'replay') {
      return {
        key: 'takeover_replay',
        text: '回放调整中',
        detail: replayDetail(snap) ?? '搓动手柄选位置',
        tone: 'orange',
        pulse: true,
        title: '沿已执行轨迹回放调整接管位置；确认位置后点接管按钮正式进入人工遥操',
      };
    }
    if (tk.phase === 'failed') {
      return {
        key: 'takeover_failed',
        text: '接管失败',
        detail: '模型已恢复驱动',
        tone: 'red-soft',
        title: `上次接管拉起失败（${tk.error ?? '未知'}），模型已自动恢复驱动，可再次接管`,
      };
    }
  }

  // 3. 浏览器人工输入弹窗未提交（纠偏 / 失败理由 / 接管）。
  const dlg = snap.active_human_dialog;
  if (dlg?.open) {
    const kind = dlg.kind === 'correction' ? '纠偏弹窗'
      : dlg.kind === 'takeover' ? '接管弹窗'
      : '失败理由弹窗';
    return {
      key: 'dialog',
      text: '人工处理中',
      detail: kind,
      tone: 'amber',
      title: '浏览器有人工输入弹窗未提交——机械臂原地保持，提交或取消后流程继续',
    };
  }

  // 4. 已暂停（/pause 哨兵）。
  if (snap.paused) {
    return {
      key: 'paused',
      text: '已暂停',
      tone: 'slate',
      title: 'run 已暂停——点「继续」（或接口 /resume）后从断点继续执行',
    };
  }

  // 5. 启动相位：模型/判定服务拉起中或拉起失败。
  if (snap.startup_state === 'starting') {
    return {
      key: 'starting',
      text: '启动中',
      detail: '任务初始化',
      tone: 'blue',
      pulse: true,
      title: '任务初始化中，就绪后进入所选运行模式',
    };
  }
  if (snap.startup_state === 'failed') {
    const err = (snap.startup_error ?? '').trim();
    return {
      key: 'startup_failed',
      text: '启动失败',
      detail: err ? err.slice(0, 24) : undefined,
      tone: 'red-soft',
      title: `任务启动失败${err ? `：${err}` : ''}`,
    };
  }

  if (isObservationOnly(snap)) {
    return {
      key: 'observe',
      text: '仅观察中',
      tone: 'blue',
      title: '仅读取状态和画面；本任务不启动模型动作或人工遥操',
    };
  }

  // 6. 人工遥操 run（执行方案=人工；本就是人在开，不再报接管）。
  if (snap.active_execution_scheme === 'manual') {
    return {
      key: 'manual',
      text: '人工遥操中',
      detail: '执行方案=人工',
      tone: 'violet',
      title: '人工遥操 run：人驱动机械臂，平台负责观测/录制/判定',
    };
  }

  // 7. 常规模型执行。
  return {
    key: 'model',
    text: '模型执行中',
    tone: 'blue',
    title: '模型正在驱动机械臂；人工辅助/接管随时可干预',
  };
}
