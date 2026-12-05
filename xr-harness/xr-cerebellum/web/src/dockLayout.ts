export type DockCell = { start: number; span: number; row: number };
export type DockRect = { left: number; top: number; width: number; height: number };

export const cameraWidthPresets = [
  { value: 'left', label: '左列', start: 1, span: 1 },
  { value: 'center', label: '中列', start: 2, span: 1 },
  { value: 'left-center', label: '左＋中', start: 1, span: 2 },
  { value: 'full', label: '全宽', start: 1, span: 3 },
] as const;

export type CameraWidthPreset = typeof cameraWidthPresets[number]['value'];

export function placeDockCards<Panel>(
  panels: readonly Panel[], columns: number, spanFor: (panel: Panel) => number,
  startFor: (panel: Panel) => number | undefined = () => undefined,
  rowBreaks: readonly Panel[] = [],
): Map<Panel, DockCell> {
  const cells = new Map<Panel, DockCell>();
  let row = 1;
  let start = 1;
  for (const panel of panels) {
    const span = Math.max(1, Math.min(columns, spanFor(panel)));
    if (start + span > columns + 1 || (start > 1 && rowBreaks.includes(panel))) {
      start = 1;
      row++;
    }
    const requested = Math.min(columns + 1 - span, startFor(panel) ?? start);
    start = Math.max(start, requested);
    cells.set(panel, { start, span, row });
    start += span;
  }
  return cells;
}

export function projectDockCards<Panel>(
  cells: ReadonlyMap<Panel, DockCell>, tracks: readonly { left: number; right: number }[],
  top: number, gap: number, heightFor: (panel: Panel, width: number) => number,
): Map<Panel, DockRect> {
  const heights = new Map<number, number>();
  const boxes = new Map<Panel, DockRect>();
  for (const [panel, cell] of cells) {
    const left = tracks[cell.start - 1]!.left;
    const width = tracks[cell.start + cell.span - 2]!.right - left;
    const height = heightFor(panel, width);
    boxes.set(panel, { left, top: 0, width, height });
    heights.set(cell.row, Math.max(heights.get(cell.row) ?? 0, height));
  }
  const rowTops = new Map<number, number>();
  for (const [row, height] of heights) {
    rowTops.set(row, top);
    top += height + gap;
  }
  for (const [panel, box] of boxes) box.top = rowTops.get(cells.get(panel)!.row)!;
  return boxes;
}

export type DockBand = {
  top: number;
  bottom: number;
  occupied: { start: number; span: number; bottom: number }[];
};

const minimumFitHeight = 88;

function trackTop(band: DockBand, track: number, gap: number): number {
  return band.occupied.reduce((top, cell) => track >= cell.start && track < cell.start + cell.span
    ? Math.max(top, cell.bottom + gap) : top, band.top);
}

export function dockOpening(
  band: DockBand, tracks: readonly { left: number; right: number }[], gap: number, start: number, span: number,
): DockRect | undefined {
  const left = tracks[start - 1]?.left;
  const right = tracks[start + span - 2]?.right;
  if (left === undefined || right === undefined) return;
  let top = band.top;
  for (let track = start; track < start + span; track++) top = Math.max(top, trackTop(band, track, gap));
  const height = band.bottom - top;
  if (height >= minimumFitHeight) return { left, top, width: right - left, height };
}

export function dockOpeningAt(
  band: DockBand, tracks: readonly { left: number; right: number }[], gap: number, x: number, y: number,
): { start: number; span: number; rect: DockRect } | undefined {
  if (!tracks.length || x < tracks[0]!.left || x > tracks.at(-1)!.right || y > band.bottom) return;
  const hit = tracks.findIndex((track, index) => x <= (track.right + (tracks[index + 1]?.left ?? track.right)) / 2) + 1;
  const top = trackTop(band, hit, gap);
  if (y < top) return;
  // A step in the upper boundary separates the opening beneath a short
  // card from an adjacent empty column.
  let start = hit;
  let end = hit;
  while (start > 1 && Math.abs(trackTop(band, start - 1, gap) - top) <= 1) start--;
  while (end < tracks.length && Math.abs(trackTop(band, end + 1, gap) - top) <= 1) end++;
  const span = end - start + 1;
  const rect = dockOpening(band, tracks, gap, start, span);
  if (rect && y >= rect.top) return { start, span, rect };
}

export function dockSeparators<Panel>(cells: ReadonlyMap<Panel, DockCell>) {
  const result: { left: Panel; right: Panel; row: number; boundary: number }[] = [];
  let previous: { panel: Panel; cell: DockCell } | undefined;
  for (const [panel, cell] of cells) {
    if (previous && previous.cell.row === cell.row && previous.cell.span + cell.span === 3) {
      result.push({ left: previous.panel, right: panel, row: cell.row, boundary: cell.start - 1 });
    }
    previous = { panel, cell };
  }
  return result;
}


/** Snap to a preset in the direction the user pulled. A deliberate short
 * pull advances one preset when the ordinary nearest size would stay put. */
export function snapDockDimension(options: readonly number[], initial: number, delta: number): number | undefined {
  if (Math.abs(delta) <= 4) return;
  const requested = initial + delta;
  let closest = -1;
  let directional = -1;
  for (const [index, size] of options.entries()) {
    const distance = Math.abs(size - requested);
    if (closest < 0 || distance < Math.abs(options[closest]! - requested)) closest = index;
    if ((size - initial) * Math.sign(delta) <= 1) continue;
    if (directional < 0 || distance < Math.abs(options[directional]! - requested)) directional = index;
  }
  if (directional < 0) return;
  if (closest === directional || Math.abs(delta) >= 16) return directional;
}

/** Resize a floating panel continuously while keeping its opposite edges fixed. */
export function resizeFloatingRect(
  rect: DockRect, delta: { x: number; y: number }, edge: { x: number; y: number },
  viewport: { width: number; height: number },
): DockRect {
  const right = rect.left + rect.width;
  const bottom = rect.top + rect.height;
  const maxWidth = Math.max(1, edge.x < 0 ? right - 8 : viewport.width - rect.left - 8);
  const maxHeight = Math.max(1, edge.y < 0 ? bottom - 8 : viewport.height - rect.top - 8);
  const width = edge.x ? Math.max(Math.min(180, maxWidth), Math.min(maxWidth, rect.width + delta.x * edge.x)) : rect.width;
  const height = edge.y ? Math.max(Math.min(72, maxHeight), Math.min(maxHeight, rect.height + delta.y * edge.y)) : rect.height;
  return { width, height, left: edge.x < 0 ? right - width : rect.left, top: edge.y < 0 ? bottom - height : rect.top };
}
