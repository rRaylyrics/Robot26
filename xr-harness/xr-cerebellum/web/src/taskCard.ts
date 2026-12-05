/**
 * 任务卡片同源纯函数模块——专业模式导入与执行模式发车共用的「卡片 → 运行」底座。
 *
 * 同源不同展示（用户定调的架构概念）：专业模式 RunForm 与执行模式
 * CollectorConsole 呈现不同，但配置模型与载荷组装规则必须是同一份。本模块
 * 承载公共的那一份：
 *   - parseCardText：粘贴文本 → 卡片对象（客户端快速结构校验，中文报错；
 *     完整规则以服务端 task_cards.sanitize_card 为准，此处只拦「明显不是卡」，
 *     让粘贴错误在本地立刻可见，不发网络）；
 *   - flattenCardGroups：groups → 平铺参数表（RunForm.applyCardToForm 的
 *     反向拍平端：各组 params 顺序 Object.assign）；
 *   - cardBadges：任务指南徽章推导（用途 · Action 执行者 · Watcher 判定者）；
 *   - cardRunPayload：卡片 → /run 载荷（与 RunForm.submit 的组装规则同源，
 *     但执行模式有自己的纪律，见 buildRunPayload 的注释）。
 *
 * 纯函数、无 Vue/网络依赖——可在任何组件与 vitest 中直接使用。
 */

/** 卡片身份常量（与服务端 task_cards.py 同源；漂移由后端测试冻结）。 */
export const CARD_KIND = 'xr-cerebellum-task-card';
export const CARD_SCHEMA_VERSION = 1;
export const CARD_ID_RE = /^tc-[0-9a-f]{16}$/;

/**
 * 卡片用途四档（与服务端 task_cards.CARD_PURPOSES 同源，词表漂移由后端测试冻结）：
 *   - collection 纯数采：采可复现过程数据；
 *   - evaluation 测评：评模型/平台能力；
 *   - demo 演示：给人演示平台功能与作业流程，任务本身只是示例；
 *   - debug 调试：验证某功能/复现排查某个问题，数据价值次要。
 */
export type TaskCardPurpose = 'collection' | 'evaluation' | 'demo' | 'debug';

