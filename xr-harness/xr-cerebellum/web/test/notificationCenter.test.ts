// @vitest-environment happy-dom
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, expect, it } from 'vitest';
import { TAKEOVER_RETURNED, type AgentAnnouncement } from '../src/agentAnnouncements';
import AgentMessageCenter from '../src/components/AgentMessageCenter.vue';
import AgentMessageDetail from '../src/components/AgentMessageDetail.vue';
import { setLocale } from '../src/i18n';

afterEach(() => setLocale('zh-CN'));

it('shows a handoff as a task notification with its associated run', async () => {
  const item: AgentAnnouncement = {
    seq: 7, at_unix_ms: Date.now(), path: TAKEOVER_RETURNED, before: null, after: null,
    task_id: 'run-handoff',
  };
  const center = mount(AgentMessageCenter, { global: { stubs: { Teleport: true } }, props: { history: [item], unread: 1 } });
  expect(center.get('.msg-btn').attributes('aria-label')).toBe('消息中心（1 条未读）');
  await center.get('.msg-btn').trigger('click');
  await flushPromises();
  const card = center.get('.msg-card');
  expect(card.text()).toContain('控制权已交回模型');
  expect(card.text()).toContain('任务');
  expect(card.find('.msg-card-delta').exists()).toBe(false);
  await card.trigger('click');
  expect(center.emitted('detail')?.[0]).toEqual([item]);

  const detail = mount(AgentMessageDetail, { props: { item } });
  expect(detail.text()).toContain('run-handoff');
  expect(detail.text()).not.toContain('改动前');
  setLocale('en-US');
  await detail.vm.$nextTick();
  expect(detail.text()).toContain('Control returned to the model');
  detail.unmount();
  center.unmount();
});
