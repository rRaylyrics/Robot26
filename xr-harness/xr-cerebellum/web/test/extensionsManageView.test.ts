// @vitest-environment happy-dom
/** 插件管理页行为钉子：mock 只打在 HTTP 边界（vi.stubGlobal fetch + 真实
 *  CerebellumClient），组件真实挂载、真实交互、断言真实发出的 body——不复制
 *  业务逻辑，不全组件 mock。
 *  覆盖：分组按服务端 kinds 顺序 / 空组说明 / none 行标注 / selection 的
 *  「已选择」不是运行中 / 三态编辑与互斥（watcher 同 base、action 单选）/
 *  POST body 只写 {kind,id,enabled}（已有条目的 protocol/version 约束保留，
 *  相等判定也计入约束）/ sample_interval 入 body、清空省略字段且无效阻断 /
 *  dirty 草稿刷新不被静默覆盖 / stale 数据过期禁保存可重试 / 首载失败不显示
 *  全关闭 / 400 保存错误显示服务端文案 / env 只读 / active 门控轮询 /
 *  保存后的新盘点等旧在途 GET 结束、盘点反映待重启 /
 *  类说明如实讲统一 profile 的省略语义（shadow/遥测/MCP/面板不回退旧默认）/
 *  旧影子 env 残留提示如实说已被忽略（legacy 无横幅；managed/env 不说旧 env 优先）。 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import type { VueWrapper } from '@vue/test-utils';
import ExtensionsManageView from '../src/components/ExtensionsManageView.vue';
import { CerebellumClient, type ExtensionManagement, type ExtensionProfile, type ExtensionsManagePayload } from '../src/api';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function mgmt(overrides: Partial<ExtensionManagement> = {}): ExtensionManagement {
  return {
    authority: 'legacy',
    writable: true,
    pending_restart: false,
    active_profile: null,
    saved_profile: null,
    draft_profile: { schema: 1, extensions: [{ kind: 'panel', id: 'shadow_watchers' }] },
    legacy_shadow_override: false,
    ...overrides,
  };
}

function managePayload(overrides: Partial<ExtensionsManagePayload> = {}): ExtensionsManagePayload {
  return {
    ok: true,
    source: 'extensions',
    schema: 1,
    kinds: [
      { kind: 'watcher', protocol: 'motion.v1', wired: true },
      { kind: 'action', protocol: 'action.v1', wired: true },
      { kind: 'panel', protocol: 'panel.v1', wired: true },
      { kind: 'mcp-toolset', protocol: 'mcp.v1', wired: false },
    ],
    extensions: [
      { kind: 'watcher', id: 'rgb', version: '2.1.0', protocol: 'motion.v1', enabled: true, source: 'builtin', status: 'running' },
      { kind: 'panel', id: 'shadow_watchers', version: '1.0', protocol: 'panel.v1', enabled: true, source: 'builtin', status: 'running' },
      { kind: 'vla', id: 'openvla', version: '1.0', protocol: 'vla.v1', enabled: true, source: 'builtin', status: 'selected', status_scope: 'selection' },
      { kind: 'telemetry', id: 'disk', version: '1.0', protocol: 'telemetry.v1', enabled: true, source: 'builtin', status: 'starting', status_scope: 'runtime' },
    ],
    diagnostics: [],
    candidates: [
      { kind: 'watcher', id: 'rgb', version: '2.1.0', protocol: 'motion.v1', source: 'builtin' },
      { kind: 'watcher', id: 'ir', version: '2.1.0', protocol: 'motion.v1', source: 'builtin', base: 'rgb' },
      { kind: 'watcher', id: 'depth', version: '1.4.0', protocol: 'motion.v1', source: 'builtin' },
      { kind: 'action', id: 'action.builtin', version: '', protocol: '', source: 'builtin' },
      { kind: 'action', id: 'fast_strategy', version: '1.0.0', protocol: 'action.v1', source: 'builtin' },
      { kind: 'panel', id: 'none', version: '', protocol: '', source: 'builtin' },
    ],
    management: mgmt(),
    ...overrides,
  };
}

type GetReply = { status?: number; body?: unknown };

/** fetch 打桩在 HTTP 边界：GET / POST 行为测试中途可改（改 state 即改服务端）；
 *  get 可返回挂起的 Promise（保存时序测试用它控制旧 GET 的完成时机）。缺省
 *  POST 是「规矩的服务端」——回执 management.draft_profile = 刚上送的
 *  Profile（保存后被采纳）。 */
