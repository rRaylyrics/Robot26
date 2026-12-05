import { describe, expect, it } from 'vitest';
import {
  followModeDescription,
  followModeLabel,
  followUnavailableHint,
  followWarningText,
} from '../src/followMode';
import type { System0TeleopFeatures } from '../src/api';

function features(over: Partial<System0TeleopFeatures> = {}): System0TeleopFeatures {
  return { master_follow: true, gripper_reverse: true, ...over };
}

describe('followMode · 展示词表', () => {
  it('三条路径各有中文名与说明', () => {
    expect(followModeLabel('native')).toBe('RAP 原生');
    expect(followModeLabel('platform_pose')).toBe('平台姿态级');
    expect(followModeLabel('platform_joint')).toBe('平台关节级');
    expect(followModeDescription('native')).toContain('arm-pair');
    expect(followModeDescription('platform_pose')).toContain('14 维');
    expect(followModeDescription('platform_joint')).toContain('move-joints');
  });

  it('老服务端没有 mode 时不显示徽章文案（空串）', () => {
    expect(followModeLabel(null)).toBe('');
    expect(followModeLabel(undefined)).toBe('');
    expect(followModeDescription('unknown-mode')).toBe('');
  });

  it('缺项摘要只列前两项并给总数', () => {
    expect(followUnavailableHint(features({
      master_follow: false,
      master_follow_missing: ['native.follow', 'trajectory.left', 'joints.left.source'],
    }))).toBe('缺 3 项能力：native.follow、trajectory.left…');
    expect(followUnavailableHint(features({ master_follow: false }))).toBe('');
    expect(followUnavailableHint(null)).toBe('');
  });

  it('同构假设等 warnings 如实拼出来', () => {
    expect(followWarningText(features({
      master_follow_warnings: ['关节级镜像按同构透传'],
    }))).toBe('关节级镜像按同构透传');
    expect(followWarningText(features())).toBe('');
  });
});
