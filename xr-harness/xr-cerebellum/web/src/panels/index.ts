import { registerPanel, type PanelContribution } from './registry';

/**
 * 可信面板贡献清单（随包构建）：src/panels/contributions/ 下每个 default export
 * `definePanel({...})` 的模块都会被收集并注册。import.meta.glob 是 Vite 的
 * **编译期**展开——产物里全是静态 import，不存在运行时按字符串取代码/eval；
 * 贡献代码只能经代码评审进这个目录，这就是「可信」边界。
 *
 * 加一个可信面板 = 在 contributions/ 下新增一个文件，无需改这里、更无需改
 * 宿主页面（挂载点 <PanelSlot name="…"> 已在对应页面放好）。重名 id 会在
 * 注册时显式抛错（见 registry.ts），构建/测试即失败。
 */
const contributions = import.meta.glob<{ default: PanelContribution }>('./contributions/*.ts', { eager: true });

for (const [path, module] of Object.entries(contributions)) {
  registerPanel(module.default, path);
}