function stubApi(initialGet?: () => GetReply | Promise<GetReply>) {
  const state: {
    get: () => GetReply | Promise<GetReply>;
    post: (init?: RequestInit) => GetReply;
  } = {
    get: initialGet ?? ((): GetReply => ({ body: managePayload() })),
    post: (init?: RequestInit): GetReply => ({
      body: {
        ok: true,
        application: 'restart-required',
        management: {
          ...mgmt({ pending_restart: true }),
          draft_profile: JSON.parse(String(init?.body)) as ExtensionProfile,
        },
      },
    }),
  };
  const fetchMock = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const reply = await (init?.method === 'POST' ? state.post(init) : state.get());
    return new Response(JSON.stringify(reply.body ?? {}), {
      status: reply.status ?? 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  return { fetchMock, state };
}

function mountView(active = true): VueWrapper {
  const client = new CerebellumClient('/cerebellum');
  return mount(ExtensionsManageView, { props: { client, active } });
}

function rowById(wrapper: VueWrapper, id: string) {
  const row = wrapper.findAll('.row').find((r) => r.find('.name').text() === id);
  if (!row) throw new Error(`行 ${id} 未渲染`);
  return row;
}

/** 行的三态：返回当前点亮的分段按钮文案（无点亮 = 未配置）。 */
function stateOf(wrapper: VueWrapper, id: string): string {
  const on = rowById(wrapper, id).findAll('.tri-btn').find((b) => b.classes().includes('on'));
  return on?.text() ?? '未配置';
}

async function clickState(wrapper: VueWrapper, id: string, label: string): Promise<void> {
  const btn = rowById(wrapper, id).findAll('.tri-btn').find((b) => b.text() === label);
  if (!btn) throw new Error(`行 ${id} 没有 ${label} 按钮`);
  await btn.trigger('click');
}

function postedBodies(fetchMock: ReturnType<typeof stubApi>['fetchMock']): ExtensionProfile[] {
  return fetchMock.mock.calls
    .filter((call) => (call[1] as RequestInit | undefined)?.method === 'POST')
    .map((call) => JSON.parse((call[1] as RequestInit).body as string) as ExtensionProfile);
}

async function mountedWith(
  payload: ExtensionsManagePayload | (() => { status?: number; body?: unknown }),
) {
  const api = typeof payload === 'function'
    ? stubApi(payload)
    : stubApi(() => ({ body: payload }));
  const wrapper = mountView();
  await flushPromises();
  return { ...api, wrapper };
}

describe('插件管理 · 首屏分组与语义标注', () => {
  it('按服务端 kinds 顺序分组；空组给说明；kinds 外的盘点条目追加不丢弃', async () => {
    const payload = managePayload({
      kinds: ['watcher', 'shadow-watcher', 'monitor', 'action', 'teleop', 'mcp-toolset',
        'panel', 'human-input', 'telemetry', 'vla', 'rap']
        .map((kind) => ({ kind, protocol: null, wired: true })),
      candidates: [{ kind: 'watcher', id: 'rgb', version: '2.1.0', protocol: 'motion.v1', source: 'builtin' }],
      extensions: [{ kind: 'mcp-toolset', id: 'fs', version: '1.0', protocol: 'mcp.v1', enabled: true, source: 'builtin', status: 'running' }],
    });
    const { wrapper } = await mountedWith(payload);
    expect(wrapper.findAll('.group').map((g) => g.attributes('data-kind'))).toEqual([
      'watcher', 'shadow-watcher', 'monitor', 'action', 'teleop', 'mcp-toolset',
      'panel', 'human-input', 'telemetry', 'vla', 'rap',
    ]);
    // 空组（无候选、无盘点、草稿也没有）不消失，给一句说明。
    const shadow = wrapper.findAll('.group')[1]!;
    expect(shadow.find('.empty').text()).toContain('暂无已安装候选');
    expect(shadow.text()).toContain('可多选');
    wrapper.unmount();
  });

  it('顶部：管理来源 / 待重启横幅 / 旧影子残留提示（已被忽略，非优先）/ 管理面错误', async () => {
    const { wrapper } = await mountedWith(managePayload({
      management: mgmt({
        authority: 'managed',
        pending_restart: true,
        legacy_shadow_override: true,
        error: 'profile 解析失败：残留旧格式',
      }),
    }));
    expect(wrapper.get('.head-meta').text()).toContain('本机配置');
    expect(wrapper.get('.chip.warn').text()).toContain('待重启');
    await wrapper.get('.diag button').trigger('click');
    expect(wrapper.get('.diag').text()).toContain('旧版影子环境变量已被统一配置覆盖');
    expect(wrapper.get('.banner.err strong').text()).toBe('插件配置需要处理');
    expect(wrapper.get('.banner.err details').text()).toContain('profile 解析失败');
    wrapper.unmount();
  });

  it('旧影子残留提示：legacy 模式不出现；env 统一 profile 下说外部 env 生效、旧配置已忽略', async () => {
    // legacy：boot 契约该标志恒 false（runtime.py 仅在 managed/env 统一 profile
    // 生效时置位）→ 不出现该横幅，不会误报「旧覆盖」。
    const legacy = (await mountedWith(managePayload())).wrapper;
    expect(legacy.find('.diag').exists()).toBe(false);
    legacy.unmount();
    // env 统一 profile + 残留旧 shadow env：生效来源是外部 env，旧配置已忽略。
    const env = (await mountedWith(managePayload({
      management: mgmt({ authority: 'env', writable: false, legacy_shadow_override: true }),
    }))).wrapper;
    await env.get('.diag button').trigger('click');
    expect(env.get('.diag').text()).toContain('旧版影子环境变量已被统一配置覆盖');
    expect(env.get('.read-only').text()).toContain('外部环境变量');
    env.unmount();
  });

  it('none 行标注内置无操作（不算插件包）；组计数用「扩展项」口径', async () => {
    const { wrapper } = await mountedWith(managePayload());
    const noneRow = rowById(wrapper, 'none');
    expect(noneRow.find('.tag.none').text()).toContain('内置 · 无操作');
    expect(noneRow.find('.tag.none').text()).toContain('不是插件包');
    const panelGroup = wrapper.findAll('.group').find((g) => g.attributes('data-kind') === 'panel')!;
    expect(panelGroup.find('.hint').text()).toContain('全部未配置/禁用会隐藏扩展面板');
    expect(panelGroup.find('.count').text()).toBe('2 个扩展项');
    wrapper.unmount();
  });

  it('selection 的「已选择」标注可供任务选择不是运行中；runtime 观测如实显示', async () => {
    const { wrapper } = await mountedWith(managePayload());
    const vlaRow = rowById(wrapper, 'openvla');
    expect(vlaRow.find('.pill').text()).toBe('已选择');
    expect(vlaRow.find('.pill').attributes('title')).toContain('不是运行中');
    const diskRow = rowById(wrapper, 'disk');
    expect(diskRow.find('.pill').text()).toBe('启动中');
    wrapper.unmount();
  });
});

describe('插件管理 · 三态编辑与互斥', () => {
  it('无改动保存禁用；启用 watcher 进 POST body（只写 kind/id/enabled，不钉版本）', async () => {
    const { wrapper, fetchMock } = await mountedWith(managePayload());
    const saveBtn = wrapper.find('.save-btn');
    expect(saveBtn.attributes('disabled')).toBeDefined();
    await clickState(wrapper, 'rgb', '启用');
    expect(saveBtn.attributes('disabled')).toBeUndefined();
    await saveBtn.trigger('click');
    await flushPromises();
    const bodies = postedBodies(fetchMock);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]!.schema).toBe(1);
    // 服务端草稿里的 panel 条目原样保留；新增的 watcher 条目不带 version/protocol。
    expect(bodies[0]!.extensions).toEqual([
      { kind: 'panel', id: 'shadow_watchers' },
      { kind: 'watcher', id: 'rgb', enabled: true },
    ]);
    expect(JSON.stringify(bodies[0])).not.toContain('version');
    wrapper.unmount();
  });

  it('watcher 同 base 变体互斥（切换不残留），其他 base 的启用项保留', async () => {
    const { wrapper } = await mountedWith(managePayload());
    await clickState(wrapper, 'rgb', '启用');
    await clickState(wrapper, 'depth', '启用');
    expect(stateOf(wrapper, 'rgb')).toBe('启用');
    // rgb → ir：rgb 退回未配置（是切换不是显式禁用），depth 不受影响。
    await clickState(wrapper, 'ir', '启用');
    expect(stateOf(wrapper, 'rgb')).toBe('未配置');
    expect(stateOf(wrapper, 'ir')).toBe('启用');
    expect(stateOf(wrapper, 'depth')).toBe('启用');
    wrapper.unmount();
  });

  it('action 单选：选新策略替换旧选择（旧选择退回未配置，不是禁用）', async () => {
    const { wrapper } = await mountedWith(managePayload());
    await clickState(wrapper, 'action.builtin', '启用');
    await clickState(wrapper, 'fast_strategy', '启用');
    expect(stateOf(wrapper, 'action.builtin')).toBe('未配置');
    expect(stateOf(wrapper, 'fast_strategy')).toBe('启用');
    // 显式禁用是独立意图：单选收敛只动启用条目，禁用条目保留。
    await clickState(wrapper, 'action.builtin', '禁用');
    await clickState(wrapper, 'action.builtin', '启用');
    expect(stateOf(wrapper, 'fast_strategy')).toBe('未配置');
    expect(stateOf(wrapper, 'action.builtin')).toBe('启用');
    wrapper.unmount();
  });
});

