// @vitest-environment happy-dom
/** CurrentTaskCard「监视中」角标（Monitor 方案 2026-09）：active_monitor 非
 *  null（独立监视进程在跑中期观察）时，来源行打浅青「监视中」芯片，与
 *  判定方式芯片同位。 */
import { describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import type { Snapshot } from '../src/api';
import type { RunControls } from '../src/controls';
import CurrentTaskCard from '../src/components/CurrentTaskCard.vue';
import { brainStreaming } from '../src/agentRun';
import { clearPressLedger } from '../src/pressFeedback';

function makeSnapshot(activeMonitor: Snapshot['active_monitor']): Snapshot {
  return {
    ok: true,
    busy: true,
    paused: false,
    active_instruction: '把香蕉放到盘子里',
    active_source: '小脑测试平台',
    active_watcher_type: 'vlm',
    active_monitor: activeMonitor,
  } as Snapshot;
}

const controls: RunControls = {
  canRun: () => false,
  sending: () => false,
  submit: async () => {},
  note: () => null,
};

// setup 期的 immediate watcher 会即时 humanDialog 翻页哨——stub 掉（本测试
// 只断言来源行芯片渲染，不走任何真 API）。
const client = {
  humanDialog: async () => ({ ok: true }),
} as never;

describe('CurrentTaskCard · 遥操停止状态', () => {
  it.each([false, true])('两种页面都显示遥操停止且隐藏底层错误（readOnlyDetails=%s）', (readOnlyDetails) => {
    const error = 'RAP 动作流被对端结束（192.0.2.23:19621）';
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, readOnlyDetails,
        snapshot: { ...makeSnapshot(null), teleop: { active: false, error } } },
    });
    expect(wrapper.get('.head .status').text()).toBe('遥操作已停止 · 输入或执行异常');
    expect(wrapper.text()).not.toContain(error);
    const stop = wrapper.get('button.run-btn');
    expect(stop.text()).toContain('终止');
    wrapper.unmount();
  });
});

describe('CurrentTaskCard · Monitor 角标', () => {
  it('观察任务显示任务指令，不声称已把指令发给 VLA', () => {
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot: {
        ...makeSnapshot(null), active_execution_scheme: 'observe', active_run_mode: 'watcher',
      } as Snapshot },
    });
    expect(wrapper.text()).toContain('仅观察中');
    expect(wrapper.text()).toContain('当前任务指令');
    expect(wrapper.text()).not.toContain('实际传给 VLA 的指令');
    wrapper.unmount();
  });

  it('active_monitor 非 null 时来源行显示「监视中」（浅青芯片）', () => {
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client,
        controls,
        snapshot: makeSnapshot({
          scheme: 'mid_term', watch_rules: true, report_level: 3, alert_level: 1,
        }),
      },
    });
    const chip = wrapper.find('.mode-chip.monitor');
    expect(chip.exists()).toBe(true);
    expect(chip.text()).toBe('监视中');
    wrapper.unmount();
  });

  it('active_monitor null / 缺省时不出芯片', () => {
    for (const value of [null, undefined]) {
      const snapshot = makeSnapshot(null);
      if (value === undefined) delete snapshot.active_monitor;
      const wrapper = mount(CurrentTaskCard, {
        props: { client, controls, snapshot },
      });
      expect(wrapper.find('.mode-chip.monitor').exists()).toBe(false);
      expect(wrapper.text()).not.toContain('监视中');
      wrapper.unmount();
    }
  });
});

/** 「归位带」固定表格（当前任务分别显示双臂判断带与距离）——位姿球模式
 * 与读数失败/老服务器回退。 */
