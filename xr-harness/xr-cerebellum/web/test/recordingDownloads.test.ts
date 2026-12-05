import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import RecordingDownloads from '../src/components/RecordingDownloads.vue';
import { CerebellumClient } from '../src/api';

it('requests one background export and enables download when its bag is ready', async () => {
  vi.useFakeTimers();
  const client = new CerebellumClient();
  const exportBag = vi.spyOn(client, 'standardBagExport')
    .mockResolvedValueOnce({ mode: 'on_demand', state: 'not_requested' })
    .mockResolvedValueOnce({ mode: 'on_demand', state: 'pending' })
    .mockResolvedValueOnce({ mode: 'on_demand', state: 'ready' });
  const wrapper = mount(RecordingDownloads, {
    props: { taskId: 'run-deferred', client, deferred: true, recordingStatus: 'ready' },
  });
  try {
    const urls = () => wrapper.findAll('a').map(link => link.attributes('href'));
    const recording = '/cerebellum/recordings/run-deferred';
    await flushPromises();
    expect(urls()).toEqual([`${recording}/download_replay`]);
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.get('button').attributes('disabled')).toBeDefined();
    expect(urls()).toEqual([`${recording}/download_replay`]);
    await vi.advanceTimersByTimeAsync(2000);
    await flushPromises();
    expect(urls()).toEqual([
      `${recording}/standard_bag/download`, `${recording}/download_replay`, `${recording}/download_full`,
    ]);
    await vi.advanceTimersByTimeAsync(2000);
    expect(exportBag.mock.calls).toEqual([
      ['run-deferred', false], ['run-deferred', true], ['run-deferred', false],
    ]);
  } finally {
    wrapper.unmount();
    vi.useRealTimers();
  }
});