/** 用途 → 中文徽章/筛选文案（卡片列表、任务指南、生成对话框共用同一份）。 */
export const CARD_PURPOSE_LABELS: Record<TaskCardPurpose, string> = {
  collection: '纯数采',
  evaluation: '测评',
  demo: '演示',
  debug: '调试',
};
export type TaskCardType = 'experience' | 'skill' | 'workflow' | 'preset';
export const CARD_TYPE_LABELS: Record<TaskCardType, string> = {
  experience: '经验', skill: '技能', workflow: '编排', preset: '预设',
};
export function normalizeCardTags(raw: unknown): string[] {
  const values = Array.isArray(raw) ? raw : String(raw ?? '').split(/[,，\n;；]+/);
  const out: string[] = []; const seen = new Set<string>();
  for (const value of values) {
    if (typeof value !== 'string') continue;
    const tag = value.trim().replace(/^#+/, '').replace(/\s+/g, ' ');
    if (!tag || tag.length > 48) continue;
    const key = tag.toLocaleLowerCase();
    if (!seen.has(key) && out.length < 24) { seen.add(key); out.push(tag); }
  }
  return out;
}

/** 用途词表校验（parseCardText 与 AI 建议回填共用）。 */
export function isCardPurpose(value: unknown): value is TaskCardPurpose {
  return value === 'collection' || value === 'evaluation'
    || value === 'demo' || value === 'debug';
}

export interface TaskCardInstruction {
  mode: 'single' | 'instruction-list';
  /** single 形态：主指令（与 task 至少其一）。 */
  instruction?: string;
  /** 结构化任务名：single 的任务名或 Plan 的 episode-level 总目标。 */
  task?: string;
  /** single 形态：任务级补充说明（Task + 当前 L1）。 */
  detail?: string;
  /** instruction-list 形态：1~20 条子步序列（Plan）。 */
  steps?: string[];
}

export interface TaskCardGroup {
  panel: string;
  params: Record<string, unknown>;
}

/**
 * System 0 is a machine-level endpoint rather than a normal /run setting.
 * Cards written by the current WebUI store the endpoint id as `system0` in a
 * dedicated `panel: "system0"` group; `selected` and a top-level object are
 * accepted as compatibility spellings for cards produced by older/newer
 * clients.  Consumers should use the canonical `selected` value below and
 * send it through CerebellumClient.saveSystem0, never through /run.
 */
export interface TaskCardSystem0Config {
  selected?: string;
  gripper_reverse?: boolean;
  /** 主从臂跟随是 System 0 面板中的运行时开关，加载卡片时必须通过
   * /master_follow 真正应用，不能只作为下一次 /run 的普通表单值。 */
  master_follow?: boolean;
}

export interface TaskCard {
  kind: typeof CARD_KIND;
  schema_version: number;
  card_id: string;
  created_by?: string;
  created_at_unix_ms?: number;
  updated_at_unix_ms?: number;
  title: string;
  summary?: string;
  purpose: TaskCardPurpose;
  card_type?: TaskCardType;
  tags?: string[];
  instruction: TaskCardInstruction;
  /** 注册表驱动的参数分组（缺省 = 用本机平台默认）。 */
  groups?: TaskCardGroup[];
  /** VLA 后端条目定义（随卡安装进注册表）。 */
  vla_backend_def?: Record<string, unknown>;
  collector_notes?: string;
  /** 服务端安装段（仅服务端副本有；导出文本剥离）。 */
  runtime?: { vla_backend_installed?: string; [key: string]: unknown };
}

export type ParseCardResult = { card: TaskCard } | { error: string };

/** 卡片摘要（GET /cards 列表项；服务端 task_cards.list_cards 的字段子集）。 */
export interface TaskCardSummary {
  card_id: string;
  title: string;
  summary: string;
  purpose: TaskCardPurpose;
  card_type?: TaskCardType;
  tags: string[];
  created_by: string;
  created_at_unix_ms?: number;
  updated_at_unix_ms?: number;
  /** 分组拍平出的关键值（缺省组不进摘要）。 */
  run_mode?: string;
  vla_backend?: string;
  execution_scheme?: string;
  watcher_scheme?: string;
  instruction_mode: string;
  instruction_step_count?: number;
  instruction_preview?: string[];
  has_vla_backend_def: boolean;
  /** Non-secret VLA metadata for list/visual cards (full definition is in GET /cards). */
  vla_backend_id?: string;
  vla_backend_label?: string;
  vla_backend_uri?: string;
  vla_transport?: string;
  vla_backend_notes?: string;
  vla_backend_description?: string;
  vla_backend_version?: string;
  vla_backend_capabilities?: string[] | Record<string, unknown>;
  vla_image_passing_mode?: string;
  vla_action_horizon?: number;
  vla_skip_first_step?: boolean;
  vla_view_count?: number;
  vla_pose?: string;
}

/** 新建卡片的草稿形态：身份字段（kind/schema_version/card_id/时间戳/runtime）
 * 由服务端补齐——导入文本必须自带 card_id，新建由服务端铸造。 */
export type TaskCardDraft = Omit<
  TaskCard,
  'kind' | 'schema_version' | 'card_id'
  | 'created_at_unix_ms' | 'updated_at_unix_ms' | 'runtime'
>;

/** suggest-title 请求体：任务要求 + 可选的会话一次性模型配置。 */
export interface SuggestTitleRequest {
  instruction: string;
  /** 保留单指令 / Plan 语义，便于文案按步骤生成采集提醒。 */
  instruction_mode?: 'single' | 'instruction-list';
  instruction_steps?: string[];
  purpose?: string;
  groups?: TaskCardGroup[];
  /** 当前卡片会随卡安装的 VLA 定义（不含密钥）。 */
  vla_backend_def?: Record<string, unknown>;
  /** 需求速记：用户用自然语言（或语音转写）随手描述的任务背景与意图；
   *  非空时是理解这张卡片的最高优先级信息，且可顶替 instruction 的必填性。 */
  user_brief?: string;
  /** 已填写的文案；非空时平台把本次调用视为 AI 润色而非从零生成。 */
  draft_title?: string;
  draft_summary?: string;
  draft_notes?: string;
}

/** AI 生成/优化卡片文案的回包：文案三件套 + AI 判定的用途（词表外由服务端
 *  回落请求档位；前端只在用户未手动选过用途时采用）。 */
export interface SuggestTitleResult {
  title: string;
  summary: string;
  collector_notes?: string;
  purpose?: TaskCardPurpose;
  card_type?: TaskCardType;
  tags?: string[];
}

/** AI 辅助填报请求：内容字段可以是不完整草稿，平台只生成建议。 */
export interface TaskAssistRequest {
  user_brief?: string;
  mode?: 'single' | 'instruction-list';
  instruction_mode?: 'single' | 'instruction-list';
  instruction?: string;
  task?: string;
  detail?: string;
  steps?: string[];
  purpose?: TaskCardPurpose | string;
  groups?: TaskCardGroup[];
  vla_backend_def?: Record<string, unknown>;
}

/** 一个配置核对建议。value 是当前/建议值的机器可读投影，choice/reason 给人看；
 * 这是 advisory 数据，应用任务助手时不会自动写入运行或安全开关。 */
export interface TaskAssistSettingRecommendation {
  section: 'settings' | 'system' | 'execution' | 'watcher' | 'xr' | 'system0' | string;
  label: string;
  key: string;
  value?: string | number | boolean | null;
  choice: string;
  reason: string;
}

export interface TaskAssistRecommendations {
  mode: {
    value: 'single' | 'instruction-list';
    label: string;
    reason: string;
  };
  instruction_hint: string;
  settings: TaskAssistSettingRecommendation[];
  /** Local card summaries used as patterns; never full card prompts or secrets. */
  references: TaskCardSummary[];
}

/** 服务端严格清洗后的文字填报建议；硬件/安全参数不在返回类型内。
 * recommendations 只读展示配置核对路径，不会被「应用」动作写回。 */
export interface TaskAssistSuggestion {
  schema_version: number;
  source: 'xr-harness-ai' | string;
  mode: 'single' | 'instruction-list';
  instruction: string;
  task: string;
  detail: string;
  steps: string[];
  title: string;
  summary: string;
  collector_notes: string;
  purpose: TaskCardPurpose;
  warnings: string[];
  recommendations?: TaskAssistRecommendations;
}

/**
 * 卡片端点的最小客户端接口。批次一的组件（TaskCardDialog / CollectorConsole）
 * 经 props 注入此接口；批次二在 api.ts 的 CerebellumClient 上落真实实现——
 * 组件代码不因接线先后而返工。
 */
export interface TaskCardsApi {
  /** 卡片摘要列表（updated_at 倒序）。 */
  list(options?: TaskCardSearchOptions): Promise<TaskCardSummary[]>;
  /** 单卡全文（含服务端 runtime 安装段；不存在返回 null）。 */
  get(cardId: string): Promise<TaskCard | null>;
  /** 粘贴导入：整卡校验 + 判定任务/VLA 后端一键安装；幂等（同 ID 同内容 no-op）。 */
  importText(text: string): Promise<{ card: TaskCard; imported: boolean }>;
  /** 新建（服务端补 card_id/created_by/时间戳）。 */
  create(draft: TaskCardDraft): Promise<TaskCard>;
  /** 编辑已保存卡片（card_id 不变；服务端重新校验并安装依赖）。 */
  update(card: TaskCard): Promise<TaskCard>;
  /** 删除库内卡片（仅专业模式暴露入口；404 = 已不存在，视为删除成功）。 */
  remove(cardId: string): Promise<void>;
  /** LLM 生成/优化标题/摘要/注意事项/用途（未配置 400 / 调用失败 502——文案见服务端）。 */
  suggestTitle(req: SuggestTitleRequest): Promise<SuggestTitleResult>;
  /** AI 辅助整理任务文字与 Plan；不修改运行/安全开关。 */
  assistTask(req: TaskAssistRequest): Promise<TaskAssistSuggestion>;
}

export interface TaskCardSearchOptions {
  query?: string; tags?: string[]; card_type?: TaskCardType | string;
  purpose?: TaskCardPurpose | string; match?: 'all' | 'any'; limit?: number;
}

/**
 * 粘贴文本 → 卡片对象：JSON 解析 + 身份字段快查。
 * 只拦「明显不是本平台卡片」，逐项中文报错；数值域/键白名单等完整校验在
 * 服务端 sanitize_card（导入端点 400 才是权威）。
 */
export function parseCardText(text: string): ParseCardResult {
  const trimmed = (text ?? '').trim();
  if (!trimmed) return { error: '请粘贴任务卡片文本（复制自专业模式「生成卡片」）。' };
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return { error: '不是合法的 JSON——请粘贴卡片全文（复制时勿截断）。' };
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { error: 'JSON 顶层不是卡片对象。' };
  }
  const raw = parsed as Record<string, unknown>;
  if (raw.kind !== CARD_KIND) {
    return { error: `这不是任务卡片（kind 应为 ${CARD_KIND}）。` };
  }
  if (raw.schema_version !== CARD_SCHEMA_VERSION) {
    return { error: `卡片 schema_version 需为 ${CARD_SCHEMA_VERSION}（收到 ${String(raw.schema_version)}）；更高版本来自未来平台，请先升级小脑。` };
  }
  if (typeof raw.card_id !== 'string' || !CARD_ID_RE.test(raw.card_id)) {
    return { error: 'card_id 不合法（需 ^tc-[0-9a-f]{16}$）——请粘贴完整卡片文本。' };
  }
  if (typeof raw.title !== 'string' || !raw.title.trim()) {
    return { error: '卡片缺少 title。' };
  }
  if (!isCardPurpose(raw.purpose)) {
    return { error: '卡片 purpose 需为 collection（纯数采）/ evaluation（测评）/ demo（演示）/ debug（调试）。' };
  }
  const instruction = raw.instruction;
  if (instruction === null || typeof instruction !== 'object'
    || Array.isArray(instruction)) {
    return { error: '卡片缺少 instruction（指令块）。' };
  }
  const mode = (instruction as Record<string, unknown>).mode;
  if (mode !== 'single' && mode !== 'instruction-list') {
    return { error: '卡片 instruction.mode 需为 single 或 instruction-list。' };
  }
  return { card: raw as unknown as TaskCard };
}

