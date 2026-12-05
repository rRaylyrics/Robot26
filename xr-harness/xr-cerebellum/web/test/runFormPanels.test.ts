// @vitest-environment happy-dom
/**
 * RunForm 左列方案栏的结构契约（RunForm 是「任务提交」左框里的全参数表单）。
 *
 * 这里不挂载组件：RunForm 由 client 注入驱动、挂载成本高且脆。本测试守的是
 * 用户能一眼看到的那一层——**栏位在不在、有没有被塞进别的栏里**。
 * 事故形态（2026-09 上线当天用户报「左框选项里没有 Monitor 方案」）：
 * Monitor 的整块设置被写在 `<CollapsiblePanel title="Watcher 方案">` 内部，
 * 折叠状态下左列根本看不到这一栏。
 *
 * 源码经 Vite 的 `?raw` 内联（vite/client 自带声明），不读磁盘、不依赖 cwd。
 */
import { describe, expect, it } from 'vitest';
import source from '../src/components/RunForm.vue?raw';

/** 面板开标签的 title（按出现顺序）。 */
function panelTitles(text: string): string[] {
  return [...text.matchAll(/<CollapsiblePanel\b[^>]*?\s:title="tr\('([^']+)'\)"/gs)].map((m) => m[1]!);
}

/** 面板开标签在源码里的下标（按出现顺序）。 */
function panelStarts(text: string): number[] {
  return [...text.matchAll(/<CollapsiblePanel\b/gs)].map((m) => m.index!);
}

const PANEL_CLOSE = '</CollapsiblePanel>';

describe('RunForm · Monitor secret presence', () => {
  it('renders and persists a masked saved secret, not YOUR_API_KEY', () => {
    expect(source).toContain('monitor_vlm_api_key_set === true');
    expect(source).toContain('v-model="displayMonitorVlmApiKey" type="password"');
    expect(source).not.toContain('v-model="form.monitor_vlm_api_key" type="password" placeholder="YOUR_API_KEY"');
    expect(source).toContain("const MONITOR_MASK = '••••••••••••••••••••••••••••••••'");
    expect(source).toContain('const reply = await props.client.saveSettings(runDefaults);');
    expect(source).toContain("form.monitor_vlm_api_key = value === MONITOR_MASK && monitorVlmSavedApiKey.value ? '' : value;")
  });
});

