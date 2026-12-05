import { describe, expect, it } from 'vitest';
import {
  CARD_ID_RE,
  cardAsrConfig,
  canonicalCardForExport,
  cardBadges,
  cardRunPayload,
  flattenCardGroups,
  instructionGuideTexts,
  instructionTexts,
  isHumanWatcher,
  isRulesWatcher,
  parseCardText,
  sanitizeCardGroupParams,
  secretKeysCarried,
  system0CardConfig,
  withWorkspaceRunSettings,
  type TaskCard,
} from '../src/taskCard';

/** 最小合法卡片（与服务端测试同形状：single 指令 + 两组参数）。 */
function makeCard(overrides: Partial<TaskCard> = {}): TaskCard {
  return {
    kind: 'xr-cerebellum-task-card',
    schema_version: 1,
    card_id: 'tc-0123456789abcdef',
    title: '叠毛巾单臂采集',
    purpose: 'collection',
    instruction: { mode: 'single', instruction: '把毛巾叠成三等份' },
    groups: [
      { panel: 'motion', params: { run_mode: 'joint', cycles: 50, recording: true } },
      { panel: 'watcher', params: { watcher_scheme: 'link', confirm_n: 2 } },
    ],
    ...overrides,
  };
}

const CARD_JSON = JSON.stringify(makeCard());

it('links workspace action settings without switching the card device or reusing its installed model', () => {
  const original = makeCard({
    groups: [
      { panel: 'motion', params: { execution_scheme: 'model', vla_backend: 'original', cycles: 50 } },
      { panel: 'system0', params: { system0: 'card-device', master_follow: false } },
    ],
    runtime: { vla_backend_installed: 'installed-original' },
  });
  const linked = withWorkspaceRunSettings(original, [
    { panel: 'Action 方案', params: { execution_scheme: 'model', vla_backend: 'local-action', cycles: 120, master_follow: true } },
    { panel: 'system', params: { system0: 'other-device' } },
  ]);
  expect(system0CardConfig(linked)).toEqual({ selected: 'card-device', master_follow: false });
  expect(cardRunPayload(linked)).toMatchObject({ vla_backend: 'local-action', cycles: 120, master_follow: false });
  expect(cardRunPayload(original)).toMatchObject({ vla_backend: 'installed-original', cycles: 50 });
});

describe('parseCardText', () => {
  it('parses a valid card', () => {
    const result = parseCardText(CARD_JSON);
    expect('card' in result && result.card.card_id).toBe('tc-0123456789abcdef');
  });

  it('rejects empty / non-JSON / non-object with Chinese guidance', () => {
    expect('error' in parseCardText('')).toBe(true);
    expect('error' in parseCardText('不是json')).toBe(true);
    expect('error' in parseCardText('[1,2]')).toBe(true);
  });

  it('checks identity fields: kind / schema_version / card_id / title / purpose / instruction', () => {
    expect('error' in parseCardText(JSON.stringify({ ...makeCard(), kind: 'other' }))).toBe(true);
    expect('error' in parseCardText(JSON.stringify({ ...makeCard(), schema_version: 2 }))).toBe(true);
    expect('error' in parseCardText(JSON.stringify({ ...makeCard(), card_id: 'tc-XYZ' }))).toBe(true);
    expect('error' in parseCardText(JSON.stringify({ ...makeCard(), title: '' }))).toBe(true);
    // 用途词表四档开放后（demo/debug 已合法），词表外的值仍被拒。
    expect('error' in parseCardText(JSON.stringify({ ...makeCard(), purpose: 'smoke-test' }))).toBe(true);
    expect('card' in parseCardText(JSON.stringify({ ...makeCard(), purpose: 'demo' }))).toBe(true);
    expect('card' in parseCardText(JSON.stringify({ ...makeCard(), purpose: 'debug' }))).toBe(true);
    expect('error' in parseCardText(JSON.stringify({ ...makeCard(), instruction: undefined }))).toBe(true);
    expect('error' in parseCardText(JSON.stringify({
      ...makeCard(), instruction: { mode: 'plan' },
    }))).toBe(true);
  });

  it('card id regex matches minted shape', () => {
    expect(CARD_ID_RE.test('tc-0123456789abcdef')).toBe(true);
    expect(CARD_ID_RE.test('tc-0123456789abcde')).toBe(false);
    expect(CARD_ID_RE.test('TC-0123456789ABCDEF')).toBe(false);
  });
});