describe('CurrentTaskCard · 归位带固定表格', () => {
  function homeSnapshot(arms: NonNullable<Snapshot['active_home_arms']>,
                        extras: Partial<Snapshot> = {}): Snapshot {
    return {
      ok: true, busy: true, paused: false,
      active_instruction: '把香蕉放到盘子里',
      active_source: '小脑测试平台',
      active_watcher_type: 'rules',
      active_home_judge: true,
      active_home_ref: true,
      active_home_arms: arms,
      ...extras,
    } as Snapshot;
  }

  it('位姿球模式：判断带与距离同框，按右臂/左臂列对齐', () => {
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client, controls,
        snapshot: homeSnapshot([
          { side: 'left', valid: true, in_band: true, zone: 'at_home',
            distance_cm: 1.2, tolerance_cm: 2.0 },
          { side: 'right', valid: true, in_band: false, zone: 'tween',
            distance_cm: 3.4, tolerance_cm: 2.0 },
        ], { active_home_zone: 'tween' }),
      },
    });
    const values = wrapper.findAll('.home-judge-value');
    expect(values).toHaveLength(4);
    expect(values[0]!.text()).toBe('中间带');
    expect(values[1]!.text()).toBe('带内');
    expect(values[2]!.text()).toBe('3.4 cm');
    expect(values[3]!.text()).toBe('1.2 cm');
    // 半径单 run 恒定：行级统一呈现一次（2026-09-24 用户定调）。
    const radius = wrapper.find('.home-radius');
    expect(radius.exists()).toBe(true);
    expect(radius.text()).toContain('半径 2 cm');
    wrapper.unmount();
  });

  it('关节零位模式：最偏电机与容差分行显示', () => {
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client, controls,
        snapshot: homeSnapshot([
          { side: 'left', valid: true, in_band: true, zone: 'at_home',
            max_dev_deg: 3.2, worst_joint: 3, tolerance_deg: 5.0 },
          { side: 'right', valid: true, in_band: false, zone: 'far',
            max_dev_deg: 20.0, worst_joint: 2, tolerance_deg: 5.0 },
        ], { active_home_ref: false, active_home_zone: 'far' }),
      },
    });
    const values = wrapper.findAll('.home-judge-value');
    expect(values).toHaveLength(4);
    expect(values[0]!.text()).toBe('远离');
    expect(values[1]!.text()).toBe('带内');
    expect(values[2]!.text()).toBe('20°');
    expect(values[3]!.text()).toBe('3.2°');
    wrapper.unmount();
  });

  it('一臂失联：该臂如实行「读数失败」，聚合芯片「一臂失联」（不虚报带内）', () => {
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client, controls,
        snapshot: homeSnapshot([
          { side: 'left', valid: true, in_band: true, zone: 'at_home',
            distance_cm: 0.8, tolerance_cm: 2.0 },
          { side: 'right', valid: false, in_band: null, zone: null,
            distance_cm: null, tolerance_cm: 2.0 },
        ], { active_home_zone: null }),
      },
    });
    const values = wrapper.findAll('.home-judge-value');
    expect(values[0]!.text()).toBe('读数失败');
    expect(wrapper.find('.home-judge-box').attributes('title')).toBe('一臂失联');
    wrapper.unmount();
  });

  it('按臂分行在场时底座豁免读数仍在卡上（fix F6：分行曾被 worst 行的 v-else-if 压掉）', () => {
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client, controls,
        snapshot: homeSnapshot([
          { side: 'left', valid: true, in_band: true, zone: 'at_home',
            max_dev_deg: 3.2, worst_joint: 3, tolerance_deg: 5.0 },
          { side: 'right', valid: true, in_band: false, zone: 'far',
            max_dev_deg: 20.0, worst_joint: 2, tolerance_deg: 5.0 },
        ], { active_home_ref: false, active_home_zone: 'far',
             active_home_max_deg: 20.0,
             active_home_base_deg: { left: 1.5, right: 2.5 } }),
      },
    });
    expect(wrapper.findAll('.home-judge-value')).toHaveLength(4);
    expect(wrapper.find('.home-worst').text()).toBe('底座 L1.5° R2.5°（豁免）');
    wrapper.unmount();
  });

  it('老服务器无 active_home_arms 时 worst 行原样含底座段（回退口径不变）', () => {
    const snapshot = homeSnapshot([], {
      active_home_ref: false,
      active_home_max_deg: 12.5,
      active_home_worst: { side: 'right', joint: 2, deg: 12.5 },
      active_home_base_deg: { left: 1.5, right: null },
    });
    delete snapshot.active_home_arms;
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot },
    });
    expect(wrapper.findAll('.home-arm')).toHaveLength(0);
    expect(wrapper.find('.home-worst').text()).toContain('底座 L1.5° R—°（豁免）');
    wrapper.unmount();
  });

  it('老服务器（无 active_home_arms 键）回退聚合 worst 行', () => {
    const snapshot = homeSnapshot([], {
      active_home_pos_err_cm: 3.4,
      active_home_judge_pos_tol_m: 0.02,
      active_home_worst: { side: 'right', pos_err_cm: 3.4 },
    });
    delete snapshot.active_home_arms;
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot },
    });
    expect(wrapper.findAll('.home-arm')).toHaveLength(0);
    expect(wrapper.find('.home-worst').text()).toContain('3.4cm');
    wrapper.unmount();
  });
});

