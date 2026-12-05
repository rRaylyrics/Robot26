import { describe, expect, it } from 'vitest';
import { bboxCoord1000, canvasPosition, pointCoord1000 } from '../src/grounding';

const rect = { left: 100, top: 50, width: 960, height: 540 };

describe('canvasPosition', () => {
  it('uses original dimensions instead of rendered dimensions', () => {
    const p = canvasPosition(580, 320, rect, 1920, 1080);
    expect(p.ratio).toEqual([0.5, 0.5]);
    expect(p.pointPixel).toEqual([960, 540]);
    expect(p.edgePixel).toEqual([960, 540]);
  });

  it('keeps point indices inside the image and bbox edges on the boundary', () => {
    const p = canvasPosition(1060, 590, rect, 1920, 1080);
    expect(p.pointPixel).toEqual([1919, 1079]);
    expect(p.edgePixel).toEqual([1920, 1080]);
  });

  it('clamps pointer positions outside the rendered image', () => {
    const p = canvasPosition(-50, 2000, rect, 640, 480);
    expect(p.pointPixel).toEqual([0, 479]);
    expect(p.edgePixel).toEqual([0, 480]);
  });
});

describe('0-1000 normalization', () => {
  it('normalizes point pixels against original width and height', () => {
    expect(pointCoord1000([960, 540], 1920, 1080)).toEqual([500, 500]);
  });

  it('allows bbox right/bottom edges to reach 1000', () => {
    expect(bboxCoord1000([0, 0, 1920, 1080], 1920, 1080)).toEqual([0, 0, 1000, 1000]);
  });
});
