// @vitest-environment happy-dom
/**
 * RunForm · 模型配置编辑器「另存为新配置」的行为契约（2026-09-17）。
 *
 * 背景：编辑既有模型配置时原来只有「保存配置」（原地覆盖）。用户要的是
 * 「另存为新配置」——以当前表单新建一条注册表条目，原配置不动，相当于
 * 复制一份再改参，不必手工抄。
 *
 * 与 runFormPanels.test.ts 同一取向：RunForm 由 client 注入驱动、挂载成本
 * 高且脆，这里守源码契约。核心不变量：
 *   1. 按钮只在编辑既有条目时渲染（新建态的主按钮本来就是「保存为新配置」）；
 *   2. 同名拒绝：服务端 id 由显示名铸造（label→slug），同名 = 同 id = 覆盖，
 *      所以「另存」连正在编辑的原条目也算冲突（includeSelf），且不走
 *      「保存配置」那条覆盖确认路径——另存的本意就是不覆盖任何东西；
 *   3. 请求体不带 id（服务端铸新 id 落新记录），原条目整份拷贝（rtc 等
 *      注册表字段不丢），草稿清空的字段不从原条目漏回来。唯一例外
 *      （2026-09-19 F7）：profile 的未知扩展节不随拷贝——服务端
 *      resolve_profile 遇未知节直接 400 unknown section，整包复制
 *      会让另存稳定失败；profile 归一化到编辑器已知五节。
 *
 * 2026-09-20 追加（用户要求）：编辑既有条目时点「保存配置」不再直接原地
 * 覆盖，先弹二次确认弹层——覆盖当前配置 / 另存为新配置 / 取消。新建态
 * （vlaEditingId 为空）无歧义，仍直接保存；探测成功的自动注册不弹。
 */
import { describe, expect, it } from 'vitest';
import source from '../src/components/RunForm.vue?raw';

/** 取源码里某段函数体（从签名到下一个顶层函数声明）。 */
function fnBody(name: string): string {
  const start = source.indexOf(`function ${name}`);
  expect(start).toBeGreaterThanOrEqual(0);
  const next = source.indexOf('\nasync function ', start + 1);
  const nextSync = source.indexOf('\nfunction ', start + 1);
  const nextComment = source.indexOf('\n/** ', start + 1);
  const end = Math.min(...[next, nextSync, nextComment].filter((i) => i > 0));
  return source.slice(start, end);
}