describe('CurrentTaskCard · 暂停/继续恢复运行按钮', () => {
  it('暂停态不被旧终止回执遮住，继续后恢复为终止按钮', async () => {
    const terminate = vi.fn(async () => ({ ok: true, safe_stop: { pending: true } }));
    const pause = vi.fn(async () => ({ ok: true, paused: true }));
    const resume = vi.fn(async () => ({ ok: true, paused: false }));
    const controlClient = {
      humanDialog: async () => ({ ok: true }), terminate, pause, resume,
    } as never;
    const initial = { ...makeSnapshot(null), active_task_id: 'run-pause-1', paused: false } as Snapshot;
    const wrapper = mount(CurrentTaskCard, {
      props: { client: controlClient, controls, snapshot: initial },
    });

    await wrapper.find('.run-btn').trigger('click');
    await flushPromises();
    expect(wrapper.find('.run-btn').text()).toContain('停止确认中');
    expect(wrapper.text()).not.toContain('已停住');
    expect(wrapper.find('.ctl-note').text()).toContain('等待执行退出和控制权确认');

    await wrapper.setProps({ snapshot: { ...initial, paused: true } });
    expect(wrapper.find('.status').text()).toContain('已暂停');
    expect(wrapper.find('.run-btn').text()).toContain('终止');
    expect(wrapper.find('.run-btn').text()).not.toContain('停止确认中');

    await wrapper.find('.pause-btn').trigger('click');
    await flushPromises();
    expect(resume).toHaveBeenCalledTimes(1);
    await wrapper.setProps({ snapshot: { ...initial, paused: false } });
    expect(wrapper.find('.run-btn').text()).toContain('终止');
    wrapper.unmount();
  });
});

describe('CurrentTaskCard · 快速启停', () => {
  it('收尾和归零期间禁止发车，确认空闲后第一下就提交', async () => {
    const submit = vi.fn(async () => {});
    const idle = { ...makeSnapshot(null), busy: false, active_task_id: null };
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client,
        controls: { ...controls, canRun: () => true, submit },
        snapshot: { ...idle, run_slot_busy: true },
      },
    });
    const button = () => wrapper.get<HTMLButtonElement>('.run-btn');
    expect(button().attributes('aria-disabled')).toBe('true');
    await wrapper.setProps({ snapshot: {
      ...idle, zeroing: { active: true, started_at: Math.floor(Date.now() / 1000) - 20 },
    } });
    expect(wrapper.get('.zeroing-note').text()).toMatch(/回零已等待 2[01] 秒/);
    expect(button().attributes('aria-disabled')).toBe('true');
    expect(button().text()).toContain('回零');
    await button().trigger('click');
    expect(wrapper.get('.ctl-note[role="status"]').text()).toContain('设备正在归位');
    expect(submit).not.toHaveBeenCalled();
    await wrapper.setProps({ snapshot: {
      ...idle, zeroing: { active: false, elapsed_ms: 41000, error: 'ReturnHome arms did not converge' },
    } });
    expect(wrapper.get('details.ctl-note summary').text()).toContain('RAP 未确认机械臂到达回零位置');
    expect(wrapper.get('details.ctl-note summary').text()).toContain('41 秒');
    expect(button().attributes('aria-disabled')).toBeUndefined();
    await button().trigger('click');
    expect(submit).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('上一轮迟到的终止回执不会锁住下一轮', async () => {
    let acknowledge!: (reply: { ok: boolean }) => void;
    const terminate = vi.fn(() => new Promise<{ ok: boolean }>((resolve) => {
      acknowledge = resolve;
    }));
    const old = { ...makeSnapshot(null), active_task_id: 'old' };
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client: { humanDialog: async () => ({ ok: true }), terminate } as never,
        controls,
        snapshot: old,
      },
    });
    await wrapper.get('.run-btn').trigger('click');
    expect(terminate).toHaveBeenCalledWith('web console terminate', 'old');
    await wrapper.setProps({ snapshot: { ...old, active_task_id: 'new' } });
    acknowledge({ ok: true });
    await flushPromises();
    const button = wrapper.get<HTMLButtonElement>('.run-btn');
    expect(button.text()).toContain('终止');
    expect(button.element.disabled).toBe(false);
    wrapper.unmount();
  });
});