describe('插件管理 · 服务端条目约束保留', () => {
  /** 服务端草稿在已有条目上钉了 protocol/version（复现口径：telemetry
   *  host_monitor 的 plugin-manifest 约束）。 */
  function constrainedDraft(version: string): ExtensionProfile {
    return {
      schema: 1,
      extensions: [{ kind: 'telemetry', id: 'host_monitor', enabled: true, protocol: 'plugin-manifest-v1', version }],
    };
  }

  it('切换已有条目的三态不丢 protocol/version；POST body 原样保留', async () => {
    const { wrapper, fetchMock } = await mountedWith(managePayload({
      management: mgmt({ draft_profile: constrainedDraft('1.0.0') }),
    }));
    await clickState(wrapper, 'host_monitor', '禁用');
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    const bodies = postedBodies(fetchMock);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]!.extensions).toEqual([
      { kind: 'telemetry', id: 'host_monitor', enabled: false, protocol: 'plugin-manifest-v1', version: '1.0.0' },
    ]);
    wrapper.unmount();
  });

  it('来回切回原状态 = 与服务端草稿语义相等（约束也算数），保存保持禁用', async () => {
    const { wrapper, fetchMock } = await mountedWith(managePayload({
      management: mgmt({ draft_profile: constrainedDraft('1.0.0') }),
    }));
    await clickState(wrapper, 'host_monitor', '禁用');
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeUndefined();
    await clickState(wrapper, 'host_monitor', '启用');
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeDefined();
    expect(postedBodies(fetchMock)).toEqual([]);
    wrapper.unmount();
  });

  it('刷新后基准的约束变化不算相等——dirty 不解除，可保存', async () => {
    vi.useFakeTimers();
    const { wrapper, state } = await mountedWith(managePayload({
      management: mgmt({ draft_profile: constrainedDraft('1.0.0') }),
    }));
    await clickState(wrapper, 'rgb', '启用');
    state.get = () => ({ body: managePayload({
      management: mgmt({
        draft_profile: {
          schema: 1,
          extensions: [
            { kind: 'telemetry', id: 'host_monitor', enabled: true, protocol: 'plugin-manifest-v1', version: '2.0.0' },
            { kind: 'watcher', id: 'rgb', enabled: true },
          ],
        },
      }),
    }) });
    await vi.advanceTimersByTimeAsync(60000);
    expect(stateOf(wrapper, 'rgb')).toBe('启用');
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeUndefined();
    wrapper.unmount();
  });
});

