import { Service } from "@deepseek-ai/cordis";
import { randomUUID } from "node:crypto";
import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { parseEnvelope } from "@x2robot/xr-agent";
import { clientRequestSchema } from "@deepseek-ai/dsh-client-connection";
import z from "@deepseek-ai/schemastery";
// src/config.ts
/**
* XR 邮箱配置(Plugins 行详情页的表单字段来源;全部 volatile)。
* 邮箱地址 = mailHost:mailPort——这就是邮箱 ID,别人往
* `http://<host>:<port>/mail` POST 协议信封即可投递。
*/
const Config = z.object({
	mailHost: z.string().volatile().default("127.0.0.1").description("Mailbox bind host"),
	mailPort: z.number().step(1).min(0).max(65535).volatile().default(5057).description("Mailbox port (the mailbox ID)"),
	brainId: z.string().volatile().default("brain:main").description("Mailbox identity (From header)"),
	brainUrl: z.string().volatile().default("").description("Advertised return URL (empty = auto from host:port)"),
	maxRecords: z.number().step(1).min(10).max(1e4).volatile().default(500).description("Kept records per folder (oldest dropped)"),
	maxAttachmentBytes: z.number().step(1024).min(65536).max(16777216).volatile().default(1048576).description("Attachment size cap per mail (bytes, 64 KiB .. 16 MiB)"),
	notify: z.union([
		"off",
		"level1",
		"all"
	]).volatile().default("level1").description("Desktop notification: off / level1 (urgent only) / all"),
	quietHours: z.string().volatile().default("").description("Do-not-disturb window, HH:MM-HH:MM (empty = never silent)"),
	hideBelowLevel: z.union([
		"none",
		"level1",
		"wake"
	]).volatile().default("none").description("Hide inbox mail below this level by default"),
	sendTimeoutMs: z.number().step(1).min(1e3).max(12e4).volatile().default(1e4).description("Delivery timeout (ms)"),
	sendRetryCount: z.number().step(1).min(0).max(5).volatile().default(1).description("Delivery retries on network failure")
});
// src/index.ts
/** Cordis plugin name. */
const name = "xr-mail";
/** Required services: the authenticated connection channel. */
const inject = ["connection", "xrRuntime"];
/** 附件上限的硬天花板(配置再大也不越过):base64 在内存里展开三倍。 */
const ATTACHMENT_CEILING_BYTES = 16777216;
/** 人读的字节数(错误文案与界面提示共用,避免出现 1048576 这种数)。 */
function formatBytes(bytes) {
	if (bytes >= 1048576) return `${(bytes / 1048576).toFixed(bytes % 1048576 === 0 ? 0 : 1)} MB`;
	if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
	return `${String(bytes)} B`;
}
/** The standing mailbox service: transport, storage, and fan-out. */
var XrMailService = class extends Service {
	config;
	received = [];
	sent = [];
	handlers = /* @__PURE__ */ new Set();
	storeDir;
	/** 已读 message_id 集合;随邮箱落盘(web 重启后未读态不归零)。 */
	readIds = /* @__PURE__ */ new Set();
	/**
	* message_id → 删除时刻(ms)。收件箱/发件箱的 JSONL 是只追加的,记录本身
	* 没有可变字段,所以"在哪一栏"全部由这两张表派生:在 trash 里 = 回收站,
	* 在 deleted 里 = 彻底删除。两份表一起落在 deleted.json。
	*/
	trash = /* @__PURE__ */ new Map();
	deleted = /* @__PURE__ */ new Map();
	constructor(ctx, config) {
		super(ctx, "xrMail");
		this.config = config;
		const home = process.env.DSH_HOME?.trim();
		this.storeDir = join(home ? resolve(home) : join(homedir(), ".dsh"), "xr-mail");
	}
	/** The advertised mailbox address (where senders POST envelopes). */
	getUrl() {
		const explicit = this.config.brainUrl.get().trim();
		if (explicit !== "") return explicit;
		const host = this.config.mailHost.get().trim() || "127.0.0.1";
		const authority = host === "0.0.0.0" || host === "::" ? "127.0.0.1" : host;
		return `http://${authority.includes(":") && !authority.startsWith("[") ? `[${authority}]` : authority}:${String(this.ctx.get("xrRuntime").inbox.port || this.config.mailPort.get())}/mail`;
	}
	/** The effective attachment cap (config value, clamped to the hard ceiling). */
	attachmentCap() {
		const configured = this.config.maxAttachmentBytes.get();
		return Math.min(ATTACHMENT_CEILING_BYTES, Math.max(0, Number.isFinite(configured) ? configured : 0) || ATTACHMENT_CEILING_BYTES);
	}
	/** Whether the listener is accepting mail. */
	isListening() {
		return this.ctx.get("xrRuntime").inbox.listening;
	}
	/** The mailbox identity used in the From header. */
	identity() {
		return this.config.brainId.get().trim() || "brain:main";
	}
	/** Subscribe to incoming mail (the brain's discipline path). */
	subscribe(handler) {
		this.handlers.add(handler);
		return () => {
			this.handlers.delete(handler);
		};
	}
	/** 当前已读的 message_id(投递给浏览器的未读数从这里算)。 */
	readIdsSnapshot() {
		return [...this.readIds];
	}
	/**
	* 标记已读/未读。已读态是操作员的阅读痕迹,不是邮件内容的派生物:
	* 落盘复访还在,清空则整箱回到未读。
	*/
	markRead(ids, read) {
		let changed = 0;
		for (const id of ids) {
			if (id === "") continue;
			if (read) {
				if (!this.readIds.has(id)) {
					this.readIds.add(id);
					changed++;
				}
			} else if (this.readIds.delete(id)) changed++;
		}
		if (changed > 0) this.persistReadState();
		return changed;
	}
	persistReadState() {
		try {
			writeFileSync(join(this.storeDir, "read.json"), JSON.stringify([...this.readIds]));
		} catch {}
	}
	/** 回收站里的 message_id(按删除时刻)。 */
	trashIds() {
		return [...this.trash.entries()].sort((a, b) => a[1] - b[1]).map(([id]) => id);
	}
	/** 已彻底删除的 message_id。 */
	deletedIds() {
		return [...this.deleted.keys()];
	}
	/**
	* 彻底删除后清掉已读痕迹:留下一堆指向不存在邮件的 id,只会让"标记全部
	* 已读"类的操作对着幽灵记账。回收站里的邮件仍算"看过",保留其已读态。
	*/
	forgetRead(ids) {
		let changed = false;
		for (const id of ids) if (this.readIds.delete(id)) changed = true;
		if (changed) this.persistReadState();
	}
	/**
	* 把一批 message_id 移入回收站 / 恢复 / 彻底删除。id 在记录里不存在时
	* 仍然记账(小脑重投同一帧前删过,重投的副本也必须留在回收站),这是
	* 有意的:墓碑表是 message_id 的主权,不是记录表现的派生物。
	* @param request - folder/ids/mode。folder 只影响「在回收站里再删一次」的
	* 语义解释:`mode: 'trash'` + 已回收的 id = 彻底删除(界面里在回收站点删除
	* 就是这个意思);`mode: 'restore'` 从回收站拉回。
	* @returns 真正发生变化的 id 与两张表的快照。
	*/
	applyDeletions(request) {
		const now = Date.now();
		const changed = [];
		for (const id of request.ids) {
			if (id === "") continue;
			if (request.mode === "restore") {
				if (this.deleted.has(id)) continue;
				if (this.trash.delete(id)) changed.push(id);
				continue;
			}
			if (request.mode === "forever" || this.trash.has(id)) {
				if (this.deleted.has(id)) continue;
				this.deleted.set(id, now);
				this.trash.delete(id);
				changed.push(id);
				continue;
			}
			if (this.trash.has(id)) continue;
			this.trash.set(id, now);
			changed.push(id);
		}
		if (changed.length > 0) {
			this.forgetRead(changed.filter((id) => this.deleted.has(id)));
			this.persistDeletionState();
		}
		return {
			changed,
			trash: this.trashIds(),
			deleted: this.deletedIds()
		};
	}
	/** 清空回收站:把回收站里所有 id 彻底删除。 */
	emptyTrash() {
		return this.applyDeletions({
			folder: "inbox",
			ids: this.trashIds(),
			mode: "forever"
		});
	}
	persistDeletionState() {
		try {
			writeFileSync(join(this.storeDir, "deleted.json"), JSON.stringify({
				trash: [...this.trash.entries()],
				deleted: [...this.deleted.entries()]
			}));
		} catch {}
	}
	/** Current received records, newest first (trashed and deleted ones included). */
	inbox() {
		return [...this.received].reverse();
	}
	/** Current sent records, newest first. */
	outbox() {
		return [...this.sent].reverse();
	}
	/** 新建一条收件箱记录时的自检来源:已彻底删除的 id 不再入库。 */
	isDeleted(id) {
		return this.deleted.has(id);
	}
	/** Open the store without binding the listener (tests drive the folder model). */
	openStore() {
		mkdirSync(this.storeDir, { recursive: true });
		this.loadStore();
	}
	/** 把收件回调接上监听单例;与 `openStore()` 分开,便于无端口的存储测试。 */
	bindInbox() {
		this.ctx.effect(() => this.ctx.get("xrRuntime").subscribe(envelope => this.record(envelope)));
	}
	/** Start the listener and the store; idempotent. */
	async start() {
		this.openStore();
		this.bindInbox();
		await this.ctx.get("xrRuntime").inbox.ensureListening(this.config.mailPort.get(), this.config.mailHost.get());
	}
	/** Compose and deliver a mail to every recipient URL; records the delivery. */
	async send(request) {
		const recipients = [...new Set([...request.to ?? [], ...request.cc ?? []].map((url) => url.trim()).filter((url) => url !== ""))];
		if (recipients.length === 0) throw new Error("no recipient");
		let attachments;
		if (request.attachments !== void 0) {
			let total = 0;
			for (const file of request.attachments) {
				const size = Math.floor(file.data.length * 3 / 4);
				total += size;
				const cap = this.attachmentCap();
				if (total > cap) throw new Error(`附件合计 ${formatBytes(total)} 超过上限 ${formatBytes(cap)}(可在设置中调整)`);
			}
			attachments = request.attachments;
		}
		const envelope = {
			message_id: `mail-${randomUUID()}`,
			protocol: "xr-mail",
			protocol_version: 1,
			from: this.identity(),
			to: request.to[0] ?? recipients[0] ?? "",
			...request.cc !== void 0 && request.cc.length > 0 ? { cc: request.cc } : {},
			...request.subject !== void 0 && request.subject.trim() !== "" ? { subject: request.subject } : {},
			event: "mail",
			level: 3,
			content: request.content,
			...attachments === void 0 ? {} : { attachments }
		};
		const delivery = await Promise.all(recipients.map(async (to) => {
			const attempts = Math.max(1, this.config.sendRetryCount.get() + 1);
			let last = "";
			for (let attempt = 0; attempt < attempts; attempt++) try {
				const response = await fetch(to, {
					method: "POST",
					headers: { "content-type": "application/json" },
					body: JSON.stringify(envelope),
					signal: AbortSignal.timeout(this.config.sendTimeoutMs.get())
				});
				const text = await response.text().catch(() => "");
				return {
					to,
					ok: response.ok,
					detail: response.ok ? "ok" : `HTTP ${String(response.status)} ${text.slice(0, 120)}`
				};
			} catch (e) {
				last = e instanceof Error ? e.message : String(e);
			}
			return {
				to,
				ok: false,
				detail: last
			};
		}));
		const record = {
			envelope,
			at: Date.now(),
			delivery
		};
		this.sent.push(record);
		this.trim(this.sent, this.config.maxRecords.get());
		try {
			appendFileSync(join(this.storeDir, "sent.jsonl"), `${JSON.stringify(record)}\n`);
		} catch {}
		return record;
	}
	/**
	* Store one received envelope and fan out to subscribers.
	*
	* 已彻底删除的 message_id 一律不再记入列表(墓碑表是主权),但**仍然分发**
	* 给订阅者:邮件可能是可执行的动作请求,操作员点删除不该让大脑漏掉一次
	* 派发。回收站里的 id 重投进来则把它拉回收件箱 —— 新到的邮件不该埋在
	* 回收站里,和真实邮件客户端「再次收到同一封就回到收件箱」一致。
	*/
	record(envelope) {
		const record = {
			envelope,
			at: Date.now()
		};
		const id = envelope.message_id;
		if (!this.isDeleted(id)) {
			if (this.trash.delete(id)) this.persistDeletionState();
			this.received.push(record);
			this.trim(this.received, this.config.maxRecords.get());
			try {
				appendFileSync(join(this.storeDir, "inbox.jsonl"), `${JSON.stringify(record)}\n`);
			} catch {}
		}
		for (const handler of [...this.handlers]) try {
			handler(envelope);
		} catch {}
	}
	/** Drop the oldest records beyond the cap. */
	trim(records, cap) {
		while (records.length > cap) records.shift();
	}
	/** Reload persisted records at boot. */
	loadStore() {
		const load = (file, into) => {
			try {
				for (const line of readFileSync(join(this.storeDir, file), "utf8").split("\n")) {
					if (line.trim() === "") continue;
					try {
						into.push(JSON.parse(line));
					} catch {}
				}
			} catch {}
		};
		this.received.length = 0;
		this.sent.length = 0;
		load("inbox.jsonl", this.received);
		load("sent.jsonl", this.sent);
		this.readIds.clear();
		try {
			const raw = JSON.parse(readFileSync(join(this.storeDir, "read.json"), "utf8"));
			if (Array.isArray(raw)) {
				for (const id of raw) if (typeof id === "string") this.readIds.add(id);
			}
		} catch {}
		this.trash.clear();
		this.deleted.clear();
		try {
			const raw = JSON.parse(readFileSync(join(this.storeDir, "deleted.json"), "utf8"));
			const entriesOf = (value) => Array.isArray(value) ? value.filter((item) => Array.isArray(item) && typeof item[0] === "string" && item[0] !== "" && typeof item[1] === "number" && Number.isFinite(item[1])) : [];
			if (typeof raw === "object" && raw !== null) {
				for (const entry of entriesOf(raw.trash)) this.trash.set(entry[0], entry[1]);
				for (const entry of entriesOf(raw.deleted)) this.deleted.set(entry[0], entry[1]);
			}
		} catch {}
		for (const id of this.deleted.keys()) this.readIds.delete(id);
		this.trim(this.received, this.config.maxRecords.get());
		this.trim(this.sent, this.config.maxRecords.get());
	}
};
/**
* Register the standing mailbox: service, listener, and the authenticated
* browser API (records / send / status) for the mail page.
* @param ctx - Host root context.
* @param config - validated plugin config.
*/
async function apply(ctx, config) {
	const service = new XrMailService(ctx, config);
	await service.start();
	const connection = ctx.get("connection");
	if (connection === void 0) throw new Error("xr-mail requires the client connection");
	const route = (endpoint, handler) => {
		ctx.effect(() => connection.fetch.register({
			path: `/api/xrMail/${endpoint}`,
			methods: ["POST"],
			requestBody: "buffered",
			fetch: async (request) => {
				let raw;
				try {
					raw = await request.json();
				} catch {
					return new Response("body is not JSON", { status: 400 });
				}
				const envelope = clientRequestSchema.safeParse(raw);
				if (!envelope.success || envelope.data.method !== `xrMail/${endpoint}`) return new Response(`invalid xrMail/${endpoint} request`, { status: 400 });
				const result = await handler(envelope.data.payload);
				return Response.json({
					type: "server-response",
					rpcId: envelope.data.rpcId,
					result
				});
			}
		}), `xr-mail: ${endpoint}`);
	};
	route("status", async () => ({
		ok: true,
		url: service.getUrl(),
		identity: service.identity(),
		listening: service.isListening()
	}));
	route("records", async () => ({
		ok: true,
		inbox: service.inbox(),
		sent: service.outbox(),
		readIds: service.readIdsSnapshot(),
		trash: service.trashIds(),
		deleted: service.deletedIds()
	}));
	route("delete", async (payload) => {
		const args = (typeof payload === "object" && payload !== null ? payload : {}).args ?? {};
		const ids = Array.isArray(args.ids) ? args.ids.filter((id) => typeof id === "string" && id !== "") : typeof args.id === "string" && args.id !== "" ? [args.id] : [];
		const folder = args.folder === "sent" ? "sent" : "inbox";
		const mode = args.mode === "restore" || args.mode === "forever" ? args.mode : "trash";
		if (ids.length === 0) return {
			ok: false,
			error: {
				code: "xr-mail/bad-request",
				message: "ids required",
				details: {}
			}
		};
		const result = service.applyDeletions({
			folder,
			ids,
			mode
		});
		return {
			ok: true,
			changed: result.changed,
			trash: result.trash,
			deleted: result.deleted,
			readIds: service.readIdsSnapshot()
		};
	});
	route("emptyTrash", async () => {
		const result = service.emptyTrash();
		return {
			ok: true,
			changed: result.changed,
			trash: result.trash,
			deleted: result.deleted,
			readIds: service.readIdsSnapshot()
		};
	});
	route("markRead", async (payload) => {
		const args = (typeof payload === "object" && payload !== null ? payload : {}).args ?? {};
		const ids = Array.isArray(args.ids) ? args.ids.filter((id) => typeof id === "string") : typeof args.id === "string" ? [args.id] : [];
		const read = args.read !== false;
		return {
			ok: true,
			changed: service.markRead(ids, read),
			readIds: service.readIdsSnapshot()
		};
	});
	route("send", async (payload) => {
		if (typeof payload !== "object" || payload === null || Array.isArray(payload)) return {
			ok: false,
			error: {
				code: "xr-mail/bad-request",
				message: "payload required",
				details: {}
			}
		};
		const raw = payload.args ?? {};
		const listOf = (value) => typeof value === "string" ? value.split(/[\n,;]+/u).map((item) => item.trim()).filter((item) => item !== "") : Array.isArray(value) ? value.filter((item) => typeof item === "string") : [];
		try {
			const ccList = listOf(raw.cc);
			const subject = typeof raw.subject === "string" ? raw.subject : void 0;
			const filteredAttachments = Array.isArray(raw.attachments) ? raw.attachments.filter((file) => typeof file === "object" && file !== null && typeof file.name === "string" && typeof file.data === "string") : void 0;
			const request = {
				to: listOf(raw.to),
				content: typeof raw.content === "string" ? raw.content : "",
				...ccList.length > 0 ? { cc: ccList } : {},
				...subject !== void 0 && subject.trim() !== "" ? { subject } : {},
				...filteredAttachments !== void 0 && filteredAttachments.length > 0 ? { attachments: filteredAttachments } : {}
			};
			return {
				ok: true,
				value: { delivery: (await service.send(request)).delivery }
			};
		} catch (e) {
			return {
				ok: false,
				error: {
					code: "xr-mail/send-failed",
					message: e instanceof Error ? e.message : String(e),
					details: {}
				}
			};
		}
	});
}
export { Config, XrMailService, apply, formatBytes, inject, name, parseEnvelope };
