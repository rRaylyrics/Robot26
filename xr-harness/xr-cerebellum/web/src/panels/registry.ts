/* 前端插件面板注册表（2026-11 平台插件化）：宿主页面只暴露**具名挂载点**，
 * 面板以「可信贡献模块」的形式随包构建、静态 import 收集进来——注册表不接收
 * 任何服务器下发的字符串去动态 import / eval，代码面 100% 在构建产物里。
 *
 * 对接约定（已落地：统一 registry / 统一 profile）：
 *  - 后端 GET /api/v1/extensions 的 kind="panel" 条目是唯一开关源；可信清单
 *    在 cerebellum/plugins/panels/manifests/ 下（只数据）。新增面板 = 本目录
 *    加一个可信 Vue contribution + 后端加一份同 id 清单，宿主无需改。
 *  - 前端唯一接口 = PanelSlot 的 enabledPanelIds prop：undefined/null = 没有
 *    配置 / 旧后端 → 保留默认内置面板（全显）；数组 = 显式白名单（空数组 =
 *    全隐藏）。折算见 panels/profile.ts（短暂读取错误保留最后有效 profile）。
 *    本模块不发明第二套 env/config，也不碰机器人状态热修——开关语义只在
 *    「渲染不渲染」。
 */
import type { Component } from 'vue';

/** 具名挂载点：宿主页面暴露给可信面板贡献的位置。新增挂载点 = 在这里加一个
 *  字面量 + 在对应页面放一个 <PanelSlot name="…">。 */
export const PANEL_SLOTS = [
  /** 系统监视页顶部——标题/时间窗之后、采样与曲线之前。 */
  'sysmon.after-header',
] as const;

export type PanelSlotName = (typeof PANEL_SLOTS)[number];

/** 宿主公开 props 袋：宿主页面以 :host="{ client, active, … }" 传入，面板从这里
 *  拿现有公开 props（client / active 等）。类型宽松是有意的——各贡献自己声明
 *  需要什么，宿主不替它收窄。 */
export type PanelHostProps = Record<string, unknown>;

export interface PanelContribution {
  /** 稳定面板 ID：跨版本不变的对外契约，也是后端统一 profile 开关的键。 */
  id: string;
  /** 具名挂载点（见 PANEL_SLOTS，注册时校验，未知即拒）。 */
  slot: PanelSlotName;
  /** 可选排序键：小者靠前；缺省 0。同 order 按注册次序稳定排列。 */
  order?: number;
  /** 随包构建的 Vue 组件（静态 import；不接收服务器下发的任何代码）。 */
  component: Component;
  /** 可选：从宿主 props 袋挑选/映射传给组件的 props；缺省 = 整袋透传
   *  （Vue 只会命中组件声明过的 props，其余不会落进组件）。 */
  props?: (host: PanelHostProps) => Record<string, unknown>;
}

export interface RegisteredPanel {
  id: string;
  slot: PanelSlotName;
  order: number;
  /** 注册次序——同 order 时的稳定 tiebreak（不依赖 Array#sort 的实现稳定性）。 */
  index: number;
  component: Component;
  props?: (host: PanelHostProps) => Record<string, unknown>;
}

const panels: RegisteredPanel[] = [];
let nextIndex = 0;

/** 声明一个面板贡献（纯数据、无副作用）：贡献模块 default export 这个结果。
 *  结构校验发生在 registerPanel——声明本身可被测试与清单直接消费。 */
export function definePanel(contribution: PanelContribution): PanelContribution {
  return contribution;
}

/** 注册一个面板贡献。重名 id（全局唯一，含跨挂载点）显式抛错——不许静默覆盖：
 *  panel ID 是 profile 开关的键，静默覆盖会把开关语义换到另一个组件上。 */
export function registerPanel(contribution: PanelContribution, source = ''): void {
  const id = contribution?.id;
  if (typeof id !== 'string' || !id.trim()) {
    throw new Error(`面板贡献${source ? `（${source}）` : ''}缺少稳定 id`);
  }
  if (!(PANEL_SLOTS as readonly string[]).includes(contribution.slot)) {
    throw new Error(`面板「${id}」使用了未知挂载点「${String(contribution.slot)}」（可用：${PANEL_SLOTS.join(', ')}）`);
  }
  if (contribution.component == null) {
    throw new Error(`面板「${id}」未提供 Vue 组件`);
  }
  const existing = panels.find((panel) => panel.id === id);
  if (existing) {
    throw new Error(`面板 id「${id}」重复注册${source ? `（${source}）` : ''}`
      + `——已注册于挂载点「${existing.slot}」，重名显式拒绝`);
  }
  panels.push({
    id,
    slot: contribution.slot,
    order: typeof contribution.order === 'number' && Number.isFinite(contribution.order)
      ? contribution.order
      : 0,
    index: nextIndex++,
    component: contribution.component,
    props: contribution.props,
  });
}

export interface PanelQuery {
  /** 显式启用的面板 ID 集合（后端统一 profile 映射的开关面）。undefined/null =
   *  没有配置 → 默认内置面板全显；数组 = 白名单（空数组 = 全隐藏）。 */
  enabledPanelIds?: readonly string[] | null;
}

/** 取某挂载点当前应渲染的面板（order 升序，同 order 按注册次序——稳定）。
 *  返回的是浅拷贝数组，调用方排序/遍历不影响注册表。 */
export function panelsForSlot(slot: PanelSlotName, query: PanelQuery = {}): RegisteredPanel[] {
  const enabled = query.enabledPanelIds;
  return panels
    .filter((panel) => panel.slot === slot)
    .filter((panel) => enabled == null || enabled.includes(panel.id))
    .sort((a, b) => a.order - b.order || a.index - b.index);
}

/** 诊断/测试：当前已注册的面板 ID（注册次序）。 */
export function registeredPanelIds(): string[] {
  return panels.map((panel) => panel.id);
}

/** 测试专用：复位注册表（vitest 按文件隔离模块，文件内用例间手工复位）。 */
export function resetPanelsForTest(): void {
  panels.length = 0;
  nextIndex = 0;
}