describe('插件管理 · sample_interval', () => {
  async function mountedWithShadow() {
    const payload = managePayload({
      kinds: [{ kind: 'shadow-watcher', protocol: null, wired: true }, { kind: 'panel', protocol: null, wired: true }],
      candidates: [{ kind: 'shadow-watcher', id: 'file', version: '1.0', protocol: 'p', source: 'builtin' }],
      sample_interval_s: 15,
      // 草稿确有 sample 字段：清空才是「改为未配置」的真实编辑路径。
      management: mgmt({
        draft_profile: { schema: 1, extensions: [{ kind: 'panel', id: 'shadow_watchers' }], sample_interval_s: 15 },
      }),
    });
    return mountedWith(payload);
  }

  it('当前生效值展示；输入进 POST body', async () => {
    const { wrapper, fetchMock } = await mountedWithShadow();
    expect(wrapper.find('.s-cur').text()).toContain('当前生效 15s');
    await wrapper.find('input[type="number"]').setValue('30');
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    const bodies = postedBodies(fetchMock);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]!.sample_interval_s).toBe(30);
    wrapper.unmount();
  });

  it('草稿带 sample 时清空 = 未配置：body 省略该字段；非法输入阻断保存', async () => {
    const { wrapper, fetchMock } = await mountedWithShadow();
    await wrapper.find('input[type="number"]').setValue('');
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeUndefined();
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    const bodies = postedBodies(fetchMock);
    expect(bodies).toHaveLength(1);
    expect('sample_interval_s' in bodies[0]!).toBe(false);
    // 非法输入阻断：不再有新的 POST。
    await wrapper.find('input[type="number"]').setValue('-5');
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeDefined();
    expect(wrapper.text()).toContain('采样间隔须在 5–300 秒之间');
    expect(postedBodies(fetchMock)).toHaveLength(1);
    wrapper.unmount();
  });
});

