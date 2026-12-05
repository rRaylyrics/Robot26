import { t } from './i18n';

export const qualityLevels = { preview: '预览', standard: '标准', high: '高' } as const;
export const qualityFields = {
  maximum: '统一画质上限',
  preview: '观看预览',
  observation: '模型取帧最低',
  recording: '录制最低',
} as const;

export type QualityField = keyof typeof qualityFields;
export type QualityLevel = keyof typeof qualityLevels;
export type QualitySettings = Record<QualityField, QualityLevel>;

const levels = Object.keys(qualityLevels) as QualityLevel[];
export const qualityLevelRank = (level: QualityLevel) => levels.indexOf(level);

export function isQualityLevel(value: unknown): value is QualityLevel {
  return typeof value === 'string' && Object.hasOwn(qualityLevels, value);
}

export function renderQualityError(error: unknown): string | undefined {
  const message = error instanceof Error ? error.message : String(error);
  const conflict = /\b(?:preview|observation|recording) minimum (preview|standard|high) exceeds render ceiling (preview|standard|high)\b/.exec(message);
  if (conflict) {
    const [, minimum, ceiling] = conflict;
    return t('仿真画质超出上限。请求为「{0}」，当前上限为「{1}」。', {
      0: t(qualityLevels[minimum as QualityLevel]),
      1: t(qualityLevels[ceiling as QualityLevel]),
    });
  }
  if (message.includes('RAP simulation render ceiling is unavailable')) {
    return t('暂时无法读取仿真画质上限，请稍后重试。');
  }
}