describe('RunForm · 左列方案栏', () => {
  it('归零速度滑块只在执行端 home 声明 duration_s 时出现', () => {
    // main 线 arm-home 没有 duration 字段：滑块必须由 /system0 的
    // home_duration_available 能力事实门控，不能对老机型假装可调。
    expect(source).toContain('homeDurationAvailable');
    expect(source).toContain('id="home-duration-input"');
    // 原生 home 固定「先微张、到位闭合」，没有平台侧夹爪开关。
    expect(source).not.toContain('home-gripper-open-chk');
  });
  it('遥操设置 · 主从跟随展示服务端给的路径模式与缺项/告警', () => {
    // 数据面已给 master_follow_mode/modes/warnings/missing（2026-11），界面必须
    // 露出来：可用时显示路径徽章，不可用时显示缺项，同构假设等显示告警。
    expect(source).toContain('data-testid="teleop-follow-mode"');
    expect(source).toContain('data-testid="teleop-follow-missing"');
    expect(source).toContain('data-testid="teleop-follow-warning"');
    expect(source).toContain('followModeText');
    expect(source).toContain('followMissingText');
  });

  it('遥操设置 独立成栏，夹在 系统设置 与 Action 方案 之间', () => {
    // 用户定调（2026-10）：接管那组 + 主从跟随/夹爪方向反转都是「遥操要选的
    // 东西」，既不属于系统运行偏好，也不属于机配——单独一栏，位置固定在
    // 系统设置之后、Action 方案（原「运动执行方案」）之前。
    const titles = panelTitles(source);
    const system = titles.indexOf('系统设置');
    const teleop = titles.indexOf('遥操设置');
    const execution = titles.indexOf('Action 方案');
    expect(system).toBeGreaterThanOrEqual(0);
    expect(teleop).toBe(system + 1);
    expect(execution).toBe(teleop + 1);
  });

  it('接管那组与两个遥操开关都在 遥操设置 栏体内，不在系统设置/System0 执行层', () => {
    const starts = panelStarts(source);
    const titles = panelTitles(source);
    const start = starts[titles.indexOf('遥操设置')]!;
    const body = source.slice(start, source.indexOf(PANEL_CLOSE, start));
    for (const anchor of [
      'data-setting-section="teleop"',
      'id="takeover-replay-chk"',
      'id="takeover-reason-required-chk"',
      'id="takeover-judge-equivalent-chk"',
      'data-testid="teleop-follow-switch"',
      'data-testid="teleop-gripper-switch"',
    ]) expect(body).toContain(anchor);
    // 系统设置栏内不再残留接管组（事故形态：同一组控件两处渲染，改一处不生效）。
    const systemStart = starts[titles.indexOf('系统设置')]!;
    const systemBody = source.slice(systemStart, source.indexOf(PANEL_CLOSE, systemStart));
    expect(systemBody).not.toContain('id="takeover-replay-chk"');
    expect(systemBody).not.toContain('settings-group-title">接管');
  });

  it('「保存平台运行默认设置」留在运行设置段、在任务卡操作之前', () => {
    const cardLoad = source.indexOf('class="card-load"');
    const saveDefaults = source.indexOf('data-testid="platform-defaults-save"');
    expect(cardLoad).toBeGreaterThanOrEqual(0);
    expect(saveDefaults).toBeGreaterThan(source.indexOf('class="setup-section setup-settings"'));
    expect(saveDefaults).toBeLessThan(cardLoad);
    expect(source).toContain('保存平台运行默认设置');
    expect(source).not.toContain('data-testid="system0-save-settings"');
  });

  it('Monitor 方案 是左列独立一栏，紧跟在 Watcher 方案 之后', () => {
    const titles = panelTitles(source);
    const watcher = titles.indexOf('Watcher 方案');
    const monitor = titles.indexOf('Monitor 方案');
    expect(watcher).toBeGreaterThanOrEqual(0);
    expect(monitor).toBeGreaterThanOrEqual(0);
    expect(monitor).toBe(watcher + 1);
  });

  it('Monitor 栏体在 Watcher 栏的收口之后（是兄弟栏，不是塞进去的子块）', () => {
    const starts = panelStarts(source);
    const titles = panelTitles(source);
    const watcherStart = starts[titles.indexOf('Watcher 方案')]!;
    const monitorStart = starts[titles.indexOf('Monitor 方案')]!;
    // Watcher 开标签 → Monitor 开标签之间必须已经出现 Watcher 的收口标签。
    const between = source.slice(watcherStart, monitorStart);
    expect(between).toContain(PANEL_CLOSE);
    // 反向断言：Watcher 栏体内不再含 Monitor 的栏体块（旧事故形态）。
    const watcherBody = source.slice(watcherStart, watcherStart + between.indexOf(PANEL_CLOSE));
    expect(watcherBody).not.toContain('monitor-options');
    expect(watcherBody).not.toContain('监视规则（一行一条）');
  });

  it('判定首帧 挂在 Link 方案栏里，不在「Watcher 共用设置」块内', () => {
    // 参考首帧只对 VLM 判定的 prompt 有意义：人工头不看画面、规则头不调模型，
    // 两个方案都没有这个概念——所以它是 Link 私有控件，不能放进"三方案都成立"
    // 的共用块（用户 2026-09 指出过一次）。
    // 锚在区块注释上（<label> 行会随排版微调，注释是这块的稳定标识）。
    const picker = source.indexOf('<!-- ===== 判定首帧（Link 私有');
    expect(picker).toBeGreaterThanOrEqual(0);
    const block = source.slice(picker, picker + 1600);
    expect(block).toContain('class="mode-switch initial-frame-switch"');
    expect(block).toContain('v-for="opt in INITIAL_FRAME_OPTIONS"');
    const linkTemplate = source.lastIndexOf(
      '<template v-if="judgeChoice === \'link\'">', picker);
    const linkTemplateEnd = source.indexOf('</template>', picker);
    expect(linkTemplate).toBeGreaterThanOrEqual(0);
    expect(linkTemplateEnd).toBeGreaterThan(picker);
    // 共用块的锚点必须排在它之后（即 picker 不在共用块里）。用分隔条的
    // 标记而不是文案——"Watcher 共用设置"这几个字在别处的注释里也出现过。
    const sharedDivider = source.indexOf(
      "<div class=\"watcher-common-divider\"><span>{{ tr('Watcher 共用设置') }}</span></div>");
    expect(sharedDivider).toBeGreaterThanOrEqual(0);
    expect(sharedDivider).toBeGreaterThan(picker);
  });

  it('判定首帧默认选中「指令首帧」，且老布尔值进表前一律归一', () => {
    // 表单初始默认 = 指令首帧（与服务端 INITIAL_FRAME_DEFAULT 同档）。
    expect(source).toContain("judge_initial_frame: 'instruction',");
    // 两条外部水合路径都必须过归一：localStorage 草稿 + 平台默认 saved_settings。
    // 漏掉任何一条，老布尔（判定首帧曾经是 bool）就会原样落进表单——三档按钮
    // 一个都不亮（true 不等于任何档位字符串），界面看着像"没选"。
    expect(source).toContain(
      'form.judge_initial_frame = normalizeInitialFrameMode(form.judge_initial_frame);');
    expect(source).toContain('? normalizeInitialFrameMode(value)');
  });

  it('判定首帧三档标签完整，且带按内容宽度排布的类', () => {
    // 「不带首帧」曾在共用块的两列栅格里被 flex:1 + nowrap 截成「不带首」，
    // initial-frame-switch 是那条换行/自适应规则的选择器——类名被删就会复发。
    for (const label of ['指令首帧', '任务首帧', '不带首帧']) {
      expect(source).toContain(`label: '${label}'`);
    }
    expect(source).toContain('mode-switch initial-frame-switch');
    expect(source).toContain('.mode-switch.initial-frame-switch');
  });

  it('Monitor 栏带折叠摘要与设置锚点（左列清单里可读出当前档位）', () => {
    const start = source.indexOf(":title=\"tr('Monitor 方案')\"");
    const opening = source.slice(Math.max(0, start - 200), start + 260);
    expect(opening).toContain(':summary="monitorSummary"');
    expect(opening).toContain('data-setting-section="monitor"');
  });

  it('人工辅助 挂在「Watcher 共用设置」块内，模型和规则均渲染', () => {
    // 用户定调（规则也可人工辅助）：人工辅助是自动判定头（Link/规则）共用的
    // 人侧覆盖通道——开关必须在共用块里、对两个方案都渲染；失败转接管仍为
    // Link 私有（规则头没有模型失败判定可转）。
    const sharedDivider = source.indexOf(
      "<div class=\"watcher-common-divider\"><span>{{ tr('Watcher 共用设置') }}</span></div>");
    expect(sharedDivider).toBeGreaterThanOrEqual(0);
    const assistCheck = source.indexOf('id="human-assist-chk"');
    expect(assistCheck).toBeGreaterThan(sharedDivider);
    // 共用块内 模型和规则共用一个人工辅助模板块。
    const assistTemplate = source.lastIndexOf(
      "<template v-if=\"judgeChoice === 'link' || judgeChoice === 'rules'\">", assistCheck);
    expect(assistTemplate).toBeGreaterThan(sharedDivider);
    // 失败转接管保持 Link 私有（共用块内独立模板块）。
    const takeoverCheck = source.indexOf('id="takeover-on-error-chk"');
    expect(takeoverCheck).toBeGreaterThan(assistCheck);
    const takeoverTemplate = source.lastIndexOf(
      '<template v-if="judgeChoice === \'link\'">', takeoverCheck);
    expect(takeoverTemplate).toBeGreaterThan(assistCheck);
  });
});