describe('插件管理 · 刷新与失败纪律', () => {
  it('dirty 草稿不被轮询刷新静默覆盖（基准更新，本地选择保留）', async () => {
    vi.useFakeTimers();
    const { wrapper, state } = await mountedWith(managePayload());
    await clickState(wrapper, 'ir', '启用');
    // 服务端草稿换成 rgb（模拟外部保存）——本地 ir 的选择必须还在。
    state.get = () => ({ body: managePayload({
      management: mgmt({ draft_profile: { schema: 1, extensions: [{ kind: 'watcher', id: 'rgb', enabled: true }] } }),
    }) });
    await vi.advanceTimersByTimeAsync(60000);
    expect(stateOf(wrapper, 'ir')).toBe('启用');
    expect(wrapper.find('.chip.dirty').exists()).toBe(true);
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeUndefined();
    wrapper.unmount();
  });

  it('无改动时刷新采纳服务端草稿（外部保存如实反映）', async () => {
    vi.useFakeTimers();
    const { wrapper, state } = await mountedWith(managePayload());
    state.get = () => ({ body: managePayload({
      management: mgmt({ draft_profile: { schema: 1, extensions: [{ kind: 'watcher', id: 'depth', enabled: true }] } }),
    }) });
    await vi.advanceTimersByTimeAsync(60000);
    expect(stateOf(wrapper, 'depth')).toBe('启用');
    expect(wrapper.find('.chip.dirty').exists()).toBe(false);
    wrapper.unmount();
  });

  it('后续轮询失败：保留最后有效列表、标数据过期、禁保存；重试恢复', async () => {
    vi.useFakeTimers();
    const { wrapper, state } = await mountedWith(managePayload());
    await clickState(wrapper, 'rgb', '启用');
    state.get = () => ({ status: 503, body: { error: '服务暂不可用' } });
    await vi.advanceTimersByTimeAsync(60000);
    expect(wrapper.find('.chip.warn').text()).toContain('数据过期');
    // 列表还在（最后一次有效盘点），保存被禁用。
    expect(wrapper.findAll('.row').length).toBeGreaterThan(0);
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeDefined();
    state.get = () => ({ body: managePayload() });
    await wrapper.find('.retry-btn').trigger('click');
    await flushPromises();
    expect(wrapper.find('.chip.warn').exists()).toBe(false);
    // 本地草稿在故障期间保留，重试后仍可保存。
    expect(stateOf(wrapper, 'rgb')).toBe('启用');
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeUndefined();
    wrapper.unmount();
  });

  it('首载失败：错误态 + 重试，不显示任何「全部关闭」列表', async () => {
    const { wrapper } = await mountedWith((): { status: number; body: unknown } =>
      ({ status: 503, body: { error: '服务暂不可用' } }));
    expect(wrapper.find('.state.err').text()).toContain('插件管理读取失败');
    expect(wrapper.find('.retry-btn').exists()).toBe(true);
    expect(wrapper.findAll('.group')).toEqual([]);
    expect(wrapper.findAll('.row')).toEqual([]);
    wrapper.unmount();
  });

  it('旧镜像 404 → 可读说明（未提供插件管理接口）', async () => {
    const { wrapper } = await mountedWith((): { status: number; body: unknown } =>
      ({ status: 404, body: { error: 'no such route' } }));
    expect(wrapper.find('.state.err').text()).toContain('平台未提供插件管理接口');
    wrapper.unmount();
  });
});

