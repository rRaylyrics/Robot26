import { nextTick, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue';

/** Position a body-ported menu without clipping it inside a scrolling pane. */
export function useAnchoredPopover(anchor: Ref<HTMLElement | null>, panel: Ref<HTMLElement | null>,
  open: Ref<boolean>, side: () => 'below' | 'beside' = () => 'below') {
  const position = ref({ left: '8px', top: '8px' });
  function update(): void {
    if (!open.value || !anchor.value || !panel.value) return;
    const a = anchor.value.getBoundingClientRect();
    const p = panel.value.getBoundingClientRect();
    const beside = side() === 'beside' && window.innerWidth > 900;
    const left = beside ? a.right + 16 : a.right - p.width;
    const top = beside ? a.bottom - p.height
      : a.bottom + p.height + 16 <= window.innerHeight ? a.bottom + 8 : a.top - p.height - 8;
    position.value = {
      left: `${Math.round(Math.max(8, Math.min(left, window.innerWidth - p.width - 8)))}px`,
      top: `${Math.round(Math.max(8, Math.min(top, window.innerHeight - p.height - 8)))}px`,
    };
  }
  let observer: ResizeObserver | undefined;
  watch(open, async visible => {
    observer?.disconnect();
    if (!visible) return;
    await nextTick();
    if (!open.value) return;
    update();
    observer = new ResizeObserver(update);
    if (panel.value) observer.observe(panel.value);
    if (anchor.value) observer.observe(anchor.value);
  });
  onMounted(() => {
    window.addEventListener('resize', update);
    document.addEventListener('scroll', update, true);
  });
  onBeforeUnmount(() => {
    observer?.disconnect();
    window.removeEventListener('resize', update);
    document.removeEventListener('scroll', update, true);
  });
  return position;
}
