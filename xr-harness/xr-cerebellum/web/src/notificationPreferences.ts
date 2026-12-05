import { ref } from 'vue';

export const notificationSources = {
  mcp: 'Agent / MCP 操作',
  takeover: '接管交还',
  task: '任务状态',
  verdict: '判定结果',
  device: 'RAP 连接',
  safety: '急停与归位',
  recording: '录制与上传',
  mail: '任务收件',
} as const;

export type NotificationSource = keyof typeof notificationSources;
type NotificationPreferences = {
  bubbles: boolean;
  badge: boolean;
  sources: Partial<Record<NotificationSource, boolean>>;
};

const storageKey = 'xr.notifications.preferences';
function load(): NotificationPreferences {
  const defaults: NotificationPreferences = { bubbles: true, badge: true, sources: {} };
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) ?? 'null');
    if (!saved || typeof saved !== 'object') return defaults;
    if (typeof saved.bubbles === 'boolean') defaults.bubbles = saved.bubbles;
    if (typeof saved.badge === 'boolean') defaults.badge = saved.badge;
    for (const key of Object.keys(notificationSources) as NotificationSource[]) {
      const value = saved.sources?.[key];
      if (typeof value === 'boolean') defaults.sources[key] = value;
    }
  } catch { /* Keep the defaults when browser storage is unavailable. */ }
  return defaults;
}

export const notificationPreferences = ref(load());
export const legacyMcpNotifications = ref(true);

export function acceptsNotification(source: NotificationSource): boolean {
  return notificationPreferences.value.sources[source]
    ?? (source === 'mcp' ? legacyMcpNotifications.value : source === 'takeover');
}

export function setNotificationPreference(key: 'bubbles' | 'badge' | NotificationSource, value: boolean): void {
  const prefs = notificationPreferences.value;
  notificationPreferences.value = key === 'bubbles' || key === 'badge'
    ? { ...prefs, [key]: value }
    : { ...prefs, sources: { ...prefs.sources, [key]: value } };
  try { localStorage.setItem(storageKey, JSON.stringify(notificationPreferences.value)); }
  catch { /* The new preference remains effective in the current page. */ }
}