describe('canonicalCardForExport', () => {
  it('removes the legacy instruction mirror and backfills the motion VLA snapshot', () => {
    const card = makeCard({
      groups: [
        { panel: '指令（队列）文本', params: { mode: 'single', instruction: '重复' } },
        { panel: '运动执行方案', params: { execution_scheme: 'model', vla_backend: 'alternate-vla' } },
      ],
      vla_backend_def: { id: 'alternate-vla', label: 'Alternate VLA', uri: 'ws://vla:1145' },
      runtime: { vla_backend_installed: 'alternate-vla' },
    });
    const out = canonicalCardForExport(card);
    expect(out).not.toHaveProperty('runtime');
    expect((out.groups as Array<{ panel: string }>).map((g) => g.panel))
      .toEqual(['运动执行方案']);
    expect((out.groups as Array<{ params: Record<string, unknown> }>)[0]!.params.vla_backend_config)
      .toEqual(card.vla_backend_def);
  });
});

describe('flattenCardGroups', () => {
  it('merges group params in order (later groups win)', () => {
    const card = makeCard({
      groups: [
        { panel: 'a', params: { cycles: 10, shared: 'first' } },
        { panel: 'b', params: { shared: 'second' } },
      ],
    });
    expect(flattenCardGroups(card)).toEqual({ cycles: 10, shared: 'second' });
  });

  it('skips malformed groups and handles missing groups', () => {
    // 结构识别与 applyImportedConfig 同构：非对象组跳过、params 非对象跳过。
    const card = makeCard({
      groups: [
        { panel: 'a', params: { cycles: 10 } },
        { panel: 'bad', params: 'nope' },
      ] as TaskCard['groups'],
    });
    expect(flattenCardGroups(card)).toEqual({ cycles: 10 });
    expect(flattenCardGroups(makeCard({ groups: undefined }))).toEqual({});
  });
});

describe('cardAsrConfig', () => {
  it('extracts only explicit ASR delivery settings', () => {
    const card = makeCard({
      groups: [
        { panel: 'asr', params: {
          asr_url: 'https://infer.example/infer/asr-1',
          asr_delivery_mode: 'realtime',
          asr_partial_mode: 'ed',
          asr_vad_backend: 'fsmn',
          asr_vad_max_end_silence_time: 800,
        } },
        { panel: 'motion', params: { cycles: 20 } },
      ],
    });
    expect(cardAsrConfig(card)).toEqual({
      asr_url: 'https://infer.example/infer/asr-1',
      asr_delivery_mode: 'realtime',
      asr_partial_mode: 'ed',
      asr_vad_backend: 'fsmn',
      asr_vad_max_end_silence_time: 800,
    });
  });

  it('returns empty when a newer card omits ASR, preserving browser prefs', () => {
    expect(cardAsrConfig(makeCard())).toEqual({});
  });
});

