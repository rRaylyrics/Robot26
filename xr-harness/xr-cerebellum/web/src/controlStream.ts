import { payloadBytes } from './netStats';

export type ControlStreamMessage = {
  type: string;
  revision?: number;
  state?: unknown;
  payload?: Record<string, unknown>;
  command_id?: string;
  [key: string]: unknown;
};

type Pending = {
  resolve: (value: Record<string, unknown>) => void;
  reject: (reason: unknown) => void;
  timer: ReturnType<typeof setTimeout>;
  envelope: Record<string, unknown>;
  accepted: boolean;
};

/** One state socket per page.  Commands keep the same ID across reconnects;
 * callers can safely retry the envelope without toggling a gate twice. */
export class ControlStream {
  private socket: WebSocket | null = null;
  private closed = false;
  private retry: ReturnType<typeof setTimeout> | null = null;
  private pingTimer: ReturnType<typeof setInterval> | null = null;
  private revision: number | null = null;
  private bootId: string | null = null;
  private pending = new Map<string, Pending>();
  private readonly url: string;

  constructor(
    base: string,
    private readonly onMessage: (message: ControlStreamMessage) => void,
    private readonly onConnection?: (connected: boolean) => void,
    private readonly onTraffic?: (direction: 'up' | 'down', bytes: number) => void,
  ) {
    const root = base.endsWith('/') ? base.slice(0, -1) : base;
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    this.url = `${scheme}//${location.host}${root}/ws/control`;
  }

  private send(socket: WebSocket, value: Record<string, unknown>): void {
    const raw = JSON.stringify(value);
    socket.send(raw);
    this.onTraffic?.('up', payloadBytes(raw));
  }

  get connected(): boolean { return this.socket?.readyState === WebSocket.OPEN; }
  get lastRevision(): number | null { return this.revision; }

  start(): void { this.closed = false; this.open(); }

  stop(): void {
    this.closed = true;
    if (this.retry) clearTimeout(this.retry);
    this.retry = null;
    if (this.pingTimer) clearInterval(this.pingTimer);
    this.pingTimer = null;
    this.socket?.close();
    this.socket = null;
    this.onConnection?.(false);
  }

  command(path: string, body: Record<string, unknown> = {}, action?: string): Promise<Record<string, unknown>> {
    const commandId = `cmd-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
    const envelope = {
      type: 'command', command_id: commandId,
      client_id: this.clientId(), button_seq: ++buttonSeq,
      path, action, body,
      client_timestamp_ms: Date.now(),
    };
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(commandId);
        reject(new Error('control command timed out; retry with the same command id'));
      }, 10000);
      this.pending.set(commandId, { resolve, reject, timer, envelope, accepted: false });
      if (this.connected) this.send(this.socket!, envelope);
      else rejectPending(this.pending, commandId, new Error('control stream unavailable'));
    });
  }

  private clientId(): string {
    const key = 'xr-control-client-id';
    const existing = sessionStorage.getItem(key);
    if (existing) return existing;
    const value = `web-${crypto.randomUUID?.() ?? Math.random().toString(36).slice(2)}`;
    sessionStorage.setItem(key, value);
    return value;
  }

  private open(): void {
    if (this.closed || this.socket?.readyState === WebSocket.CONNECTING || this.connected) return;
    const socket = new WebSocket(this.url);
    this.socket = socket;
      socket.onopen = () => {
      this.send(socket, { type: 'hello', client_id: this.clientId(),
        last_revision: this.revision, boot_id: this.bootId });
      for (const pending of this.pending.values()) this.send(socket, pending.envelope);
      this.pingTimer = setInterval(() => {
        if (socket.readyState === WebSocket.OPEN) {
          this.send(socket, { type: 'ping', nonce: crypto.randomUUID?.() ?? String(Date.now()), client_timestamp_ms: Date.now() });
        }
      }, 2000);
      this.onConnection?.(true);
    };
    socket.onmessage = (event) => {
      const raw = String(event.data);
      this.onTraffic?.('down', payloadBytes(raw));
      let message: ControlStreamMessage;
      try { message = JSON.parse(raw) as ControlStreamMessage; } catch { return; }
      if (typeof message.boot_id === 'string') this.bootId = message.boot_id;
      if (typeof message.revision === 'number') this.revision = Math.max(this.revision ?? 0, message.revision);
      this.onMessage(message);
      const acceptedId = message.command_id ?? message.payload?.command_id;
      if (message.type === 'command.accepted' && acceptedId) {
        const pending = this.pending.get(String(acceptedId));
        if (pending) pending.accepted = true;
      }
      const completedId = message.command_id ?? message.payload?.command_id;
      if ((message.type === 'command.completed' || message.type === 'command.result') && completedId) {
        const pending = this.pending.get(String(completedId));
        if (pending) {
          clearTimeout(pending.timer);
          this.pending.delete(String(completedId));
          const raw = message.type === 'command.result'
            ? (message.body ?? message.result ?? {})
            : (message.payload?.result ?? message.result ?? {});
          const result = (raw && typeof raw === 'object' && 'body' in raw
            ? (raw as { body?: unknown }).body
            : raw) as Record<string, unknown>;
          pending.resolve(result ?? {});
        }
      }
    };
    socket.onclose = () => {
      if (this.socket === socket) this.socket = null;
      if (this.pingTimer) clearInterval(this.pingTimer);
      this.pingTimer = null;
      this.onConnection?.(false);
      if (!this.closed) this.retry = setTimeout(() => this.open(), 500);
    };
    socket.onerror = () => { /* onclose drives bounded reconnect */ };
  }
}

let buttonSeq = 0;
function rejectPending(map: Map<string, Pending>, id: string, error: Error) {
  const pending = map.get(id);
  if (!pending) return;
  clearTimeout(pending.timer);
  map.delete(id);
  pending.reject(error);
}
