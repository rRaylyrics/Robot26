import { watchPostEffect, type Ref } from 'vue';

type HistoryWindow = {
  limit: number;
  item: string;
  expanded?: string;
  leadingDetails?: string;
  newestAtEnd?: boolean;
};

function expandedHeight(parent: HTMLElement, selector?: string): number {
  if (!selector) return 0;
  return Array.from(parent.querySelectorAll(selector)).reduce((total, detail) => {
    if (detail.closest('details:not([open])')) return total;
    const height = detail.getBoundingClientRect().height;
    if (!height) return total;
    const { marginTop, marginBottom } = getComputedStyle(detail);
    return total + height + parseFloat(marginTop) + parseFloat(marginBottom);
  }, 0);
}

/** Size a library viewport from the latest collapsed rows. History stays in the DOM. */
export function useDockHistoryWindow(
  list: Ref<HTMLElement | null>,
  options: () => HistoryWindow | undefined,
): void {
  watchPostEffect(onCleanup => {
    const el = list.value;
    const settings = options();
    if (!el || !settings) return;
    const { limit, item, expanded, leadingDetails, newestAtEnd } = settings;
    const items = Array.from(el.querySelectorAll<HTMLElement>(item));
    const rows = newestAtEnd ? items.slice(-limit) : items.slice(0, limit);
    if (!rows.length) return;

    const measure = () => {
      if (!el.clientWidth) return;
      const rects = rows.map(row => row.getBoundingClientRect());
      const height = rects.reduce((total, rect, index) =>
        total + rect.height - expandedHeight(rows[index]!, expanded), 0);
      const gaps = rects.slice(1).reduce((total, rect, index) =>
        total + rect.top - rects[index]!.bottom, 0);
      const style = getComputedStyle(el);
      const inset = newestAtEnd
        ? parseFloat(style.paddingBottom) + parseFloat(style.borderTopWidth)
        : rects[0]!.top - el.getBoundingClientRect().top + el.scrollTop
          - expandedHeight(el, leadingDetails);
      const estimatedHeight = (height + gaps) * limit / rows.length;
      el.style.setProperty('--dock-history-window', Math.ceil(
        inset + estimatedHeight + parseFloat(style.borderBottomWidth),
      ) + 'px');
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    let frame = 0;
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(measure);
    });
    for (const row of rows) observer.observe(row);
    // Leading summary/banners can change height independently of the rows.
    observer.observe(el);
    onCleanup(() => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    });
  });
}