describe('cardBadges', () => {
  it('derives purpose / action / watcher badges', () => {
    expect(cardBadges(makeCard())).toEqual([
      '纯数采', 'Action AI · 支持人工接管', 'Watcher AI 判定',
    ]);
    // 测评 + 人工遥操。
    expect(cardBadges(makeCard({
      purpose: 'evaluation',
      groups: [{ panel: 'motion', params: { execution_scheme: 'manual' } }],
    }))).toEqual(['测评', 'Action 人工遥操', 'Watcher AI 判定']);
    // 演示 / 调试用途徽章（AI 生成时可达）。
    expect(cardBadges(makeCard({ purpose: 'demo' }))[0]).toBe('演示');
    expect(cardBadges(makeCard({ purpose: 'debug' }))[0]).toBe('调试');
    // AI 判定 + 人工辅助覆盖。
    expect(cardBadges(makeCard({
      groups: [{ panel: 'watcher', params: { human_assist: true } }],
    }))[2]).toBe('Watcher AI · 支持人工辅助覆盖');
    // 人工判定（watcher_type 旧 wire 与 watcher_scheme 新键都识别）。
    expect(cardBadges(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_type: 'human' } }],
    }))[2]).toBe('Watcher 人工判定');
    expect(isHumanWatcher({ watcher_scheme: 'human' })).toBe(true);
    // 规则判定（2026-09 建制）：watcher_type / watcher_scheme 双信号；
    // 规则卡没有失败转接管徽章（规则头无模型失败判定）。
    expect(cardBadges(makeCard({
      groups: [{
        panel: 'watcher',
        params: { watcher_scheme: 'rules', home_judge: true, takeover_on_error: true },
      }],
    }))[2]).toBe('Watcher 规则判定');
    expect(cardBadges(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_type: 'rules', home_judge: true } }],
    }))[2]).toBe('Watcher 规则判定');
    // 规则判定 + 人工辅助覆盖（用户定调放宽：规则头同款受理人工辅助）。
    expect(cardBadges(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_scheme: 'rules', home_judge: true, human_assist: true } }],
    }))[2]).toBe('Watcher 规则 · 支持人工辅助覆盖');
    expect(isRulesWatcher({ watcher_type: 'rules' })).toBe(true);
    expect(isRulesWatcher({ watcher_scheme: 'rules' })).toBe(true);
    expect(isRulesWatcher({ watcher_scheme: 'link' })).toBe(false);
    // run_mode 字段已下线(卡片导入时服务端静默剥除旧 run_mode 键)——遗留组内
    // 值不再影响徽章:只剩方案档位/manual 与判定头两路。
    expect(cardBadges(makeCard({
      groups: [{ panel: 'motion', params: { run_mode: 'vla' } }],
    }))).toEqual(['纯数采', 'Action AI · 支持人工接管', 'Watcher AI 判定']);
  });
});

describe('instructionTexts', () => {
  it('single mode joins main + detail', () => {
    expect(instructionTexts(makeCard())).toEqual(['把毛巾叠成三等份']);
    expect(instructionTexts(makeCard({
      instruction: { mode: 'single', task: '叠毛巾', detail: '三等份对齐' },
    }))).toEqual(['叠毛巾（三等份对齐）']);
  });

  it('list mode filters empty steps', () => {
    expect(instructionTexts(makeCard({
      instruction: { mode: 'instruction-list', steps: ['取毛巾', ' ', '叠三等份'] },
    }))).toEqual(['取毛巾', '叠三等份']);
  });

  it('guide mode shows the Plan goal without turning it into a run step', () => {
    expect(instructionGuideTexts(makeCard({
      instruction: { mode: 'instruction-list', task: '整理桌面', steps: ['取物', '归位'] },
    }))).toEqual(['目标：整理桌面', '取物', '归位']);
  });
});

