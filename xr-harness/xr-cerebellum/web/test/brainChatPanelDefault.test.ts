// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { mount } from '@vue/test-utils';
import BrainChatPanel from '../src/components/BrainChatPanel.vue';

afterEach(() => { vi.unstubAllGlobals(); });

it.each(['3080', '5007', '5008'])('migrates a saved local Harness on %s to the mount', (port) => {
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => key === 'xr.embeddedPageUrl' ? `http://127.0.0.1:${port}/` : null,
    setItem: () => {},
  });
  const panel = mount(BrainChatPanel);
  try {
    expect(panel.get('iframe').attributes('src')).toBe(`${window.location.origin}/xxrh`);
  } finally {
    panel.unmount();
  }
});

it('opens the managed Harness by default without a sandbox or a token URL', () => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} });
  const panel = mount(BrainChatPanel);
  try {
    const frame = panel.get('iframe');
    expect(frame.attributes('src')).toBe(`${window.location.origin}/xxrh`);
    expect(frame.attributes('sandbox')).toBeUndefined();
    expect(frame.attributes('src')).not.toContain('token=');
  } finally {
    panel.unmount();
  }
});
