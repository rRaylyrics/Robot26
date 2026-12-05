import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import TaskHistory from '../src/components/TaskHistory.vue';
import type { CerebellumClient, TaskEntry, TaskRecording } from '../src/api';

function task(id: string, recording: TaskRecording | null): TaskEntry {
  return {
    task_id: id, active: false, vla: null, watch: null, verdict: null,
    instruction: '把餐巾纸放到盒子里', updated_at: 1_700_000_000_000,
    recording,
  } as unknown as TaskEntry;
}

function rec(overrides: Partial<TaskRecording> = {}): TaskRecording {
  return {
    status: 'ready', duration_s: 12, record_video: true, samples: 300,
    videos: ['front', 'left', 'right'], package_bytes: 1024,
    manifest_url: '', download_url: '', ...overrides,
  };
}

/** 分页接口只喂一行；列渲染才是被测对象。 */
function client(entries: TaskEntry[]): CerebellumClient {
  return {
    list: vi.fn().mockResolvedValue([]),
    tasksPage: vi.fn().mockResolvedValue({
      rows: entries.map((t) => ({ kind: 'task', task: t })),
      total_rows: entries.length, total_tasks: entries.length,
    }),
    uploadQueueStatus: vi.fn().mockResolvedValue({ items: [], paused: false }),
    recordingVideoEncode: vi.fn().mockResolvedValue({ ok: true, state: 'encoded' }),
  } as unknown as CerebellumClient;
}

async function mountHistory(recording: TaskRecording | null, clientOverride?: CerebellumClient) {
  const api = clientOverride ?? client([task('run-x', recording)]);
  const w = mount(TaskHistory, {
    props: { client: api, currentTaskId: null, active: false },
  });
  await flushPromises();
  await w.setProps({ active: true });
  await flushPromises();
  for (let i = 0; i < 4; i += 1) {
    await flushPromises();
    await Promise.resolve();
  }
  return { w, api };
}

async function badges(recording: TaskRecording | null): Promise<string> {
  // 组件用 v-show 常驻，首拍在建组件当下就打（poller immediate）。它读的
  // sortKey 声明在脚本后段——测试里同步挂载会在建组件途中就读到它，只能挂
  // 在下一个宏任务（与 App 里 v-show 挂载时序一致）。
  const w = mount(TaskHistory, {
    props: { client: client([task('run-x', recording)]), currentTaskId: null, active: false },
  });
  await flushPromises();
  await w.setProps({ active: true });
  await flushPromises();
  for (let i = 0; i < 4; i += 1) {
    await flushPromises();
    await Promise.resolve();
  }
  return w.findAll('.video-badge').map((n) => n.text()).join('|');
}

describe('任务历史筛选', () => {
  it('下拉筛选组合发送给服务端，切换筛选回到首页，清除后恢复全部记录', async () => {
    const api = client([task('run-filter', rec())]);
    vi.mocked(api.tasksPage).mockResolvedValue({
      rows: [{ kind: 'task', task: task('run-filter', rec()) }], total_rows: 100, total_tasks: 100,
    });
    const { w } = await mountHistory(null, api);
    try {
      await w.findAll('button').find((b) => b.text() === '下一页 ›')!.trigger('click');
      await flushPromises();
      expect(vi.mocked(api.tasksPage).mock.lastCall?.[0]).toBeGreaterThan(0);
      const selects = w.findAll('.filter-group select');
      await selects[0]!.setValue('done');
      await flushPromises();
      await selects[1]!.setValue('human');
      await flushPromises();
      expect(api.tasksPage).toHaveBeenLastCalledWith(
        0, expect.any(Number), undefined, undefined,
        { upload: 'done', watcher: 'human', card_id: '' },
      );
      const search = w.get('input[type="search"]');
      await search.setValue('  Apple ');
      await search.trigger('keydown', { key: 'Enter' });
      await flushPromises();
      expect(api.tasksPage).toHaveBeenLastCalledWith(
        0, expect.any(Number), undefined, undefined,
        { upload: 'done', watcher: 'human', card_id: '', query: 'Apple' },
      );
      await w.findAll('button').find((b) => b.text() === '清除筛选')!.trigger('click');
      await flushPromises();
      expect(vi.mocked(api.tasksPage).mock.lastCall?.[4]).toEqual({
        upload: '', watcher: '', card_id: '',
      });
      expect(selects.map((s) => (s.element as HTMLSelectElement).value)).toEqual(['', '', '']);
    } finally {
      w.unmount();
    }
  });
});

describe('任务历史「视频」列', () => {
  beforeEach(() => vi.clearAllMocks());

  it('已出片：按路数显示 ✓ 3 路', async () => {
    expect(await badges(rec())).toContain('✓ 3 路');
  });

  it('manifest 把 cv2 缺失写进 videos.error 时显示编码失败，而不是误报有片', async () => {
    // 现场形状：{"videos": {"error": "OpenCV unavailable: No module named 'cv2'"}}
    const text = await badges(rec({ videos: ['error'], record_video: true }));
    expect(text).toContain('编码失败');
    expect(text).not.toContain('✓');
  });

  it('未勾录制 / 收尾中 / 无包 各说各话', async () => {
    expect(await badges(rec({ record_video: false, videos: [] }))).toContain('未录制');
    expect(await badges(rec({ status: 'finalizing', videos: [] }))).toContain('编码中');
    expect(await badges(rec({ status: 'ready', videos: [] }))).toContain('无帧');
    expect(await badges(null)).toContain('—');
  });
});

describe('任务历史「视频」列 · 补编', () => {
  beforeEach(() => vi.clearAllMocks());

  it('可补编时「编码失败」是可点的按钮，点下去调补编接口', async () => {
    const { w, api } = await mountHistory(
      rec({ videos: ['error'], record_video: true, video_retryable: true }));
    const btn = w.find('.video-badge.retry');
    expect(btn.exists()).toBe(true);
    expect(btn.text()).toContain('可补编');
    await btn.trigger('click');
    await flushPromises();
    expect(api.recordingVideoEncode).toHaveBeenCalledWith('run-x');
  });

  it('不可补编（老服务端无此键 / 源帧已删）时只是徽章，点了也没反应', async () => {
    const { w } = await mountHistory(
      rec({ videos: ['error'], record_video: true, video_retryable: false }));
    expect(w.find('.video-badge.retry').exists()).toBe(false);
    expect(w.find('.video-badge').text()).toContain('编码失败');
  });

  it('补编失败把服务端原因原样说出来（最常见：还是没 cv2）', async () => {
    const api = client([task('run-x', rec({ videos: ['error'], video_retryable: true }))]);
    (api.recordingVideoEncode as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: false, state: 'failed', detail: "OpenCV unavailable: No module named 'cv2'",
    });
    const { w } = await mountHistory(rec({ videos: ['error'], video_retryable: true }), api);
    await w.find('.video-badge.retry').trigger('click');
    await flushPromises();
    const note = w.find('.video-encode-note');
    expect(note.exists()).toBe(true);
    expect(note.text()).toContain('cv2');
  });
});