describe('cardRunPayload', () => {
  const opts = { operatorId: 'op-01' };

  it('maps single instruction to {task, detail}', () => {
    const payload = cardRunPayload(makeCard(), opts);
    expect(payload.task).toBe('把毛巾叠成三等份');
    expect(payload.detail).toBeUndefined();
    expect(payload.instructions).toBeUndefined();
  });

  it('maps instruction-list to {instructions}', () => {
    const payload = cardRunPayload(makeCard({
      instruction: { mode: 'instruction-list', task: '完成桌面整理', steps: ['一', '二'] },
    }), opts);
    expect(payload.instructions).toEqual(['一', '二']);
    expect(payload.task).toBe('完成桌面整理');
  });

  it('carries attribution: card_id / operator_id / source', () => {
    const payload = cardRunPayload(makeCard(), opts);
    expect(payload.card_id).toBe('tc-0123456789abcdef');
    expect(payload.operator_id).toBe('op-01');
    expect(payload.source).toBe('webui');
  });

  it('sends flattened params explicitly and strips unset values', () => {
    const payload = cardRunPayload(makeCard({
      groups: [
        { panel: 'watcher', params: {
          watcher_scheme: 'link', confirm_n: null, guard_uri: '',
          enforce_stop: true,
        } },
      ],
    }), opts);
    expect(payload.watcher_scheme).toBe('link');
    expect(payload.enforce_stop).toBe(true);
    expect(payload).not.toHaveProperty('confirm_n');
    expect(payload).not.toHaveProperty('guard_uri');
  });

  it('keeps the VLA audit snapshot in the card but never sends it to /run', () => {
    const payload = cardRunPayload(makeCard({
      groups: [{ panel: '运动执行方案', params: {
        execution_scheme: 'model',
        vla_backend: 'alternate-vla',
        vla_backend_config: {
          id: 'alternate-vla', uri: 'ws://127.0.0.1:1145',
          transport: 'harrix-msgpack',
          profile: { state: { left_key: 'follow1_pos' } },
        },
      } }],
      vla_backend_def: {
        id: 'alternate-vla', uri: 'ws://127.0.0.1:1145',
        transport: 'harrix-msgpack',
      },
    }), opts);
    expect(payload.vla_backend).toBe('alternate-vla');
    expect(payload).not.toHaveProperty('vla_backend_config');
  });

  it('never sends task_id / Hz aliases / grounding_id / asr_* even if smuggled into groups', () => {
    const payload = cardRunPayload(makeCard({
      groups: [{
        panel: 'watcher',
        params: {
          task_id: 'run-evil', judge_hz: 5, input_hz: 20, grounding_id: 'g1',
          asr_enabled: true, asr_url: 'http://asr',
          asr_delivery_mode: 'realtime', asr_vad_max_end_silence_time: 800,
        },
      }],
    }), opts);
    for (const key of ['task_id', 'judge_hz', 'input_hz', 'grounding_id',
      'asr_enabled', 'asr_url']) {
      expect(payload).not.toHaveProperty(key);
    }
    expect(payload).not.toHaveProperty('asr_delivery_mode');
    expect(payload).not.toHaveProperty('asr_vad_max_end_silence_time');
  });

  it('keeps the instruction block authoritative over smuggled group fields', () => {
    const payload = cardRunPayload(makeCard({
      instruction: { mode: 'instruction-list', task: '总目标', steps: ['第一步', '第二步'] },
      groups: [{ panel: 'legacy', params: {
        task: '伪造目标', detail: '伪造细节', instructions: ['伪造步骤'],
        card_id: 'tc-deadbeefdeadbeef', source: 'evil',
      } }],
    }), opts);
    expect(payload.task).toBe('总目标');
    expect(payload.instructions).toEqual(['第一步', '第二步']);
    expect(payload.detail).toBeUndefined();
    expect(payload.card_id).toBe('tc-0123456789abcdef');
    expect(payload.source).toBe('webui');
  });

  it('keeps System 0 machine keys out of /run while preserving master_follow', () => {
    const card = makeCard({
      groups: [{
        panel: 'system0',
        params: {
          system0: 'dual-arm-master-slave',
          gripper_reverse: true,
          master_follow: true,
        },
      }],
    });
    const payload = cardRunPayload(card, opts);
    expect(payload).not.toHaveProperty('system0');
    expect(payload).not.toHaveProperty('gripper_reverse');
    expect(payload.master_follow).toBe(true);
    expect(system0CardConfig(card)).toEqual({
      selected: 'dual-arm-master-slave',
      gripper_reverse: true,
      master_follow: true,
    });
  });

  it('reads selected/top-level System 0 compatibility spellings without flattening them', () => {
    expect(system0CardConfig(makeCard({
      groups: [{
        panel: 'System 0 执行层',
        params: { selected: 'mana-env', gripper_reverse: false, master_follow: false },
      }],
    }))).toEqual({ selected: 'mana-env', gripper_reverse: false, master_follow: false });
    expect(system0CardConfig(makeCard({
      groups: [{ title: 'system0', params: { system0: 'mana-env' } }] as unknown as TaskCard['groups'],
    }))).toEqual({ selected: 'mana-env' });
    expect(system0CardConfig({
      ...makeCard({ groups: [] }),
      system0: { selected: 'dual-arm-master-slave', gripper_reverse: true },
    } as TaskCard)).toEqual({ selected: 'dual-arm-master-slave', gripper_reverse: true });
  });

  it('passes through card-carried vlm_api_key; session input overrides; absent = env chain', () => {
    // 卡片未带密钥且会话未输入 → 不发，走部署 env 链。
    const base = cardRunPayload(makeCard(), opts);
    expect(base).not.toHaveProperty('vlm_api_key');
    // 卡片显式携带密钥（VLM 方案交付通道）→ 原样随 /run。
    const cardKey = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher_vlm', params: { vlm_api_key: 'card-secret' } }],
    }), opts);
    expect(cardKey.vlm_api_key).toBe('card-secret');
    // 会话一次性输入优先于卡内值。
    const withKey = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher_vlm', params: { vlm_api_key: 'card-secret' } }],
    }), { ...opts, vlmApiKey: ' k3-secret ' });
    expect(withKey.vlm_api_key).toBe('k3-secret');
  });

  it('guards human_assist: human judge forces false; AI keeps card value', () => {
    const human = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_type: 'human', human_assist: true } }],
    }), opts);
    expect(human.human_assist).toBe(false);
    const ai = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher', params: { human_assist: true } }],
    }), opts);
    expect(ai.human_assist).toBe(true);
    const rules = makeCard({ groups: [{ panel: 'watcher', params: { watcher_scheme: 'rules' } }] });
    expect(cardRunPayload(rules, opts)).not.toHaveProperty('human_assist');
    const rulesOptOut = makeCard({
      groups: [{ panel: 'watcher', params: { watcher_scheme: 'rules', human_assist: false } }],
    });
    expect(cardRunPayload(rulesOptOut, opts).human_assist).toBe(false);
  });

  it('guards rules watcher: assist kept, takeover forced false, home_judge kept (判定来源)', () => {
    // 用户定调放宽（规则也可人工辅助）：规则卡的人工辅助位直发——规则头与
    // Link 同款受理人工辅助覆盖（服务端 run_request 已松绑）；失败转接管仍
    // 为 Link 专属（规则头没有模型失败判定可转）。
    const rules = cardRunPayload(makeCard({
      groups: [{
        panel: 'watcher',
        params: { watcher_type: 'rules', human_assist: true, takeover_on_error: true, home_judge: true },
      }],
    }), opts);
    expect(rules.human_assist).toBe(true);
    expect(rules.takeover_on_error).toBe(false);
    expect(rules.home_judge).toBe(true);
    // 人工判定卡：归位判断（规则兜底）不带——服务端对显式 human+home_judge 400。
    const human = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_type: 'human', home_judge: true } }],
    }), opts);
    expect(human.home_judge).toBe(false);
    // Link 卡：规则兜底照旧带发。
    const link = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_scheme: 'link', home_judge: true } }],
    }), opts);
    expect(link.home_judge).toBe(true);
  });

  it('guards motion_judge: rules card keeps, Link/human forces false (2026-10)', () => {
    // 无运动判失败仅规则判定方案支持（服务端对非规则方案显式 true 教学
    // 400）——规则卡照发原值与判定时长（失败判定规则），Link/人工卡恒发 false。
    const rules = cardRunPayload(makeCard({
      groups: [{
        panel: 'watcher',
        params: { watcher_type: 'rules', home_judge: true, motion_judge: true, motion_judge_timeout_s: 15 },
      }],
    }), opts);
    expect(rules.motion_judge).toBe(true);
    expect(rules.motion_judge_timeout_s).toBe(15);
    const link = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_scheme: 'link', motion_judge: true } }],
    }), opts);
    expect(link.motion_judge).toBe(false);
    const human = cardRunPayload(makeCard({
      groups: [{ panel: 'watcher', params: { watcher_type: 'human', motion_judge: true } }],
    }), opts);
    expect(human.motion_judge).toBe(false);
  });

  it('legacy long_lane maps to the default bridge lane (2026-10 redesign)', () => {
    // 旧布尔 long_lane 单键在旧链上是静默无操作（旧默认即桥）：按服务端
    // 遗留映射一律落「通讯开、内置关」，旧键不再随发（新旧同存 400 教学）。
    const off = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: { mid_lane: false, long_lane: true } }],
    }), opts);
    expect(off.long_memory_bridge).toBe(true);
    expect(off.long_memory_builtin).toBeUndefined();
    expect(off.long_lane).toBeUndefined();
    const on = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: { mid_lane: true, long_lane: true } }],
    }), opts);
    expect(on.long_memory_bridge).toBe(true);
    expect(on.long_memory_builtin).toBeUndefined();
    expect(on.long_lane).toBeUndefined();
  });

  it('Monitor 与长期两路互不强制（2026-10：进程内车道退役，监视不再压键）', () => {
    // 监视开着照常工作；旧长期伴生键按遗留映射转新键（桥），不再因
    // monitor=mid_term 被压 false。
    const payload = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: {
        monitor: 'mid_term',
        monitor_params: { mid_term_s: 12, watch_rules: '看到小兔子出现要通知' },
        long_lane: true,
      } }],
    }), opts);
    expect(payload.monitor).toBe('mid_term');
    expect(payload.monitor_params).toEqual({
      mid_term_s: 12, watch_rules: '看到小兔子出现要通知',
    });
    expect(payload.long_memory_bridge).toBe(true);
    expect(payload.long_lane).toBeUndefined();
    // monitor=none 的卡同理（桥与监视无关）。
    const settled = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: { monitor: 'none', long_lane: true } }],
    }), opts);
    expect(settled.long_memory_bridge).toBe(true);
  });

  it('builtin 内置 = 选择 Monitor 输出的内容：开着即点亮监视（2026-10 重设计）', () => {
    // 旧三档 builtin → 内置开 + 通讯关；监视被点亮（镜像 RunForm 的 watch
    // 先行归一——服务端对显式 builtin + monitor=none 400 教学）。
    const payload = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: {
        monitor: 'mid_term',
        long_memory_mode: 'builtin',
        long_lane: true,
      } }],
    }), opts);
    expect(payload.long_memory_bridge).toBe(false);
    expect(payload.long_memory_builtin).toBe(true);
    expect(payload.monitor).toBe('mid_term');
    expect(payload.long_memory_mode).toBeUndefined();
    expect(payload.long_lane).toBeUndefined();
    // 卡片点名 monitor=none 也一样：内置的定义就是 Monitor 的输出。
    const settled = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: {
        monitor: 'none', long_memory_mode: 'builtin', long_lane: true,
      } }],
    }), opts);
    expect(settled.long_memory_builtin).toBe(true);
    expect(settled.long_memory_bridge).toBe(false);
    expect(settled.monitor).toBe('mid_term');
  });

  it('两路新键直发并保留 monitor 原值（都开 = 都进上下文）', () => {
    const both = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: {
        long_memory_bridge: true,
        long_memory_builtin: true,
      } }],
    }), opts);
    expect(both.long_memory_bridge).toBe(true);
    expect(both.long_memory_builtin).toBe(true);
    // 新键在场时旧键不再迁移，但照旧删（不吃新旧同存 400）。
    const mixed = cardRunPayload(makeCard({
      groups: [{ panel: 'memory', params: {
        long_memory_bridge: false,
        long_memory_mode: 'off',
        long_lane: true,
      } }],
    }), opts);
    expect(mixed.long_memory_bridge).toBe(false);
    expect(mixed.long_memory_builtin).toBeUndefined();
    expect(mixed.long_memory_mode).toBeUndefined();
    expect(mixed.long_lane).toBeUndefined();
  });

  it('uses the installed VLA id and keeps platform LLM fields out of /run', () => {
    const card = makeCard({
      groups: [{ panel: 'motion', params: {
        vla_backend: 'legacy-vla',
        llm_base_url: 'http://k3:8000/v1',
        llm_model: 'k3-task-assist',
        llm_api_key: 'do-not-send',
        takeover_reason_toast: true,
        takeover_reason_auto_send: false,
      } }],
      vla_backend_def: {
        id: 'portable-vla', label: 'Portable VLA', uri: 'ws://vla:1',
      },
      runtime: { vla_backend_installed: 'portable-vla' },
    });
    const payload = cardRunPayload(card, opts);
    expect(payload.vla_backend).toBe('portable-vla');
    for (const key of ['llm_base_url', 'llm_model', 'llm_api_key',
      'takeover_reason_toast', 'takeover_reason_auto_send']) {
      expect(payload).not.toHaveProperty(key);
    }
  });

  it('no longer normalizes retired guard backends (server rejects them with 400)', () => {
    // Guard V4/Shadow 判定头已整链移除：旧卡携带的非法 backend 不再被前端
    // 迁移/normalize——卡片原样显式发送，由服务端 REMOVED_RUN_FIELDS 兜底 400。
    const card = makeCard({
      groups: [{ panel: 'watcher', params: {
        watcher_type: 'vlm',
        watcher_scheme: 'link',
        watcher_backend: 'guard_v4',
        watcher_states: ['mistake'],
        correction: true,
        mistake_confirm_n: 99,
        mid_lane: true,
        long_lane: true,
        long_memory_mode: 'builtin',
        watcher_params: { custom_guard_flag: 'keep-me' },
      } }],
    });
    const payload = cardRunPayload(card, opts);
    expect(payload.watcher_backend).toBe('guard_v4');
    expect(payload.watcher_states).toEqual(['mistake']);
    expect(payload.correction).toBe(true);
    expect(payload.watcher_params).toEqual({ custom_guard_flag: 'keep-me' });
  });

  it('no longer recognizes legacy guard scheme ids (passed through as-is)', () => {
    const card = makeCard({
      groups: [{ panel: 'watcher', params: {
        watcher_scheme: 'guard_v4',
        watcher_states: ['mistake'],
        correction: true,
        long_memory_mode: 'builtin',
        mid_lane: true,
        long_lane: true,
      } }],
    });
    const payload = cardRunPayload(card, opts);
    expect(payload.watcher_scheme).toBe('guard_v4');
    expect(payload.watcher_states).toEqual(['mistake']);
    expect(payload.correction).toBe(true);
    // 长期记忆旧三档键照常按遗留映射转新键（与 Guard 无关的既有规则）。
    expect(payload.long_memory_builtin).toBe(true);
    expect(payload.long_memory_bridge).toBe(false);
    expect(payload.monitor).toBe('mid_term');
    expect(payload.long_lane).toBeUndefined();
  });
});

