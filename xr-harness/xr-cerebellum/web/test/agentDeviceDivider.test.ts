import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, type VueWrapper } from '@vue/test-utils';
import { nextTick } from 'vue';
import AgentDeviceDivider from '../src/components/AgentDeviceDivider.vue';
import { setLocale } from '../src/i18n';

const key = 'xr.agent.devicePanelWidth';
let wrapper: VueWrapper | undefined;
let containerWidth = 1208;
let observedResize: (() => void) | undefined;
const disconnect = vi.fn();
const capture = vi.fn();
const release = vi.fn();
beforeEach(() => {
  localStorage.clear();
  containerWidth = 1208;
  vi.stubGlobal('innerWidth', 1280);
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { observedResize = callback; }
    observe() {}
    disconnect = disconnect;
  });
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(() => ({ width: containerWidth }) as DOMRect);
  Object.defineProperties(HTMLElement.prototype, {
    setPointerCapture: { configurable: true, value: capture },
    hasPointerCapture: { configurable: true, value: () => true },
    releasePointerCapture: { configurable: true, value: release },
  });
});
afterEach(() => {
  wrapper?.unmount(); wrapper = undefined;
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.clearAllMocks(); setLocale('zh-CN');
});
function render() {
  wrapper = mount(AgentDeviceDivider, { attachTo: document.body });
  return wrapper;
}
function separator() { return wrapper!.get('[role="separator"]'); }
function width() { return Number(separator().attributes('aria-valuenow')); }
async function pointer(type: string, x: number, pointerId = 1) {
  separator().element.dispatchEvent(new PointerEvent(type, { pointerId, button: 0, clientX: x, bubbles: true }));
  await nextTick();
}

describe('Agent / device split', () => {
  it('measures before revealing the retained divider without replacing its saved preference', async () => {
    localStorage.setItem(key, '700'); render();
    const handle = separator().element;
    await wrapper!.setProps({ visible: false });
    containerWidth = 1048;
    await wrapper!.setProps({ visible: true });
    expect(separator().element).toBe(handle);
    expect(width()).toBe(568);
    expect(localStorage.getItem(key)).toBe('700');
  });
  it('captures a drag across the iframe, respects both bounds, and restores the saved width on remount', async () => {
    render();
    await pointer('pointerdown', 868);
    expect(capture).toHaveBeenCalledWith(1);
    expect(wrapper!.find('.agent-resize-shield').exists()).toBe(true);
    await pointer('pointermove', 748, 2);
    expect(width()).toBe(340);
    await pointer('pointermove', 748);
    expect(width()).toBe(460);
    await pointer('pointermove', -500);
    expect(width()).toBe(720);
    await pointer('pointermove', 1500);
    expect(width()).toBe(320);
    await pointer('pointermove', 748);
    await pointer('pointerup', 748);
    expect(wrapper!.find('.agent-resize-shield').exists()).toBe(false);
    expect(localStorage.getItem(key)).toBe('460');
    wrapper!.unmount(); wrapper = undefined;
    render();
    expect(width()).toBe(460);
  });

  it('clamps to the current viewport without overwriting the preferred width', async () => {
    localStorage.setItem(key, '700'); render();
    containerWidth = 1048;
    vi.stubGlobal('innerWidth', 1120);
    observedResize!(); await nextTick();
    expect(width()).toBe(568);
    expect(localStorage.getItem(key)).toBe('700');
    containerWidth = 1368;
    vi.stubGlobal('innerWidth', 1440);
    window.dispatchEvent(new Event('resize')); await nextTick();
    expect(width()).toBe(700);
    vi.stubGlobal('innerWidth', 800);
    window.dispatchEvent(new Event('resize')); await nextTick();
    expect(separator().attributes('style')).toContain('display: none');
  });

  it('supports translated keyboard controls without resetting on click or double-click', async () => {
    setLocale('en-US'); render();
    expect(separator().attributes('aria-label')).toBe('Resize device panel');
    await separator().trigger('keydown', { key: 'ArrowLeft' });
    expect(width()).toBe(356);
    await separator().trigger('keydown', { key: 'ArrowRight', shiftKey: true });
    expect(width()).toBe(320);
    await separator().trigger('keydown', { key: 'End' });
    expect(width()).toBe(720);
    await separator().trigger('dblclick');
    expect(width()).toBe(720);
    expect(localStorage.getItem(key)).toBe('720');
    await separator().trigger('click');
    await separator().trigger('keydown', { key: 'Enter' });
    expect(width()).toBe(720);
  });

  it.each(['pointercancel', 'lostpointercapture', 'blur', 'unmount'])('cleans up interrupted drag on %s', async reason => {
    render(); await pointer('pointerdown', 868); await pointer('pointermove', 788);
    const oldHandle = separator().element;
    if (reason === 'unmount') { wrapper!.unmount(); wrapper = undefined; }
    else if (reason === 'blur') { window.dispatchEvent(new Event('blur')); await nextTick(); }
    else await pointer(reason, 788);
    expect(document.querySelector('.agent-resize-shield')).toBeNull();
    oldHandle.dispatchEvent(new PointerEvent('pointermove', { pointerId: 1, clientX: 0 }));
    expect(localStorage.getItem(key)).toBe('420');
    expect(release).toHaveBeenCalledWith(1);
    if (reason === 'unmount') expect(disconnect).toHaveBeenCalled();
  });

  it('falls back from corrupt storage and resizes when persistence is unavailable', async () => {
    localStorage.setItem(key, '"bogus"'); render();
    expect(width()).toBe(340);
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('disabled'); });
    await separator().trigger('keydown', { key: 'ArrowLeft' });
    expect(width()).toBe(356);
  });
});
