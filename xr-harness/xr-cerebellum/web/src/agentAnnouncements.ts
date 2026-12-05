/**
 * Agent 操作公告轮询（2026-10-27）。
 *
 * 现场：Agent 通过 MCP 调 `platform_write` 把「录制视频」关了，**后端真的生效**
 * （/settings recording=false、磁盘文件也改了），但页面上那个开关还是亮的——
 * 因为页面显示的是本机草稿（localStorage 优先于服务端默认），而且平台没有任何
 * 「刚才有人（不是人）改了配置」的推送。用户要的正是这个：「能不能出个吐司气泡，
 * 网页右上角提示……实时联动的在页面上立马显示，并且提示做了什么」。
 *
 * 链路：服务端 `POST /agent-surface/write`（MCP platform_write / pipeline 都走它）
 * 成功落盘后 `agent_announce.announce()` 记一条 → 页面每 2 s 轮询
 * `GET /agent-announcements?since=<cursor>` → 右上角吐司 + **把表单草稿同步成新值**。
 *
 * 同步草稿是这件事的关键半步：只弹提示、开关还亮着，操作员仍会以为没生效。
 * 所以每条公告除了显示，还要按 path 回灌对应 UI 状态（见 `applyToDraft`）。
 *
 * 纪律：
 *  - 轮询/解析全 try/catch——失败静默，绝不影响控制台主流程；
 *  - 按 seq 去重（同一秒内多次拉取不重复弹）；
 *  - 只处理「本页面已挂载」时才启动（`start()` 由 App 调一次）。
 */

import type { NotificationSource } from './notificationPreferences';

export const TAKEOVER_RETURNED = 'task.takeover.returned';

export type AgentAnnouncement = {
  seq: number;
  at_unix_ms: number;
  path: string;
  before: unknown;
  after: unknown;
  applies?: string;
  actor?: string;
  source?: string;
  tool?: string;
  note?: string;
  task_id?: string | null;
  category?: NotificationSource;
  label?: string;
};

/** 轮询间隔：公告是低频事件（人手不可能 1 秒改十次配置），2 s 足够「立马」。 */
const POLL_MS = 2000;

let cursor = 0;
let timer: number | null = null;
let inFlight = false;
const seen = new Set<number>();

/** 回调：弹吐司 + 回灌草稿（由 uiEvents 装配，避免本模块依赖 Vue 组件）。 */
type Handler = (items: AgentAnnouncement[]) => void;
let handler: Handler | null = null;

export function onAgentAnnouncements(fn: Handler): void {
  handler = fn;
}

async function poll(baseUrl: string): Promise<void> {
  if (inFlight) return;
  inFlight = true;
  try {
    const url = `${baseUrl}/agent-announcements?since=${cursor}&limit=10`;
    const resp = await fetch(url, { headers: { Accept: 'application/json' } });
    if (!resp.ok) return;
    const data = (await resp.json()) as {
      ok?: boolean;
      cursor?: number;
      entries?: AgentAnnouncement[];
    };
    const items = Array.isArray(data.entries) ? data.entries : [];
    const fresh = items.filter((item) => {
      if (!item || typeof item.seq !== 'number') return false;
      if (seen.has(item.seq)) return false;
      seen.add(item.seq);
      return true;
    });
    if (typeof data.cursor === 'number' && data.cursor >= cursor) cursor = data.cursor;
    // 去重集合有界：只留最近 500 个 seq
    if (seen.size > 500) {
      const sorted = [...seen].sort((a, b) => a - b);
      for (const seq of sorted.slice(0, sorted.length - 500)) seen.delete(seq);
    }
    if (fresh.length && handler) handler(fresh);
  } catch {
    // 轮询失败静默（控制台不能因为公告拉不到就报错）
  } finally {
    inFlight = false;
  }
}

/** 启动轮询（幂等）。先取一次「当前 cursor」把历史吃掉，避免一进页面就弹旧消息。 */
export function startAgentAnnouncements(baseUrl: string): void {
  if (timer != null) return;
  void (async () => {
    try {
      // 首拉不带 since：服务端回 cursor + 最近条目。历史条目只用于对齐 cursor，
      // **不弹**——进页面不该被一屏历史吐司埋掉。
      const resp = await fetch(`${baseUrl}/agent-announcements?limit=1`, {
        headers: { Accept: 'application/json' },
      });
      if (resp.ok) {
        const data = (await resp.json()) as { cursor?: number };
        if (typeof data.cursor === 'number') cursor = data.cursor;
      }
    } catch {
      /* 首拉失败就从 0 开始，后续轮询会补上 */
    }
    timer = window.setInterval(() => {
      if (document.visibilityState === 'hidden') return; // 后台标签页不轮询
      void poll(baseUrl);
    }, POLL_MS);
  })();
}

export function stopAgentAnnouncements(): void {
  if (timer != null) {
    window.clearInterval(timer);
    timer = null;
  }
}

/** 拉一次完整历史（消息中心下拉用；也用于页面刚打开时补全）。 */
export async function fetchAgentAnnouncementHistory(
  baseUrl: string,
  limit = 200,
): Promise<AgentAnnouncement[]> {
  try {
    const resp = await fetch(`${baseUrl}/agent-announcements?limit=${limit}`, {
      headers: { Accept: 'application/json' },
    });
    if (!resp.ok) return [];
    const data = (await resp.json()) as { entries?: AgentAnnouncement[] };
    return Array.isArray(data.entries) ? data.entries : [];
  } catch {
    return [];
  }
}

/** 仅在测试里重置。 */
export function __resetAgentAnnouncements(): void {
  stopAgentAnnouncements();
  cursor = 0;
  inFlight = false;
  seen.clear();
  handler = null;
}
