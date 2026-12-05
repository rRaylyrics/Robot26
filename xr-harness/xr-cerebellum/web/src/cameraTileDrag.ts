import { onBeforeUnmount, shallowRef, type Ref } from 'vue';

const holdMs = 320;
const moveThreshold = 6;

type Point = { x: number; y: number };
type DragPreview = Point & {
  source: string;
  target?: string;
  label: string;
  image?: string;
  moving: boolean;
};

function scrollSpeed(point: number, start: number, end: number): number {
  if (point < start || point > end) return 0;
  const edge = Math.min(30, (end - start) / 2);
  if (point < start + edge) return -Math.ceil((start + edge - point) / 3);
  if (point > end - edge) return Math.ceil((point - end + edge) / 3);
  return 0;
}

function verticalScroller(grid: HTMLElement): HTMLElement | undefined {
  for (let parent = grid.parentElement; parent; parent = parent.parentElement) {
    if (parent.scrollHeight > parent.clientHeight + 1
        && /^(auto|scroll)$/.test(getComputedStyle(parent).overflowY)) return parent;
  }
  const scroller = document.scrollingElement;
  if (scroller instanceof HTMLElement && scroller.scrollHeight > window.innerHeight) return scroller;
}

export function useCameraTileDrag(grid: Ref<HTMLElement | null>, drop: (source: string, target: string) => void) {
  const preview = shallowRef<DragPreview>();
  let cleanup: (() => void) | undefined;
  function cancel(): void { cleanup?.(); }
  onBeforeUnmount(cancel);

  function press(event: PointerEvent, source: string, label: string, getImage: () => string | undefined): void {
    const root = grid.value;
    const tile = event.currentTarget as HTMLElement;
    if (!root || event.button !== 0 || event.isPrimary === false
        || (event.target instanceof Element && event.target.closest('button, a, input, select, textarea'))) return;
    event.stopPropagation();
    if (cleanup) return;

    const canvas = root;
    const pointerId = event.pointerId;
    const start = { x: event.clientX, y: event.clientY };
    let point = start;
    let moving = false;
    let image: string | undefined;
    let frame = 0;
    let scroller: HTMLElement | undefined;
    let tiles: HTMLElement[] = [];
    const distance = () => Math.hypot(point.x - start.x, point.y - start.y);

    const hold = window.setTimeout(() => {
      if (!canvas.contains(tile) || !tile.getClientRects().length) {
        finish();
        return;
      }
      tiles = Array.from(canvas.querySelectorAll<HTMLElement>('[data-camera-id]'));
      scroller = verticalScroller(canvas);
      image = getImage();
      update();
      try { tile.setPointerCapture(pointerId); } catch { /* Window listeners also track the pointer. */ }
    }, holdMs);

    function targetAt({ x, y }: Point): string | undefined {
      const hit = document.elementFromPoint(x, y);
      if (!hit || !canvas.contains(hit)) return;
      let nearest: string | undefined;
      let best = Infinity;
      for (const item of tiles) {
        const box = item.getBoundingClientRect();
        const dx = Math.max(box.left - x, x - box.right, 0);
        const dy = Math.max(box.top - y, y - box.bottom, 0);
        const score = dx * dx + dy * dy;
        if (score >= best) continue;
        best = score;
        nearest = item.dataset.cameraId;
      }
      return nearest === source ? undefined : nearest;
    }

    function update(): void {
      preview.value = { ...point, source, label, image, moving, target: moving ? targetAt(point) : undefined };
    }

    function scroll(): void {
      frame = 0;
      const bounds = canvas.getBoundingClientRect();
      const { x, y } = point;
      const left = canvas.scrollLeft;
      const top = scroller?.scrollTop;
      if (y >= bounds.top && y <= bounds.bottom) {
        canvas.scrollLeft += scrollSpeed(x, bounds.left, bounds.right);
      }
      if (scroller && x >= bounds.left && x <= bounds.right) {
        const viewport = scroller === document.scrollingElement
          ? { top: 0, bottom: window.innerHeight } : scroller.getBoundingClientRect();
        scroller.scrollTop += scrollSpeed(y, viewport.top, viewport.bottom);
      }
      if (left !== canvas.scrollLeft || top !== scroller?.scrollTop) {
        update();
        frame = requestAnimationFrame(scroll);
      }
    }

    function move(next: PointerEvent): void {
      if (next.pointerId !== pointerId) return;
      point = { x: next.clientX, y: next.clientY };
      if (!preview.value) {
        if (distance() > moveThreshold) finish();
        return;
      }
      next.preventDefault();
      moving ||= distance() > moveThreshold;
      update();
      if (moving && !frame) frame = requestAnimationFrame(scroll);
    }

    function release(next: PointerEvent): void {
      if (next.pointerId !== pointerId) return;
      point = { x: next.clientX, y: next.clientY };
      const target = preview.value && (moving || distance() > moveThreshold) ? targetAt(point) : undefined;
      finish();
      if (target) drop(source, target);
    }

    function stopPointer(next: PointerEvent): void {
      if (next.pointerId === pointerId && (next.type !== 'lostpointercapture' || next.target === tile)) finish();
    }

    function escape(next: KeyboardEvent): void {
      if (next.key !== 'Escape') return;
      if (preview.value) {
        next.preventDefault();
        next.stopPropagation();
      }
      finish();
    }

    function finish(): void {
      window.clearTimeout(hold);
      if (frame) cancelAnimationFrame(frame);
      window.removeEventListener('pointermove', move, true);
      window.removeEventListener('pointerup', release, true);
      window.removeEventListener('pointercancel', stopPointer, true);
      window.removeEventListener('keydown', escape, true);
      window.removeEventListener('blur', cancel);
      tile.removeEventListener('lostpointercapture', stopPointer);
      if (tile.hasPointerCapture?.(pointerId)) tile.releasePointerCapture(pointerId);
      preview.value = undefined;
      cleanup = undefined;
    }

    cleanup = finish;
    window.addEventListener('pointermove', move, { capture: true, passive: false });
    window.addEventListener('pointerup', release, true);
    window.addEventListener('pointercancel', stopPointer, true);
    window.addEventListener('keydown', escape, true);
    window.addEventListener('blur', cancel);
    tile.addEventListener('lostpointercapture', stopPointer);
  }

  return { preview, press, cancel };
}
