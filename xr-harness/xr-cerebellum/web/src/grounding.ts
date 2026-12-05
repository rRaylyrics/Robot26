export type GroundingAnnotationType = 'point' | 'bbox';
export type GroundingPointRole = 'object_point' | 'interaction_point';

export interface GroundingAnnotation {
  target_id: string;
  type: GroundingAnnotationType;
  role?: GroundingPointRole;
  label?: string;
  /** Point uses [x,y] pixel indices. Bbox uses [x1,y1,x2,y2] image-edge coordinates. */
  pixel: number[];
  /** Same coordinates normalized against the original image width/height. */
  coord_1000: number[];
}

export interface GroundingViewSubmission {
  stream_id: string;
  frame_id: string;
  width: number;
  height: number;
  annotations: GroundingAnnotation[];
}

export interface GroundingDocument {
  schema_version: number;
  grounding_id: string;
  observation_id: string;
  captured_at_unix_ms: number;
  status: 'captured' | 'ready';
  coordinate_convention: {
    origin: 'top-left';
    axes: 'x-right-y-down';
    scale: 1000;
    point_pixel_range: '[0,width-1] x [0,height-1]';
    bbox_pixel_range: '[0,width] x [0,height]';
  };
  views: GroundingViewSubmission[];
}

export interface GroundingCaptureImage {
  stream_id: string;
  media_type: string;
  base64: string;
  frame_id: string;
  timestamp_unix_ms: number;
  /** Dimensions decoded and trusted by the server from the persisted JPEG. */
  width: number;
  height: number;
}

export interface GroundingCapture {
  grounding_id: string;
  observation_id: string;
  captured_at_unix_ms: number;
  images: GroundingCaptureImage[];
}

export interface CanvasPosition {
  ratio: [number, number];
  pointPixel: [number, number];
  edgePixel: [number, number];
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

/** Convert rendered-canvas mouse coordinates using the ORIGINAL image dimensions.
 *  CSS scaling never enters the saved coordinate system. */
export function canvasPosition(
  clientX: number,
  clientY: number,
  rect: Pick<DOMRect, 'left' | 'top' | 'width' | 'height'>,
  imageWidth: number,
  imageHeight: number,
): CanvasPosition {
  if (rect.width <= 0 || rect.height <= 0 || imageWidth <= 0 || imageHeight <= 0) {
    throw new Error('invalid canvas or image dimensions');
  }
  const rx = clamp((clientX - rect.left) / rect.width, 0, 1);
  const ry = clamp((clientY - rect.top) / rect.height, 0, 1);
  return {
    ratio: [rx, ry],
    // A point identifies a real pixel, so the maximum is width-1 / height-1.
    pointPixel: [
      clamp(Math.floor(rx * imageWidth), 0, imageWidth - 1),
      clamp(Math.floor(ry * imageHeight), 0, imageHeight - 1),
    ],
    // A bbox describes edges, so its right/bottom edge may equal width/height.
    edgePixel: [
      clamp(Math.round(rx * imageWidth), 0, imageWidth),
      clamp(Math.round(ry * imageHeight), 0, imageHeight),
    ],
  };
}

export function pointCoord1000(
  pixel: [number, number],
  width: number,
  height: number,
): [number, number] {
  return [
    clamp(Math.round(pixel[0] / width * 1000), 0, 1000),
    clamp(Math.round(pixel[1] / height * 1000), 0, 1000),
  ];
}

export function bboxCoord1000(
  pixel: [number, number, number, number],
  width: number,
  height: number,
): [number, number, number, number] {
  return [
    clamp(Math.round(pixel[0] / width * 1000), 0, 1000),
    clamp(Math.round(pixel[1] / height * 1000), 0, 1000),
    clamp(Math.round(pixel[2] / width * 1000), 0, 1000),
    clamp(Math.round(pixel[3] / height * 1000), 0, 1000),
  ];
}

export function annotationCount(document: GroundingDocument | null | undefined): number {
  return document?.views.reduce((sum, view) => sum + view.annotations.length, 0) ?? 0;
}