/**
 * groups → 平铺参数表。按数组顺序 Object.assign 各组 params（后组覆盖前组
 * 同名键），非对象组跳过。专业模式整卡回填（RunForm.applyCardToForm）与执行
 * 模式发车（buildRunPayload）都从这里拿同一份平铺。
 */
export function flattenCardGroups(card: TaskCard): Record<string, unknown> {
  const flat: Record<string, unknown> = {};
  for (const group of card.groups ?? []) {
    if (group !== null && typeof group === 'object') {
      const params = (group as TaskCardGroup).params;
      if (params !== null && typeof params === 'object' && !Array.isArray(params)) {
        Object.assign(flat, params);
      }
    }
  }
  return flat;
}

/**
 * Make an execution-only view of a task card with the run settings from the workspace.
 * A configured device, its gripper, and its follow confirmation still belong to the card.
 */
export function withWorkspaceRunSettings(card: TaskCard, workspace: TaskCardGroup[]): TaskCard {
  if (!workspace.length) return card;
  const deviceKeys = new Set(['system0', 'selected', 'gripper_reverse', 'scene', 'master_follow']);
  const groups = workspace.map(group => ({
    panel: group.panel,
    params: Object.fromEntries(Object.entries(group.params).filter(([key]) => !deviceKeys.has(key))),
  }));
  const keys = new Set(groups.flatMap(group => Object.keys(group.params)));
  // The canonical workspace pair supersedes the old board-memory aliases.
  for (const key of [
    'long_lane', 'long_memory_mode', 'mid_lane', 'memory',
    'monitor_vlm_base_url', 'monitor_vlm_model', 'monitor_vlm_api_key',
    'long_memory_bridge', 'long_memory_builtin', 'mid_term_s', 'long_term_midterms',
    'home_judge_settle_s', 'home_judge_tolerance_deg', 'home_judge_pos_tol_m', 'motion_judge_timeout_s',
  ]) keys.add(key);
  const retained = (card.groups ?? []).map(group => ({
    ...group, params: Object.fromEntries(Object.entries(group?.params ?? {}).filter(([key]) => !keys.has(key))),
  })).filter(group => Object.keys(group.params).length);
  const model = groups.find(group => Object.hasOwn(group.params, 'vla_backend'))?.params.vla_backend_config;
  return {
    ...card,
    groups: [...retained, ...groups],
    vla_backend_def: model && typeof model === 'object' && !Array.isArray(model) ? model as Record<string, unknown> : undefined,
    runtime: card.runtime ? { ...card.runtime, vla_backend_installed: undefined } : undefined,
  };
}

