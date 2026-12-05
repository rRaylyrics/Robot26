import ShadowWatcherPanel from '../../components/ShadowWatcherPanel.vue';
import { definePanel } from '../registry';

/**
 * 影子判定只读面板（生产注册，2026-11）：id「shadow-watchers」是稳定对外契约，
 * 后端统一 profile 的面板开关用这个 ID 对接（约定见 panels/registry.ts 头注）。
 *
 * 挂载点 sysmon.after-header：系统监视页顶部，标题/时间窗之后、采样与曲线之前。
 * 主窗口不再占整行——正常操作面保持清爽；诊断入口仍在系统监视页可见，并随
 * 该页签的 active 状态启停轮询。
 */
export default definePanel({
  id: 'shadow-watchers',
  slot: 'sysmon.after-header',
  order: 0,
  component: ShadowWatcherPanel,
  // 从宿主公开 props 袋拿现有 props：client（API 客户端）与 active（系统监视
  // 页签可见性——离开停轮询、回来即刷；undefined 时组件自身默认恒轮询）。
  props: (host) => ({ client: host.client, active: host.active }),
});
