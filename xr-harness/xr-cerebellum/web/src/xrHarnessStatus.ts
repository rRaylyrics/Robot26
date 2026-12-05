/** XR-Harness 保存回执的「重载三态」文案(纯函数,测试直取,不进组件)。
 *
 * 服务端保存时把配置增量同步到 XR-Harness v2 的 settings（在线进程即时
 * 生效），并保留 env 作为监督进程下次启动的来源。best-effort:
 * 探不到/超时都不阻断保存,结果进 reply.reload,这里统一翻成三态:
 *   ok + 双 running → 已重启生效
 *   ok 但有未起    → 已重载但状态异常(指引检查独立的网页嵌入/主机服务)
 *   !ok            → 下次启动生效(带原因)
 * reload 缺席(auto_launch=关,服务端不打)→ null,调用方走常规「已保存」。 */
export interface XrHarnessReloadResult {
  ok: boolean;
  mode?: string;
  error?: string;
  brain_running?: boolean;
  bridge_running?: boolean;
}

export type XrHarnessReloadStatus = { kind: 'ok' | 'warn'; text: string } | null;

export function xrHarnessReloadStatusText(
  reload: XrHarnessReloadResult | undefined | null,
): XrHarnessReloadStatus {
  if (!reload) return null;
  if (reload.ok) {
    if (reload.mode === 'v2-settings') {
      return { kind: 'ok', text: '已保存，XR-Harness v2 运行时配置已同步生效' };
    }
    if (reload.brain_running && reload.bridge_running) {
      return { kind: 'ok', text: '已保存,新参数已重启生效(大脑与界面桥已用新配置拉起)' };
    }
    return {
      kind: 'warn',
      text: '已保存,已重载但大脑/界面桥未在跑——请检查主机服务；右侧网页嵌入栏可用新窗口独立查看',
    };
  }
  const reason = reload.error || '未知原因';
  return { kind: 'warn', text: `已保存,下次启动生效(自动重载失败:${reason})` };
}