/**
 * Read a card's System 0 machine configuration without merging it into the
 * ordinary settings table.  A missing/empty group means "keep this machine's
 * current System 0"; this is intentional so cards made by older servers stay
 * usable.  Invalid scalar values are ignored here and remain subject to the
 * /system0 endpoint's authoritative validation when a consumer applies them.
 */
export function system0CardConfig(card: TaskCard): TaskCardSystem0Config | null {
  const readParams = (raw: unknown): TaskCardSystem0Config | null => {
    if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const params = raw as Record<string, unknown>;
    const selectedRaw = params.selected ?? params.system0;
    const out: TaskCardSystem0Config = {};
    if (typeof selectedRaw === 'string' && selectedRaw.trim()) {
      out.selected = selectedRaw.trim();
    }
    if (typeof params.gripper_reverse === 'boolean') {
      out.gripper_reverse = params.gripper_reverse;
    }
    if (typeof params.master_follow === 'boolean') {
      out.master_follow = params.master_follow;
    }
    return Object.keys(out).length ? out : null;
  };

  for (const group of card.groups ?? []) {
    if (group === null || typeof group !== 'object') continue;
    // Older export envelopes used `title` instead of `panel`; the server
    // accepts both spellings, so keep the reader equally tolerant.
    const groupRecord = group as TaskCardGroup & { title?: unknown };
    const panel = String(groupRecord.panel || groupRecord.title || '').trim()
      .toLowerCase().replace(/[\s_-]+/g, '');
    if (panel === 'system0' || panel === 'system0执行层') {
      const config = readParams(groupRecord.params);
      if (config) return config;
    }
  }

  // Keep a narrow forward/backward-compatibility escape hatch for a card that
  // carries System 0 at top level.  The normal exporter never emits this form.
  const topLevel = (card as unknown as Record<string, unknown>).system0;
  if (typeof topLevel === 'string' && topLevel.trim()) {
    return { selected: topLevel.trim() };
  }
  return readParams(topLevel);
}

/** 判定者是人工吗（旧 wire watcher_type 与新 watcher_scheme 双信号）。 */
export function isHumanWatcher(flat: Record<string, unknown>): boolean {
  return flat.watcher_type === 'human' || flat.watcher_scheme === 'human';
}

