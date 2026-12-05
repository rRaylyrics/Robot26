/* 插件管理页的纯逻辑（2026-11 平台插件化）：kind 元数据、草稿编辑与行装配。
 *
 * 编辑纪律（与后端契约对齐）：页面只编辑「选择」——条目只写 {kind, id,
 * enabled}（human-input 的 channel 沿用草稿已有值，页面不发明宿主授权字段）。
 * 新条目不主动钉 version/protocol（插件升级不因版本不符被拒）；已有条目只改
 * enabled，沿用服务端下发的 protocol/version/channel 约束。
 * 单选 / 同 base 互斥在本地保证不产出冲突组合；服务端仍做最终校验。
 */
import { t as tr } from './i18n';
import type {
  ExtensionCandidate,
  ExtensionProfile,
  ExtensionProfileEntry,
  ExtensionsManagePayload,
} from './api';

export type CandidateDraftState = 'unconfigured' | 'enabled' | 'disabled';
export type KindSelectMode = 'multi' | 'single' | 'base-single';

export interface ExtensionKindMeta {
  label: string;
  /** 选择方式 + 「未配置 vs 显式禁用」的语义说明（按 kind 各自的默认回落）。 */
  hint: string;
  mode: KindSelectMode;
}

/** 11 个 kind 的页面元数据。hint 讲操作员能理解的效果：未配置的后果按 kind
 *  各自说明（统一 profile 下 shadow/遥测/MCP 工具集/面板未配置即不运行，
 *  不回退旧默认；watcher 等仍用内置），显式禁用 = 明确关闭不回落；
 *  manifest/profile 等实现词不进 hint。 */
export const KIND_META: Record<string, ExtensionKindMeta> = {
  'watcher': {
    label: '判定方案（watcher）',
    hint: '同一基础实现的变体只启用一个（选择新的会替换同 base 旧选择，其他 base 的启用项保留）。省略本类 = 使用内置判定方案；显式禁用 = 明确关闭该方案，不回落内置。',
    mode: 'base-single',
  },
  'shadow-watcher': {
    label: '影子判定插件',
    hint: '可多选；仅观察记录、不参与判定，下方采样间隔只作用于影子。保存后只运行启用项；全部未配置/禁用则不运行。',
    mode: 'multi',
  },
  'monitor': {
    label: '监视方案（monitor）',
    hint: '同一基础实现的变体只启用一个。省略本类 = 使用内置监视方案；显式禁用 = 明确关闭，不回落。',
    mode: 'base-single',
  },
  'action': {
    label: 'Action 策略',
    hint: '只能启用一个策略（选择新的会替换旧选择）。省略本类 = 内置恒等策略（历史行为）；显式禁用 = 明确关闭。',
    mode: 'single',
  },
  'teleop': {
    label: '遥操映射',
    hint: '只能启用一个映射（选择新的会替换旧选择）。省略本类 = 内置默认映射；显式禁用 = 明确关闭。',
    mode: 'single',
  },
  'mcp-toolset': {
    label: 'MCP 工具集',
    hint: '可多选。保存后只接入启用的工具集；未配置/禁用时平台基础工具保留。',
    mode: 'multi',
  },
  'panel': {
    label: '前端面板',
    hint: '可多选。全部未配置/禁用会隐藏扩展面板，管理入口保留；禁用单个 = 只隐藏该面板。',
    mode: 'multi',
  },
  'human-input': {
    label: '人工输入映射',
    hint: '可多选；条目的输入通道由宿主授权（页面沿用草稿里的值，不提供发明入口）。省略本类 = 不加载任何映射包；显式禁用 = 明确停用。',
    mode: 'multi',
  },
  'telemetry': {
    label: '遥测插件',
    hint: '可多选；状态列是运行观测，如实显示、不推断原因。保存后只启动启用的遥测插件；全部未配置/禁用则不启动。',
    mode: 'multi',
  },
  'vla': {
    label: 'VLA 后端',
    hint: '可多选，仅选择已安装候选；端点填写与设备激活仍走任务表单 / VLA 注册表原入口，本页不提供 endpoint 表单。省略本类 = 不加载任何 provider 行（普通用户 JSON 不受影响）。',
    mode: 'multi',
  },
  'rap': {
    label: 'RAP 执行端',
    hint: '可多选，仅选择已安装候选；实际设备激活仍走 System 0 执行层原入口。省略本类 = 不加载 provider 行；显式禁用 = 明确停用。',
    mode: 'multi',
  },
};