describe('CurrentTaskCard · 运行前校验反馈', () => {
  it.each([
    { compact: true, agentWorkspace: false },
    { compact: false, agentWorkspace: false },
    { compact: false, agentWorkspace: true },
  ])('shows validation below the visible controls after an attempted run (%j)', async (layout) => {
    const validation = '请为当前设备选择兼容的 Action 模型连接';
    const submit = vi.fn();
    const wrapper = mount(CurrentTaskCard, {
      props: {
        client,
        ...layout,
        controls: { ...controls, submit, validation: () => validation },
        snapshot: { ...makeSnapshot(null), busy: false, paused: false },
      },
    });
    expect(wrapper.find('.phase-detail').exists()).toBe(false);
    const run = wrapper.get('.run-btn');
    if (!layout.compact) expect(wrapper.get('.pause-btn').attributes('disabled')).toBeDefined();
    expect(wrapper.find('.ctl-note.err').exists()).toBe(false);
    await run.trigger('click');
    const feedback = wrapper.get('.ctl-note.err');
    expect(feedback.text()).toBe(validation);
    expect(run.attributes('aria-describedby')).toBe(feedback.attributes('id'));
    expect(wrapper.get('.actions').element.compareDocumentPosition(feedback.element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    if (!layout.compact) expect(wrapper.get('.pause-btn').attributes('disabled')).toBeDefined();
    expect(wrapper.text().split(validation)).toHaveLength(2);
    expect(submit).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});

/** 接管按钮（2026-10 「取消接管要按好几下」修复）：
 *  - replay 相位有独立「✕ 取消接管」次按钮，走显式 action=cancel；
 *  - 受理后冷却期（快照相位未翻转）点击被挡——防反向乒乓；
 *  - 竞态 409 自动重试并先核对目标相位。 */
describe('CurrentTaskCard · 接管按钮', () => {
  function takeoverSnapshot(phase: string): Snapshot {
    return {
      ok: true, busy: true, paused: false,
      active_instruction: '把杯子放到盘子里',
      active_source: '小脑测试平台',
      active_watcher_type: 'vlm',
      active_execution_scheme: 'model',
      // 关掉并行补录面板入口：本组测试只看接管按钮，不拉起理由面板
      // （面板挂载 useVoiceInput 需要完整 ASR 客户端）。
      active_takeover_parallel_reason: false,
      takeover: { phase, session_id: 'tk-test', awaiting_reason: false },
    } as unknown as Snapshot;
  }

  function clientWith(overrides: Record<string, unknown>) {
    return {
      humanDialog: async () => ({ ok: true }),
      postEvent: async () => ({ ok: true }),
      takeover: vi.fn(async () => ({ ok: true, takeover: 'replay' })),
      takeoverCancel: vi.fn(async () => ({ ok: true, takeover: 'cancelled' })),
      healthz: vi.fn(async () => takeoverSnapshot('idle')),
      ...overrides,
    } as never;
  }

  it('replay 相位：独立「✕ 取消接管」按钮存在，点击走显式 cancel（不是 toggle）', async () => {
    clearPressLedger();
    const client = clientWith({});
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot: takeoverSnapshot('replay') },
    });
    const cancelBtn = wrapper.find('.takeover-cancel-btn');
    expect(cancelBtn.exists()).toBe(true);
    expect(cancelBtn.text()).toContain('取消接管');
    await cancelBtn.trigger('click');
    await flushPromises();
    const stub = client as unknown as {
      takeover: ReturnType<typeof vi.fn>;
      takeoverCancel: ReturnType<typeof vi.fn>;
    };
    expect(stub.takeoverCancel).toHaveBeenCalledTimes(1);
    expect(stub.takeover).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('已取消接管');
    wrapper.unmount();
  });

  it('受理后冷却期（快照相位未翻转）再次点击被挡：防反向乒乓', async () => {
    clearPressLedger();
    const client = clientWith({});
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot: takeoverSnapshot('replay') },
    });
    await wrapper.find('.takeover-cancel-btn').trigger('click');
    await flushPromises();
    const stub = client as unknown as { takeoverCancel: ReturnType<typeof vi.fn> };
    expect(stub.takeoverCancel).toHaveBeenCalledTimes(1);
    // 快照还停在旧相位（replay）：冷却中，按钮已禁用，再点不再发请求。
    const again = wrapper.find('.takeover-cancel-btn');
    expect((again.element as HTMLButtonElement).disabled).toBe(true);
    await again.trigger('click');
    await flushPromises();
    expect(stub.takeoverCancel).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('active 相位主按钮 = 取消接管，同样走显式 cancel', async () => {
    clearPressLedger();
    const client = clientWith({});
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot: takeoverSnapshot('active') },
    });
    expect(wrapper.find('.takeover-cancel-btn').exists()).toBe(false);
    const main = wrapper.find('.takeover-btn');
    expect(main.text()).toContain('取消接管');
    await main.trigger('click');
    await flushPromises();
    const stub = client as unknown as {
      takeover: ReturnType<typeof vi.fn>;
      takeoverCancel: ReturnType<typeof vi.fn>;
    };
    expect(stub.takeoverCancel).toHaveBeenCalledTimes(1);
    expect(stub.takeover).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('竞态 409（状态已变化）但目标已达成 → 自动核对后按成功呈现，不抛错给操作员', async () => {
    clearPressLedger();
    const client = clientWith({
      takeoverCancel: vi.fn(async () => ({ ok: false, error: '接管状态已变化，请刷新后重试' })),
      healthz: vi.fn(async () => takeoverSnapshot('idle')),
    });
    const wrapper = mount(CurrentTaskCard, {
      props: { client, controls, snapshot: takeoverSnapshot('active') },
    });
    await wrapper.find('.takeover-btn').trigger('click');
    await flushPromises();
    const stub = client as unknown as {
      takeoverCancel: ReturnType<typeof vi.fn>;
      healthz: ReturnType<typeof vi.fn>;
    };
    // 一次 409 后自动查实时相位：idle = 取消已达成 → 按成功收尾，不再重发。
    expect(stub.takeoverCancel).toHaveBeenCalledTimes(1);
    expect(stub.healthz).toHaveBeenCalled();
    expect(wrapper.text()).toContain('已取消接管');
    wrapper.unmount();
  });
});