describe('插件管理 · 保存回执', () => {
  it('不支持网页重启时，保存回执提示待重启', async () => {
    const { wrapper, state } = await mountedWith(managePayload());
    await clickState(wrapper, 'rgb', '启用');
    // 保存后的 GET 返回保存后的盘点（managed + 待重启 + 草稿已含 rgb）。
    state.get = () => ({ body: managePayload({
      management: mgmt({ authority: 'managed', pending_restart: true,
        draft_profile: { schema: 1, extensions: [
          { kind: 'panel', id: 'shadow_watchers' }, { kind: 'watcher', id: 'rgb', enabled: true },
        ] } }),
    }) });
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    expect(wrapper.find('.note.ok').text()).toContain('已保存，等待重启');
    expect(wrapper.find('.chip.warn').text()).toContain('待重启');
    expect(wrapper.find('.chip.dirty').exists()).toBe(false);
    expect(wrapper.find('.restart-btn').exists()).toBe(false);
    // unchanged 回执：当前选择与启动配置一致，不断言保存文件是否改过。
    state.post = () => ({ body: { ok: true, application: 'unchanged', management: mgmt() } });
    await clickState(wrapper, 'depth', '启用');
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    expect(wrapper.find('.note.ok').text()).toBe('已保存');
    wrapper.unmount();
  });

  it('400 保存失败：显示服务端校验诊断，不写文件的文案原样呈现', async () => {
    const { wrapper, state } = await mountedWith(managePayload());
    await clickState(wrapper, 'rgb', '启用');
    state.post = () => ({ status: 400, body: { error: 'profile 校验失败：watcher 条目 id 未知' } });
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    expect(wrapper.find('.note.err').text()).toContain('保存失败');
    expect(wrapper.find('.note.err').text()).toContain('watcher 条目 id 未知');
    // 失败后草稿保留，修好可再保存。
    state.post = (init?: RequestInit): { status?: number; body?: unknown } => ({
      body: { ok: true, application: 'restart-required', management: { ...mgmt(), draft_profile: JSON.parse(String(init?.body)) as ExtensionProfile } },
    });
    expect(wrapper.find('.save-btn').attributes('disabled')).toBeUndefined();
    wrapper.unmount();
  });
});

