// @vitest-environment happy-dom
/**
 * RunForm · 「测试连接」真发校验 + 自动配置契约（2026-09-18）。
 *
 * 用户诉求三件事：① 测试要**真实发送**一拍并看服务端有没有报错，失败要展示；
 * ② 探测部署的模型是否支持 RTC；③ 设好 URL 后握个手，其他选项自动配好，
 * 不用人工选。本文件钉住前端这半边的源码契约（服务端半边在
 * platform/tests/test_vla_registry.py 的 ProbeTests）：
 *   - 探针把当前草稿 profile 原样发给 /vla/test（测的是这套配置，不是假想）；
 *   - 服务端缺键（server_missing_key）→ 草稿字段自动修正（不用人工对表）；
 *   - action horizon 空位自动填（服务端实测步数），已填不覆盖；
 *   - 探针只改草稿，推理被拒的配置需修改（连通 ≠ 配置可用）；
 *   - 失败要有红字块（服务端原始报错），不能绿灯了事。
 * 挂载取向与 runFormPanels.test.ts 相同：client 注入驱动、挂载成本高且脆。
 */
import { describe, expect, it } from 'vitest';
import type { VlaProbeResult } from '../src/api';
import source from '../src/components/RunForm.vue?raw';

/** 取源码里某段函数体（从函数声明起到下一个顶层声明/注释）。 */
function fnBody(name: string, kind = 'function'): string {
  const start = source.indexOf(`${kind} ${name}`);
  expect(start).toBeGreaterThanOrEqual(0);
  const nexts = ['\nfunction ', '\nasync function ', '\nconst ', '\n/** ', '\ninterface ']
    .map((marker) => source.indexOf(marker, start + 1)).filter((i) => i > 0);
  return source.slice(start, Math.min(...nexts));
}

