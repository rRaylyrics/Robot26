import { describe, expect, it } from 'vitest';
import { dockOpening, dockOpeningAt, dockSeparators, placeDockCards, projectDockCards, snapDockDimension, resizeFloatingRect } from '../src/dockLayout';

describe('dock layout projection', () => {
  it('keeps card order and moves a wider card to the next row', () => {
    const tracks = [{ left: 0, right: 300 }, { left: 310, right: 710 }, { left: 720, right: 1020 }];
    const cells = placeDockCards(['judge', 'feed', 'outbox'], 3, panel => panel === 'feed' ? 3 : 1);
    const boxes = projectDockCards(cells, tracks, 20, 10, panel => panel === 'judge' ? 150 : 200);
    expect(boxes.get('feed')).toEqual({ left: 0, top: 180, width: 1020, height: 200 });
    expect(boxes.get('outbox')).toEqual({ left: 0, top: 390, width: 300, height: 200 });
  });

  it('projects the next row from a camera whose height follows its zoned width', () => {
    const tracks = [{ left: 0, right: 300 }, { left: 310, right: 710 }, { left: 720, right: 1020 }];
    const cells = placeDockCards(['camera', 'log'], 3, panel => panel === 'camera' ? 3 : 1);
    const boxes = projectDockCards(cells, tracks, 40, 10, (panel, width) => panel === 'camera' ? width + 32 : 260);
    expect(boxes.get('log')?.top).toBe(1102);
  });

  it('identifies only adjacent, resizable pairs in the same row', () => {
    const cards = ['one', 'two', 'three', 'four', 'five'];
    const cells = placeDockCards(cards, 3, panel => ['two', 'three'].includes(panel) ? 2 : 1);
    expect(dockSeparators(cells)).toEqual([
      { left: 'one', right: 'two', row: 1, boundary: 1 },
      { left: 'three', right: 'four', row: 2, boundary: 2 },
    ]);
  });

  it('preserves a deliberately open track and accepts a card targeted at that track', () => {
    const panels = ['wide', 'dropped', 'next'];
    const spans: Record<string, number> = { wide: 1, dropped: 1, next: 3 };
    const cells = placeDockCards(panels, 3, id => spans[id]!, id => id === 'dropped' ? 3 : undefined);
    expect(cells.get('dropped')).toEqual({ start: 3, span: 1, row: 1 });
    expect(cells.get('next')).toEqual({ start: 1, span: 3, row: 2 });
  });

  it('keeps the next row separate when shrinking a card creates an open track', () => {
    const panels = ['judge', 'feed', 'log'];
    const cells = placeDockCards(panels, 3, () => 1, id => id === 'judge' ? 2 : undefined, ['feed']);
    expect(cells.get('judge')).toEqual({ start: 2, span: 1, row: 1 });
    expect(cells.get('feed')).toEqual({ start: 1, span: 1, row: 2 });
  });

  it('fits an explicitly placed neighbor in the reserved row', () => {
    const panels = ['judge', 'action', 'feed'];
    const cells = placeDockCards(panels, 3, () => 1, id => id === 'judge' ? 2 : id === 'action' ? 3 : undefined, ['feed']);
    expect(cells.get('judge')).toEqual({ start: 2, span: 1, row: 1 });
    expect(cells.get('action')).toEqual({ start: 3, span: 1, row: 1 });
    expect(cells.get('feed')).toEqual({ start: 1, span: 1, row: 2 });
  });

  it('clamps a full-width preset to the columns available to the board', () => {
    const cells = placeDockCards(['one', 'two', 'wide'], 2, panel => panel === 'wide' ? 3 : 1);
    expect(cells.get('two')).toEqual({ start: 2, span: 1, row: 1 });
    expect(cells.get('wide')).toEqual({ start: 1, span: 2, row: 2 });
  });
});


describe('dock opening fit', () => {
  const tracks = [{ left: 0, right: 300 }, { left: 310, right: 710 }, { left: 720, right: 1020 }];

  it('fits either side of a centered camera without spanning the occupied column', () => {
    const band = { top: 20, bottom: 470, occupied: [{ start: 2, span: 1, bottom: 470 }] };
    expect(dockOpeningAt(band, tracks, 10, 150, 250)).toEqual({
      start: 1, span: 1, rect: { left: 0, top: 20, width: 300, height: 450 },
    });
    expect(dockOpeningAt(band, tracks, 10, 900, 250)?.start).toBe(3);
    expect(dockOpeningAt(band, tracks, 10, 500, 250)).toBeUndefined();
  });

  it('fits under a short panel within its column and reserves the fitted space', () => {
    const band = { top: 40, bottom: 620, occupied: [
      { start: 1, span: 1, bottom: 620 }, { start: 2, span: 1, bottom: 340 },
    ] };
    const opening = dockOpeningAt(band, tracks, 10, 480, 470);
    expect(opening).toEqual({
      start: 2, span: 1, rect: { left: 310, top: 350, width: 400, height: 270 },
    });
    expect(dockOpeningAt(band, tracks, 10, 480, 260)).toBeUndefined();
    band.occupied.push({ start: 2, span: 1, bottom: 620 });
    expect(dockOpening(band, tracks, 10, 2, 1)).toBeUndefined();
    expect(dockOpeningAt(band, tracks, 10, 830, 470)?.span).toBe(1);
  });

  it('joins neighboring tracks with the same clear height and rejects a shallow gap', () => {
    const band = { top: 0, bottom: 390, occupied: [{ start: 1, span: 1, bottom: 380 }] };
    expect(dockOpeningAt(band, tracks, 10, 450, 240)).toEqual({
      start: 2, span: 2, rect: { left: 310, top: 0, width: 710, height: 390 },
    });
    expect(dockOpeningAt({ ...band, bottom: 70 }, tracks, 10, 800, 60)).toBeUndefined();
  });
});


describe('dock resize snapping', () => {
  const presets = [300, 460, 620];
  it('ignores clicks and incidental motion at the current preset', () => {
    expect(snapDockDimension(presets, 460, 2)).toBeUndefined();
    expect(snapDockDimension(presets, 460, -10)).toBeUndefined();
  });

  it('moves one step on a deliberate short pull and keeps larger moves proportional', () => {
    expect(snapDockDimension(presets, 460, -18)).toBe(0);
    expect(snapDockDimension(presets, 460, 18)).toBe(2);
    expect(snapDockDimension(presets, 300, 290)).toBe(2);
    expect(snapDockDimension(presets, 620, 80)).toBeUndefined();
  });
});


it('resizes a floating window to exact pointer dimensions without snapping or enforcing an aspect ratio', () => {
  const rect = { left: 100, top: 100, width: 300, height: 260 };
  const viewport = { width: 1200, height: 900 };
  expect(resizeFloatingRect(rect, { x: 37, y: 23 }, { x: 1, y: 1 }, viewport)).toEqual({ left: 100, top: 100, width: 337, height: 283 });
  expect(resizeFloatingRect(rect, { x: -31, y: -17 }, { x: -1, y: -1 }, viewport)).toEqual({ left: 69, top: 83, width: 331, height: 277 });
  expect(resizeFloatingRect(rect, { x: 37, y: 200 }, { x: 1, y: 0 }, viewport).height).toBe(260);
  expect(resizeFloatingRect(rect, { x: 2000, y: 2000 }, { x: 1, y: 1 }, viewport)).toEqual({ left: 100, top: 100, width: 1092, height: 792 });
});
