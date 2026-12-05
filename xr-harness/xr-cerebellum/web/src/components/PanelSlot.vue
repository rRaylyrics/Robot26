<script setup lang="ts">
/**
 * 具名面板挂载点宿主（2026-11 平台插件化）：把注册表里挂在某具名 slot 的可信
 * 面板按稳定顺序（order 升序、同序按注册次序）渲染出来。宿主页面只声明挂载点，
 * 不认识具体面板——以后加可信贡献模块（src/panels/contributions/ 下加一个
 * default export definePanel({...}) 的文件）无需再改宿主页面。
 *
 * 渲染为 fragment（无包裹 DOM）：面板成为挂载点的直接子元素，宿主既有的
 * 布局/间距/v-show 语义对面板原样生效（换壳前后已部署页面位置不变）。
 *
 * enabledPanelIds：后端统一 profile 的面板开关面（由 panels/profile.ts 从
 * GET /api/v1/extensions 折算，约定见 panels/registry.ts 头注）。undefined/null
 * = 未配置/旧后端 → 默认内置面板全显；数组 = 显式白名单（空数组 = 全隐藏）。
 * 这里只收集合，不发明第二套 env/config，也不碰机器人状态热修。
 */
import { computed, type Component } from 'vue';
import { panelsForSlot, type PanelHostProps, type PanelSlotName } from '../panels/registry';

const props = defineProps<{
  /** 具名挂载点（PANEL_SLOTS 之一，编译期由类型钉死）。 */
  name: PanelSlotName;
  /** 宿主公开 props 袋（client / active 等），面板从这里拿现有公开 props。 */
  host?: PanelHostProps;
  /** 显式启用的面板 ID 集合；undefined = 默认内置面板。 */
  enabledPanelIds?: readonly string[] | null;
}>();

interface RenderedPanel {
  id: string;
  component: Component;
  bound: Record<string, unknown>;
}

const panels = computed<RenderedPanel[]>(() =>
  panelsForSlot(props.name, { enabledPanelIds: props.enabledPanelIds }).map((panel) => ({
    id: panel.id,
    component: panel.component,
    // 贡献没写挑选函数 = 宿主 props 袋整袋透传（Vue 只命中组件声明过的 props）。
    bound: panel.props ? panel.props(props.host ?? {}) : (props.host ?? {}),
  })));
</script>

<template>
  <component
    :is="panel.component"
    v-for="panel in panels"
    :key="panel.id"
    v-bind="panel.bound"
  />
</template>
