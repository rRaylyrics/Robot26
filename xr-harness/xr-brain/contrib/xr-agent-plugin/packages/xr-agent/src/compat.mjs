/**
 * v1 companion compatibility surface. The v1 xr-cerebellum and xr-mail
 * packages import these from xr-agent; v2 keeps exporting them until those
 * packages are ported, so a v2 xr-agent can be installed alongside v1
 * companions without breaking their fibers.
 */
/** Strip whitespace and trailing slashes; the empty URL stays empty. */
function strip(url) {
    return url.trim().replace(/\/+$/u, '');
}
/**
 * Normalize one cerebellum base URL: the v1 platform served its API under a
 * `/cerebellum` prefix, and the v1 client appended it when absent.
 * @param url - the configured base URL.
 * @returns the normalized base, or the empty string for empty input.
 */
export function normalizeCerebellumBase(url) {
    const stripped = strip(url);
    if (stripped === '')
        return '';
    return stripped.endsWith('/cerebellum') ? stripped : `${stripped}/cerebellum`;
}
/**
 * Validate one operator-supplied cerebellum URL (the `/cerebellum` hot-switch
 * command parses with this before persisting).
 * @param arg - the raw operator input.
 * @returns the accepted base URL.
 * @throws when the input is not an http(s) URL.
 */
export function parseCerebellumUrl(arg) {
    const trimmed = arg.trim();
    let parsed;
    try {
        parsed = new URL(trimmed);
    }
    catch {
        throw new Error('需要一个 http(s):// 地址');
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
        throw new Error('协议必须是 http:// 或 https://');
    }
    return trimmed;
}
/**
 * The lean probe client: v1 companions only ever construct one and call
 * {@link hello} for the connection probe. The full v1 client retired with the
 * xr.* protocol; the v2 tool host talks to the platform over `mcp.ts`.
 */
export class CerebellumClient {
    base;
    timeoutMs;
    init;
    constructor(config) {
        this.base = normalizeCerebellumBase(config.baseUrl);
        this.timeoutMs = config.timeoutMs ?? 15_000;
        const headers = { accept: 'application/json' };
        this.init = { method: 'GET', headers, ...(this.base.startsWith('https://') ? { dispatcher: undefined } : {}) };
    }
    /** Probe `<base>/healthz`; the v1 probe renders `version` when present. */
    async hello() {
        const controller = new AbortController();
        const timer = setTimeout(() => { controller.abort(); }, this.timeoutMs);
        try {
            const res = await fetch(`${this.base}/healthz`, { ...this.init, signal: controller.signal });
            if (!res.ok)
                throw new Error(`HTTP ${res.status}`);
            const body = await res.json();
            return body;
        }
        finally {
            clearTimeout(timer);
        }
    }
}
/**
 * Rebind the embodied runtime after a `/cerebellum` hot switch. v2 has no
 * process-level runtime to rebind — a URL change applies when the next
 * session mounts its tool host — so this reports that nothing was rebound.
 * @returns always false (no live v2 runtime to rebind).
 */
export function rebindEmbodiedCerebellum(_url) {
    return false;
}
