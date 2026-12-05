import { currentLocale, t } from './i18n';

const diagnosticPatterns = [
  [/^状态流频率 ≥ (\d+) Hz（可用 (\S+) Hz）$/, '状态流频率 ≥ {0} Hz（可用 {1} Hz）'],
  [/^缺少 (\S+) 的 (\S+) (\S+) 能力$/, '缺少 {0} 的 {1} {2} 能力'],
  [/^(\S+) 应为有限正数$/, '{0} 应为有限正数'],
  [/^缺少 (end_pose|joints_pos)$/, '缺少 {0}'],
  [/^实时不可用：(.+)$/, '实时不可用：{0}'],
] as const;

/** Localize platform-generated reports at display time, preserving capability identifiers. */
export function system0DiagnosticText(source: string): string {
  const translated = t(source);
  if (currentLocale.value !== 'en-US' || translated !== source) return translated;
  const parts = source.split('；');
  const localized = parts.map(part => {
    for (const [pattern, message] of diagnosticPatterns) {
      const values = pattern.exec(part);
      if (!values) continue;
      return t(message, { 0: values[1]?.replaceAll('、', ', '), 1: values[2], 2: values[3] });
    }
    return t(part);
  });
  return localized.some((part, index) => part !== parts[index]) ? localized.join(' · ') : source;
}