describe('插件管理 · 轮询门控与保存时序', () => {
  it('active=false 一次也不请求；切 true 立即读取；切回 false 停轮询', async () => {
    vi.useFakeTimers();
    const { fetchMock } = stubApi();
    const client = new CerebellumClient('/cerebellum');
    const wrapper = mount(ExtensionsManageView, { props: { client, active: false } });
    await flushPromises();
    await vi.advanceTimersByTimeAsync(60000);
    expect(fetchMock).toHaveBeenCalledTimes(0);
    await wrapper.setProps({ active: true });
    await flushPromises();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await wrapper.setProps({ active: false });
    await vi.advanceTimersByTimeAsync(60000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('保存后的新盘点只等旧的在途 GET 结束后才发出（同一时刻一个 GET）', async () => {
    vi.useFakeTimers();
    const { fetchMock, state } = stubApi();
    const wrapper = mountView();
    await flushPromises();
    const getCallCount = () => fetchMock.mock.calls
      .filter((call) => (call[1] as RequestInit | undefined)?.method !== 'POST').length;
    await clickState(wrapper, 'rgb', '启用');
    // 保存前出发的旧 GET 挂起（P2 语境：保存前的慢盘点）。
    let settleOld: ((reply: { body: unknown }) => void) | null = null;
    state.get = (): Promise<{ body: unknown }> => new Promise((resolve) => {
      settleOld = (reply: { body: unknown }) => resolve(reply);
    });
    await vi.advanceTimersByTimeAsync(60000);
    expect(getCallCount()).toBe(2); // 首读 + 挂起的旧 GET
    await wrapper.find('.save-btn').trigger('click');
    await flushPromises();
    // POST 已落盘；新盘点必须等旧 GET 结束——此刻没有第三个 GET。
    expect(fetchMock.mock.calls
      .filter((call) => (call[1] as RequestInit | undefined)?.method === 'POST')).toHaveLength(1);
    expect(getCallCount()).toBe(2);
    // 放行旧 GET（不带保存结果），并把新盘点换成保存后的版本。
    state.get = () => ({ body: managePayload({
      management: mgmt({ authority: 'managed', pending_restart: true,
        draft_profile: { schema: 1, extensions: [
          { kind: 'panel', id: 'shadow_watchers' }, { kind: 'watcher', id: 'rgb', enabled: true },
        ] } }),
    }) });
    settleOld!({ body: managePayload() });
    await flushPromises();
    expect(getCallCount()).toBe(3);
    // 草稿与盘点都取保存后的最新：待重启横幅出现，本地选择保留且不再 dirty。
    expect(wrapper.find('.chip.warn').text()).toContain('待重启');
    expect(stateOf(wrapper, 'rgb')).toBe('启用');
    expect(wrapper.find('.chip.dirty').exists()).toBe(false);
    wrapper.unmount();
  });
});

describe('插件管理 · env 只读', () => {
  it('外部 env 管理：无保存按钮、三态控件禁用、给出只读说明', async () => {
    const { wrapper, fetchMock } = await mountedWith(managePayload({
      management: mgmt({ authority: 'env', writable: false }),
    }));
    expect(wrapper.find('.save-btn').exists()).toBe(false);
    expect(wrapper.find('.read-only').text()).toContain('外部环境变量');
    const buttons = rowById(wrapper, 'rgb').findAll('.tri-btn');
    expect(buttons.every((b) => b.attributes('disabled') !== undefined)).toBe(true);
    expect(wrapper.find('.head-meta').text()).toContain('只读');
    expect(fetchMock.mock.calls.every((call) => (call[1] as RequestInit | undefined)?.method !== 'POST')).toBe(true);
    wrapper.unmount();
  });
});

describe('插件管理 · 类说明与真实语义', () => {
  it('shadow/遥测/MCP 工具集/面板的省略语义如实——统一保存后不回退旧默认', async () => {
    const { wrapper } = await mountedWith(managePayload({
      kinds: [
        { kind: 'shadow-watcher', protocol: null, wired: true },
        { kind: 'telemetry', protocol: null, wired: true },
        { kind: 'mcp-toolset', protocol: null, wired: true },
        { kind: 'panel', protocol: null, wired: true },
      ],
    }));
    const hintOf = (kind: string) => wrapper.find(`.group[data-kind="${kind}"] .hint`).text();
    // 真实消费路径（extensions.py: shadow_profile / client/runtime.py: telemetry
    // manifests / mcp_toolsets.registry_lookup）：统一 profile 下省略即不运行，
    // 旧 manifest/profile 默认只在未采用统一 Profile 时成立。
    expect(hintOf('shadow-watcher')).toContain('只运行启用项');
    expect(hintOf('shadow-watcher')).toContain('全部未配置/禁用则不运行');
    expect(hintOf('telemetry')).toContain('只启动启用的遥测插件');
    expect(hintOf('mcp-toolset')).toContain('平台基础工具保留');
    expect(hintOf('panel')).toContain('管理入口保留');
    for (const kind of ['shadow-watcher', 'telemetry', 'mcp-toolset', 'panel']) {
      expect(hintOf(kind)).not.toContain('沿用旧');
    }
    wrapper.unmount();
  });
});

describe('插件管理 · 修复和重启', () => {
  it('异常筛选与修复只修改草稿，保留其它插件', async () => {
    const draft: ExtensionProfile = { schema: 1, extensions: [
      { kind: 'rap', id: 'removed' }, { kind: 'watcher', id: 'rgb' },
    ] };
    const { wrapper, fetchMock } = await mountedWith(managePayload({
      management: mgmt({ saved_profile: draft, draft_profile: draft, error: 'unknown extension',
        missing_extensions: [{ kind: 'rap', id: 'removed' }] }),
    }));
    await wrapper.get('.filters button').trigger('click');
    expect(wrapper.findAll('.row').map(row => row.get('.name').text())).toEqual(['removed']);
    await wrapper.get('.banner.err button').trigger('click');
    expect(fetchMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(0);
    await wrapper.get('.save-btn').trigger('click');
    await flushPromises();
    const body = JSON.parse(String(fetchMock.mock.calls.find(call => call[1]?.method === 'POST')?.[1]?.body));
    expect(body.extensions).toEqual([{ kind: 'watcher', id: 'rgb' }]);
    wrapper.unmount();
  });

  it('等待新进程的 boot_id 后才确认配置已生效', async () => {
    vi.useFakeTimers();
    const { wrapper, state, fetchMock } = await mountedWith(managePayload({
      management: mgmt({ boot_id: 'old', pending_restart: true, restart_available: true }),
    }));
    state.post = () => ({ status: 202, body: { ok: true, boot_id: 'old' } });
    await wrapper.get('.savebar .restart-btn').trigger('click');
    await wrapper.get('.confirmation .restart-btn').trigger('click');
    await flushPromises();
    expect(fetchMock.mock.calls.find(call => call[1]?.method === 'POST')?.[0])
      .toBe('/cerebellum/api/v1/extensions/restart');
    await vi.advanceTimersByTimeAsync(1500);
    expect(wrapper.emitted('applied')).toBeUndefined();
    state.get = () => ({ body: managePayload({
      management: mgmt({ boot_id: 'new', pending_restart: false, restart_available: true }),
    }) });
    await vi.advanceTimersByTimeAsync(1500);
    expect(wrapper.emitted('applied')).toHaveLength(1);
    expect(wrapper.get('.note.ok').text()).toBe('平台已重启，配置已生效');
    wrapper.unmount();
  });
});