/** 判定者是规则判定头吗（watcher_type/scheme 双信号；规则 = 启用规则逐拍
 *  核对，当前唯一规则 = 归位判断）。 */
export function isRulesWatcher(flat: Record<string, unknown>): boolean {
  return flat.watcher_type === 'rules' || flat.watcher_scheme === 'rules';
}

/**
 * 任务指南徽章：用途 · Action 执行者 · Watcher 判定者。
 * 徽章告诉执行员「这一轮里我要做什么」：
 *   - Action 人工遥操 = 机械臂由操作员驱动（manual）；
 *   - Action AI = 模型执行，支持人工接管（模型卡住时可按接管按钮）；
 *   - Watcher 人工判定 = 完成与否由操作员点击；AI/规则 = 自动判定，
 *     开了人工辅助时人可直接覆盖自动判定（如卡在 ongoing 实际已完成）；
 *   - Watcher 规则判定 = 不调模型，归位规则触发即完成。
 */
export function cardBadges(card: TaskCard): string[] {
  const flat = flattenCardGroups(card);
  const badges: string[] = [CARD_PURPOSE_LABELS[card.purpose] ?? card.purpose];
  // run_mode 字段已下线(卡片库残留的 run_mode 键由服务端导入清洗时静默剥除),
  // 徽章只看方案档位:manual=人工遥操,model=AI 链路。
  if (flat.execution_scheme === 'manual') {
    badges.push('Action 人工遥操');
  } else {
    badges.push('Action AI · 支持人工接管');
  }
  if (isHumanWatcher(flat)) {
    badges.push('Watcher 人工判定');
  } else if (isRulesWatcher(flat)) {
    badges.push(flat.human_assist === true
      ? 'Watcher 规则 · 支持人工辅助覆盖'
      : 'Watcher 规则判定');
  } else {
    badges.push(flat.human_assist === true ? 'Watcher AI · 支持人工辅助覆盖' : 'Watcher AI 判定');
    // 失败转接管：AI 判定失败不自动停机，按接管设定转人工接管。
    if (flat.takeover_on_error === true) badges.push('失败转接管');
  }
  return badges;
}

/**
 * 指南展示的步骤文本：instruction-list = 子步序列；single = 单条主指令
 * （detail 作为补充说明拼在主指令后，执行员看到的是完整一句任务要求）。
 */
export function instructionTexts(card: TaskCard): string[] {
  const block = card.instruction ?? { mode: 'single' };
  if (block.mode === 'instruction-list') {
    return (block.steps ?? []).filter((s): s is string => typeof s === 'string' && !!s.trim());
  }
  const main = (block.instruction ?? block.task ?? '').toString().trim();
  const detail = (block.detail ?? '').toString().trim();
  if (main && detail) return [`${main}（${detail}）`];
  return main ? [main] : detail ? [detail] : [];
}

/** Read-only guide lines for visual cards. Unlike instructionTexts(), this
 * includes the optional Plan goal; it must never be reused as the /run step
 * array because the goal is a separate payload field, not an executable step.
 */
export function instructionGuideTexts(card: TaskCard): string[] {
  const steps = instructionTexts(card);
  const block = card.instruction ?? { mode: 'single' };
  if (block.mode !== 'instruction-list') return steps;
  const task = (block.task ?? '').toString().trim();
  return task ? [`目标：${task}`, ...steps] : steps;
}

/**
 * 绝不随卡片载荷进 /run 的键（执行模式纪律 + 非 /run 域的键）：
 *   - task_id：执行模式绝不发——服务端每轮铸造新采集包 ID，发同 ID 会替换
 *     上一轮的录制包（数采的核心纪律）；
 *   - grounding_id：冻结三视图标注是专业模式本机资产，跨机器无意义；
 *   - judge_hz / input_hz：旧 wire 兼容键，新服务器在 *_interval_s 存在时
 *     本就忽略；卡片只带秒数形态（注册表 export=False 键，进不了 groups，
 *     此处再拦一道是纵深防御——手改的卡片文本可能夹带）；
 *   - asr_*（含自动收尾三参数）/ judge_dialog、judge_voice、takeover_dialog、
 *     takeover_voice 各偏好键：浏览器本地偏好（走 /settings 水合，不进 /run，
 *     与 RunForm.submit 一致——服务端只托管不消费）；
 *   - system0 / gripper_reverse：System 0 机配由卡片导入安装到 /system0，
 *     不是 /run 键；master_follow 是真实 /run 键，仍随每轮发车生效；
 *   - vlm_api_key **不在此**：卡片可显式携带密钥（VLM 方案交付通道），导入
 *     有谁是什么（见下方 opts.vlmApiKey 的覆盖纪律）。
 */