const UNKNOWN_KIND_META: ExtensionKindMeta = {
  label: '未知类别',
  hint: '服务端盘点携带了 kinds 之外的类别——按多选处理，以服务端校验为准。',
  mode: 'multi',
};

export function kindMeta(kind: string): ExtensionKindMeta {
  return KIND_META[kind] ?? UNKNOWN_KIND_META;
}

export function kindModeLabel(mode: KindSelectMode): string {
  if (mode === 'single') return tr('仅一个');
  if (mode === 'base-single') return tr('同 base 一个');
  return tr('可多选');
}

/** 观测状态的展示标签；未知状态原样显示（不编造原因）。「已选择」的语义
 *  注记（selection scope = 可供任务选择，不是运行中）由组件的 pill title
 *  按 status_scope 给出，这里只做纯标签映射。 */
export function statusLabel(status: string | undefined): string {
  if (!status) return '—';
  const known: Record<string, string> = {
    running: '运行中',
    starting: '启动中',
    idle: '空闲',
    unavailable: '不可用',
    error: '错误',
    selected: '已选择',
    disabled: '已禁用',
    blocked: '已屏蔽',
    rejected: '已拒绝',
  };
  const label = known[status];
  return label ? tr(label) : status;
}

/** 条目在草稿中的三态；无条目 = 未配置（省略，回落该 kind 默认语义）。 */
export function draftStateOf(
  draft: ExtensionProfile | null | undefined,
  kind: string,
  id: string,
): CandidateDraftState {
  const entry = draft?.extensions.find((item) => item.kind === kind && item.id === id);
  if (!entry) return 'unconfigured';
  return entry.enabled === false ? 'disabled' : 'enabled';
}

/** 三态切换 → 新草稿（不就地改动）。启用时按 kind 语义收敛冲突：single 收敛
 *  同 kind 全部、base-single 收敛同 base 的其他启用条目（退回未配置——是切换，
 *  不是显式禁用）；显式禁用条目不动。rows 提供 base 归属（候选/盘点的 base）。 */
export function setDraftState(
  draft: ExtensionProfile,
  rows: readonly ManageRow[],
  kind: string,
  id: string,
  state: CandidateDraftState,
): ExtensionProfile {
  const meta = kindMeta(kind);
  const existing = draft.extensions.find((item) => item.kind === kind && item.id === id);
  let entries = draft.extensions.filter((item) => !(item.kind === kind && item.id === id));
  if (state !== 'unconfigured') {
    // 已有条目只换 enabled：protocol/version/channel 是服务端（或宿主授权）下发的
    // 约束，保留不改写；新条目不钉版本——插件升级不因 version 不符被拒。
    const entry: ExtensionProfileEntry = existing
      ? { ...existing, enabled: state === 'enabled' }
      : { kind, id, enabled: state === 'enabled' };
    entries = [...entries, entry];
  }
  if (state === 'enabled' && meta.mode !== 'multi') {
    const baseById = new Map(
      rows.filter((row) => row.kind === kind)
        .map((row) => [row.id, row.base || row.id] as const),
    );
    entries = entries.filter((entry) => {
      if (entry.kind !== kind || entry.id === id || entry.enabled === false) return true;
      const exclusive = meta.mode === 'single'
        || baseById.get(entry.id) === baseById.get(id);
      return !exclusive;
    });
  }
  return { ...draft, extensions: entries };
}

/** 语义相等（顺序无关；enabled 缺省 = true 与后端一致；可选约束字段
 *  protocol/version/channel 按 null 归一——服务端约束变化不算相等）。
 *  用于「无改动禁保存」与「刷新是否覆盖草稿」的判定。 */
export function profileEquals(
  a: ExtensionProfile | null | undefined,
  b: ExtensionProfile | null | undefined,
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  const norm = (profile: ExtensionProfile) => {
    const map = new Map<string, {
      enabled: boolean; channel: string | null; protocol: string | null; version: string | null;
    }>();
    for (const entry of profile.extensions ?? []) {
      map.set(`${entry.kind}/${entry.id}`, {
        enabled: entry.enabled !== false,
        channel: entry.channel ?? null,
        protocol: entry.protocol ?? null,
        version: entry.version ?? null,
      });
    }
    return { map, sample: profile.sample_interval_s ?? null };
  };
  const na = norm(a);
  const nb = norm(b);
  if (na.map.size !== nb.map.size) return false;
  for (const [key, value] of na.map) {
    const other = nb.map.get(key);
    if (!other || other.enabled !== value.enabled || other.channel !== value.channel
      || other.protocol !== value.protocol || other.version !== value.version) return false;
  }
  return na.sample === nb.sample;
}

