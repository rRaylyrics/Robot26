import { t } from './i18n';
import type { system0Cameras } from './system0Media';

export type CameraLayout = 'single' | 'square' | 'triple';
export type CameraView = ReturnType<typeof system0Cameras>[number];
export type CameraViewPreferences = {
  hidden: string[];
  order: string[];
  showNames: boolean;
  showFps: boolean;
  showAnnotationButton: boolean;
};

const roleLabels: Record<string, string> = {
  left_wrist: '左臂', head: '正前方', right_wrist: '右臂',
  external_left: '左侧外部相机', wrist: '腕部相机', external_right: '右侧外部相机',
};
const localizedLabels = new Set([...Object.values(roleLabels), '左腕相机', '右腕相机']);

export function cameraViewLabel(camera: CameraView): string {
  const label = camera.displayLabel || roleLabels[camera.role] || camera.label || camera.id;
  return localizedLabels.has(label) ? t(label) : label;
}

export function orderedCameraViews(cameras: CameraView[], order: string[], layout: CameraLayout): CameraView[] {
  const byId = new Map(cameras.map(camera => [camera.id, camera]));
  if (!order.length && layout === 'square') {
    const head = cameras.find(camera => camera.role === 'head');
    return head ? [head, ...cameras.filter(camera => camera !== head)] : cameras;
  }
  const ordered = [];
  for (const id of order) {
    const camera = byId.get(id);
    if (camera) ordered.push(camera);
    byId.delete(id);
  }
  return [...ordered, ...byId.values()];
}

export function visibleCameraViews(ordered: CameraView[], hidden: string[]): CameraView[] {
  const visible = ordered.filter(camera => !hidden.includes(camera.id));
  return visible.length ? visible : ordered;
}

export function swapCameraViews(views: CameraView[], saved: string[], source: string, target: string): string[] {
  const order = views.map(view => view.id);
  const from = order.indexOf(source);
  const to = order.indexOf(target);
  if (from < 0 || to < 0 || from === to) return saved;
  [order[from], order[to]] = [target, source];
  return [...order, ...saved.filter(id => !order.includes(id))];
}

const preferenceKey = (deviceId: string) => `xr.cameraViews.${deviceId}`;
const strings = (value: unknown): string[] => Array.isArray(value)
  ? [...new Set(value.filter((item): item is string => typeof item === 'string'))] : [];

export function loadCameraViewPreferences(deviceId: string): CameraViewPreferences {
  try {
    const value = deviceId ? JSON.parse(localStorage.getItem(preferenceKey(deviceId)) ?? 'null') : null;
    return { hidden: strings(value?.hidden), order: strings(value?.order),
      showNames: value?.showNames !== false, showFps: value?.showFps !== false,
      showAnnotationButton: value?.showAnnotationButton === true };
  } catch {
    return { hidden: [], order: [], showNames: true, showFps: true, showAnnotationButton: false };
  }
}

export function saveCameraViewPreferences(deviceId: string, value: CameraViewPreferences): void {
  if (!deviceId) return;
  try { localStorage.setItem(preferenceKey(deviceId), JSON.stringify(value)); }
  catch { /* The controls remain usable for this session. */ }
}