const NON_RUN_KEYS: ReadonlySet<string> = new Set([
  'task_id', 'grounding_id', 'judge_hz', 'input_hz',
  // Instruction fields come from the card's dedicated `instruction` block,
  // not from flattened groups.  Valid server-authored cards cannot place these
  // export=false keys in groups, but keeping the final boundary defensive
  // prevents a hand-edited group from overriding the canonical task/Plan.
  'instruction', 'task', 'detail', 'instructions', 'step_mail', 'memory_scope',
  'group_id', 'group_name', 'card_id', 'operator_id', 'source',
  'asr_url', 'asr_enabled', 'asr_recognize', 'asr_streaming',
  'asr_delivery_mode', 'asr_partial_mode', 'asr_vad_backend',
  'asr_vad_max_end_silence_time', 'asr_vad_max_start_silence_time',
  'asr_vad_max_single_segment_time', 'asr_vad_speech_noise_thres',
  'asr_vad_sil_to_speech_time_thres', 'asr_vad_speech_to_sil_time_thres',
  'asr_auto_stop_silence_ms', 'asr_auto_stop_min_ms', 'asr_auto_stop_rms_threshold',
  'judge_dialog_toast', 'judge_voice_auto_begin', 'judge_voice_auto_send',
  'takeover_dialog_toast', 'takeover_voice_auto_begin', 'takeover_voice_auto_send',
  // These historical aliases are settings/UI preferences, not /run fields.
  // Keeping them in a card is useful for cross-version settings hydration, but
  // sending them to the motion endpoint is a no-op (and older servers may
  // reject unknown fields), so strip them at the final run boundary too.
  'takeover_reason_toast', 'takeover_reason_auto_send',
  // Platform LLM credentials belong to card text generation/AI assist and are
  // installed through /cards/import -> /settings.  They are never consumed by
  // the robot /run contract; in particular do not leak an llm_api_key into
  // run logs or motion-process metadata.
  'llm_base_url', 'llm_model', 'llm_api_key',
  'system0', 'gripper_reverse',
  // Portable VLA definition is installed from the top-level
  // `vla_backend_def`; the motion-group copy is an audit snapshot only and
  // must never be sent as an unknown /run JSON parameter.
  'vla_backend_config',
  // 判定帧落盘开关已整链移除（/run 显式带键 400）：旧卡片夹带此键在此拦截，
  // 判定 prompt 逐判落盘 + snap 帧绑定恒开即可溯源。
  'judge_frames',
]);

/** 平铺值是否「未发」：null / undefined / 空串 = 三态合并里走本机平台默认。 */
function isUnset(value: unknown): boolean {
  return value === null || value === undefined
    || (typeof value === 'string' && !value.trim());
}

/** ASR is a browser interaction facility, not a /run parameter.  Cards still
 * carry it so another operator can activate the same speech service. */
export const CARD_ASR_KEYS: ReadonlySet<string> = new Set([
  'asr_url', 'asr_enabled', 'asr_recognize', 'asr_streaming',
  'asr_delivery_mode', 'asr_partial_mode', 'asr_vad_backend',
  'asr_vad_max_end_silence_time', 'asr_vad_max_start_silence_time',
  'asr_vad_max_single_segment_time', 'asr_vad_speech_noise_thres',
  'asr_vad_sil_to_speech_time_thres', 'asr_vad_speech_to_sil_time_thres',
]);

/** Extract only values explicitly carried by a card.  An empty result means
 * "keep this browser's current ASR configuration" rather than "clear it". */
export function cardAsrConfig(card: TaskCard): Record<string, unknown> {
  const flat = flattenCardGroups(card);
  return Object.fromEntries(
    Object.entries(flat).filter(([key, value]) =>
      CARD_ASR_KEYS.has(key) && !isUnset(value)),
  );
}

/** 卡片可携带的密钥键（显式交付通道纪律）：只有所选的 VLM 方案组才带
 *  （RunForm 组构造器按 watcher wire_type 网关），人工方案整机不导 VLM 信息；
 *  导出入口（TaskCardDialog）对命中的键做明文外发风险提示。 */
export const CARD_SECRET_KEYS: ReadonlySet<string> = new Set(['vlm_api_key', 'llm_api_key', 'monitor_vlm_api_key']);

/** 一组参数里实际随卡片外发的密钥键（有值才报——空串=未填不进卡）。 */
export function secretKeysCarried(params: Record<string, unknown>): string[] {
  return Object.entries(params)
    .filter(([key, value]) => CARD_SECRET_KEYS.has(key) && !isUnset(value))
    .map(([key]) => key);
}

/**
 * 组参数进卡前的清洗——「生成卡片」（TaskCardDialog）与「保存卡片修改」
 * （RunForm.saveCardEdits）共用的同一条纪律：
 *   - 卡片只存本方案用到的参数（2026-09-13 用户定调）：方案联动键由
 *     RunForm.buildConfigGroups 按 watcher_type 决定带/不带——Link 带 VLM
 *     接入与人工辅助/规则兜底当前值,规则带规则参数与人工辅助当前值,人工
 *     判定卡不带 VLM 接入/人工辅助/规则兜底;联动键 undefined 经此剔除;
 *   - 未设置值（null/undefined/空串）剔除 = 没选/留空的不进卡，导入端按
 *     本机平台默认三态合并；组因此清空时由调用方整组剔除（未启用的方案组
 *     ——如人工 Watcher 下不存在的 VLM 接入组——自然消失）；
 *   - 密钥键（vlm_api_key）**放行**：卡片是显式交付通道，服务端
 *     task_cards._sanitize_groups 对注册表 secret=True 键同样放行。
 */
