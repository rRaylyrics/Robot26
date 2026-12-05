import { t } from './i18n';
/** 主从跟随「路径模式」的展示词表（2026-11-01）。
 *
 * 服务端 `teleop_features` 现在给出的是**路径**而不是单一布尔：
 *   native         同机 arm-pair 原生对组跟随（RAP 自己驱动）
 *   platform_pose  平台读从臂位姿 → 按 14 维动作块驱动主臂
 *   platform_joint 平台读从臂关节 → 透传主臂 move-joints（同构假设，见 warnings）
 * 老服务端没有 mode 字段时返回空串，UI 退回原来的「可用/不可用」文案。
 */
import type { System0TeleopFeatures } from './api';

export type FollowMode = 'native' | 'platform_pose' | 'platform_joint' | string | null | undefined;

export function followModeLabel(mode: FollowMode): string {
  switch (mode) {
    case 'native': return t('RAP 原生');
    case 'platform_pose': return t('平台姿态级');
    case 'platform_joint': return t('平台关节级');
    default: return '';
  }
}

export function followModeDescription(mode: FollowMode): string {
  switch (mode) {
    case 'native': return t('同一台 RAP 自己按臂对执行（arm-pair 原生跟随）');
    case 'platform_pose': return t('平台读从臂位姿，按 14 维动作块驱动主臂');
    case 'platform_joint': return t('平台读从臂关节，透传到主臂 move-joints');
    default: return '';
  }
}

/** 不可用时的缺项摘要（只列前两项，避免把长清单糊在界面上）。 */
export function followUnavailableHint(features?: System0TeleopFeatures | null): string {
  const missing = features?.master_follow_missing ?? [];
  if (!missing.length) return '';
  const head = missing.slice(0, 2).join('、');
  return t('缺 {0} 项能力：{1}{2}', { 0: missing.length, 1: head, 2: missing.length > 2 ? '…' : '' });
}

/** 同构假设等需要如实提示的内容。 */
export function followWarningText(features?: System0TeleopFeatures | null): string {
  return (features?.master_follow_warnings ?? []).join('；');
}
