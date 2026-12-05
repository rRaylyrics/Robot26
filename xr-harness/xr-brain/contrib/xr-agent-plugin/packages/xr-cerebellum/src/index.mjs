import { Service } from "@deepseek-ai/cordis";
import { randomUUID } from "node:crypto";
import { summarizeTool } from "./catalog.mjs";
import { visionHandler } from "./vision.mjs";
import { mcpListTools, mcpRpc, CerebellumClient, normalizeCerebellumBase, parseCerebellumUrl, rebindEmbodiedCerebellum } from "@x2robot/xr-agent";
import { clientRequestSchema } from "@deepseek-ai/dsh-client-connection";
import z from "@deepseek-ai/schemastery";
// src/config.ts
/**
* XR 具身联调平台配置:小脑/具身平台的地址与 MCP 桥(全部 volatile——
* Plugins 行详情页表单实时编辑,写入持久化到 profile 补丁)。
*/
const Config = z.object({
	cerebellumUrl: z.string().volatile().default("").description("Cerebellum / platform URL"),
	controlUrl: z.string().volatile().default("").description("Control-plane URL (empty = same as cerebellum)"),
	caCertPath: z.string().volatile().default("").hidden(true).description("Legacy field; configure the Node trust store with NODE_EXTRA_CA_CERTS"),
	tlsVerify: z.union([
		"auto",
		"strict",
		"insecure"
	]).volatile().default("auto").hidden(true).description("Legacy field; Node certificate verification remains enabled"),
	probeTimeoutMs: z.number().step(1).min(500).max(12e4).volatile().default(8e3).description("Connection probe timeout (ms)"),
	healthCheckMs: z.number().step(1).min(0).max(36e5).volatile().default(0).description("Background health check interval (ms; 0 = off)"),
	mcpEnabled: z.boolean().volatile().default(false).hidden(true).description("Legacy bridge flag; platform tools are hosted by xr-agent"),
	mcpUrl: z.string().volatile().default("").description("MCP endpoint (empty = same port as the platform, /mcp)"),
	serviceEnabled: z.boolean().volatile().default(true).description("Enable the /api/xrAgent/startSession endpoint"),
	sessionIdPrefix: z.string().volatile().default("xr-").description("Auto session ID prefix"),
	maxPromptChars: z.number().step(1).min(1).max(1e6).volatile().default(2e4).description("Prompt length cap (chars)"),
	healthRoute: z.boolean().volatile().default(true).description("Enable the /health readiness route"),
	productLabel: z.string().volatile().default("xr-harness").description("Probe response product field")
});
// src/index.ts
/** Cordis plugin name. */
const name = "xr-cerebellum";
/** Required services: tool registry (MCP), slash commands, the settings store, and the shared web server. */
const inject = [
	"tools",
	"commands",
	"settings",
	"webServer"
];
/** Wire endpoint consumed by the platform's one-click task launcher. */
const XR_AGENT_START_ENDPOINT = "xrAgent/startSession";
/** The XR favicon document, inlined so the serving route needs no file I/O. */
const FAVICON_SVG = "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 32 32\"><style>.xr-x{fill:#2563eb}.xr-r{fill:#ec4899}@media (prefers-color-scheme:dark){.xr-x{fill:#8eb1ff}.xr-r{fill:#ff9ac5}}</style><text x=\"16\" y=\"23\" text-anchor=\"middle\" font-family=\"system-ui,sans-serif\" font-size=\"19\" font-weight=\"700\" letter-spacing=\"-0.5\"><tspan class=\"xr-x\">X</tspan><tspan class=\"xr-r\">R</tspan></text></svg>";
const FAVICON_PATHS = ["/favicon.svg", "/xr/favicon.svg"];
/** Keep icon links relative so the shell also works behind an embedding prefix. */
function rewriteFaviconHref(html) {
	return html.replace(/<link\b[^>]*>/gi, (tag) => {
		const rel = tag.match(/\brel\s*=\s*(["'])(.*?)\1/i)?.[2];
		if (rel === void 0 || !rel.split(/\s+/).some((token) => token.toLowerCase() === "icon")) return tag;
		return tag.replace(/(href\s*=\s*)(["'])(?:https?:\/\/[^"']+|\/?(?:\.\/)?(?:xr\/)?favicon\.svg)\2/i, "$1$2./xr/favicon.svg$2");
	});
}
/** The connection-layer service: the one authority for the cerebellum address. */
var XrCerebellumService = class extends Service {
	config;
	listeners = /* @__PURE__ */ new Set();
	probeSnapshot;
	constructor(ctx, config) {
		super(ctx, "xrCerebellum");
		this.config = config;
	}
	/** Effective cerebellum URL (the volatile config field). */
	getUrl() {
		return this.config.cerebellumUrl.get().trim().replace(/\/+$/, "");
	}
	/** Effective control-plane URL (falls back to the cerebellum URL). */
	getControlUrl() {
		const control = this.config.controlUrl.get().trim();
		return control !== "" ? control : this.getUrl();
	}
	/** Optional CA certificate path ('' = intranet self-signed allowance). */
	getCaCertPath() {
		return this.config.caCertPath.get().trim();
	}
	/** Observe connection-layer changes (URL/MCP fields alike). */
	subscribe(listener) {
		this.listeners.add(listener);
		return () => {
			this.listeners.delete(listener);
		};
	}
	/** Notify listeners after a settings write. */
	notify() {
		for (const listener of [...this.listeners]) listener();
	}
	/** Effective TLS verification posture (the volatile config field). */
	getTlsVerify() {
		return this.config.tlsVerify.get();
	}
	/** Probe timeout in milliseconds. */
	getProbeTimeoutMs() {
		return this.config.probeTimeoutMs.get();
	}
	/**
	* Probe the cerebellum hello endpoint.
	*
	* The result is remembered: the operator wants a durable "last probe" line
	* on the connection summary, not a value that only exists while a button
	* click is in flight. A manual probe and a background check share this one
	* record so either can answer "when did we last see it".
	*/
	async probeCerebellum() {
		const url = this.getUrl();
		if (url === "") return this.recordProbe({
			ok: false,
			detail: "未配置"
		});
		try {
			const caCertPath = this.getCaCertPath();
			const hello = await new CerebellumClient({
				baseUrl: url,
				tlsVerify: this.getTlsVerify(),
				timeoutMs: this.getProbeTimeoutMs(),
				...caCertPath === "" ? {} : { caCertPath }
			}).hello();
			return this.recordProbe({
				ok: true,
				detail: hello.version ?? "ok"
			});
		} catch (e) {
			return this.recordProbe({
				ok: false,
				detail: e instanceof Error ? e.message : String(e)
			});
		}
	}
	/** The last probe outcome and when it was taken (undefined = never probed). */
	lastProbe() {
		return this.probeSnapshot;
	}
	recordProbe(result) {
		this.probeSnapshot = {
			result,
			at: Date.now()
		};
		this.notify();
		return result;
	}
	/**
	* The effective MCP endpoint: an explicit mcpUrl wins; empty derives the
	* platform's built-in same-port control MCP (`<platform>/mcp`,
	* served alongside the console and the cerebellum API).
	*/
	effectiveMcpUrl() {
		const explicit = this.config.mcpUrl.get().trim();
		if (explicit !== "") return explicit;
		const base = this.getUrl().replace(/\/cerebellum\/?$/, "");
		return base ? `${base}/mcp` : "";
	}
	/** Probe the stateless platform endpoint and optionally read its complete catalog. */
	async probeMcp(includeTools = false) {
		const url = this.effectiveMcpUrl();
		if (!url) return { ok: false, detail: "未配置", reason: "unconfigured" };
		const timeout = this.getProbeTimeoutMs();
		const deadline = AbortSignal.timeout(timeout);
		try {
			const info = await mcpRpc(url, "initialize", {
				protocolVersion: "2025-06-18", capabilities: {},
				clientInfo: { name: "xr-cerebellum-probe", version: "0.1.0" }
			}, timeout, deadline);
			if (typeof info?.serverInfo?.name !== "string")
				throw new Error("Invalid MCP initialize reply");
			const detail = info.serverInfo.name.slice(0, 120);
			if (!includeTools) return { ok: true, detail };
			const tools = await mcpListTools(url, timeout, deadline);
			return { ok: true, detail, tools: tools.map(tool => tool.name), catalog: tools.map(summarizeTool) };
		} catch (error) {
			return { ok: false, detail: String(error.message ?? error).slice(0, 240) };
		}
	}
	async probeMcpTools() {
		return await this.probeMcp(true);
	}
};
/**
* Register the connection layer: service, MCP bridge, operator command,
* probe route, and the platform task entrypoint.
* @param ctx - Host root context.
* @param config - validated plugin config.
*/
function apply(ctx, config) {
	const service = new XrCerebellumService(ctx, config);
	const visionToken = process.env.XR_VISION_BRIDGE_TOKEN;
	if (visionToken) {
		for (const mode of ["vision", "text"]) ctx.effect(() => ctx.webServer.register({
			kind: "exact",
			path: `/xr-cerebellum/internal/${mode}`,
			handler: visionHandler(ctx, visionToken, { textOnly: mode === "text" })
		}), `xr-cerebellum: internal ${mode}`);
	}
	if (rebindEmbodiedCerebellum(service.getUrl()) === true) ctx.logger?.info?.("xr-cerebellum: rebound an already-live embodied runtime");
	ctx.effect(() => ctx.on("settings/document-updated", (ns) => {
		if (ns !== "xr-cerebellum") return;
		service.notify();
	}), "xr-cerebellum: settings listener");
	ctx.effect(() => {
		let intervalMs = 0;
		let timer;
		let previousOk;
		const clear = () => {
			if (timer !== void 0) {
				clearInterval(timer);
				timer = void 0;
			}
		};
		const tick = () => {
			service.probeCerebellum().then((result) => {
				if (previousOk !== void 0 && previousOk !== result.ok) {
					const detail = `xr-cerebellum: 体检 ${result.ok ? "恢复可达" : "不可达"}(${result.detail})`;
					if (result.ok) ctx.logger?.info?.(detail);
					else ctx.logger?.warn?.(detail);
				}
				previousOk = result.ok;
			});
		};
		const arm = () => {
			const next = config.healthCheckMs.get();
			if (next === intervalMs && timer !== void 0) return;
			clear();
			intervalMs = next;
			if (next <= 0) return;
			timer = setInterval(tick, next);
			timer.unref?.();
		};
		arm();
		const unsubscribe = service.subscribe(arm);
		return () => {
			unsubscribe();
			clear();
		};
	}, "xr-cerebellum: background health check");
	ctx.effect(() => ctx.commands.register({
		name: "cerebellum",
		description: "查看/切换小脑地址:无参=当前绑定与探测;clear=清除;或直接给 http(s)://... 地址(热切换)",
		input: { hint: "clear | https://host:5006" },
		handler: async (invocation) => {
			const arg = invocation.rawInput.trim();
			if (arg === "") {
				const probe = await service.probeCerebellum();
				const mcp = await service.probeMcp();
				return {
					kind: "success",
					text: `小脑地址:${service.getUrl()}\n探测:${probe.ok ? `可达(${probe.detail})` : `不可达(${probe.detail})`}\nMCP 端点:${service.effectiveMcpUrl()}\nMCP 探测:${mcp.ok ? `可达(${mcp.detail})` : `不可达(${mcp.detail})`}\n切换:/cerebellum https://<host>:5006   清除:/cerebellum clear`
				};
			}
			if (arg.toLowerCase() === "clear") {
				await writeCerebellumUrl(ctx, "");
				return {
					kind: "success",
					text: "已清除小脑地址;robot_* 工具回到未配置安全态。"
				};
			}
			let url;
			try {
				url = parseCerebellumUrl(arg);
			} catch (e) {
				return {
					kind: "error",
					text: `地址不合法:${e instanceof Error ? e.message : String(e)}`
				};
			}
			await writeCerebellumUrl(ctx, url);
			const probe = await service.probeCerebellum();
			return {
				kind: "success",
				text: `小脑地址已热切换 → ${url}\n探测:${probe.ok ? `可达(${probe.detail})` : `不可达(${probe.detail})`}\n运行中的大脑会话已按新地址重启后台(收件箱/对账/轮询);配置已持久化。`
			};
		}
	}), "xr-cerebellum: command cerebellum");
	ctx.effect(() => ctx.webServer.register({
		kind: "exact",
		path: "/health",
		handler: (_req, res) => {
			if (config.healthRoute.get() !== true) {
				res.writeHead(404, { "content-type": "application/json; charset=utf-8" });
				res.end(JSON.stringify({ ok: false }));
				return;
			}
			res.writeHead(200, { "content-type": "application/json; charset=utf-8" });
			res.end(JSON.stringify({
				ok: true,
				status: "ok",
				product: config.productLabel.get()
			}));
		}
	}), "xr-cerebellum: /health");
	for (const faviconPath of FAVICON_PATHS) ctx.effect(() => ctx.webServer.register({
		kind: "exact",
		path: faviconPath,
		handler: (_req, res) => {
			res.writeHead(200, {
				"content-type": "image/svg+xml; charset=utf-8",
				"cache-control": "no-cache"
			});
			res.end(FAVICON_SVG);
		}
	}), `xr-cerebellum: ${faviconPath}`);
	ctx.effect(() => ctx.webServer.tapIndex(rewriteFaviconHref), "xr-cerebellum: icon link");
	ctx.effect(() => ctx.webServer.register({
		kind: "exact",
		path: "/xr-cerebellum/probe",
		handler: (_req, res) => {
			const last = service.lastProbe();
			res.writeHead(200, { "content-type": "application/json; charset=utf-8" });
			res.end(JSON.stringify({
				ok: true,
				cerebellumUrl: service.getUrl(),
				controlUrl: service.getControlUrl(),
				mcpEnabled: config.mcpEnabled.get(),
				mcpUrl: service.effectiveMcpUrl(),
				caCertPath: service.getCaCertPath(),
				tlsVerify: service.getTlsVerify(),
				probeTimeoutMs: service.getProbeTimeoutMs(),
				healthCheckMs: config.healthCheckMs.get(),
				lastProbe: last === void 0 ? void 0 : {
					ok: last.result.ok,
					detail: last.result.detail,
					at: last.at
				}
			}));
		}
	}), "xr-cerebellum: probe route");
	ctx.effect(() => ctx.webServer.register({
		kind: "exact",
		path: "/xr-cerebellum/probe/deep",
		handler: (_req, res) => {
			(async () => {
				const cerebellumUrl = service.getUrl();
				const [cerebellum, mcp] = await Promise.all([service.probeCerebellum(), service.probeMcpTools()]);
				res.writeHead(200, { "content-type": "application/json; charset=utf-8" });
				res.end(JSON.stringify({
					ok: true,
					cerebellumUrl,
					cerebellum: {
						ok: cerebellum.ok,
						detail: cerebellum.detail
					},
					mcp
				}));
			})();
		}
	}), "xr-cerebellum: deep probe route");
	const connection = ctx.get("connection");
	const sessions = ctx.get("sessionController");
	ctx.inject(["connection"], (scope) => {
		scope.effect(() => scope.connection.fetch.register({
			path: "/api/xrAgent/recordings",
			methods: ["GET"],
			requestBody: "buffered",
			fetch: async (request) => {
				const sessionId = new URL(request.url).searchParams.get("sessionId");
				if (!sessionId || sessionId.length > 256) return Response.json({ error: "invalid sessionId" }, { status: 400 });
				const controlUrl = service.getControlUrl();
				if (!controlUrl) return Response.json({ recordings: [] });
				try {
					const base = normalizeCerebellumBase(controlUrl);
					const endpoint = new URL(base + "/recordings/brain-session");
					endpoint.searchParams.set("session_id", sessionId);
					const signal = AbortSignal.any([request.signal, AbortSignal.timeout(service.getProbeTimeoutMs())]);
					const response = await fetch(endpoint, { signal, redirect: "error" });
					if (!response.ok) return Response.json({ error: "Cerebellum recordings unavailable" }, { status: 502 });
					const replayBase = normalizeCerebellumBase(service.getUrl() || controlUrl).replace(/\/cerebellum$/, "");
					return Response.json({ ...await response.json(), replay_base: replayBase }, {
						headers: { "cache-control": "no-store" }
					});
				} catch (error) {
					ctx.logger?.debug?.("recording query failed: %s", error);
					return Response.json({ error: "Cerebellum recordings unavailable" }, { status: 502 });
				}
			}
		}), "xr-cerebellum: session recordings");
	});
	if (connection !== void 0 && sessions !== void 0 && config.serviceEnabled.get() === true) ctx.effect(() => connection.fetch.register({
		path: `/api/${XR_AGENT_START_ENDPOINT}`,
		methods: ["POST"],
		requestBody: "buffered",
		fetch: async (request) => {
			if (config.serviceEnabled.get() !== true) return new Response("xr-cerebellum task entry disabled", { status: 404 });
			let raw;
			try {
				raw = await request.json();
			} catch {
				return new Response("body is not JSON", { status: 400 });
			}
			const envelope = clientRequestSchema.safeParse(raw);
			if (!envelope.success || envelope.data.method !== "xrAgent/startSession") return new Response("invalid xrAgent/startSession request", { status: 400 });
			const result = await startSession(sessions, envelope.data.payload, config, request.signal);
			return Response.json({
				type: "server-response",
				rpcId: envelope.data.rpcId,
				result
			});
		}
	}), "xr-cerebellum: startSession");
}
/** Persist an address edit through the settings store (single write path). */
async function writeCerebellumUrl(ctx, url) {
	const settings = ctx.get("settings");
	if (settings === void 0) throw new Error("xr-cerebellum: settings service unavailable");
	await settings.update("xr-cerebellum", url === "" ? { cerebellumUrl: "" } : { cerebellumUrl: url });
	rebindEmbodiedCerebellum(url);
}
/** Execute the one-click create + first-prompt operation (from xr-agent-service). */
async function startSession(sessions, payload, config, signal) {
	try {
		const request = parseRequest(payload, config);
		const sessionId = request.sessionId ?? `${config.sessionIdPrefix.get()}${request.taskId ?? randomUUID()}`;
		const created = await sessions.create({
			sessionId,
			...request.workspaceId === void 0 ? {} : { workspaceId: request.workspaceId },
			...request.cwd === void 0 ? {} : { cwd: request.cwd },
			agentPreset: "xr-agent"
		});
		await sessions.prompt({
			sessionId: created.sessionId,
			requestId: `xr-first-${randomUUID()}`,
			mode: "queue",
			content: [{
				type: "text",
				text: request.prompt
			}]
		}, signal ?? new AbortController().signal);
		return {
			ok: true,
			value: {
				accepted: true,
				sessionId: created.sessionId,
				agentPreset: "xr-agent"
			}
		};
	} catch (error) {
		return {
			ok: false,
			error: {
				code: "xr-cerebellum/start-failed",
				message: error instanceof Error ? error.message : String(error),
				details: {}
			}
		};
	}
}
function parseRequest(payload, config) {
	if (typeof payload !== "object" || payload === null || Array.isArray(payload) || typeof payload.args !== "object") throw new Error("xrAgent/startSession requires payload.args");
	const args = payload.args;
	if (typeof args.prompt !== "string" || args.prompt.trim() === "") throw new Error("xrAgent/startSession requires a non-empty prompt");
	if (args.prompt.length > config.maxPromptChars.get()) throw new Error(`xrAgent/startSession prompt exceeds ${String(config.maxPromptChars.get())} characters`);
	const optionalString = (key) => {
		const value = args[key];
		if (value === void 0) return void 0;
		if (typeof value !== "string" || value.trim() === "") throw new Error(`${key} must be a non-empty string`);
		return value.trim();
	};
	const workspaceId = optionalString("workspaceId");
	const cwd = optionalString("cwd");
	if (workspaceId !== void 0 && cwd !== void 0) throw new Error("workspaceId and cwd are mutually exclusive");
	const taskId = optionalString("taskId");
	const sessionId = optionalString("sessionId");
	return {
		prompt: args.prompt,
		...taskId === void 0 ? {} : { taskId },
		...sessionId === void 0 ? {} : { sessionId },
		...workspaceId === void 0 ? {} : { workspaceId },
		...cwd === void 0 ? {} : { cwd }
	};
}
export { Config, XR_AGENT_START_ENDPOINT, XrCerebellumService, apply, inject, name };