export function sanitizeCardGroupParams(
  params: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(params)) {
    if (isUnset(value)) continue;
    out[key] = value;
  }
  return out;
}

/**
 * Canonical public card text for copy/export.  Older cards may still contain
 * the instruction group (a mirror of the top-level instruction block) and may
 * predate the motion-group VLA audit snapshot.  Normalize those two historical
 * shapes at the copy boundary without mutating the stored card.
 */
export function canonicalCardForExport(card: TaskCard): Record<string, unknown> {
  const out = JSON.parse(JSON.stringify(card)) as Record<string, unknown>;
  delete out.runtime;
  const groups = Array.isArray(out.groups) ? out.groups : [];
  const filtered = groups.filter((group) => {
    if (group === null || typeof group !== 'object') return false;
    const record = group as Record<string, unknown>;
    const panel = String(record.panel ?? record.title ?? '').toLowerCase()
      .replace(/[\s_()（）-]+/g, '');
    return !['指令队列文本', '指令与plan', 'instruction', 'instructions'].includes(panel);
  }) as Record<string, unknown>[];
  const def = out.vla_backend_def;
  if (def !== null && typeof def === 'object' && !Array.isArray(def)) {
    const motion = filtered.find((group) => {
      // 面板显示名 2026-10 起为「Action 方案」；老卡片仍可能写「运动执行方案」
      // 或更早的 wire 名 motion，三者按同一组处理。
      const panel = String(group.panel ?? group.title ?? '').trim().toLowerCase()
        .replace(/[\s_()（）-]+/g, '');
      return panel === 'motion' || panel === '运动执行方案' || panel === 'action方案';
    });
    const params = motion?.params;
    if (motion && params !== null && typeof params === 'object' && !Array.isArray(params)
      && !('vla_backend_config' in (params as Record<string, unknown>))) {
      (params as Record<string, unknown>).vla_backend_config = def;
    }
  }
  if (filtered.length) out.groups = filtered;
  else delete out.groups;
  return out;
}

export interface RunPayloadOptions {
  /** Optional attribution for callers that already know the operator. */
  operatorId?: string;
  /** 执行模式会话一次性输入的判定模型密钥；非空时覆盖卡片自带的密钥，
   *  卡片未带且未输入 = 走部署 env 链。 */
  vlmApiKey?: string;
}

/**
 * 卡片 → /run 载荷（执行模式发车；专业模式导入后走 RunForm.submit 自组装）。
 *
 * 与 RunForm.submit 同源的规则：
 *   - single → { task, detail? }（结构化合并形态）；list → { instructions }；
 *   - human_assist 守卫：人工判定恒 false（RunForm 同一条规则；Link/规则
 *     两档自动判定头同款支持人工辅助覆盖）；
 *   - 长期记忆两路独立开关（2026-10 重设计，可多选）：新卡平铺键直发；旧卡
 *     只带三档 long_memory_mode / 布尔 long_lane 时按服务端遗留映射转新键
 *     再发（转完删旧键——新旧同存服务端 400 教学，数采发车不吃教学性 400）；
 *     「内置」= 选择 Monitor 输出的内容，开着即点亮监视（镜像 RunForm 的
 *     watch 先行归一）；
 *   - source: 'webui'。
 *
 * 执行模式自己的纪律（与 RunForm 不同处，全部有注释）：
 *   - 不发 task_id（每轮新采集包）、不发旧 Hz 键（见 NON_RUN_KEYS）；
 *   - 全部参数从卡片平铺显式发送（空值剔除 = 三态合并走本机默认），
 *     不调 saveDefaultsBeforeRun——多卡切换不把某张卡的参数写脏成本机默认；
 *   - card_id 随行；调用方已有 operator_id 时可附带归因，执行模式不要求填写。
 */