it('labels the scene operation separately from run finalization and keeps run disabled', () => {
  const wrapper = mount(CurrentTaskCard, { props: { client, controls, snapshot: {
    ...makeSnapshot(null), busy: false, run_slot_busy: true,
    scene_change: { scene_state: 'loading', ready: false, elapsed_s: 10 },
  } as Snapshot } });
  expect(wrapper.text()).toContain('仿真场景切换中');
  expect(wrapper.text()).not.toContain('任务收尾中');
  const button = wrapper.findAll('button').find(b => b.text().includes('场景切换中…'))!;
  expect(button.attributes('aria-disabled')).toBe('true');
  wrapper.unmount();
});

it('shows Agent progress without adding a conversation control to the task card', async () => {
  brainStreaming.value = true;
  const idle = { ok: true, busy: false } as Snapshot;
  const wrapper = mount(CurrentTaskCard, { props: { client, controls, agentWorkspace: true, snapshot: idle } });
  try {
    expect(wrapper.get('.status').text()).toBe('Agent 处理中');
    expect(wrapper.find('.agent-reply-note').exists()).toBe(true);
    expect(wrapper.get('.run-btn').text()).toBe('▶ 运行');
    expect(wrapper.get('.pause-btn').attributes('disabled')).toBeDefined();
    await wrapper.setProps({ snapshot: { ...idle, busy: true } });
    expect(wrapper.get('.run-btn').text()).toBe('✕ 终止');
    expect(wrapper.text()).not.toContain('取消 Agent 回复');
  } finally {
    wrapper.unmount();
    brainStreaming.value = null;
  }
});
