import { t as tr } from './i18n';

/** Display native episode evidence without turning it into a Watcher verdict. */
export interface ActionStopNotice { text: string; tone: 'warn' | 'info' }

export function actionStopNotice(line: string): ActionStopNotice | null {
  let event: Record<string, unknown>;
  try { event = JSON.parse(line); } catch { return null; }
  if (!event || event.phase !== 'stopping' || event.reason !== 'environment_terminal') return null;
  const env = event.environment as Record<string, unknown> | undefined;
  if (!env || env.done !== true || typeof env.episode_id !== 'string') return null;
  const number = (v: unknown) => typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null;
  const steps = number(env.steps), limit = number(env.step_limit), cycles = number(event.cycles);
  const cycleCount = () => cycles == null ? '' : ' · ' + tr('{0} 轮', { 0: cycles });
  if (env.truncated === true && env.step_limit_enabled === true && limit != null && steps != null && steps >= limit) {
    return {
      tone: 'warn',
      get text() {
        return tr('达到回合步数上限（{0}/{1} 步）', { 0: steps, 1: limit })
          + cycleCount()
          + (env.success === false ? ' · ' + tr('未达成目标') : '');
      },
    };
  }
  return {
    tone: env.success === false ? 'warn' : 'info',
    get text() {
      const outcome = env.success === true ? tr('环境报告成功') : env.success === false ? tr('未达成目标') : '';
      return tr('回合结束') + cycleCount() + (outcome ? ' · ' + outcome : '');
    },
  };
}