export function cardRunPayload(card: TaskCard, opts: RunPayloadOptions = {}): Record<string, unknown> {
  const flat = flattenCardGroups(card);
  const payload: Record<string, unknown> = {};

  // 指令块 → /run 指令字段（与 submit 的双形态逐字段同构）。
  const block = card.instruction;
  if (block.mode === 'instruction-list') {
    payload.instructions = instructionTexts(card);
    // RunForm.submit keeps the optional Plan-level goal alongside the step
    // list; preserve it here too so a collector run does not lose the context
    // used by motion/VLA prompts.  It remains mutually
    // exclusive with the single-instruction fields.
    const task = (block.task ?? '').toString().trim();
    if (task) payload.task = task;
  } else {
    const main = (block.instruction ?? '').toString().trim()
      || (block.task ?? '').toString().trim();
    if (main) payload.task = main;
    const detail = (block.detail ?? '').toString().trim();
    if (detail) payload.detail = detail;
  }

  // 溯源与来源标签。
  payload.card_id = card.card_id;
  if (opts.operatorId) payload.operator_id = opts.operatorId;
  payload.source = 'webui';

  // 平铺参数显式发送（空值剔除；NON_RUN_KEYS 拦截）。
  for (const [key, value] of Object.entries(flat)) {
    if (NON_RUN_KEYS.has(key) || isUnset(value)) continue;
    payload[key] = value;
  }

  // Import installs a portable VLA definition and records the normalized ID in
  // runtime.  Prefer that ID over a stale/legacy group value (or a hand-edited
  // mixed-case value); otherwise the new machine can reject the run even
  // though the card's vla_backend_def was installed successfully.  Offline
  // cards without a runtime marker still fall back to the definition ID when
  // no explicit group value was supplied.
  const installedVla = card.runtime?.vla_backend_installed;
  if (typeof installedVla === 'string' && installedVla.trim()) {
    payload.vla_backend = installedVla.trim();
  } else if (isUnset(payload.vla_backend)) {
    const definedVla = card.vla_backend_def?.id;
    if (typeof definedVla === 'string' && definedVla.trim()) {
      payload.vla_backend = definedVla.trim();
    }
  }

  // human_assist 守卫：人工判定头没有「辅助覆盖」语义恒 false——Link 与规则
  // 两个自动判定头同款支持人工辅助覆盖（镜像 RunForm.submit 的
  // watcher_type === 'human' ? false : human_assist；服务端同语义受理）。
  if ('human_assist' in payload || isHumanWatcher(flat)) {
    payload.human_assist = isHumanWatcher(flat)
      ? false : payload.human_assist === true;
  }
  // takeover_on_error 守卫（与 human_assist 同规——人工判定头没有「模型确认
  // 失败转接管」语义、规则判定头没有模型失败判定可转，恒 false）。
  if ('takeover_on_error' in payload || isHumanWatcher(flat) || isRulesWatcher(flat)) {
    payload.takeover_on_error = (isHumanWatcher(flat) || isRulesWatcher(flat))
      ? false : payload.takeover_on_error === true;
  }
  // 归位判断守卫（同规）：人工判定不提供规则兜底（服务端显式带 true 直接
  // 400）——卡片侧恒发 false；规则卡照发原值（归位 = 判定来源）。
  if (isHumanWatcher(flat)) {
    payload.home_judge = false;
  }
  // 无运动判失败守卫（2026-10，同规）：仅规则判定方案支持（Link 失败由模型
  // 判、人工头人判终局；服务端对非规则方案显式 true 教学 400）——非规则
  // 卡恒发 false，规则卡照发原值。
  if (!isRulesWatcher(flat)) {
    payload.motion_judge = false;
  }

  // 长期记忆两路独立开关（2026-10 重设计）：新卡平铺键直发（空值剔除在上方
  // 平铺回路）。旧卡只带三档 long_memory_mode / 布尔 long_lane 时按服务端
  // 遗留映射就地转新键再发——bridge→通讯、builtin→内置、off→全关；long_lane
  // 单键在旧链上是静默无操作（旧默认即桥）。转完删旧键：新旧键同存服务端
  // 400 教学，数采发车不吃教学性 400。
  if (payload.long_memory_bridge === undefined && payload.long_memory_builtin === undefined) {
    if (typeof flat.long_memory_mode === 'string') {
      payload.long_memory_bridge = flat.long_memory_mode === 'bridge';
      payload.long_memory_builtin = flat.long_memory_mode === 'builtin';
    } else if (!isUnset(flat.long_lane)) {
      payload.long_memory_bridge = true;
    }
  }
  delete payload.long_memory_mode;
  delete payload.long_lane;
  // 「内置」= 选择 Monitor 输出的内容：开着即点亮监视（服务端同规受理；
  // 镜像 RunForm 的 builtin watch 先行归一）。
  if (payload.long_memory_builtin === true) {
    payload.monitor = 'mid_term';
  }

  // Guard V4/Shadow 判定头已整链移除：旧卡携带的 guard_backend 不再做
  // 迁移/normalize——显式发送由服务端按 REMOVED_RUN_FIELDS 400 拒绝。

  // 密钥优先级：会话一次性输入 > 卡片自带密钥（「导入有谁是什么」）> 部署
  // env 链（payload 不带 vlm_api_key 时服务端兜底）。
  if (opts.vlmApiKey && opts.vlmApiKey.trim()) {
    payload.vlm_api_key = opts.vlmApiKey.trim();
  }
  return payload;
}
