/** The cerebellum mail inbox: one HTTP POST /mail endpoint per process. */
import { createServer } from 'node:http';
/**
 * Parse one xr-mail/1 envelope.
 * @param raw - the decoded JSON body.
 * @returns the envelope, or undefined when the body is not valid mail.
 */
export function parseEnvelope(raw) {
    if (typeof raw !== 'object' || raw === null)
        return undefined;
    const e = raw;
    const str = (v) => typeof v === 'string' && v.length > 0 ? v : undefined;
    const message_id = str(e.message_id);
    const from = str(e.from);
    const to = str(e.to);
    const event = str(e.event);
    // v2 relaxation: standalone platform tasks carry an empty `to`; accept them
    // instead of dropping the mail (v1 rejected any empty required header).
    if (message_id === undefined || from === undefined || event === undefined)
        return undefined;
    if (e.protocol !== undefined && e.protocol !== 'xr-mail')
        return undefined;
    if (e.protocol_version !== undefined
        && (typeof e.protocol_version !== 'number' || !Number.isInteger(e.protocol_version) || e.protocol_version !== 1)) {
        return undefined;
    }
    const envelope = {
        message_id, from, to: to ?? 'brain:unspecified', event,
    };
    if (typeof e.in_reply_to === 'string')
        envelope.in_reply_to = e.in_reply_to;
    else if (e.in_reply_to === null)
        envelope.in_reply_to = null;
    return { ...envelope, ...e, message_id, from, to: envelope.to, event };
}
/**
 * The process-singleton inbox server. Bind one listener at a time; mail that
 * arrives unbound answers 409 so the platform's relay retries after the
 * brain session comes up.
 */
export class MailInbox {
    server;
    bound;
    port = 0;
    get listening() { return this.server?.listening === true; }
    /** Start listening once; rebind the listener on later sessions. */
    async ensureListening(port, host) {
        if (this.server !== undefined)
            return this.port;
        const srv = createServer((req, res) => {
            void this.handle(req, res).catch(() => {
                try {
                    if (!res.destroyed) {
                        res.writeHead(400, { 'content-type': 'application/json' });
                        res.end(JSON.stringify({ error: 'aborted' }));
                    }
                }
                catch { /* response already gone */ }
            });
        });
        this.server = srv;
        await new Promise((resolve, reject) => { srv.once("error", reject); srv.listen(port, host, () => { srv.removeListener("error", reject); resolve(); }); });
        const address = srv.address();
        this.port = typeof address === 'object' && address !== null ? address.port : port;
        return this.port;
    }
    /** Bind (or rebind) the brain session receiving mail. */
    bind(listener) {
        this.bound = listener;
    }
    /** v1-compat alias: xr-mail v1 rebinds its session listener through this. */
    rebind(listener) {
        this.bound = listener;
    }
    /** v1-compat alias: clear the bound brain session (mail answers 409 again). */
    unbind() {
        this.bound = undefined;
    }
    /** Stop the server; a later ensureListening may listen again. */
    async dispose() {
        const srv = this.server;
        this.server = undefined;
        this.bound = undefined;
        this.port = 0;
        if (srv === undefined)
            return;
        await new Promise(resolve => srv.close(() => resolve()));
    }
    /** Route one HTTP exchange; package-visible for tests. */
    async handle(req, res) {
        const url = req.url ?? '/';
        if (req.method === 'GET' && url === '/healthz') {
            res.writeHead(200, { 'content-type': 'application/json' });
            res.end(JSON.stringify({ ok: true, inbox: 'xr-mail/1' }));
            return;
        }
        if (req.method !== 'POST' || !(url === '/mail' || url.startsWith('/mail?'))) {
            res.writeHead(404, { 'content-type': 'application/json' });
            res.end(JSON.stringify({ error: 'not_found' }));
            return;
        }
        const chunks = [];
        try {
            for await (const chunk of req) {
                chunks.push(chunk);
                if (chunks.reduce((n, x) => n + x.length, 0) > 16_777_216) { res.writeHead(413); res.end(); return; }
            }
        }
        catch {
            return;
        }
        const bodyText = Buffer.concat(chunks).toString('utf8');
        const { status, payload } = this.dispatch(bodyText);
        res.writeHead(status, { 'content-type': 'application/json' });
        res.end(payload);
    }
    /** Parse and acknowledge one envelope; package-visible for tests. */
    dispatch(bodyText) {
        let parsed;
        try {
            parsed = JSON.parse(bodyText);
        }
        catch {
            return { status: 400, payload: JSON.stringify({ error: 'rejected: invalid envelope' }) };
        }
        const envelope = parseEnvelope(parsed);
        if (envelope === undefined)
            return { status: 400, payload: JSON.stringify({ error: 'rejected: invalid envelope' }) };
        const bound = this.bound;
        if (bound === undefined)
            return { status: 409, payload: JSON.stringify({ error: 'busy: brain agent unavailable' }) };
        bound.onMail(envelope);
        return { status: 200, payload: JSON.stringify({ ok: true, message_id: envelope.message_id }) };
    }
}
