/** Register an embodied preset over the installed standard composition. */
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import z from '@deepseek-ai/schemastery';
import { entryListSchema } from '@deepseek-ai/cordis-plugin-include';
import { load } from 'js-yaml';
import { desktopService } from './desktop.mjs';
export const name = 'xr-preset';
export const inject = ['agentPresets', 'xrRuntime', 'xrCerebellum', 'settings', 'agents', 'permissionPresets'];
export const Config = z.object({
  timeoutMs: z.number().min(100).default(30000),
  cooldownThreshold: z.number().step(1).min(1).max(20).default(3),
  personaOverride: z.string().default('').description('Empty uses the bundled XR persona.'),
  taskPlanningSkill: z.string().default('xr-task-instructions').description('Skill to read before XR task decomposition. Project/user skills can override the bundled skill.'),
});
export function xrPresetDefinition(standard, config, persona) {
  return { id: 'xr-agent', name: 'XR-Agent', order: 0, description: 'XR embodied planner and dynamic platform tools',
    plugins: [...standard.filter(row => row.id !== 'tool-ask-user').map(row => row.id === 'persona'
      ? { ...row, config: { prefix: persona } } : row.id === 'skill-filesystem'
        ? { ...row, config: { ...row.config, bundledSkillDir: fileURLToPath(new URL('../skills/', import.meta.url)) } } : row),
    { id: 'xr-agent', name: '@x2robot/xr-agent', config }] };
}
export async function apply(ctx, c) {
  const require = createRequire(import.meta.url);
  const root = dirname(require.resolve('@deepseek-ai/dsh-web-app/package.json'));
  const patch = load(readFileSync(join(root, 'presets/standard.patch.yml'), 'utf8'), { schema: entryListSchema });
  const standard = patch.flatMap(row => row.insert ?? []).find(row => row.id === 'preset-standard')?.config?.plugins;
  if (!standard) throw new Error('XR preset requires the installed web standard preset.');
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(c.taskPlanningSkill)) throw new Error('XR taskPlanningSkill must be a skill name.');
  const officialClient = Boolean(process.env.XR_EX001_CLIENT_URL?.trim());
  const personaFile = officialClient ? './persona-ex001.md' : './persona.md';
  const persona = (c.personaOverride.trim() || readFileSync(new URL(personaFile, import.meta.url), 'utf8'))
    + `\n\n开始任务拆分、编写或修改运动计划之前，必须读取 ${c.taskPlanningSkill}；快飞已按本会话技能优先级加载并注入正文与摘要时直接复用，否则用 skill 工具读取。按当前加载版本的 L1～L3、语言、粒度与约束规则规划；技能不可用时明确说明并恢复技能，不能凭旧规则下发动作。技能中的计划不是物理完成证据，也不能替代授权、设备声明或当前工具 schema。`;
  ctx.provide('xrTaskPlanning', { skillName: c.taskPlanningSkill });
  ctx.get('xrRuntime').discipline.cooldownThreshold = c.cooldownThreshold;
  const definition = xrPresetDefinition(standard,
    { timeoutMs: c.timeoutMs, cooldownThreshold: c.cooldownThreshold }, persona);
  let reading = false;
  const refreshDisplay = () => {
    if (reading) return;
    reading = true;
    try {
      const preference = ctx.get('settings').describe().find(row => row.ns === 'locale')?.value?.preference;
      const primary = typeof preference === 'string' ? preference.toLowerCase().split('-')[0] : 'en';
      const language = ['en', 'zh', 'ja', 'es', 'fr', 'de', 'ru', 'pt'].includes(primary) ? primary : 'en';
      // The registry reads this owned declaration's metadata for each roster request.
      // Keep its composition registered once when only the UI language changes.
      definition.description = JSON.parse(readFileSync(new URL('../locale/' + language + '.json', import.meta.url), 'utf8')).meta.description;
    } finally { reading = false; }
  };
  ctx.on('settings/document-updated', ns => { if (ns === 'locale') refreshDisplay(); });
  ctx.effect(() => { refreshDisplay(); return ctx.agentPresets.register(definition); });
  if (process.env.XR_DESKTOP_TOKEN) {
    const allowed = ['persona', 'time-context', 'skill-filesystem', 'tool-skill', 'compaction'];
    const desktop = xrPresetDefinition(standard.filter(row => allowed.includes(row.id)),
      { timeoutMs: c.timeoutMs, cooldownThreshold: c.cooldownThreshold }, persona
      + '\n每次首次执行或修订计划时，先用 ex001_plan 发布可观察的步骤及验收条件，再调用 ex001_start。'
      + '\n用户给出的比赛预设只用于本批任务，不改变工具权限。推理模式由界面锁定，无需在指令中选择。');
    ctx.effect(() => ctx.agentPresets.register({ ...desktop, id: 'robot26-desktop', name: 'Robot26 Desktop' }));
    desktopService(ctx);
  }
}
