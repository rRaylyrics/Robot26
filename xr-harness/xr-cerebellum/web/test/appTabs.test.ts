// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import source from '../src/App.vue?raw';

describe('工作区依判定方案切换内容', () => {
  it('发件、收件、日志和事件流使用同一画布', () => {
    expect(source).not.toContain('class="workspace-tabs"');
    for (const slot of ['outbox', 'inbox', 'vla', 'watcher']) expect(source).toContain('<template #' + slot + '>');
  });
  it('判定画面切换不强制跳页（旧 watch(activeSurface) 跳页已移除）', () => {
    expect(/activeTab\.value = 'human'/.test(source)).toBe(false);
    expect(/activeTab\.value = 'scheme'/.test(source)).toBe(false);
  });
  it('开跑一律回主窗口（lanes），不随判定头分流', () => {
    expect(/activeTab\.value = 'lanes';/.test(source)).toBe(true);
  });
  it('主窗口按判定头换芯都在 lanes pane 内（日志/方案态/三栏视图）', () => {
    expect(/<HumanLogView v-if="activeSurface === 'human-judge'"/.test(source)).toBe(true);
    expect(/<SchemeStatusPanel v-else-if="activeSurface !== 'link-lanes'"/.test(source)).toBe(true);
    expect(/<WatcherLanes v-else/.test(source)).toBe(true);
    expect(/v-show="activeTab === 'human'"/.test(source)).toBe(false);
    expect(/v-show="activeTab === 'scheme'"/.test(source)).toBe(false);
  });
  it('人工操控台只在主窗口常驻（human 页签 id 已不存在）', () => {
    expect(source).toMatch(/humanConsoleVisible = computed\(\(\) => activeTab.value === 'lanes'\s+&& \(consoleWorkspace.value \|\| agentWorkspaceOpen.value \|\| humanMode.value \|\| assistAvailable.value\)\)/);
    expect(source).toMatch(/<HumanJudgePanel\s+v-show="humanConsoleVisible"/);
    expect(/activeTab === 'lanes' \|\| activeTab === 'human'/.test(source)).toBe(false);
  });
});