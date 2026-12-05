/** Streamable HTTP JSON-RPC for the stateless platform MCP endpoint. */
export class McpError extends Error {
    constructor(code, message, status) {
        super(`mcp: ${message}`);
        this.code = code;
        this.status = status;
    }
}

function parseJson(raw) {
    try {
        return JSON.parse(raw);
    } catch {
        throw new McpError('bad-wire', 'response is not JSON');
    }
}

function eventPayload(event) {
    const data = event.split(/\r?\n/).filter(line => line.startsWith('data:'))
        .map(line => line.slice(5).replace(/^ /, '')).join('\n');
    return data ? parseJson(data) : undefined;
}

async function readResponse(response, id) {
    if (response.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'text/event-stream') {
        // Older bridges sometimes send a completed SSE message with a generic MIME type.
        const raw = (await response.text()).trimStart();
        if (!/^(?:data:|event:|:)/.test(raw)) return parseJson(raw);
        for (const event of raw.split(/\r?\n\r?\n/)) {
            const payload = eventPayload(event);
            if (payload?.id === id) return payload;
        }
        throw new McpError('bad-wire', 'SSE ended without a matching reply');
    }

    const reader = response.body?.getReader();
    if (!reader) throw new McpError('bad-wire', 'missing SSE body');
    const decoder = new TextDecoder();
    let pending = '';
    try {
        while (true) {
            const { value, done } = await reader.read();
            pending += done ? decoder.decode() : decoder.decode(value, { stream: true });
            const events = pending.split(/\r?\n\r?\n/);
            pending = done ? '' : events.pop();
            for (const event of events) {
                const payload = eventPayload(event);
                if (payload?.id === id) return payload;
            }
            if (done) throw new McpError('bad-wire', 'SSE ended without a matching reply');
        }
    } finally {
        // A server can leave the event stream open after sending our reply.
        void reader.cancel().catch(() => {});
        reader.releaseLock();
    }
}

const MAX_CATALOG_PAGES = 128;
let requestId = 0;
export async function mcpRpc(url, method, params, timeoutMs, signal) {
    const timeout = AbortSignal.timeout(timeoutMs);
    const requestSignal = signal ? AbortSignal.any([signal, timeout]) : timeout;
    const id = ++requestId;
    try {
        requestSignal.throwIfAborted();
        const response = await fetch(url, {
            method: 'POST', redirect: 'error',
            headers: { 'content-type': 'application/json', accept: 'application/json, text/event-stream' },
            body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
            signal: requestSignal,
        });
        if (!response.ok) {
            void response.body?.cancel().catch(() => {});
            throw new McpError('http', `HTTP ${response.status}`, response.status);
        }
        const payload = await readResponse(response, id);
        if (payload?.jsonrpc !== '2.0' || payload.id !== id)
            throw new McpError('bad-wire', 'invalid JSON-RPC reply or request ID');
        if (payload.error !== undefined)
            throw new McpError('rpc', String(payload.error?.message ?? payload.error?.code ?? 'rpc error').slice(0, 240));
        if (!Object.hasOwn(payload, 'result')) throw new McpError('bad-wire', 'missing RPC result');
        return payload.result;
    } catch (error) {
        if (error instanceof McpError) throw error;
        if (requestSignal.aborted && requestSignal.reason?.name === 'TimeoutError')
            throw new McpError('timeout', `timed out after ${timeoutMs}ms`);
        throw new McpError('transport', String(error));
    }
}

/** Return the complete live toolset, including the original schemas used by the host. */
export async function mcpListTools(url, timeoutMs, signal) {
    const timeout = AbortSignal.timeout(timeoutMs);
    const deadline = signal ? AbortSignal.any([signal, timeout]) : timeout;
    const tools = new Map(), cursors = new Set();
    let cursor;
    for (let page = 0; page < MAX_CATALOG_PAGES; page++) {
        const result = await mcpRpc(url, 'tools/list', cursor === undefined ? {} : { cursor }, timeoutMs, deadline);
        if (!Array.isArray(result?.tools)) throw new McpError('bad-wire', 'tools/list is missing its tools array');
        for (const tool of result.tools) {
            if (typeof tool?.name !== 'string' || !tool.name.trim())
                throw new McpError('bad-wire', 'tools/list contains an unnamed tool');
            if (tools.has(tool.name)) throw new McpError('bad-wire', 'tools/list contains duplicate names');
            tools.set(tool.name, tool);
        }
        cursor = result.nextCursor;
        if (cursor === undefined || cursor === null) return [...tools.values()];
        if (typeof cursor !== 'string' || !cursor || cursors.has(cursor))
            throw new McpError('bad-wire', 'tools/list returned an invalid or repeated cursor');
        cursors.add(cursor);
    }
    throw new McpError('pagination-limit', `tools/list exceeds the ${MAX_CATALOG_PAGES}-page limit`);
}

export async function mcpCallTool(url, name, args, timeoutMs, signal, metadata) {
    const params = metadata === undefined ? { name, arguments: args } : { name, arguments: args, _meta: metadata };
    return await mcpRpc(url, 'tools/call', params, timeoutMs, signal);
}
