import { afterEach, describe, expect, it, vi } from 'vitest';
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils';
import type { CerebellumClient, PlanSnapshot, Snapshot } from '../src/api';
import LivePlanInstructions from '../src/components/LivePlanInstructions.vue';

enableAutoUnmount(afterEach);

const plan: PlanSnapshot = {
  task: 'Original instruction', overall_goal: null, total: 2, active: 1, revision: 7,
  active_instruction: 'Current instruction', current_instruction: 'Current instruction',
  steps: [
    { id: 1, goal_id: 'current', instruction: 'Current instruction', status: 'active', corrections: 0 },
    { id: 2, goal_id: 'next', instruction: 'Upcoming instruction', status: 'pending', corrections: 0 },
  ],
};

function snapshot(activePlan: PlanSnapshot = plan): Snapshot {
  return {
    ok: true, busy: true, paused: true, started_at: 0, active_task_id: 'test-task',
    active_task: activePlan.task, active_instruction: activePlan.active_instruction, active_plan: activePlan,
  };
}

function render(activePlan: PlanSnapshot = plan) {
  const editRuntimePlan = vi.fn().mockResolvedValue({ ok: true, plan: activePlan });
  const wrapper = mount(LivePlanInstructions, {
    attachTo: document.body,
    props: {
      client: { editRuntimePlan } as unknown as CerebellumClient,
      snapshot: snapshot(activePlan), instruction: activePlan.current_instruction ?? '',
      instructionLabel: '实际传给 VLA 的指令',
    },
  });
  return { wrapper, editRuntimePlan };
}

describe('current task queue', () => {
  it('only displays a distinct optional goal', async () => {
    const { wrapper } = render();
    expect(wrapper.find('.task-goal').exists()).toBe(false);
    await wrapper.setProps({ snapshot: snapshot({ ...plan, overall_goal: 'Set the table' }) });
    expect(wrapper.get('.task-goal').text()).toContain('Set the table');
    await wrapper.setProps({ snapshot: snapshot({ ...plan, overall_goal: plan.current_instruction }) });
    expect(wrapper.find('.task-goal').exists()).toBe(false);
    await wrapper.setProps({
      snapshot: snapshot({ ...plan, overall_goal: undefined, task: plan.active_instruction }),
    });
    expect(wrapper.find('.task-goal').exists()).toBe(false);
  });

  it('keeps an edit through snapshot refresh and saves only the chosen instruction', async () => {
    const { wrapper, editRuntimePlan } = render();
    await wrapper.get('.quick-edit-btn').trigger('click');
    const input = wrapper.get<HTMLTextAreaElement>('.live-instruction textarea');
    expect(input.element.value).toBe('Current instruction');
    await input.setValue('Changed current instruction');
    await wrapper.setProps({ snapshot: snapshot({ ...plan }) });
    expect(input.element.value).toBe('Changed current instruction');
    await wrapper.get('form').trigger('submit');
    await flushPromises();
    expect(editRuntimePlan).toHaveBeenCalledWith('test-task', {
      operation: 'update', step_id: 1, instruction: 'Changed current instruction', expected_revision: 7,
    });
    expect(wrapper.find('form').exists()).toBe(false);

    await wrapper.get('button[aria-label="修改第 2 步"]').trigger('click');
    await wrapper.get('textarea').setValue('Changed upcoming instruction');
    await wrapper.get('form').trigger('submit');
    await flushPromises();
    expect(editRuntimePlan).toHaveBeenLastCalledWith('test-task', {
      operation: 'update', step_id: 2, instruction: 'Changed upcoming instruction', expected_revision: 7,
    });
  });

  it('appends a new instruction with the queue revision', async () => {
    const { wrapper, editRuntimePlan } = render();
    await wrapper.get('.append-action').trigger('click');
    expect(wrapper.get<HTMLButtonElement>('button[type=submit]').element.disabled).toBe(true);
    await wrapper.get('textarea').setValue('A new instruction');
    await wrapper.get('form').trigger('submit');
    await flushPromises();
    expect(editRuntimePlan).toHaveBeenCalledWith('test-task', {
      operation: 'append', instruction: 'A new instruction', expected_revision: 7,
    });
    expect(wrapper.get('[role=status]').text()).toContain('已加入队列');
  });

  it('preserves the draft and refuses to save after the active step changes', async () => {
    const { wrapper, editRuntimePlan } = render();
    await wrapper.get('.quick-edit-btn').trigger('click');
    await wrapper.get('textarea').setValue('Unsaved changes');
    await wrapper.setProps({ snapshot: snapshot({
      ...plan, revision: 8, active: 2, steps: [
        { ...plan.steps[0]!, status: 'complete' },
        { ...plan.steps[1]!, status: 'active' },
      ],
    }) });
    await wrapper.get('form').trigger('submit');
    expect(editRuntimePlan).not.toHaveBeenCalled();
    expect(wrapper.get('[role=alert]').text()).toContain('队列已更新');
    expect(wrapper.get<HTMLTextAreaElement>('textarea').element.value).toBe('Unsaved changes');
  });
});
