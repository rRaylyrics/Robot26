window.__ModuleLoader__.load({
	id: "@x2robot/xr-cerebellum",
	factory: (require) => {
		var module = { exports: {} };
		var exports = module.exports;
// XR_LOCALES_BEGIN
const XR_LOCALES = {
  "en": {
    "probe.action": "Test connection",
    "probe.running": "Probing…",
    "probe.ok": "Reachable",
    "probe.unreachable": "Unreachable",
    "probe.mcp": "MCP",
    "probe.cerebellum": "Cerebellum",
    "mcp.title": "Platform MCP tools",
    "mcp.refresh": "Refresh",
    "mcp.loading": "Reading…",
    "mcp.empty": "The platform declares no MCP tools.",
    "mcp.unreachable": "Catalog unavailable",
    "mcp.robotNote": "The connected server advertises these tools. Each task’s profile and permissions determine which tools and operations it can use.",
    "conn.title": "Effective connection",
    "conn.cerebellum": "Cerebellum",
    "conn.control": "Control",
    "conn.sameAsCerebellum": "same as cerebellum",
    "conn.mcp": "MCP",
    "conn.mcpOff": "No MCP endpoint configured",
    "conn.tls": "TLS",
    "conn.caSet": "CA cert",
    "conn.caUnset": "Node trust store (NODE_EXTRA_CA_CERTS)",
    "conn.lastProbe": "Last probe",
    "conn.never": "never probed",
    "conn.unconfigured": "Platform URL not configured",
    "mcp.filter": "Filter by name, operation or argument",
    "mcp.noMatches": "No matching tools.",
    "mcp.operations": "Operations",
    "mcp.parameters": "Arguments",
    "mcp.required": "Required",
    "mcp.example": "One call for platform status, task context and camera images"
  },
  "zh": {
    "probe.action": "测试连接",
    "probe.running": "探测中…",
    "probe.ok": "可达",
    "probe.unreachable": "不可达",
    "probe.mcp": "MCP",
    "probe.cerebellum": "小脑",
    "mcp.title": "平台 MCP 工具",
    "mcp.refresh": "刷新",
    "mcp.loading": "读取中…",
    "mcp.empty": "平台未声明任何 MCP 工具。",
    "mcp.unreachable": "无法读取工具目录",
    "mcp.robotNote": "这里列出当前服务器声明的工具。每个任务实际可用的工具和操作由任务配置与权限决定。",
    "conn.title": "实际生效的连接",
    "conn.cerebellum": "小脑",
    "conn.control": "控制面",
    "conn.sameAsCerebellum": "沿用小脑地址",
    "conn.mcp": "MCP",
    "conn.mcpOff": "未配置 MCP 地址",
    "conn.tls": "TLS",
    "conn.caSet": "CA 证书",
    "conn.caUnset": "使用 Node 信任库（NODE_EXTRA_CA_CERTS）",
    "conn.lastProbe": "上次探测",
    "conn.never": "尚未探测",
    "conn.unconfigured": "未配置平台地址",
    "mcp.filter": "按工具名、操作或参数筛选",
    "mcp.noMatches": "没有匹配的工具。",
    "mcp.operations": "声明的操作",
    "mcp.parameters": "输入参数",
    "mcp.required": "必填",
    "mcp.example": "一次读取平台状态、任务上下文和相机画面"
  },
  "ja": {
    "probe.action": "接続をテスト",
    "probe.running": "確認中…",
    "probe.ok": "接続可能",
    "probe.unreachable": "接続不可",
    "probe.mcp": "MCP",
    "probe.cerebellum": "小脳",
    "mcp.title": "プラットフォームの MCP ツール",
    "mcp.refresh": "更新",
    "mcp.loading": "読み込み中…",
    "mcp.empty": "プラットフォームは MCP ツールを公開していません。",
    "mcp.unreachable": "ツール一覧を取得できません",
    "mcp.robotNote": "接続先サーバーが公開するツールです。タスクで使えるツールと操作は、そのタスクのプロファイルと権限で決まります。",
    "conn.title": "有効な接続",
    "conn.cerebellum": "小脳",
    "conn.control": "制御",
    "conn.sameAsCerebellum": "小脳と同じ",
    "conn.mcp": "MCP",
    "conn.mcpOff": "MCP 接続先が未設定",
    "conn.tls": "TLS",
    "conn.caSet": "CA 証明書",
    "conn.caUnset": "Node 信頼ストア（NODE_EXTRA_CA_CERTS）",
    "conn.lastProbe": "前回の確認",
    "conn.never": "未確認",
    "conn.unconfigured": "プラットフォーム URL が未設定",
    "mcp.filter": "名前・操作・引数で絞り込み",
    "mcp.noMatches": "一致するツールはありません。",
    "mcp.operations": "操作",
    "mcp.parameters": "引数",
    "mcp.required": "必須",
    "mcp.example": "1 回の呼び出しで状態、タスクの情報、カメラ画像を取得"
  },
  "es": {
    "probe.action": "Probar conexión",
    "probe.running": "Comprobando…",
    "probe.ok": "Accesible",
    "probe.unreachable": "No accesible",
    "probe.mcp": "MCP",
    "probe.cerebellum": "Cerebelo",
    "mcp.title": "Herramientas MCP de la plataforma",
    "mcp.refresh": "Actualizar",
    "mcp.loading": "Leyendo…",
    "mcp.empty": "La plataforma no declara herramientas MCP.",
    "mcp.unreachable": "Catálogo no disponible",
    "mcp.robotNote": "El servidor conectado anuncia estas herramientas. El perfil y los permisos de cada tarea determinan qué herramientas y operaciones puede usar.",
    "conn.title": "Conexión efectiva",
    "conn.cerebellum": "Cerebelo",
    "conn.control": "Control",
    "conn.sameAsCerebellum": "igual que el cerebelo",
    "conn.mcp": "MCP",
    "conn.mcpOff": "Sin dirección MCP configurada",
    "conn.tls": "TLS",
    "conn.caSet": "Certificado CA",
    "conn.caUnset": "Almacén de confianza de Node (NODE_EXTRA_CA_CERTS)",
    "conn.lastProbe": "Última comprobación",
    "conn.never": "sin comprobar",
    "conn.unconfigured": "URL de la plataforma sin configurar",
    "mcp.filter": "Filtrar por nombre, operación o argumento",
    "mcp.noMatches": "No hay herramientas coincidentes.",
    "mcp.operations": "Operaciones",
    "mcp.parameters": "Argumentos",
    "mcp.required": "Obligatorio",
    "mcp.example": "Una llamada para obtener el estado, el contexto de la tarea y las imágenes de las cámaras"
  },
  "fr": {
    "probe.action": "Tester la connexion",
    "probe.running": "Vérification…",
    "probe.ok": "Accessible",
    "probe.unreachable": "Inaccessible",
    "probe.mcp": "MCP",
    "probe.cerebellum": "Cervelet",
    "mcp.title": "Outils MCP de la plateforme",
    "mcp.refresh": "Actualiser",
    "mcp.loading": "Lecture…",
    "mcp.empty": "La plateforme ne déclare aucun outil MCP.",
    "mcp.unreachable": "Catalogue indisponible",
    "mcp.robotNote": "Le serveur connecté publie ces outils. Le profil et les autorisations de chaque tâche déterminent les outils et les opérations accessibles.",
    "conn.title": "Connexion effective",
    "conn.cerebellum": "Cervelet",
    "conn.control": "Contrôle",
    "conn.sameAsCerebellum": "identique au cervelet",
    "conn.mcp": "MCP",
    "conn.mcpOff": "Aucune adresse MCP configurée",
    "conn.tls": "TLS",
    "conn.caSet": "Certificat CA",
    "conn.caUnset": "Magasin de confiance Node (NODE_EXTRA_CA_CERTS)",
    "conn.lastProbe": "Dernière vérification",
    "conn.never": "jamais vérifié",
    "conn.unconfigured": "URL de la plateforme non configurée",
    "mcp.filter": "Filtrer par nom, opération ou argument",
    "mcp.noMatches": "Aucun outil correspondant.",
    "mcp.operations": "Opérations",
    "mcp.parameters": "Arguments",
    "mcp.required": "Obligatoire",
    "mcp.example": "Un appel pour obtenir l’état, le contexte de la tâche et les images des caméras"
  },
  "de": {
    "probe.action": "Verbindung testen",
    "probe.running": "Wird geprüft…",
    "probe.ok": "Erreichbar",
    "probe.unreachable": "Nicht erreichbar",
    "probe.mcp": "MCP",
    "probe.cerebellum": "Kleinhirn",
    "mcp.title": "MCP-Werkzeuge der Plattform",
    "mcp.refresh": "Aktualisieren",
    "mcp.loading": "Wird gelesen…",
    "mcp.empty": "Die Plattform stellt keine MCP-Werkzeuge bereit.",
    "mcp.unreachable": "Katalog nicht verfügbar",
    "mcp.robotNote": "Der verbundene Server meldet diese Werkzeuge. Profil und Berechtigungen jeder Aufgabe bestimmen, welche Werkzeuge und Operationen sie verwenden kann.",
    "conn.title": "Wirksame Verbindung",
    "conn.cerebellum": "Kleinhirn",
    "conn.control": "Steuerung",
    "conn.sameAsCerebellum": "wie Kleinhirn",
    "conn.mcp": "MCP",
    "conn.mcpOff": "Kein MCP-Endpunkt konfiguriert",
    "conn.tls": "TLS",
    "conn.caSet": "CA-Zertifikat",
    "conn.caUnset": "Node-Vertrauensspeicher (NODE_EXTRA_CA_CERTS)",
    "conn.lastProbe": "Letzte Prüfung",
    "conn.never": "noch nicht geprüft",
    "conn.unconfigured": "Plattform-URL nicht konfiguriert",
    "mcp.filter": "Nach Name, Operation oder Argument filtern",
    "mcp.noMatches": "Keine passenden Werkzeuge.",
    "mcp.operations": "Operationen",
    "mcp.parameters": "Argumente",
    "mcp.required": "Erforderlich",
    "mcp.example": "Status, Aufgabenkontext und Kamerabilder mit einem Aufruf abrufen"
  },
  "ru": {
    "probe.action": "Проверить подключение",
    "probe.running": "Проверка…",
    "probe.ok": "Доступно",
    "probe.unreachable": "Недоступно",
    "probe.mcp": "MCP",
    "probe.cerebellum": "Мозжечок",
    "mcp.title": "Инструменты MCP платформы",
    "mcp.refresh": "Обновить",
    "mcp.loading": "Чтение…",
    "mcp.empty": "Платформа не объявляет инструменты MCP.",
    "mcp.unreachable": "Каталог недоступен",
    "mcp.robotNote": "Здесь перечислены инструменты, объявленные подключённым сервером. Доступные задаче инструменты и операции определяются её профилем и правами.",
    "conn.title": "Действующее подключение",
    "conn.cerebellum": "Мозжечок",
    "conn.control": "Управление",
    "conn.sameAsCerebellum": "как у мозжечка",
    "conn.mcp": "MCP",
    "conn.mcpOff": "Адрес MCP не настроен",
    "conn.tls": "TLS",
    "conn.caSet": "Сертификат CA",
    "conn.caUnset": "Хранилище доверия Node (NODE_EXTRA_CA_CERTS)",
    "conn.lastProbe": "Последняя проверка",
    "conn.never": "ещё не проверялось",
    "conn.unconfigured": "Адрес платформы не настроен",
    "mcp.filter": "Фильтр по имени, операции или аргументу",
    "mcp.noMatches": "Подходящих инструментов нет.",
    "mcp.operations": "Операции",
    "mcp.parameters": "Аргументы",
    "mcp.required": "Обязательно",
    "mcp.example": "Состояние, контекст задачи и изображения с камер за один вызов"
  },
  "pt": {
    "probe.action": "Testar conexão",
    "probe.running": "Verificando…",
    "probe.ok": "Acessível",
    "probe.unreachable": "Inacessível",
    "probe.mcp": "MCP",
    "probe.cerebellum": "Cerebelo",
    "mcp.title": "Ferramentas MCP da plataforma",
    "mcp.refresh": "Atualizar",
    "mcp.loading": "Lendo…",
    "mcp.empty": "A plataforma não declara ferramentas MCP.",
    "mcp.unreachable": "Catálogo indisponível",
    "mcp.robotNote": "O servidor conectado anuncia estas ferramentas. O perfil e as permissões de cada tarefa determinam as ferramentas e operações que ela pode usar.",
    "conn.title": "Conexão efetiva",
    "conn.cerebellum": "Cerebelo",
    "conn.control": "Controle",
    "conn.sameAsCerebellum": "igual ao cerebelo",
    "conn.mcp": "MCP",
    "conn.mcpOff": "Endereço MCP não configurado",
    "conn.tls": "TLS",
    "conn.caSet": "Certificado CA",
    "conn.caUnset": "Repositório de confiança do Node (NODE_EXTRA_CA_CERTS)",
    "conn.lastProbe": "Última verificação",
    "conn.never": "nunca verificado",
    "conn.unconfigured": "URL da plataforma não configurada",
    "mcp.filter": "Filtrar por nome, operação ou argumento",
    "mcp.noMatches": "Nenhuma ferramenta corresponde ao filtro.",
    "mcp.operations": "Operações",
    "mcp.parameters": "Argumentos",
    "mcp.required": "Obrigatório",
    "mcp.example": "Uma chamada para obter o estado, o contexto da tarefa e as imagens das câmeras"
  }
};
// XR_LOCALES_END
		Object.defineProperty(exports, Symbol.toStringTag, { value: "Module" });
		let react = require("react");
		let react_jsx_runtime = require("react/jsx-runtime");
		// src/client/XrProbeAction.tsx
		/**
		* 「测试连接」按钮:挂在 xr-cerebellum 行详情页的动作区。点击后请求本源
		* `/xr-cerebellum/probe/deep`,Host 侧对平台与小脑 MCP 端点做真实握手,
		* 结果就地展示(地址 + 两路可达性)。
		* 视觉层见 cerebellum.css.ts(scoped [data-xr-cerebellum] 注入)。
		*/
		/** Render the test-connection button on the xr-cerebellum row's page. */
		function XrProbeAction({ subject, t }) {
			if (subject.kind !== "row" || subject.row?.moduleName !== "@x2robot/xr-cerebellum") return null;
			return react.createElement(ProbeButton, { t });
		}
		function ProbeButton({ t }) {
			const { result, loading } = useProbe();
			const [requested, setRequested] = react.useState(false);
			const run = () => { setRequested(true); refreshProbe(); };
			const line = (label, target) => target === void 0 ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
				className: "xrc-probe-line",
				"data-ok": target.ok,
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					"aria-hidden": true,
					children: target.ok ? "✓" : "✗"
				}), /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", { children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("strong", {
						style: { fontWeight: 600 },
						children: label
					}),
					" ",
					target.ok ? `${t("probe.ok")}(${target.detail})` : `${t("probe.unreachable")}(${target.detail})`
				] })]
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				"data-xr-cerebellum": "",
				style: {
					display: "inline-flex",
					gap: 12,
					alignItems: "center",
					flexWrap: "wrap"
				},
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
					type: "button",
					className: "xrc-btn xrc-btn-primary",
					disabled: loading && requested,
					onClick: run,
					children: [loading && requested ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrc-spin" }) : null, loading && requested ? t("probe.running") : t("probe.action")]
				}), requested && !loading && result !== null ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
					style: {
						display: "inline-flex",
						gap: 12,
						flexWrap: "wrap",
						alignItems: "center"
					},
					children: [line(t("probe.cerebellum"), result.cerebellum), line(t("probe.mcp"), result.mcp)]
				}) : null]
			});
		}
		// src/client/ConnectionSummary.tsx
		/**
		* 连接概况:xr-cerebellum 配置表单顶部只读回显。
		*
		* 表单里能看到的是「我填了什么」,看不到「实际生效的是什么」—— 空字段
		* 会被派生、地址会被归一化、CA 证书有没有真的用上、上次探测什么时候
		* 成功。这一块把派生结果摊开,省掉"填了没生效"的排查。
		*
		* 数据来自本源只读路由 `/xr-cerebellum/probe`(与 /health 同信任级)。
		* 视觉层见 cerebellum.css.ts(卡片类在 [data-xr-cerebellum] 作用域内)。
		* @module ConnectionSummary
		*/
		function asString(value) {
			return typeof value === "string" ? value.trim() : "";
		}
		function asLastProbe(value) {
			if (typeof value !== "object" || value === null || Array.isArray(value)) return void 0;
			const record = value;
			if (typeof record.ok !== "boolean") return void 0;
			return {
				ok: record.ok,
				detail: typeof record.detail === "string" ? record.detail : "",
				at: typeof record.at === "number" ? record.at : 0
			};
		}
		/** Local clock rendering; the panel is operator-facing, not exported. */
		function clockOf(at) {
			const date = new Date(at);
			const pad = (n) => String(n).padStart(2, "0");
			return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
		}
		/** One labelled row; empty values render an explicit "unset" instead of a blank. */
		function Row({ label, value, note }) {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				className: "xrc-sum-row",
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
						className: "xrc-sum-label",
						children: label
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
						className: "xrc-sum-value",
						"data-empty": value === "" ? "yes" : "no",
						children: value === "" ? "—" : value
					}),
					note === void 0 ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
						className: "xrc-sum-note",
						children: note
					})
				]
			});
		}
		/** Read-only effective-connection card for the xr-cerebellum row. */
		function ConnectionSummary({ t }) {
			const [snapshot, setSnapshot] = (0, react.useState)(void 0);
			(0, react.useEffect)(() => {
				let live = true;
				const load = () => {
					fetch(new URL("xr-cerebellum/probe", document.baseURI), { cache: "no-store", headers: { accept: "application/json" } }).then(async (response) => await response.json()).then((value) => {
						if (live) setSnapshot(value);
					}).catch(() => {});
				};
				load();
				const timer = setInterval(load, 5e3);
				return () => {
					live = false;
					clearInterval(timer);
				};
			}, []);
			if (snapshot === void 0) return null;
			const cerebellumUrl = asString(snapshot.cerebellumUrl);
			const controlUrl = asString(snapshot.controlUrl);
			const mcpUrl = asString(snapshot.mcpUrl);
			const caCertPath = asString(snapshot.caCertPath);
			const tlsVerify = asString(snapshot.tlsVerify);
			const last = asLastProbe(snapshot.lastProbe);
			const sameControl = controlUrl !== "" && controlUrl === cerebellumUrl;
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("section", {
				"data-xr-cerebellum": "",
				className: "xrc-sum",
				"aria-label": t("conn.title"),
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
						className: "xrc-sum-head",
						children: t("conn.title")
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Row, {
						label: t("conn.cerebellum"),
						value: cerebellumUrl,
						note: cerebellumUrl === "" ? t("conn.unconfigured") : void 0
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Row, {
						label: t("conn.control"),
						value: sameControl ? t("conn.sameAsCerebellum") : controlUrl
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Row, {
						label: t("conn.mcp"),
						value: mcpUrl || t("conn.mcpOff")
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Row, {
						label: t("conn.tls"),
						value: "strict",
						note: t("conn.caUnset")
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Row, {
						label: t("conn.lastProbe"),
						value: last === void 0 ? t("conn.never") : `${last.ok ? t("probe.ok") : t("probe.unreachable")} · ${clockOf(last.at)}`,
						note: last === void 0 ? void 0 : last.detail
					})
				]
			});
		}
		// src/client/preface.ts
		const KEY = Symbol.for("@x2robot/xr-config-form.preface-renderers");
		function registry() {
			const holder = globalThis;
			let table = holder[KEY];
			if (table === void 0) {
				table = /* @__PURE__ */ new Map();
				holder[KEY] = table;
			}
			return table;
		}
		/** 注册一个行序言;返回注销函数(插件卸载/HMR 时调用)。 */
		function registerConfigPreface(rowId, render) {
			const table = registry();
			table.set(rowId, render);
			return () => {
				if (table.get(rowId) === render) table.delete(rowId);
			};
		}
		const h = react.createElement;
		const listeners = new Set();
		let probeState = { loading: false, result: null }, request;
		function publishProbe(state) {
			probeState = state;
			for (const listener of listeners) listener();
		}
		function subscribeProbe(listener) {
			listeners.add(listener);
			return () => listeners.delete(listener);
		}
		const readProbeState = () => probeState;
		function useProbe() {
			return react.useSyncExternalStore(subscribeProbe, readProbeState);
		}
		function refreshProbe() {
			if (request) return request;
			const endpoint = new URL("xr-cerebellum/probe/deep", document.baseURI);
			request = fetch(endpoint, { cache: "no-store", headers: { accept: "application/json" },
				signal: AbortSignal.timeout(125000) }).then(async response => {
				if (!response.ok) throw new Error(`HTTP ${response.status}`);
				const result = await response.json();
				if (typeof result?.mcp?.ok !== "boolean" || (result.mcp.ok && !Array.isArray(result.mcp.tools)))
					throw new Error("Invalid MCP probe response");
				return result;
			}).catch(error => {
				const failure = { ok: false, detail: String(error.message ?? error) };
				return { cerebellum: failure, mcp: failure };
			}).then(result => {
				request = undefined;
				publishProbe({ loading: false, result });
			});
			publishProbe({ loading: true, result: null });
			return request;
		}

		function Field({ field, t }) {
			const values = (field.values ?? []).map(value => JSON.stringify(value));
			if (field.moreValues) values.push(`… (+${field.moreValues})`);
			return h("li", null,
				h("code", null, field.name), " ", [field.type, field.required && t("mcp.required")].filter(Boolean).join(" · "),
				field.description && h("p", null, field.description),
				values.length > 0 && h("code", { className: "xrc-values" }, values.join(" | ")),
				field.targets?.length > 0 && h("ul", null, field.targets.map(target =>
					h("li", { key: JSON.stringify(target) }, h("code", null, JSON.stringify(target))))),
				field.moreTargets > 0 && h("small", null, `… (+${field.moreTargets})`));
		}

		function ToolRow({ tool, t }) {
			const fields = tool.fields ?? [], ops = tool.operations ?? [];
			const example = tool.name === "platform" && ops.includes("read") && fields.some(field => field.name === "params");
			if (!tool.description && !fields.length && !ops.length)
				return h("div", { className: "xrc-tool-row xrc-name-only" }, h("code", null, tool.name));
			return h("details", { className: "xrc-tool-row" },
				h("summary", null, h("code", null, tool.name), tool.description && h("span", { className: "xrc-preview", "aria-hidden": true }, tool.description)),
				h("div", { className: "xrc-tool-body" },
					tool.description && h("p", null, tool.description),
					ops.length > 0 && h("div", null, h("strong", null, t("mcp.operations")),
						h("ul", { className: "xrc-chips" }, ops.map(op => h("li", { key: op }, h("code", null, op))))),
					fields.length > 0 && h("div", null, h("strong", null, t("mcp.parameters")),
						h("ul", { className: "xrc-fields" }, fields.map(field =>
							h(Field, { key: field.name, field, t })))),
					example && h("div", null, h("strong", null, t("mcp.example")),
						h("pre", null, h("code", null, JSON.stringify({ name: "platform", arguments: {
							op: "read", params: { sections: "snapshot,run_context,frames", include_frames: "inline" }
						} }, null, 2))))));
		}

		function ToolCatalog({ t }) {
			const { result, loading } = useProbe();
			const [query, setQuery] = react.useState("");
			react.useEffect(() => { refreshProbe(); }, []);
			const mcp = result?.mcp;
			const tools = mcp?.catalog ?? mcp?.tools?.map(name => ({ name })) ?? [];
			const term = query.trim().toLowerCase();
			const visible = tools.filter(tool => [tool.name, tool.description, ...(tool.operations ?? []),
				...(tool.fields ?? []).map(field => field.name)].some(value => value?.toLowerCase().includes(term)));
			const status = !mcp ? t("mcp.loading") : mcp.ok ? `${t("probe.ok")} · ${tools.length}` : t("mcp.unreachable");
			return h("section", { "data-xr-cerebellum": "", className: "xrc-catalog", "aria-label": t("mcp.title") },
				h("header", null, h("h3", null, t("mcp.title")),
					h("span", { className: "xrc-status", role: "status", "data-state": !mcp ? "unknown" : mcp.ok ? "ok" : "bad" }, status),
					h("button", { type: "button", className: "xrc-btn", disabled: loading, onClick: refreshProbe }, t("mcp.refresh"))),
				h("p", null, t("mcp.robotNote")),
				mcp?.ok === false && h("p", { className: "xrc-error" }, mcp.reason === "unconfigured" ? t("conn.mcpOff") : mcp.detail),
				mcp?.ok && tools.length === 0 && h("p", null, t("mcp.empty")),
				tools.length > 0 && h("label", null, t("mcp.filter"),
					h("input", { type: "search", value: query, onChange: e => setQuery(e.target.value) })),
				tools.length > 0 && visible.length === 0 && h("p", { role: "status" }, t("mcp.noMatches")),
				visible.map(tool => h(ToolRow, { key: tool.name, tool, t })));
		}
		function XrMcpToolSection({ subject, t }) {
			return subject.kind === "row" && subject.row?.moduleName === "@x2robot/xr-cerebellum" ? h(ToolCatalog, { t }) : null;
		}
		// src/client/cerebellum.css.ts
		/**
		* 「XR 具身联调平台」详情页扩展区块的 scoped 视觉层:选择器限定在
		* [data-xr-cerebellum] 根下,由 apply 注入/拆卸。颜色走宿主 alias
		* token(带硬编码回退),跟随明暗主题。
		* @module cerebellum.css
		*/
		/** The connection detail sections' scoped visual layer, inlined at build time. */
		const XR_CEREBELLUM_CSS = `[data-xr-cerebellum] {
  --xrc-accent: var(--xr-blue-600, #2f6bff);
  --xrc-accent-strong: var(--xr-blue-700, #2458d8);
  --xrc-ok: var(--dsw-alias-state-success-primary, #2f8d68);
  --xrc-bad: var(--dsw-alias-state-error-primary, #c7355e);
  --xrc-line: var(--dsw-alias-border-l2, rgba(31, 57, 112, 0.12));
  --xrc-line-soft: var(--dsw-alias-border-l1, rgba(31, 57, 112, 0.07));
  --xrc-surface: var(--dsw-alias-bg-layer-1, #ffffff);
  --xrc-surface-soft: var(--dsw-alias-bg-layer-3, #f5f7fc);
  --xrc-muted: var(--dsw-alias-label-tertiary, #74819a);
  --xrc-text: var(--dsw-alias-label-primary, #17233f);
}
[data-xr-cerebellum] * { box-sizing: border-box; }
[data-xr-cerebellum] button { font: inherit; color: inherit; }

[data-xr-cerebellum] .xrc-btn {
  display: inline-flex; align-items: center; gap: 6px;
  border: 1px solid var(--xrc-line); background: var(--xrc-surface);
  border-radius: 8px; padding: 5px 12px; cursor: pointer;
  font-size: 0.8125rem; line-height: 1.2; white-space: nowrap;
  transition: background-color 150ms ease, border-color 150ms ease,
    transform 150ms cubic-bezier(0.34, 1.56, 0.64, 1);
}
[data-xr-cerebellum] .xrc-btn:hover { border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14)); }
[data-xr-cerebellum] .xrc-btn:active { transform: scale(0.97); }
[data-xr-cerebellum] .xrc-btn:focus-visible { outline: 2px solid var(--xrc-accent); outline-offset: 2px; }
[data-xr-cerebellum] .xrc-btn-primary {
  border-color: rgba(47, 107, 255, 0.35); background: var(--xrc-accent); color: #fff; font-weight: 600;
}
[data-xr-cerebellum] .xrc-btn-primary:hover:not(:disabled) { background: var(--xrc-accent-strong); }
[data-xr-cerebellum] .xrc-btn-primary:disabled { opacity: 0.6; cursor: default; }

/* 状态 pill(几何与 xr-mail 的监听 pill 同款,色彩语义保留染色底) */
[data-xr-cerebellum] .xrc-status {
  display: inline-flex; align-items: center; gap: 8px; font-size: 0.75rem;
  padding: 3px 12px; border-radius: 999px; white-space: nowrap;
  background: var(--xrc-surface-soft); border: 1px solid var(--xrc-line-soft);
  color: var(--xrc-muted);
}
[data-xr-cerebellum] .xrc-status .xrc-dot {
  width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block;
}
[data-xr-cerebellum] .xrc-status[data-state='ok'] { color: var(--xrc-ok); background: rgba(47, 141, 104, 0.08); }
[data-xr-cerebellum] .xrc-status[data-state='bad'] { color: var(--xrc-bad); background: rgba(199, 53, 94, 0.07); }

[data-xr-cerebellum].xrc-catalog {
  max-width: 960px; min-width: 0; margin-top: 8px; padding: 14px 16px; border-radius: 12px;
  color: var(--xrc-text); background: var(--xrc-surface); border: 1px solid var(--xrc-line);
  font-size: .875rem; line-height: 1.5; overflow-wrap: anywhere;
}
.xrc-catalog header { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.xrc-catalog h3 { margin: 0; font-size: 1rem; }
.xrc-catalog header .xrc-btn { margin-inline-start: auto; }
.xrc-catalog .xrc-status { white-space: normal; }
.xrc-catalog > p { margin: 8px 0; }
.xrc-catalog label { display: grid; gap: 4px; margin: 10px 0; }
.xrc-catalog input { padding: .45em .6em; border-radius: 6px; background: var(--xrc-surface);
  color: var(--xrc-text); font: inherit; border: 1px solid var(--xrc-line); min-width: 0; }
.xrc-catalog summary { cursor: pointer; padding: 9px 2px; }
.xrc-catalog summary:focus-visible, .xrc-catalog input:focus-visible { outline: 2px solid var(--xrc-accent); outline-offset: 1px; }
.xrc-catalog .xrc-tool-row { border-top: 1px solid var(--xrc-line); }
.xrc-catalog .xrc-name-only { padding: 9px 2px; }
.xrc-catalog .xrc-preview { display: block; margin-inline-start: 16px; overflow: hidden; white-space: nowrap;
  text-overflow: ellipsis; color: var(--dsw-alias-label-secondary, #4f5e78); }
.xrc-catalog details[open] .xrc-preview { display: none; }
.xrc-catalog .xrc-tool-body { display: grid; gap: 10px; padding: 0 4px 12px 16px; }
.xrc-catalog .xrc-tool-body p, .xrc-catalog ul { margin: 0; }
.xrc-catalog .xrc-chips { display: flex; flex-wrap: wrap; gap: 4px; list-style: none; padding: 3px 0; }
.xrc-catalog .xrc-chips li { padding: 1px 7px; background: var(--xrc-surface-soft); border-radius: 4px; }
.xrc-catalog .xrc-fields { padding-inline-start: 18px; }
.xrc-catalog .xrc-fields > li + li { margin-top: 5px; }
.xrc-catalog .xrc-values { display: block; }
.xrc-catalog pre { margin: 4px 0; padding: 8px; border-radius: 6px; white-space: pre-wrap;
  overflow-wrap: anywhere; background: var(--xrc-surface-soft); }
.xrc-catalog .xrc-error { color: var(--xrc-bad); }

/* 探测结果行 */
[data-xr-cerebellum] .xrc-probe-line { display: inline-flex; align-items: baseline; gap: 5px; font-size: 0.75rem; }
[data-xr-cerebellum] .xrc-probe-line[data-ok='true'] { color: var(--xrc-ok); }
[data-xr-cerebellum] .xrc-probe-line[data-ok='false'] { color: var(--xrc-bad); }

[data-xr-cerebellum] .xrc-spin {
  width: 12px; height: 12px; border-radius: 50%; flex: 0 0 auto;
  border: 2px solid rgba(255, 255, 255, 0.35); border-top-color: #fff;
  animation: xrc-rotate 800ms linear infinite;
}
@keyframes xrc-rotate { to { transform: rotate(360deg); } }

/* 连接概况(配置表单顶部只读卡):平面层级,只用边线与底色分层 */
[data-xr-cerebellum].xrc-sum {
  display: flex; flex-direction: column; gap: 2px;
  margin: 0 0 16px; padding: 12px 14px;
  border: 1px solid var(--xrc-line-soft); border-radius: 10px;
  background: var(--xrc-surface-soft);
}
[data-xr-cerebellum] .xrc-sum-head {
  font-size: 0.75rem; color: var(--xrc-muted); letter-spacing: 0.02em;
  padding-bottom: 8px; margin-bottom: 4px;
  border-bottom: 1px solid var(--xrc-line-soft);
}
[data-xr-cerebellum] .xrc-sum-row {
  display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
  font-size: 0.75rem; line-height: 1.7;
}
[data-xr-cerebellum] .xrc-sum-label {
  flex: 0 0 84px; color: var(--xrc-muted);
}
[data-xr-cerebellum] .xrc-sum-value {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--dsw-alias-label-primary, #1d2b45);
  word-break: break-all;
}
[data-xr-cerebellum] .xrc-sum-value[data-empty='yes'] { color: var(--xrc-muted); }
[data-xr-cerebellum] .xrc-sum-note { color: var(--xrc-muted); }
`;
		// src/client/index.ts
		/** Cordis client plugin name. */
		const name = "xr-cerebellum";
		/** Required services: the slot registry and the locale service. */
		const inject = ["slots", "locale"];
		/**
		* Register the probe action on this plugin's row detail page.
		* @param ctx - Client root context.
		*/
		function apply(ctx) {
			ctx.effect(() => {
				if (typeof document === "undefined") return () => {};
				const tag = document.createElement("style");
				tag.dataset.plugin = "@x2robot/xr-cerebellum";
				tag.dataset.pluginCss = "@x2robot/xr-cerebellum/detail";
				tag.textContent = XR_CEREBELLUM_CSS;
				document.head.appendChild(tag);
				return () => {
					tag.remove();
				};
			}, "xr-cerebellum: detail styles");
			ctx.effect(() => ctx.locale.register("xr-cerebellum", XR_LOCALES), "xr-cerebellum: locales");
			ctx.effect(() => registerConfigPreface("xr-cerebellum", (rowId) => rowId === "xr-cerebellum" ? (0, react.createElement)(ConnectionSummary, { t: ctx.locale.bind("xr-cerebellum") }) : null), "xr-cerebellum: connection summary preface");
			ctx.effect(() => ctx.slots.inject("plugins.detail.actions", () => ctx.slots.register({
				name: "plugins.detail.actions",
				id: "xr-cerebellum-probe",
				locale: "xr-cerebellum"
			}, XrProbeAction)), "xr-cerebellum: probe action");
			ctx.effect(() => ctx.slots.inject("plugins.detail.section", () => ctx.slots.register({
				name: "plugins.detail.section",
				id: "xr-cerebellum-mcp",
				order: 10,
				locale: "xr-cerebellum"
			}, XrMcpToolSection)), "xr-cerebellum: mcp tool section");
		}
		exports.apply = apply;
		exports.inject = inject;
		exports.name = name;
		return module.exports;
	}
});