describe('sanitizeCardGroupParams', () => {
  it('keeps secret keys when set (explicit delivery channel), drops blank ones', () => {
    // 「用了谁，导出谁」：VLM 方案组里填了的密钥随卡走；空串密钥=未填不进卡。
    const out = sanitizeCardGroupParams({
      vlm_base_url: 'http://vlm', vlm_model: 'kimi-k3',
      vlm_api_key: 'k3-secret', llm_api_key: '',
    });
    expect(out).toEqual({
      vlm_base_url: 'http://vlm', vlm_model: 'kimi-k3', vlm_api_key: 'k3-secret',
    });
  });

  it('drops unset values (null / undefined / blank string), keeps real values', () => {
    const out = sanitizeCardGroupParams({
      confirm_n: null, guard_uri: '', enforce_stop: false, cycles: 0,
      undef: undefined,
    });
    expect(out).toEqual({ enforce_stop: false, cycles: 0 });
  });

  it('returns empty object when the whole group is unset (group must be dropped by caller)', () => {
    expect(sanitizeCardGroupParams({ vlm_base_url: '', vlm_api_key: '' })).toEqual({});
  });
});

describe('secretKeysCarried', () => {
  it('reports only secret keys with actual values (blank key = not carried)', () => {
    expect(secretKeysCarried({
      vlm_base_url: 'http://vlm', vlm_api_key: 'k3', llm_api_key: '',
    })).toEqual(['vlm_api_key']);
    expect(secretKeysCarried({ vlm_api_key: '' })).toEqual([]);
    expect(secretKeysCarried({})).toEqual([]);
  });
});
