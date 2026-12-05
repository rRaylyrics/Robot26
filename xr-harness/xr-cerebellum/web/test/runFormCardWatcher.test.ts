// @vitest-environment happy-dom
/**
 * RunForm 卡片×Watcher 方案的参数裁剪契约(2026-09-13 用户定调):
 *
 *   - 保存/生成卡片只存本方案用到的参数——Link 卡带 VLM 接入与人工辅助/规则
 *     兜底当前值,规则卡带规则参数与人工辅助当前值,人工判定卡三样都不带;
 *     归位判完成的判据宽度三键只在勾选(归位判完成=规则兜底开)后随卡。
 *   - 加载卡片时,卡片未携带的联动字段→空/默认(文本 '',布尔 false,数值
 *     表单默认)——如加载人工判定卡,Link 的 VLM 地址必为空。
 *   - 发车语义(用户定调放宽):人工辅助对 Link/规则两个自动判定头同款受理
 *     ——cardRunPayload/RunForm.submit 的守卫只对人工判定头剥离,规则卡的
 *     human_assist=true 直发,服务端同语义受理。
 *
 * 不挂载组件:?raw 守源码文案(与 runFormPanels.test.ts 同模式)。
 */
import { describe, expect, it } from 'vitest';
import source from '../src/components/RunForm.vue?raw';

describe('RunForm · 卡片 Watcher 参数裁剪', () => {
  it('human_assist:Link+规则带真值,人工判定/Pipeline 卡不带(sanitize 剔除 undefined)', () => {
    expect(source).toContain("human_assist: form.watcher_type !== 'human' ? form.human_assist : undefined,");
  });

  it('home_judge(规则兜底):人工判定卡不带', () => {
    expect(source).toContain("home_judge: form.watcher_type === 'human' ? undefined : form.home_judge,");
  });

  it('motion_judge(无运动判失败):仅规则卡带,判定时长按勾选随卡', () => {
    expect(source).toContain("motion_judge: form.watcher_type === 'rules' ? form.motion_judge : undefined,");
    expect(source).toContain("? { motion_judge_timeout_s: form.motion_judge_timeout_s }");
  });

  it('归位判完成宽度三键只在勾选后随卡(与 UI 展开条件一致)', () => {
    expect(source).toContain("...(form.watcher_type !== 'human' && form.home_judge");
    expect(source).toContain('home_judge_settle_s: form.home_judge_settle_s');
    expect(source).toContain('home_judge_tolerance_deg: form.home_judge_tolerance_deg');
    expect(source).toContain('home_judge_pos_tol_m: form.home_judge_pos_tol_m');
  });

  it('takeover_on_error(失败转接管)仅 Link 带(Pipeline 不带)', () => {
    expect(source).toContain("takeover_on_error: form.watcher_type === 'vlm' ? form.takeover_on_error : undefined,");
  });

  it('加载卡片:联动字段复位表(文本/布尔/默认)在水合前生效', () => {
    expect(source).toContain('CARD_APPLY_WATCHER_RESET_TEXT');
    expect(source).toContain('CARD_APPLY_WATCHER_RESET_BOOL');
    expect(source).toContain('CARD_APPLY_WATCHER_RESET_DEFAULTS');
    expect(source).toContain("'vlm_base_url', 'vlm_model', 'vlm_api_key', 'watch_rules'");
    expect(source).toContain("'home_judge', 'motion_judge', 'takeover_on_error'");
    expect(source).toContain('flat.human_assist : savedPlatformSettings.value.human_assist !== false');
    expect(source).toContain('Object.assign(form as unknown as Record<string, unknown>, CARD_APPLY_WATCHER_RESET_DEFAULTS)');
  });

  it('旧「非 Link 强制 false」收尾已整链移除(由复位表承接,规则卡的辅助值随卡恢复)', () => {
    expect(source).not.toContain("if (form.watcher_type !== 'vlm') {");
    expect(source).not.toContain('form.human_assist = false;\n    form.takeover_on_error = false;');
  });
});