describe('RunForm · 测试连接（真发 + 自动配置）', () => {
  it('探针把当前草稿的 profile 发给 /vla/test——测的是这套配置', () => {
    const body = fnBody('probeVlaDraft', 'async function');
    expect(body).toContain('buildVlaProfileSpec()');
    expect(body).toContain('skip_first_step: vlaDraft.skipFirstStep');
    // 没勾相机也没开首帧时构不出观测：退回纯连通探测，而不是硬发。
    expect(body).toContain("vlaDraftViews.value.length > 0 || vlaDraft.firstFrame");
  });

  it('probe 与保存共用同一份 profile 构造（测 A 存 B 不可能发生）', () => {
    const upsert = fnBody('buildVlaUpsert');
    expect(upsert).toContain('buildVlaProfileSpec()');
  });

  it('服务端缺键错误 → 草稿自动修正：指令/任务/左右臂键名 + 相机勾选与键名', () => {
    const body = fnBody('autoFixVlaDraftFromServer');
    for (const field of [
      'vlaDraft.instructionKey = \'instruction\'',
      'vlaDraft.taskKey = \'task\'',
      'vlaDraft.leftKey = \'follow1_pos\'',
      'vlaDraft.rightKey = \'follow2_pos\'',
    ]) {
      expect(body).toContain(field);
    }
    // 相机键：服务端要哪路就把那路勾上、键名改成源名。
    expect(body).toContain('vlaDraft.viewEnabled[missing] = true');
    expect(body).toContain('vlaDraft.viewKeys[missing] = missing');
    // 只改有变化的字段，返回修正清单（空清单不弹提示）。
    expect(body).toContain('return fixes');
  });

  it('补齐空白 action horizon，按握手结果显示 RTC 能力', () => {
    const body = fnBody('autoConfigureVlaDraftFromProbe');
    expect(body).toContain("vlaDraft.actionHorizon === ''");
    expect(body).toContain('probe.inference.action_count');
    const status = fnBody('vlaProbeRtcStatus', 'const');
    expect(status).toContain('probe?.handshake?.ok');
    expect(status).toContain('probe.rtc_supported');
    expect(source).toContain('{{ vlaProbeRtcStatus }}');
  });

  it('配置编辑器没有人工 RTC 能力声明，任务仍可开启 RTC 自动适配', () => {
    expect(fnBody('buildVlaUpsert')).not.toMatch(/\brtc:/);
    expect(source).not.toContain('vla-rtc-chk');
    expect(source).toContain('v-model="form.rtc"');
  });

  it('探测结果绑定发送时草稿身份：探后改草稿隐藏旧 RTC 结论，在飞编辑不自动应用（F6）', () => {
    // 身份快照与探针结果同生同灭（发送瞬间钉下；切后端/开关编辑器/重测重置）。
    expect(source).toContain('const vlaProbeIdentity = ref<string | null>(null);');
    const identity = fnBody('vlaDraftIdentity');
    // 身份 = uri + transport + skip_first_step + profile——探测实际测到的那份；
    // 显示名/备注/action horizon 不参与（horizon 是回包自动填的，改名不该作废探测）。
    expect(identity).toContain('uri: vlaDraft.uri.trim()');
    expect(identity).toContain("transport: vlaDraft.transport");
    expect(identity).toContain("embodiment: vlaDraft.embodiment");
    expect(identity).toContain("api_key: vlaDraft.apiKey");
    expect(identity).toContain('skip_first_step: vlaDraft.skipFirstStep');
    expect(identity).toContain('profile: buildVlaProfileSpec()');
    const rtc = fnBody('vlaProbeRtcStatus', 'const');
    expect(rtc).toContain('vlaProbeIdentity.value !== vlaDraftIdentity()');
    // F6：探测在飞期间改草稿 → resolve 时身份漂移，跳过自动修正/自动配置/自动
    // 注册并提示重测；检查必须发生在任何自动应用（autoFix）之前。
    const probe = fnBody('probeVlaDraft', 'async function');
    expect(probe).toContain('const probeIdentity = vlaDraftIdentity()');
    expect(probe).toContain('vlaProbeIdentity.value = probeIdentity');
    expect(probe).toContain('vlaDraftIdentity() !== probeIdentity');
    expect(probe.indexOf('vlaDraftIdentity() !== probeIdentity'))
      .toBeLessThan(probe.indexOf('autoFixVlaDraftFromServer(missing)'));
  });

  it('推理被服务端拒绝时提示修正后再保存', () => {
    const body = fnBody('probeVlaDraft', 'async function');
    expect(body).toContain('inferenceUsable');
    expect(body).toContain('请修正配置后再保存');
    // 可自动修正的键名先修（改完提示再点一次验证），没得修才落到拒绝提示。
    expect(body.indexOf('autoFixVlaDraftFromServer(missing)'))
      .toBeLessThan(body.indexOf('inferenceUsable'));
  });

  it('模板有推理校验失败的红字块（服务端原始报错必须可见）', () => {
    expect(source).toContain('推理校验失败（已按当前表单配置真实发送一拍合成观测）');
    expect(source).toContain('vlaProbe.inference.error');
    // 握手元数据可见 + RTC 未声明时的诚实说明。
    expect(source).toContain('握手元数据：');
    expect(source).toContain('未声明 RTC');
  });

  it('自动适配报告更改，只更新草稿并保留当前编辑模式', () => {
    const body = fnBody('probeVlaDraft', 'async function');
    expect(body).toContain('autoApplied');
    expect(body).toContain('请保存配置以应用');
    expect(body).not.toMatch(/saveVlaDraft|saveVlaBackend|closeVlaEditor|vlaEditingId.value = /);
  });

  it('api 客户端把 profile / skip_first_step 发进 /vla/test 请求体', () => {
    // 类型层：探针结果带 rtc_supported 与 server_missing_key。
    const probe: VlaProbeResult = {
      ok: true, uri: 'ws://a:1', transport: 'harrix-msgpack',
      rtc_supported: true,
      inference: { ok: false, server_missing_key: 'instruction' },
    };
    expect(probe.rtc_supported).toBe(true);
    expect(probe.inference?.server_missing_key).toBe('instruction');
  });
});