/** 深拷贝草稿（条目对象只读使用，浅层展开即够——setDraftState 永远建新条目）。 */
export function cloneProfile(profile: ExtensionProfile): ExtensionProfile {
  return { ...profile, extensions: [...profile.extensions] };
}

export interface ManageRow {
  kind: string;
  id: string;
  version: string;
  protocol: string;
  source: string;
  /** watcher/monitor 的变体归属；其余 kind = id。 */
  base: string;
  /** id === 'none'：内置「无操作」标识，不是插件包。 */
  isNone: boolean;
  detail?: string;
  /** 草稿条目携带的输入通道（human-input；展示用）。 */
  channel?: string;
  /** 盘点观测（extensions[] 同 kind/id 条目）；null = 未注册/无观测。 */
  observed: { status?: string; status_scope?: string; detail?: string } | null;
  state: CandidateDraftState;
  /** 只存在于草稿、候选与盘点都没有的条目（保留可见可编辑，服务端最终校验）。 */
  draftOnly: boolean;
}

export interface ManageKindGroup {
  kind: string;
  label: string;
  hint: string;
  mode: KindSelectMode;
  rows: ManageRow[];
}

function rowBase(candidate: ExtensionCandidate | undefined, id: string): string {
  return candidate?.base || id;
}

/** 候选 ∪ 盘点条目 ∪ 草稿条目（按 kind/id 合并）→ 分组行。服务端 kinds 顺序
 *  为准；三处携带而 kinds 之外的 kind 追加在后（不丢弃、不虚构）。 */
export function buildGroups(
  payload: ExtensionsManagePayload,
  draft: ExtensionProfile,
): ManageKindGroup[] {
  const kinds = (payload.kinds ?? [])
    .map((item) => (typeof item?.kind === 'string' ? item.kind : ''))
    .filter(Boolean);
  const kindSet = new Set(kinds);
  const extras: string[] = [];
  const note = (kind: string): void => {
    if (kind && !kindSet.has(kind) && !extras.includes(kind)) extras.push(kind);
  };
  for (const candidate of payload.candidates ?? []) note(candidate?.kind ?? '');
  for (const entry of payload.extensions ?? []) note(entry?.kind ?? '');
  for (const entry of draft.extensions) note(entry.kind);

  const groups: ManageKindGroup[] = [];
  for (const kind of [...kinds, ...extras]) {
    const meta = kindMeta(kind);
    const candidates = (payload.candidates ?? []).filter((item) => item?.kind === kind);
    const inventory = (payload.extensions ?? []).filter((item) => item?.kind === kind);
    const byId = new Map<string, ExtensionCandidate>();
    for (const candidate of candidates) {
      if (typeof candidate?.id === 'string' && candidate.id) byId.set(candidate.id, candidate);
    }
    // 盘点/草稿里同 kind/id 但不在候选中的条目也要能显示与编辑。
    const ids = new Set(byId.keys());
    for (const entry of inventory) {
      if (typeof entry?.id === 'string' && entry.id) ids.add(entry.id);
    }
    for (const entry of draft.extensions) {
      if (entry.kind === kind && entry.id) ids.add(entry.id);
    }
    const observedById = new Map(
      inventory.filter((entry) => entry?.id)
        .map((entry) => [entry.id as string, entry] as const),
    );
    const draftEntryById = new Map(
      draft.extensions.filter((entry) => entry.kind === kind)
        .map((entry) => [entry.id, entry] as const),
    );

    const rows: ManageRow[] = [];
    for (const id of ids) {
      const candidate = byId.get(id);
      const entry = observedById.get(id);
      const draftEntry = draftEntryById.get(id);
      rows.push({
        kind,
        id,
        version: candidate?.version ?? entry?.version ?? draftEntry?.version ?? '—',
        protocol: candidate?.protocol ?? entry?.protocol ?? draftEntry?.protocol ?? '—',
        source: candidate?.source ?? entry?.source ?? 'draft',
        base: rowBase(candidate, id),
        isNone: id === 'none',
        detail: candidate?.detail ?? entry?.detail,
        channel: draftEntry?.channel,
        observed: entry
          ? { status: entry.status, status_scope: entry.status_scope, detail: entry.detail }
          : null,
        state: draftStateOf(draft, kind, id),
        draftOnly: !candidate && !entry,
      });
    }
    rows.sort((a, b) => a.base.localeCompare(b.base) || a.id.localeCompare(b.id));
    groups.push({
      kind,
      label: meta.label,
      hint: meta.hint,
      mode: meta.mode,
      rows,
    });
  }
  return groups;
}