describe('RunForm · 模型配置「另存为新配置」', () => {
  it('按钮只在编辑既有条目时渲染，接线到 saveVlaDraftAsNew，禁用门与「保存配置」一致', () => {
    const btn = source.indexOf('class="vla-save-as secondary"');
    expect(btn).toBeGreaterThanOrEqual(0);
    const block = source.slice(Math.max(0, btn - 300), btn + 300);
    expect(block).toContain('v-if="vlaEditingId"');
    expect(block).toContain('@click="saveVlaDraftAsNew"');
    // 校验错误 / 保存中不可点，与主保存按钮同一道门。
    expect(block).toContain(':disabled="vlaSaving || !!vlaDraftError"');
    // 悬浮提示讲明语义（原配置不动、需改显示名）。
    expect(block).toContain('原配置保持不动');
  });

  it('操作行按钮顺序：测试连接 → 保存配置 → 另存为新配置 → 删除', () => {
    const actions = source.indexOf('<div class="vla-editor-actions">');
    expect(actions).toBeGreaterThanOrEqual(0);
    const region = source.slice(actions, source.indexOf('</div>', source.indexOf('删除', actions)));
    const order = [
      region.indexOf('@click="probeVlaDraft"'),
      // 主按钮接二次确认入口（编辑态先弹层，新建态直存），不再直连 saveVlaDraft。
      region.indexOf('@click="onVlaSaveClick"'),
      region.indexOf('@click="saveVlaDraftAsNew"'),
      region.indexOf('@click="deleteVlaEntry"'),
    ];
    expect(order.every((i) => i >= 0)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
  });

  it('同名检查连正在编辑的原条目也算冲突（includeSelf），且另存不走覆盖确认', () => {
    // 服务端 id 由显示名铸造：同名只会落回原条目（ASCII）或另铸同名重复条目
    // （中文），「另存」必须先改名。
    expect(source).toContain('vlaLabelCollision({ includeSelf: true })');
    const saveAs = fnBody('saveVlaDraftAsNew');
    // 同名必须改名，保存或另存都不能跳去覆盖另一条连接。
    expect(fnBody('saveVlaDraft')).not.toContain('window.confirm');
    expect(saveAs).not.toContain('window.confirm');
    expect(saveAs).toContain('另存为新配置需要先改「显示名」');
  });

  it('同名比对按 label 先行（中文显示名铸不出 slug，2026-09-18 真机验证的洞）', () => {
    // 纯中文显示名在服务端铸 vla-<uuid> 随机 id：旧实现 slug 为空就提前返回，
    // 同名中文条目可以连存好几条。修复 = label 相等也算冲突，slug 的 id 铸造
    // 撞车再补一道；豁免自己按条目 id（条目改名后 id≠slug，按 slug 豁免会误报）。
    const body = fnBody('vlaLabelCollision');
    expect(body).toContain('option.label === label || (slug !== \'\' && option.id === slug)');
    expect(body).toContain('option.id === vlaEditingId.value');
    expect(body).not.toContain('if (!slug) return null');
  });

  it('另存的请求体不带 id：buildVlaUpsert 的 asNew 省掉原条目 id', () => {
    expect(source).toContain('vlaEditingId.value && !opts.asNew ? { id: vlaEditingId.value }');
  });

  it('buildVlaUpsertAsNew 是原条目的完整拷贝（profile 未知节除外）：整份在前、草稿在后，id 摘掉', () => {
    const body = fnBody('buildVlaUpsertAsNew');
    // 原条目字段（rtc / version / capabilities / 未知扩展键…）原样带过去。
    expect(body.indexOf('...(source ?? {})')).toBeGreaterThanOrEqual(0);
    // 草稿覆盖编辑器暴露的字段：顺序必须是 source 在前、draft 在后。
    expect(body.indexOf('...(source ?? {})'))
      .toBeLessThan(body.indexOf('...buildVlaUpsert({ asNew: true })'));
    // 整份拷贝会把原条目的 id 带进来，必须显式摘掉。
    expect(body).toContain('delete upsert.id');
    // 草稿清空的字段不能从原条目漏回拷贝。
    expect(body).toContain("if (!vlaDraft.notes.trim()) delete upsert.notes");
    expect(body).toContain("if (vlaDraft.actionHorizon === '') delete upsert.action_horizon");
    // profile 归一化到编辑器已知五节白名单（2026-09-19 F7）：源条目的未知
    // 扩展节（编辑器不渲染）不随拷贝——服务端 resolve_profile 遇未知节 400
    // unknown section，整包复制会让另存稳定失败。原有「未知节随拷贝」的
    // 合并环必须已移除；已知节深拷贝仍走 cloneJsonValue。
    expect(body).toContain('knownSections.has(key)');
    expect(body).not.toContain('if (!known.has(key))');
    expect(body).toContain('cloneJsonValue');
  });

  it('保存成功后选中新条目，且「另存」按钮有样式（次级描边，不抢主按钮）', () => {
    const saveAs = fnBody('saveVlaDraftAsNew');
    expect(saveAs).toContain('form.vla_backend = payload.backend.id');
    expect(source).toContain('.vla-save-as {');
    // 操作行按钮两列网格排布：等宽等高两两成行，不再随文字长度挤成一团（2026-09-24）。
    expect(source).toContain('vla-editor-actions {\n  display: grid;\n  grid-template-columns: 1fr 1fr;');
  });

  it('编辑器下方的提示文案提到二次确认与「另存为新配置」不改原配置（可发现性）', () => {
    expect(source).toContain('要直接覆盖这条配置，还是以当前表单内容另存一条新配置？');
    expect(source).toContain('「另存为新配置」原配置不动');
  });

  it('保存主按钮入口：编辑态先弹二次确认弹层，新建态直接保存（2026-09-20）', () => {
    const body = fnBody('onVlaSaveClick');
    // 校验错误 / 保存中的禁用门与「保存配置」按钮一致。
    expect(body).toContain('if (vlaDraftError.value || vlaSaving.value) return');
    // 编辑态（vlaEditingId 非空）不直接 saveVlaDraft——先开弹层问覆盖还是另存。
    expect(body).toContain('if (!vlaEditingId.value)');
    expect(body.indexOf('void saveVlaDraft()'))
      .toBeLessThan(body.indexOf('vlaSaveChoiceOpen.value = true'));
  });

  it('二次确认弹层：覆盖当前配置 / 另存为新配置 / 取消 三键接线', () => {
    const overlay = source.indexOf('class="vla-choice-overlay"');
    expect(overlay).toBeGreaterThanOrEqual(0);
    // v-if 写在 class 属性之前，切片往前让一点。
    const dialog = source.slice(overlay - 120, overlay + 4000);
    expect(dialog).toContain('v-if="vlaSaveChoiceOpen && vlaEditingId"');
    expect(dialog).toContain('覆盖当前配置');
    expect(dialog).toContain('@click="confirmVlaOverwrite"');
    expect(dialog).toContain('另存为新配置');
    expect(dialog).toContain('@click="confirmVlaSaveAsNew"');
    expect(dialog).toContain('取消');
    // 点遮罩空白等同取消。
    expect(dialog).toContain('@click.self="vlaSaveChoiceOpen = false"');
    // 弹层里说清「另存」需改名（同名拒绝）。
    expect(dialog).toContain('同名会被拒绝');
  });

  it('两个确认分支各自收层后走对应保存路径', () => {
    const overwrite = fnBody('confirmVlaOverwrite');
    expect(overwrite.indexOf('vlaSaveChoiceOpen.value = false'))
      .toBeLessThan(overwrite.indexOf('void saveVlaDraft()'));
    const saveAs = fnBody('confirmVlaSaveAsNew');
    expect(saveAs.indexOf('vlaSaveChoiceOpen.value = false'))
      .toBeLessThan(saveAs.indexOf('void saveVlaDraftAsNew()'));
  });
});
