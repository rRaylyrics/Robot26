window.__ModuleLoader__.load({
	id: "@x2robot/xr-mail",
	factory: (require) => {
		var module = { exports: {} };
		var exports = module.exports;
// XR_LOCALES_BEGIN
const XR_LOCALES = {
  "en": {
    "panel": "XR Mail",
    "inbox": "Inbox",
    "sent": "Sent",
    "errors": "Errors",
    "compose": "Compose",
    "refresh": "Refresh",
    "empty": "Nothing here yet.",
    "search": "Search mail",
    "searchTerms": "Search terms",
    "fromLabel": "From",
    "toLabel": "To",
    "eventLabel": "Event",
    "searchHint": "Try from:, to:, subject:, event:, level:2, \"exact phrase\", or -exclude.",
    "clear": "Clear search",
    "folders": "Folders",
    "unread": "unread",
    "noMatch": "No messages match your search.",
    "selectMessage": "Select a message to read",
    "close": "Close",
    "messages": "messages",
    "message": "Message",
    "chooseFiles": "Choose files",
    "resizeRail": "Folder rail width",
    "resizeReader": "Reading pane width",
    "resizeHint": "drag, or use arrow keys; double-click resets",
    "to": "To (mail URLs, one per line or comma-separated)",
    "cc": "Cc",
    "subject": "Subject",
    "content": "Content",
    "attachments": "Attachments",
    "send": "Send",
    "sending": "Sending…",
    "sentOk": "Delivered",
    "sentPartial": "Partially delivered",
    "address": "Mailbox",
    "listening": "listening",
    "notListening": "not listening",
    "level": "level",
    "attachmentsCount": "attachments",
    "removeAttachment": "Remove",
    "trash": "Trash",
    "delete": "Delete",
    "restore": "Restore",
    "deleteForever": "Delete forever",
    "emptyTrash": "Empty trash",
    "trashEmpty": "Trash is empty.",
    "deleteConfirm": "Move {n} mail to trash? (Delete again inside Trash to remove permanently.)",
    "emptyTrashConfirm": "Permanently delete {n} mail in Trash? This cannot be undone.",
    "restored": "Restored",
    "movedToTrash": "Moved to Trash",
    "restoreFailed": "Action failed",
    "selectFirst": "Select a mail first",
    "undoHint": "Del / Backspace deletes the selected mail",
    "day.today": "Today",
    "day.yesterday": "Yesterday"
  },
  "zh": {
    "panel": "XR 邮箱",
    "inbox": "收件箱",
    "sent": "发件箱",
    "errors": "错误",
    "compose": "写邮件",
    "refresh": "刷新",
    "empty": "还没有邮件。",
    "search": "搜索邮件",
    "searchTerms": "搜索条件",
    "fromLabel": "发件人",
    "toLabel": "收件人",
    "eventLabel": "事件",
    "searchHint": "支持 from:、to:、subject:、event:、level:2、\"整段短语\" 与 -排除。",
    "clear": "清除搜索",
    "folders": "文件夹",
    "unread": "未读",
    "noMatch": "没有匹配搜索的邮件。",
    "selectMessage": "选择一封邮件阅读",
    "close": "关闭",
    "messages": "邮件",
    "message": "邮件详情",
    "chooseFiles": "选择文件",
    "resizeRail": "文件夹栏宽度",
    "resizeReader": "阅读栏宽度",
    "resizeHint": "拖动或方向键调节,双击复位",
    "to": "收件人(邮件 URL,逗号或换行分隔)",
    "cc": "抄送",
    "subject": "主题",
    "content": "正文",
    "attachments": "附件",
    "send": "发送",
    "sending": "发送中…",
    "sentOk": "已送达",
    "sentPartial": "部分送达",
    "address": "邮箱地址",
    "listening": "监听中",
    "notListening": "未监听",
    "level": "级别",
    "attachmentsCount": "个附件",
    "removeAttachment": "移除附件",
    "trash": "回收站",
    "delete": "删除",
    "restore": "恢复",
    "deleteForever": "彻底删除",
    "emptyTrash": "清空回收站",
    "trashEmpty": "回收站是空的。",
    "deleteConfirm": "把 {n} 封邮件移到回收站?(在回收站里再删一次才是彻底删除)",
    "emptyTrashConfirm": "彻底删除回收站里的 {n} 封邮件?此操作不可撤销。",
    "restored": "已恢复",
    "movedToTrash": "已移到回收站",
    "restoreFailed": "操作失败",
    "selectFirst": "先选中一封邮件",
    "undoHint": "Delete / Backspace 删除选中的邮件",
    "day.today": "今天",
    "day.yesterday": "昨天"
  },
  "ja": {
    "panel": "XR メール",
    "inbox": "受信トレイ",
    "sent": "送信済み",
    "errors": "エラー",
    "compose": "作成",
    "refresh": "更新",
    "empty": "メールはまだありません。",
    "search": "メールを検索",
    "searchTerms": "検索条件",
    "fromLabel": "差出人",
    "toLabel": "宛先",
    "eventLabel": "イベント",
    "searchHint": "from:、to:、subject:、event:、level:2、\"完全一致\"、-除外 が使えます。",
    "clear": "検索をクリア",
    "folders": "フォルダー",
    "unread": "未読",
    "noMatch": "検索条件に一致するメールはありません。",
    "selectMessage": "メールを選んで読む",
    "close": "閉じる",
    "messages": "件のメール",
    "message": "メール",
    "chooseFiles": "ファイルを選択",
    "resizeRail": "フォルダー欄の幅",
    "resizeReader": "閲覧欄の幅",
    "resizeHint": "ドラッグまたは矢印キーで調整、ダブルクリックでリセット",
    "to": "宛先（メール URL、改行またはコンマで区切る）",
    "cc": "Cc",
    "subject": "件名",
    "content": "本文",
    "attachments": "添付ファイル",
    "send": "送信",
    "sending": "送信中…",
    "sentOk": "配信済み",
    "sentPartial": "一部配信済み",
    "address": "メールボックス",
    "listening": "受信待機中",
    "notListening": "受信停止中",
    "level": "レベル",
    "attachmentsCount": "件の添付",
    "removeAttachment": "削除",
    "trash": "ごみ箱",
    "delete": "削除",
    "restore": "復元",
    "deleteForever": "完全に削除",
    "emptyTrash": "ごみ箱を空にする",
    "trashEmpty": "ごみ箱は空です。",
    "deleteConfirm": "{n} 件のメールをごみ箱に移動しますか？（ごみ箱内で再度削除すると完全に削除されます）",
    "emptyTrashConfirm": "ごみ箱の {n} 件を完全に削除しますか？元に戻せません。",
    "restored": "復元しました",
    "movedToTrash": "ごみ箱に移動しました",
    "restoreFailed": "操作に失敗しました",
    "selectFirst": "先にメールを選択してください",
    "undoHint": "Delete / Backspace で選択したメールを削除",
    "day.today": "今日",
    "day.yesterday": "昨日"
  },
  "es": {
    "panel": "Correo XR",
    "inbox": "Recibidos",
    "sent": "Enviados",
    "errors": "Errores",
    "compose": "Redactar",
    "refresh": "Actualizar",
    "empty": "Aún no hay mensajes.",
    "search": "Buscar correo",
    "searchTerms": "Términos de búsqueda",
    "fromLabel": "De",
    "toLabel": "Para",
    "eventLabel": "Evento",
    "searchHint": "Usa from:, to:, subject:, event:, level:2, \"frase exacta\" o -excluir.",
    "clear": "Borrar búsqueda",
    "folders": "Carpetas",
    "unread": "sin leer",
    "noMatch": "Ningún mensaje coincide con la búsqueda.",
    "selectMessage": "Selecciona un mensaje para leer",
    "close": "Cerrar",
    "messages": "mensajes",
    "message": "Mensaje",
    "chooseFiles": "Elegir archivos",
    "resizeRail": "Ancho de carpetas",
    "resizeReader": "Ancho del panel de lectura",
    "resizeHint": "arrastra o usa las flechas; doble clic para restablecer",
    "to": "Para (URL de correo, separadas por comas o saltos de línea)",
    "cc": "Cc",
    "subject": "Asunto",
    "content": "Contenido",
    "attachments": "Adjuntos",
    "send": "Enviar",
    "sending": "Enviando…",
    "sentOk": "Entregado",
    "sentPartial": "Entrega parcial",
    "address": "Buzón",
    "listening": "escuchando",
    "notListening": "sin escuchar",
    "level": "nivel",
    "attachmentsCount": "adjuntos",
    "removeAttachment": "Quitar",
    "trash": "Papelera",
    "delete": "Eliminar",
    "restore": "Restaurar",
    "deleteForever": "Eliminar permanentemente",
    "emptyTrash": "Vaciar papelera",
    "trashEmpty": "La papelera está vacía.",
    "deleteConfirm": "¿Mover {n} mensajes a la papelera? (Elimínalos de nuevo en la papelera para borrarlos permanentemente.)",
    "emptyTrashConfirm": "¿Eliminar permanentemente {n} mensajes de la papelera? No se puede deshacer.",
    "restored": "Restaurado",
    "movedToTrash": "Movido a la papelera",
    "restoreFailed": "Error en la acción",
    "selectFirst": "Selecciona primero un mensaje",
    "undoHint": "Supr / Retroceso elimina el mensaje seleccionado",
    "day.today": "Hoy",
    "day.yesterday": "Ayer"
  },
  "fr": {
    "panel": "Courrier XR",
    "inbox": "Réception",
    "sent": "Envoyés",
    "errors": "Erreurs",
    "compose": "Rédiger",
    "refresh": "Actualiser",
    "empty": "Aucun message pour le moment.",
    "search": "Rechercher du courrier",
    "searchTerms": "Termes de recherche",
    "fromLabel": "De",
    "toLabel": "À",
    "eventLabel": "Événement",
    "searchHint": "Utilisez from:, to:, subject:, event:, level:2, \"expression exacte\" ou -exclure.",
    "clear": "Effacer la recherche",
    "folders": "Dossiers",
    "unread": "non lu",
    "noMatch": "Aucun message ne correspond à la recherche.",
    "selectMessage": "Sélectionnez un message à lire",
    "close": "Fermer",
    "messages": "messages",
    "message": "Message",
    "chooseFiles": "Choisir des fichiers",
    "resizeRail": "Largeur des dossiers",
    "resizeReader": "Largeur du volet de lecture",
    "resizeHint": "glissez ou utilisez les flèches ; double-clic pour réinitialiser",
    "to": "À (URL de courrier, séparées par des virgules ou des sauts de ligne)",
    "cc": "Cc",
    "subject": "Objet",
    "content": "Contenu",
    "attachments": "Pièces jointes",
    "send": "Envoyer",
    "sending": "Envoi…",
    "sentOk": "Distribué",
    "sentPartial": "Distribution partielle",
    "address": "Boîte aux lettres",
    "listening": "en écoute",
    "notListening": "hors écoute",
    "level": "niveau",
    "attachmentsCount": "pièces jointes",
    "removeAttachment": "Retirer",
    "trash": "Corbeille",
    "delete": "Supprimer",
    "restore": "Restaurer",
    "deleteForever": "Supprimer définitivement",
    "emptyTrash": "Vider la corbeille",
    "trashEmpty": "La corbeille est vide.",
    "deleteConfirm": "Déplacer {n} messages dans la corbeille ? (Supprimez-les à nouveau dans la corbeille pour les effacer définitivement.)",
    "emptyTrashConfirm": "Supprimer définitivement {n} messages de la corbeille ? Cette action est irréversible.",
    "restored": "Restauré",
    "movedToTrash": "Déplacé dans la corbeille",
    "restoreFailed": "Échec de l’action",
    "selectFirst": "Sélectionnez d’abord un message",
    "undoHint": "Suppr / Retour arrière supprime le message sélectionné",
    "day.today": "Aujourd’hui",
    "day.yesterday": "Hier"
  },
  "de": {
    "panel": "XR-Post",
    "inbox": "Posteingang",
    "sent": "Gesendet",
    "errors": "Fehler",
    "compose": "Verfassen",
    "refresh": "Aktualisieren",
    "empty": "Noch keine Nachrichten.",
    "search": "Post durchsuchen",
    "searchTerms": "Suchbegriffe",
    "fromLabel": "Von",
    "toLabel": "An",
    "eventLabel": "Ereignis",
    "searchHint": "Nutze from:, to:, subject:, event:, level:2, \"genaue Wortfolge\" oder -ausschließen.",
    "clear": "Suche löschen",
    "folders": "Ordner",
    "unread": "ungelesen",
    "noMatch": "Keine Nachrichten entsprechen der Suche.",
    "selectMessage": "Nachricht zum Lesen auswählen",
    "close": "Schließen",
    "messages": "Nachrichten",
    "message": "Nachricht",
    "chooseFiles": "Dateien auswählen",
    "resizeRail": "Breite der Ordnerleiste",
    "resizeReader": "Breite des Lesebereichs",
    "resizeHint": "ziehen oder Pfeiltasten; Doppelklick setzt zurück",
    "to": "An (Mail-URLs, durch Kommas oder Zeilenumbrüche getrennt)",
    "cc": "Cc",
    "subject": "Betreff",
    "content": "Inhalt",
    "attachments": "Anhänge",
    "send": "Senden",
    "sending": "Wird gesendet…",
    "sentOk": "Zugestellt",
    "sentPartial": "Teilweise zugestellt",
    "address": "Postfach",
    "listening": "empfangsbereit",
    "notListening": "nicht empfangsbereit",
    "level": "Stufe",
    "attachmentsCount": "Anhänge",
    "removeAttachment": "Entfernen",
    "trash": "Papierkorb",
    "delete": "Löschen",
    "restore": "Wiederherstellen",
    "deleteForever": "Endgültig löschen",
    "emptyTrash": "Papierkorb leeren",
    "trashEmpty": "Papierkorb ist leer.",
    "deleteConfirm": "{n} Nachrichten in den Papierkorb verschieben? (Erneutes Löschen im Papierkorb entfernt sie endgültig.)",
    "emptyTrashConfirm": "{n} Nachrichten im Papierkorb endgültig löschen? Dies kann nicht rückgängig gemacht werden.",
    "restored": "Wiederhergestellt",
    "movedToTrash": "In den Papierkorb verschoben",
    "restoreFailed": "Aktion fehlgeschlagen",
    "selectFirst": "Zuerst eine Nachricht auswählen",
    "undoHint": "Entf / Rücktaste löscht die ausgewählte Nachricht",
    "day.today": "Heute",
    "day.yesterday": "Gestern"
  },
  "ru": {
    "panel": "Почта XR",
    "inbox": "Входящие",
    "sent": "Отправленные",
    "errors": "Ошибки",
    "compose": "Написать",
    "refresh": "Обновить",
    "empty": "Сообщений пока нет.",
    "search": "Поиск почты",
    "searchTerms": "Условия поиска",
    "fromLabel": "От",
    "toLabel": "Кому",
    "eventLabel": "Событие",
    "searchHint": "Используйте from:, to:, subject:, event:, level:2, \"точную фразу\" или -исключение.",
    "clear": "Очистить поиск",
    "folders": "Папки",
    "unread": "не прочитано",
    "noMatch": "Нет сообщений, соответствующих поиску.",
    "selectMessage": "Выберите сообщение для чтения",
    "close": "Закрыть",
    "messages": "сообщений",
    "message": "Сообщение",
    "chooseFiles": "Выбрать файлы",
    "resizeRail": "Ширина панели папок",
    "resizeReader": "Ширина области чтения",
    "resizeHint": "перетаскивайте или используйте стрелки; двойной щелчок сбрасывает",
    "to": "Кому (почтовые URL через запятую или с новой строки)",
    "cc": "Копия",
    "subject": "Тема",
    "content": "Содержимое",
    "attachments": "Вложения",
    "send": "Отправить",
    "sending": "Отправка…",
    "sentOk": "Доставлено",
    "sentPartial": "Доставлено частично",
    "address": "Почтовый ящик",
    "listening": "приём включён",
    "notListening": "приём выключен",
    "level": "уровень",
    "attachmentsCount": "вложений",
    "removeAttachment": "Убрать",
    "trash": "Корзина",
    "delete": "Удалить",
    "restore": "Восстановить",
    "deleteForever": "Удалить навсегда",
    "emptyTrash": "Очистить корзину",
    "trashEmpty": "Корзина пуста.",
    "deleteConfirm": "Переместить {n} сообщений в корзину? (Повторное удаление в корзине удалит их навсегда.)",
    "emptyTrashConfirm": "Навсегда удалить {n} сообщений из корзины? Это действие нельзя отменить.",
    "restored": "Восстановлено",
    "movedToTrash": "Перемещено в корзину",
    "restoreFailed": "Ошибка действия",
    "selectFirst": "Сначала выберите сообщение",
    "undoHint": "Delete / Backspace удаляет выбранное сообщение",
    "day.today": "Сегодня",
    "day.yesterday": "Вчера"
  },
  "pt": {
    "panel": "Correio XR",
    "inbox": "Entrada",
    "sent": "Enviados",
    "errors": "Erros",
    "compose": "Escrever",
    "refresh": "Atualizar",
    "empty": "Ainda não há mensagens.",
    "search": "Pesquisar e-mails",
    "searchTerms": "Termos de pesquisa",
    "fromLabel": "De",
    "toLabel": "Para",
    "eventLabel": "Evento",
    "searchHint": "Use from:, to:, subject:, event:, level:2, \"frase exata\" ou -excluir.",
    "clear": "Limpar pesquisa",
    "folders": "Pastas",
    "unread": "não lido",
    "noMatch": "Nenhuma mensagem corresponde à pesquisa.",
    "selectMessage": "Selecione uma mensagem para ler",
    "close": "Fechar",
    "messages": "mensagens",
    "message": "Mensagem",
    "chooseFiles": "Escolher arquivos",
    "resizeRail": "Largura das pastas",
    "resizeReader": "Largura do painel de leitura",
    "resizeHint": "arraste ou use as setas; clique duplo restaura",
    "to": "Para (URLs de e-mail, separadas por vírgulas ou linhas)",
    "cc": "Cc",
    "subject": "Assunto",
    "content": "Conteúdo",
    "attachments": "Anexos",
    "send": "Enviar",
    "sending": "Enviando…",
    "sentOk": "Entregue",
    "sentPartial": "Entrega parcial",
    "address": "Caixa de correio",
    "listening": "escutando",
    "notListening": "sem escuta",
    "level": "nível",
    "attachmentsCount": "anexos",
    "removeAttachment": "Remover",
    "trash": "Lixeira",
    "delete": "Excluir",
    "restore": "Restaurar",
    "deleteForever": "Excluir permanentemente",
    "emptyTrash": "Esvaziar lixeira",
    "trashEmpty": "A lixeira está vazia.",
    "deleteConfirm": "Mover {n} mensagens para a lixeira? (Exclua novamente na lixeira para remover permanentemente.)",
    "emptyTrashConfirm": "Excluir permanentemente {n} mensagens da lixeira? Esta ação não pode ser desfeita.",
    "restored": "Restaurado",
    "movedToTrash": "Movido para a lixeira",
    "restoreFailed": "Falha na ação",
    "selectFirst": "Selecione primeiro uma mensagem",
    "undoHint": "Delete / Backspace exclui a mensagem selecionada",
    "day.today": "Hoje",
    "day.yesterday": "Ontem"
  }
};
// XR_LOCALES_END
		Object.defineProperty(exports, Symbol.toStringTag, { value: "Module" });
		let react = require("react");
		let react_jsx_runtime = require("react/jsx-runtime");
		let _deepseek_ai_dsh_client_ui_primitives = require("@deepseek-ai/dsh-client-ui-primitives");
		// src/client/mail-view.ts
		/**
		* 邮件级别归一(协议 MAIL_LEVEL:1 = 必须唤醒,2 = 可思考,3 = 仅上下文)。
		* 数字越小越急;缺省按 3(最不急)。只用于"低于门槛就折叠"的比较,
		* 不改变列表展示顺序。
		*/
		function levelRank(level) {
			return typeof level === "number" && Number.isFinite(level) ? level : 3;
		}
		/**
		* `hideBelowLevel` 设置值 → 允许显示的最高级别号。
		* 'none' = 全显示(3);'level1' = 只看 wake 级(1);'wake' = 1 和 2。
		*/
		function hideBelowRank(setting) {
			if (setting === "level1") return 1;
			if (setting === "wake") return 2;
			return 3;
		}
		/** 该级别是否被 `hideBelowLevel` 隐去(级别号更小 = 更急,永远显示)。 */
		function isHiddenByLevel(level, setting) {
			return levelRank(level) > hideBelowRank(setting);
		}
		/** 列表标题:subject 缺省回退 `[event] 线程头`。 */
		function rowTitle(envelope) {
			return envelope.subject ?? `[${envelope.event}] ${String(envelope.in_reply_to ?? envelope.message_id).slice(0, 18)}`;
		}
		/**
		* 列表摘要:正文首段,压缩空白,截到 120 字。
		* 信封由邮件监听端透传(发送方可塞任意 JSON),故 content 非字符串时按空处理,
		* 不让一份畸形邮件拖垮整页渲染。
		*/
		function snippetOf(record) {
			const raw = record.envelope.content;
			if (typeof raw !== "string") return "";
			const text = raw.replace(/\s+/g, " ").trim();
			if (text === "") return "";
			return text.length > 120 ? `${text.slice(0, 120)}…` : text;
		}
		/**
		* 解析搜索表达式:`from:` / `to:` / `subject:` / `event:` 前缀把词限定到
		* 一个字段,`level:2` 只留该级别,引号括起的短语整体算一个词,`-` 前缀
		* 排除。没写前缀的词照旧全字段匹配。
		*
		* 不支持括号与 OR:两个词之间永远是"且"。邮件搜索的意图是收窄,不是
		* 表达布尔代数;真需要"或"就分两次搜。
		* @param query - 原始输入。
		* @returns 结构化的词表(空表 = 无条件)。
		*/
		function parseQuery(query) {
			const terms = [];
			for (const match of query.matchAll(/(-?)(?:(from|to|subject|event|level):)?(?:"([^"]*)"|(\S+))/gu)) {
				const negate = match[1] === "-";
				const field = match[2];
				const text = (match[3] ?? match[4] ?? "").trim();
				if (text === "") continue;
				if (field === "level") {
					const level = Number(text);
					if (!Number.isFinite(level)) continue;
					terms.push({
						field: "level",
						value: level,
						negate
					});
					continue;
				}
				terms.push({
					field: field ?? "any",
					value: text.toLowerCase(),
					negate
				});
			}
			return terms;
		}
		/** 该词是否命中这一封邮件(不考虑取反)。 */
		function termHits(envelope, term) {
			if (term.field === "level") {
				const level = envelope.level;
				return typeof level === "number" && level === term.value;
			}
			const needle = String(term.value);
			const fieldValue = (name) => {
				const raw = envelope[name];
				return typeof raw === "string" ? raw.toLowerCase() : "";
			};
			if (term.field !== "any") return fieldValue(term.field).includes(needle);
			const attachments = attachmentsOf(envelope);
			return [
				envelope.subject,
				envelope.from,
				envelope.to,
				envelope.event,
				envelope.content
			].some((part) => typeof part === "string" && part.toLowerCase().includes(needle)) || attachments.some((file) => file.name.toLowerCase().includes(needle));
		}
		/**
		* 搜索匹配:所有词都要命中(且不违反任何取反词);空查询全匹配。
		* 大小写不敏感。
		*/
		function matchesQuery(record, query) {
			const terms = parseQuery(query);
			if (terms.length === 0) return true;
			return terms.every((term) => termHits(record.envelope, term) !== term.negate);
		}
		/**
		* 一封邮件在当前视图里的归属:回收站 / 已删除 / 正常。
		*
		* 归属来自宿主的两张墓碑表而不是记录本身(记录是只追加的)。一张邮件可能
		* 带多条记录,所以这里按"任一条记录"的 message_id 判定 —— 同 id 的副本
		* 要么全在,要么全走。
		* @param trash - 回收站 message_id 集合。
		* @param deleted - 彻底删除 message_id 集合。
		* @returns `trashed` / `deleted` / `live`。
		*/
		function placeOf(id, trash, deleted) {
			if (deleted.has(id)) return "deleted";
			if (trash.has(id)) return "trashed";
			return "live";
		}
		/** 附件数组:同样容忍畸形信封(非数组/项缺 name 或 data 时过滤掉)。 */
		function attachmentsOf(envelope) {
			const raw = envelope.attachments;
			if (!Array.isArray(raw)) return [];
			return raw.filter((item) => typeof item === "object" && item !== null && typeof item.name === "string" && typeof item.data === "string");
		}
		const imageTypesByExtension = new Map([
			["avif", "image/avif"], ["bmp", "image/bmp"], ["gif", "image/gif"],
			["jpeg", "image/jpeg"], ["jpg", "image/jpeg"], ["png", "image/png"],
			["svg", "image/svg+xml"], ["webp", "image/webp"], ["ico", "image/x-icon"]
		]);
		const previewImageTypes = new Set(imageTypesByExtension.values());
		function attachmentImageType(file) {
			const declared = typeof file.type === "string" ? file.type.trim().toLowerCase() : "";
			if (previewImageTypes.has(declared)) return declared;
			return imageTypesByExtension.get(file.name.match(/\.([^.]+)$/u)?.[1].toLowerCase());
		}
		/** 同日判定(本地时区)。 */
		function isSameDay(a, b) {
			return new Date(a).toDateString() === new Date(b).toDateString();
		}
		/** 日期分组键(本地时区,年-月-日)。 */
		function dayKeyOf(at) {
			const date = new Date(at);
			return `${String(date.getFullYear())}-${String(date.getMonth() + 1)}-${String(date.getDate())}`;
		}
		const pad2 = (value) => String(value).padStart(2, "0");
		/** 紧凑时间:当天只显时分,跨天补月日。 */
		function formatTime(at, now) {
			const date = new Date(at);
			const hm = `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
			if (isSameDay(at, now)) return hm;
			return `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${hm}`;
		}
		// src/client/options.ts
		/**
		* 邮箱行为选项的实时快照(Plugins 页 xr-mail 面板写入 → settings 镜像 →
		* 页面经 useMailOptions 重渲染)。与 xr-brand 的 options.ts 同一模式:
		* 模块级存储 + 监听者,避免把 configForms 服务塞进页面组件的 props。
		* @module options
		*/
		const DEFAULTS = {
			notify: "level1",
			quietHours: "",
			hideBelowLevel: "none",
			maxAttachmentBytes: 1048576
		};
		let optionsSource = DEFAULTS;
		const listeners = /* @__PURE__ */ new Set();
		/** Read the current mail behaviour options reactively. */
		function useMailOptions() {
			const [options, setOptions] = (0, react.useState)(optionsSource);
			(0, react.useEffect)(() => {
				const listener = () => {
					setOptions(optionsSource);
				};
				listeners.add(listener);
				return () => {
					listeners.delete(listener);
				};
			}, []);
			return options;
		}
		/** Subscribe the options store to the row's settings mirror. */
		function installMailOptionsMirror(ctx) {
			const form = ctx.configForms.get("xr-mail");
			const apply = (value) => {
				optionsSource = {
					notify: value?.notify === "off" || value?.notify === "all" ? value.notify : "level1",
					quietHours: typeof value?.quietHours === "string" ? value.quietHours.trim() : "",
					hideBelowLevel: value?.hideBelowLevel === "level1" || value?.hideBelowLevel === "wake" ? value.hideBelowLevel : "none",
					maxAttachmentBytes: typeof value?.maxAttachmentBytes === "number" && value.maxAttachmentBytes > 0 ? value.maxAttachmentBytes : DEFAULTS.maxAttachmentBytes
				};
				for (const listener of listeners) listener();
			};
			apply(form.getSnapshot().value);
			return form.subscribe(() => {
				apply(form.getSnapshot().value);
			});
		}
		/**
		* 免打扰窗口判定。`HH:MM-HH:MM`;跨零点(22:00-07:00)按环处理。
		* 解析不了就当没配 —— 静默通知是"少打扰",不该因为格式打错变成"全打扰"或"全静默"。
		*/
		function inQuietHours(window, now = /* @__PURE__ */ new Date()) {
			const match = /^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$/u.exec(window.trim());
			if (match === null) return false;
			const start = Number(match[1]) * 60 + Number(match[2]);
			const end = Number(match[3]) * 60 + Number(match[4]);
			if (!Number.isFinite(start) || !Number.isFinite(end) || start === end) return false;
			const minute = now.getHours() * 60 + now.getMinutes();
			return start < end ? minute >= start && minute < end : minute >= start || minute < end;
		}
		/** 该级别的邮件是否该弹桌面通知(级别 1 最急)。 */
		function shouldNotify(notify, level) {
			if (notify === "off") return false;
			if (notify === "all") return true;
			return typeof level !== "number" || level <= 1;
		}
		// src/client/MailPage.tsx
		/**
		* XR 邮箱页面:三栏 webmail —— 文件夹栏(收件箱/发件箱/错误)+ 消息列表 +
		* 阅读栏;撰写为右侧滑出层。数据经认证 `/api/xrMail/*` 通道拉取,页面可见
		* 时 5s 轮询刷新;容器自适应(宽=三栏,中=阅读滑层,窄=图标栏)。
		* 纯视图函数(标题回退/摘要/搜索/日期分组)在 mail-view.ts。
		* 视觉层见 mail.css.ts(scoped [data-xr-mail] 注入)。
		*/
		/** This panel's identity, shared by the sidebar entry and the main occupant. */
		const MAIL_PANEL_ID = "xrMail";
		/**
		* 错误事件判定:协议里没有固定的错误事件名(已知为 task_result / task_step /
		* progress,发送方可自定 event),故按后缀 'error' 大小写不敏感匹配,
		* 覆盖 error / agent.error / task.error 等派生命名。
		*/
		function isErrorEvent(event) {
			return event.toLowerCase().endsWith("error");
		}
		/** Call one authenticated xrMail endpoint. */
		async function call(endpoint, args = {}) {
			const url = new URL(`api/xrMail/${endpoint}`, document.baseURI);
			const response = await fetch(url, {
				method: "POST",
				headers: { "content-type": "application/json" },
				body: JSON.stringify({
					type: "client-request",
					rpcId: `ui-${Math.random().toString(36).slice(2)}`,
					method: `xrMail/${endpoint}`,
					payload: { args }
				})
			});
			if (!response.ok) throw new Error(`HTTP ${String(response.status)}`);
			return (await response.json()).result;
		}
		const RAIL_MIN = 150;
		const RAIL_MAX = 360;
		const RAIL_DEFAULT = 208;
		const SPLITTER_WIDTH = 5;
		const LIST_MIN = 240;
		const READER_MIN = 320;
		const READER_DEFAULT = 480;
		/**
		* 三栏的 grid-template-columns。分隔条占 5px 固定列,夹在栏与栏之间:
		* [文件夹][条][列表][条][阅读]。中等/窄容器下这两条由 CSS 藏起,
		* 且列数切回两列;内联样式优先级高于样式表,故宽度只在宽屏布局下由这里决定。
		*/
		function shellColumns(rail, reader) {
			const splitter = `${SPLITTER_WIDTH}px`;
			return `${rail}px ${splitter} minmax(${LIST_MIN}px, 1fr) ${splitter} ${reader}px`;
		}
		/**
		* 可拖动分隔条。鼠标拖动按像素增量调整;键盘左右键各步进 16px,
		* Home/End 跳到极值。role="separator" + aria-valuenow 让读屏器能读出当前宽度。
		*/
		function Splitter({ axis, value, onChange, label, min, max, t }) {
			const startDrag = (event) => {
				event.preventDefault();
				const handle = event.currentTarget;
				handle.setPointerCapture(event.pointerId);
				const originX = event.clientX;
				const originWidth = value;
				handle.dataset.dragging = "true";
				const sign = axis === "rail" ? 1 : -1;
				const move = (moveEvent) => {
					onChange(clampWidth(originWidth + sign * (moveEvent.clientX - originX), min, max));
				};
				const end = () => {
					handle.dataset.dragging = "false";
					handle.removeEventListener("pointermove", move);
					handle.removeEventListener("pointerup", end);
					handle.removeEventListener("pointercancel", end);
					if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
				};
				handle.addEventListener("pointermove", move);
				handle.addEventListener("pointerup", end);
				handle.addEventListener("pointercancel", end);
			};
			const onKey = (event) => {
				const step = event.shiftKey ? 48 : 16;
				if (event.key === (axis === "rail" ? "ArrowRight" : "ArrowLeft")) {
					event.preventDefault();
					onChange(clampWidth(value + step, min, max));
				} else if (event.key === (axis === "rail" ? "ArrowLeft" : "ArrowRight")) {
					event.preventDefault();
					onChange(clampWidth(value - step, min, max));
				} else if (event.key === "Home") {
					event.preventDefault();
					onChange(min);
				} else if (event.key === "End") {
					event.preventDefault();
					onChange(max);
				}
			};
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
				className: "xrm-split",
				"data-axis": axis,
				role: "separator",
				"aria-orientation": "vertical",
				"aria-label": label,
				"aria-valuenow": value,
				"aria-valuemin": min,
				"aria-valuemax": max,
				"aria-valuetext": `${String(value)}px`,
				tabIndex: 0,
				title: `${label} — ${t("resizeHint")}`,
				onPointerDown: startDrag,
				onKeyDown: onKey,
				onDoubleClick: () => {
					onChange(axis === "rail" ? RAIL_DEFAULT : READER_DEFAULT);
				}
			});
		}
		/** 把宽度夹回允许区间。 */
		function clampWidth(next, min, max) {
			return Math.min(max, Math.max(min, Math.round(next)));
		}
		/** 列表行在 DOM 里的稳定 id(键盘移动时用来同步焦点)。 */
		function rowId(record) {
			return `xrm-row-${record.envelope.message_id}`;
		}
		/** Render the XR mail page (sidebar panel occupant). */
		function MailPage({ t }) {
			const settings = useMailOptions();
			const [folder, setFolder] = (0, react.useState)("inbox");
			const [selectedId, setSelectedId] = (0, react.useState)(null);
			const [query, setQuery] = (0, react.useState)("");
			const searchRef = (0, react.useRef)(null);
			/**
			* 已读集合:首轮从宿主取(随邮箱落盘),之后本地先行、后台补写。
			* 落盘而不是会话内临时态 —— 重启 WebUI 后满屏未读是纯噪音。
			*/
			const [read, setRead] = (0, react.useState)(() => /* @__PURE__ */ new Set());
			const readSeeded = (0, react.useRef)(false);
			/** 回收站/彻底删除集合:与已读态一样,首轮以宿主为准,之后跟随每轮刷新。 */
			const [trash, setTrash] = (0, react.useState)(() => /* @__PURE__ */ new Set());
			const [deleted, setDeleted] = (0, react.useState)(() => /* @__PURE__ */ new Set());
			/** 删除动作的进行态与结果横幅(操作失败不能静默)。 */
			const [busy, setBusy] = (0, react.useState)(false);
			const [notice, setNotice] = (0, react.useState)(null);
			const noticeTimer = (0, react.useRef)(void 0);
			const [composeOpen, setComposeOpen] = (0, react.useState)(false);
			/** 三栏宽度(像素):文件夹栏与阅读栏可拖动调节;列表栏吃掉剩余空间。 */
			const [railWidth, setRailWidth] = (0, react.useState)(RAIL_DEFAULT);
			const [readerWidth, setReaderWidth] = (0, react.useState)(READER_DEFAULT);
			const shellRef = (0, react.useRef)(null);
			const [shellWidth, setShellWidth] = (0, react.useState)(0);
			const readerMax = shellWidth > 0
				? Math.max(READER_MIN, shellWidth - railWidth - 2 * SPLITTER_WIDTH - LIST_MIN)
				: READER_DEFAULT;
			const displayedReaderWidth = clampWidth(readerWidth, READER_MIN, readerMax);
			(0, react.useLayoutEffect)(() => {
				const shell = shellRef.current;
				if (!shell) return;
				const measure = () => setShellWidth(shell.clientWidth);
				measure();
				const observer = new ResizeObserver(measure);
				observer.observe(shell);
				return () => observer.disconnect();
			}, []);
			const [records, setRecords] = (0, react.useState)({ ok: false });
			const [status, setStatus] = (0, react.useState)({ ok: false });
			const [loaded, setLoaded] = (0, react.useState)(false);
			const [refreshing, setRefreshing] = (0, react.useState)(false);
			/** 最新一轮刷新的序号:只有它的响应能落地(防乱序响应回退列表)。 */
			const seq = (0, react.useRef)(0);
			/** 是否已有过一轮成功状态(供 refresh 读,不触发重建)。 */
			const loadedRef = (0, react.useRef)(false);
			const refresh = (0, react.useCallback)(() => {
				const token = ++seq.current;
				setRefreshing(true);
				call("records").then((payload) => {
					if (token !== seq.current) return;
					setRecords(payload);
					if (!readSeeded.current && payload.readIds !== void 0) {
						readSeeded.current = true;
						setRead(new Set(payload.readIds));
					}
					setTrash(new Set(payload.trash ?? []));
					setDeleted(new Set(payload.deleted ?? []));
					setLoaded(true);
					loadedRef.current = true;
				}).catch(() => {
					if (token === seq.current) setLoaded(true);
				}).finally(() => {
					if (token === seq.current) setRefreshing(false);
				});
				call("status").then((payload) => {
					if (token === seq.current) setStatus(payload);
				}).catch(() => {
					if (token === seq.current && !loadedRef.current) setStatus({ ok: false });
				});
			}, []);
			(0, react.useEffect)(() => {
				refresh();
				const timer = setInterval(refresh, 5e3);
				return () => {
					clearInterval(timer);
				};
			}, [refresh]);
			const inbox = (0, react.useMemo)(() => records.inbox ?? [], [records]);
			const sent = (0, react.useMemo)(() => records.sent ?? [], [records]);
			const trashed = (0, react.useMemo)(() => [...inbox, ...sent].filter((record) => placeOf(record.envelope.message_id, trash, deleted) === "trashed"), [
				inbox,
				sent,
				trash,
				deleted
			]);
			const trashedSet = (0, react.useMemo)(() => new Set(trashed.map((record) => record.envelope.message_id)), [trashed]);
			const errors = (0, react.useMemo)(() => inbox.filter((record) => !trashedSet.has(record.envelope.message_id) && isErrorEvent(record.envelope.event)), [inbox, trashedSet]);
			const unreadCount = (0, react.useMemo)(() => inbox.filter((record) => !read.has(record.envelope.message_id) && !trashedSet.has(record.envelope.message_id)).length, [
				inbox,
				read,
				trashedSet
			]);
			const counts = {
				inbox: inbox.filter((record) => !trashedSet.has(record.envelope.message_id)).length,
				sent: sent.filter((record) => !trashedSet.has(record.envelope.message_id)).length,
				errors: errors.length,
				trash: trashed.length
			};
			const levelSetting = settings.hideBelowLevel;
			const visibleInbox = (0, react.useMemo)(() => inbox.filter((record) => !isHiddenByLevel(record.envelope.level, levelSetting) && !trashedSet.has(record.envelope.message_id)), [
				inbox,
				levelSetting,
				trashedSet
			]);
			const visibleSent = (0, react.useMemo)(() => sent.filter((record) => !trashedSet.has(record.envelope.message_id)), [sent, trashedSet]);
			const baseList = folder === "sent" ? visibleSent : folder === "errors" ? errors : folder === "trash" ? trashed : visibleInbox;
			const folderLabel = t(folder === "sent" ? "sent" : folder === "errors" ? "errors" : folder === "trash" ? "trash" : "inbox");
			const list = (0, react.useMemo)(() => baseList.filter((record) => matchesQuery(record, query)), [baseList, query]);
			const searchTerms = (0, react.useMemo)(() => parseQuery(query), [query]);
			const titleFor = (field) => {
				if (field === "any" || field === "level") return t("search");
				if (field === "from") return t("fromLabel");
				if (field === "subject") return t("subject");
				if (field === "to") return t("toLabel");
				return t("eventLabel");
			};
			const selected = selectedId === null ? null : list.find((record) => record.envelope.message_id === selectedId) ?? null;
			/** 操作结果横幅:2.8s 后自行消失,新结果覆盖旧计时器。 */
			const flash = (kind, text) => {
				setNotice({
					kind,
					text
				});
				if (noticeTimer.current !== void 0) clearTimeout(noticeTimer.current);
				noticeTimer.current = setTimeout(() => {
					setNotice(null);
				}, 2800);
			};
			(0, react.useEffect)(() => () => {
				if (noticeTimer.current !== void 0) clearTimeout(noticeTimer.current);
			}, []);
			/**
			* 删除/恢复/彻底删除。先乐观落地(本地集合先行,列表立刻反应),再以后端
			* 返回的两张表覆盖 —— 后端是主权,乐观态只负责手感。失败则整轮以宿主的
			* 下一份 records 为准,并弹横幅,不装作成功。
			*
			* 动作语义按当前文件夹解释:回收站里"删除" = 彻底删除;别处 = 移到回收站。
			* 收件箱里误删后原地还有"恢复"——不需要翻到回收站。
			*/
			const mutate = (ids, mode) => {
				const unique = [...new Set(ids.filter((id) => id !== ""))];
				if (unique.length === 0) {
					flash("error", t("selectFirst"));
					return;
				}
				const target = folder === "trash" && mode === "trash" ? "forever" : mode;
				setBusy(true);
				const optimisticTrash = new Set(trash);
				const optimisticDeleted = new Set(deleted);
				for (const id of unique) if (target === "forever") {
					optimisticDeleted.add(id);
					optimisticTrash.delete(id);
				} else if (target === "restore") {
					if (!optimisticDeleted.has(id)) optimisticTrash.delete(id);
				} else optimisticTrash.add(id);
				setTrash(optimisticTrash);
				setDeleted(optimisticDeleted);
				if (selectedId !== null && unique.includes(selectedId)) setSelectedId(null);
				call("delete", {
					folder: folder === "sent" ? "sent" : "inbox",
					ids: unique,
					mode: target
				}).then((response) => {
					if (!response.ok) {
						flash("error", t("restoreFailed"));
						refresh();
						return;
					}
					setTrash(new Set(response.trash ?? []));
					setDeleted(new Set(response.deleted ?? []));
					flash("ok", target === "restore" ? t("restored") : target === "forever" ? t("deleteForever") : t("movedToTrash"));
					refresh();
				}).catch(() => {
					flash("error", t("restoreFailed"));
					refresh();
				}).finally(() => {
					setBusy(false);
				});
			};
			/** 清空回收站:不可撤销,先确认。 */
			const emptyTrash = () => {
				const total = trashed.length;
				if (total === 0) return;
				if (!window.confirm(t("emptyTrashConfirm").replace("{n}", String(total)))) return;
				setBusy(true);
				setSelectedId(null);
				call("emptyTrash").then((response) => {
					setTrash(new Set(response.trash ?? []));
					setDeleted(new Set(response.deleted ?? []));
					flash("ok", t("deleteForever"));
					refresh();
				}).catch(() => {
					flash("error", t("restoreFailed"));
					refresh();
				}).finally(() => {
					setBusy(false);
				});
			};
			/** 选中一封邮件:展示到阅读栏,并标记已读(本地先行,后台落盘)。 */
			const select = (id) => {
				setSelectedId(id);
				setRead((previous) => {
					if (previous.has(id)) return previous;
					call("markRead", {
						id,
						read: true
					}).catch(() => {});
					return new Set(previous).add(id);
				});
			};
			/**
			* 桌面通知:只对"这一轮轮询新出现的"邮件弹,首轮只记基线(否则一开页面
			* 就把一整箱历史全弹出来)。级别门槛与免打扰在 options.ts 里判;
			* 点击通知跳回本页并选中那封。
			*/
			const seenIds = (0, react.useRef)(void 0);
			(0, react.useEffect)(() => {
				const ids = new Set(inbox.map((record) => record.envelope.message_id));
				const previous = seenIds.current;
				seenIds.current = ids;
				if (previous === void 0) return;
				if (settings.notify === "off" || inQuietHours(settings.quietHours)) return;
				if (typeof Notification === "undefined") return;
				if (Notification.permission === "denied") return;
				for (const record of inbox) {
					if (previous.has(record.envelope.message_id)) continue;
					const level = record.envelope.level;
					if (!shouldNotify(settings.notify, level)) continue;
					const title = rowTitle(record.envelope);
					const body = snippetOf(record);
					const show = () => {
						const notice = new Notification(title, {
							body,
							tag: record.envelope.message_id
						});
						notice.onclick = () => {
							window.focus();
							setFolder("inbox");
							select(record.envelope.message_id);
							notice.close();
						};
					};
					if (Notification.permission === "granted") show();
					else Notification.requestPermission().then((permission) => {
						if (permission === "granted") show();
					});
				}
			}, [
				inbox,
				settings.notify,
				settings.quietHours
			]);
			/**
			* Esc:先关撰写层,再收起(窄容器下的)阅读滑层。
			* Delete/Backspace:删除当前选中的那封(回收站里 = 彻底删除)。
			* 绑在 document 上而非根节点:关闭撰写层等操作会把焦点交还给 body,
			* React 的根容器委托收不到 body 上的 keydown。
			* 文本框/输入框里的 Delete 是编辑动作,这里先让路。
			*/
			(0, react.useEffect)(() => {
				const onKey = (event) => {
					const active = document.activeElement;
					const inField = active instanceof HTMLElement && (active.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/u.test(active.tagName));
					if (event.key === "/" && !composeOpen && !inField) {
						event.preventDefault();
						searchRef.current?.focus();
						searchRef.current?.select();
						return;
					}
					if (event.key === "Escape") {
						if (composeOpen) {
							setComposeOpen(false);
							return;
						}
						if (active === searchRef.current) {
							if (query !== "") {
								setQuery("");
								return;
							}
							searchRef.current?.blur();
							return;
						}
						if (selectedId !== null) setSelectedId(null);
						return;
					}
					if (event.key !== "Delete" && event.key !== "Backspace" || composeOpen) return;
					if (selectedId === null) return;
					if (inField) return;
					event.preventDefault();
					mutate([selectedId], "trash");
				};
				document.addEventListener("keydown", onKey);
				return () => {
					document.removeEventListener("keydown", onKey);
				};
			}, [
				composeOpen,
				selectedId,
				folder,
				trash,
				deleted,
				query
			]);
			/**
			* ↑/↓/j/k:在当前列表里移动选择。焦点同步跟到被高亮的行上——
			* 否则 Enter 会激活焦点仍停留的旧行(选择与焦点脱节)。
			*/
			const onListKey = (event) => {
				if (list.length === 0) return;
				const currentIndex = selected === null ? -1 : list.findIndex((record) => record.envelope.message_id === selected.envelope.message_id);
				let next;
				if (event.key === "ArrowDown" || event.key === "j") next = Math.min(currentIndex + 1, list.length - 1);
				else if (event.key === "ArrowUp" || event.key === "k") next = Math.max(currentIndex - 1, 0);
				else return;
				event.preventDefault();
				const target = next >= 0 ? list[next] : void 0;
				if (target === void 0) return;
				select(target.envelope.message_id);
				const row = document.getElementById(rowId(target));
				if (row !== null) {
					row.focus({ preventScroll: true });
					row.scrollIntoView({ block: "nearest" });
				}
			};
			/** 日期组标签:今天/昨天/本地化日期。 */
			const dayLabel = (at) => {
				const now = Date.now();
				if (isSameDay(at, now)) return t("day.today");
				const yesterday = new Date(now);
				yesterday.setDate(yesterday.getDate() - 1);
				if (isSameDay(at, yesterday.getTime())) return t("day.yesterday");
				return new Date(at).toLocaleDateString();
			};
			/** 列表条目流:日期组头与邮件行交替(组键变化处插组头)。 */
			const entries = [];
			let lastDay = "";
			list.forEach((record, index) => {
				const day = dayKeyOf(record.at);
				if (day !== lastDay) {
					entries.push({
						kind: "day",
						key: `day:${day}`,
						label: dayLabel(record.at)
					});
					lastDay = day;
				}
				entries.push({
					kind: "mail",
					key: `${record.envelope.message_id}:${String(index)}`,
					record,
					index
				});
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
				"data-xr-mail": "",
				style: {
					height: "100%",
					minHeight: 0
				},
				children: /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
					className: "xrm-frame",
					children: [
						/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("header", {
							className: "xrm-toolbar",
							children: [
								/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
									className: "xrm-brand",
									children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)(EnvelopeGlyph, {}), t("panel")]
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("label", {
									className: "xrm-search",
									children: [
										/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
											width: "14",
											height: "14",
											viewBox: "0 0 24 24",
											fill: "none",
											stroke: "currentColor",
											strokeWidth: "2",
											strokeLinecap: "round",
											"aria-hidden": true,
											children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("circle", {
												cx: "11",
												cy: "11",
												r: "7"
											}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "m20 20-3.5-3.5" })]
										}),
										/* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
											ref: searchRef,
											value: query,
											placeholder: t("search"),
											"aria-label": t("search"),
											onChange: (event) => {
												setQuery(event.target.value);
											}
										}),
										query !== "" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
											type: "button",
											className: "xrm-searchclear",
											title: t("clear"),
											"aria-label": t("clear"),
											onClick: () => {
												searchRef.current?.focus();
												setQuery("");
											},
											children: "×"
										}) : null
									]
								}),
								query.trim() !== "" && searchTerms.length > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrm-terms",
									"aria-label": t("searchTerms"),
									children: searchTerms.map((term, index) => /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
										className: "xrm-term",
										"data-negate": term.negate ? "true" : void 0,
										"data-field": term.field,
										children: [
											term.field === "any" ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("b", { children: titleFor(term.field) }),
											term.negate ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("i", { children: "−" }) : null,
											/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
												className: "xrm-term-text",
												children: String(term.value)
											})
										]
									}, `${term.field}:${String(term.value)}:${String(index)}`))
								}) : null,
								/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
									className: "xrm-status",
									"data-ok": status.listening === void 0 ? "unknown" : status.listening === true ? "true" : "false",
									children: [
										/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrm-dot" }),
										status.listening === void 0 ? loaded ? t("notListening") : "…" : status.listening === true ? t("listening") : t("notListening"),
										status.url !== void 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("code", {
											className: "xrm-url",
											title: `${t("address")}\n${status.url}`,
											children: status.url
										}) : null
									]
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrm-spring" }),
								/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
									type: "button",
									className: "xrm-btn",
									"data-busy": refreshing,
									onClick: refresh,
									"aria-label": t("refresh"),
									children: [
										/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
											className: "xrm-spin",
											style: { display: refreshing ? void 0 : "none" }
										}),
										"↻ ",
										t("refresh")
									]
								})
							]
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
							className: "xrm-shell",
							ref: shellRef,
							style: { gridTemplateColumns: shellColumns(railWidth, displayedReaderWidth) },
							children: [
								/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("nav", {
									className: "xrm-rail",
									"aria-label": t("folders"),
									children: [
										/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
											type: "button",
											className: "xrm-newmail",
											onClick: () => {
												setComposeOpen(true);
											},
											children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)(PencilGlyph, {}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
												className: "xrm-newmail-label",
												children: t("compose")
											})]
										}),
										folder === "trash" && trashed.length > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
											type: "button",
											className: "xrm-emptyt",
											disabled: busy,
											onClick: emptyTrash,
											children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)(TrashGlyph, {}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
												className: "xrm-newmail-label",
												children: t("emptyTrash")
											})]
										}) : null,
										/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
											className: "xrm-rail-head",
											children: t("folders")
										}),
										/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
											type: "button",
											className: "xrm-folder",
											"data-active": folder === "inbox",
											"aria-current": folder === "inbox" ? "true" : void 0,
											title: `${t("inbox")} (${String(counts.inbox)})`,
											"aria-label": `${t("inbox")} (${String(counts.inbox)})`,
											onClick: () => {
												setFolder("inbox");
												setSelectedId(null);
											},
											children: [
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)(TrayGlyph, {}),
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-folder-label",
													children: t("inbox")
												}),
												unreadCount > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-badge",
													"data-unread": "true",
													"aria-hidden": true,
													children: String(unreadCount)
												}) : null
											]
										}),
										/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
											type: "button",
											className: "xrm-folder",
											"data-active": folder === "sent",
											"aria-current": folder === "sent" ? "true" : void 0,
											title: `${t("sent")} (${String(counts.sent)})`,
											"aria-label": `${t("sent")} (${String(counts.sent)})`,
											onClick: () => {
												setFolder("sent");
												setSelectedId(null);
											},
											children: [
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)(PlaneGlyph, {}),
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-folder-label",
													children: t("sent")
												}),
												counts.sent > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-badge",
													"aria-hidden": true,
													children: String(counts.sent)
												}) : null
											]
										}),
										/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
											type: "button",
											className: "xrm-folder",
											"data-active": folder === "errors",
											"aria-current": folder === "errors" ? "true" : void 0,
											title: `${t("errors")} (${String(counts.errors)})`,
											"aria-label": `${t("errors")} (${String(counts.errors)})`,
											onClick: () => {
												setFolder("errors");
												setSelectedId(null);
											},
											children: [
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)(WarnGlyph, {}),
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-folder-label",
													children: t("errors")
												}),
												counts.errors > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-badge",
													"data-kind": "error",
													"aria-hidden": true,
													children: String(counts.errors)
												}) : null
											]
										}),
										/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
											type: "button",
											className: "xrm-folder",
											"data-active": folder === "trash",
											"aria-current": folder === "trash" ? "true" : void 0,
											title: `${t("trash")} (${String(counts.trash)})`,
											"aria-label": `${t("trash")} (${String(counts.trash)})`,
											onClick: () => {
												setFolder("trash");
												setSelectedId(null);
											},
											children: [
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)(TrashGlyph, {}),
												/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-folder-label",
													children: t("trash")
												}),
												counts.trash > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-badge",
													"aria-hidden": true,
													children: String(counts.trash)
												}) : null
											]
										})
									]
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Splitter, {
									axis: "rail",
									value: railWidth,
									onChange: setRailWidth,
									label: t("resizeRail"),
									min: RAIL_MIN,
									max: RAIL_MAX,
									t
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
									className: "xrm-list",
									role: "listbox",
									tabIndex: 0,
									onKeyDown: onListKey,
									"aria-label": `${folderLabel}: ${t("messages")}`,
									"aria-live": "off",
									"data-folder": folder,
									children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
										className: "xrm-listbar",
										role: "presentation",
										children: [
											/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
												className: "xrm-listbar-title",
												children: [folderLabel, /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
													className: "xrm-listbar-count",
													children: String(list.length)
												})]
											}),
											query.trim() !== "" && list.length !== baseList.length ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
												className: "xrm-listbar-filter",
												title: t("search"),
												children: `${String(list.length)} / ${String(baseList.length)}`
											}) : null,
											folder === "trash" ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)(react_jsx_runtime.Fragment, { children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
												type: "button",
												className: "xrm-act",
												disabled: busy || selectedId === null,
												title: t("restore"),
												onClick: () => {
													if (selectedId !== null) mutate([selectedId], "restore");
												},
												children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)(RestoreGlyph, {}), t("restore")]
											}), /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
												type: "button",
												className: "xrm-act",
												"data-danger": "true",
												disabled: busy || selectedId === null,
												title: t("deleteForever"),
												onClick: () => {
													if (selectedId !== null) mutate([selectedId], "forever");
												},
												children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)(TrashGlyph, {}), t("deleteForever")]
											})] }) : /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
												type: "button",
												className: "xrm-act",
												"data-danger": "true",
												disabled: busy || selectedId === null,
												title: `${t("delete")} — ${t("undoHint")}`,
												onClick: () => {
													if (selectedId !== null) mutate([selectedId], "trash");
												},
												children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)(TrashGlyph, {}), t("delete")]
											})
										]
									}), !loaded ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)(SkeletonList, {}) : list.length === 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)(EmptyState, {
										label: query.trim() !== "" ? t("noMatch") : folder === "trash" ? t("trashEmpty") : t("empty"),
										hint: query.trim() !== "" ? t("searchHint") : void 0,
										action: query.trim() !== "" ? {
											label: t("clear"),
											run: () => {
												setQuery("");
											}
										} : void 0
									}) : entries.map((entry) => entry.kind === "day" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
										role: "presentation",
										className: "xrm-day",
										children: entry.label
									}, entry.key) : /* @__PURE__ */ (0, react_jsx_runtime.jsx)(MailRow, {
										record: entry.record,
										now: Date.now(),
										selected: selectedId === entry.record.envelope.message_id,
										unread: !read.has(entry.record.envelope.message_id),
										onSelect: () => {
											select(entry.record.envelope.message_id);
										},
										onDelete: busy ? void 0 : () => {
											mutate([entry.record.envelope.message_id], "trash");
										},
										terms: searchTerms,
										t
									}, entry.key))]
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
									className: "xrm-veil",
									"data-open": selected !== null,
									onClick: () => {
										setSelectedId(null);
									},
									"aria-hidden": true
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)(Splitter, {
									axis: "reader",
									value: displayedReaderWidth,
									onChange: setReaderWidth,
									label: t("resizeReader"),
									min: READER_MIN,
									max: readerMax,
									t
								}),
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("aside", {
									className: "xrm-reader",
									"data-open": selected !== null,
									"aria-label": t("message"),
									children: selected === null ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)(EmptyState, { label: t("selectMessage") }) : /* @__PURE__ */ (0, react_jsx_runtime.jsx)(ReaderBody, {
										record: selected,
										terms: searchTerms,
										t,
										onClose: () => {
											setSelectedId(null);
										}
									}, selectedId)
								})
							]
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
							className: "xrm-banner",
							"data-kind": notice?.kind,
							role: "status",
							"aria-live": "polite",
							children: notice === null ? "" : notice.text
						}),
						composeOpen ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)(Compose, {
							t,
							onSent: refresh,
							onClose: () => {
								setComposeOpen(false);
							}
						}) : null
					]
				})
			});
		}
		/**
		* 把命中的搜索词包成 `<mark>`。大小写不敏感、支持多词重叠取最长非重叠匹配
		* (区间合并式)。空 needle 表直接返回原文,不制造包裹节点。
		*/
		function highlight(text, needles) {
			if (needles.length === 0 || text === "") return text;
			const lower = text.toLowerCase();
			const spans = [];
			for (const needle of needles) {
				const step = needle.length;
				let from = lower.indexOf(needle);
				while (from !== -1 && step > 0) {
					spans.push({
						start: from,
						end: from + step
					});
					from = lower.indexOf(needle, from + step);
				}
			}
			if (spans.length === 0) return text;
			spans.sort((a, b) => a.start - b.start || b.end - a.end);
			const parts = [];
			let cursor = 0;
			for (const span of spans) {
				if (span.end <= cursor) continue;
				const start = Math.max(span.start, cursor);
				if (start > cursor) parts.push(text.slice(cursor, start));
				parts.push(/* @__PURE__ */ (0, react_jsx_runtime.jsx)("mark", {
					className: "xrm-hit",
					children: text.slice(start, span.end)
				}, `${String(start)}:${String(span.end)}`));
				cursor = span.end;
			}
			if (cursor < text.length) parts.push(text.slice(cursor));
			return parts;
		}
		/**
		* 列表邮件行:发件人 / 主题+摘要 / 时间,未读加粗+圆点。
		*
		* 行是按钮,删除按钮不能嵌在按钮里(HTML 不允许),所以行外再包一层
		* `position: relative` 的容器,悬停/聚焦时把删除按钮浮在行尾。行本身仍然
		* 占满宽度、可点、可 Tab 到;删除按钮单独一个 tab 停靠点。
		*/
		function MailRow({ record, now, selected, unread, onSelect, onDelete, terms, t }) {
			const e = record.envelope;
			const attachments = attachmentsOf(e);
			const needles = (terms ?? []).filter((term) => !term.negate && typeof term.value === "string").map((term) => String(term.value)).filter((value) => value !== "");
			const title = rowTitle(e);
			const from = String(e.from ?? "?");
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				className: "xrm-rowwrap",
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
					type: "button",
					role: "option",
					id: rowId(record),
					className: "xrm-row",
					"data-unread": unread,
					"aria-selected": selected,
					onClick: onSelect,
					children: [
						/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
							className: "xrm-unread-col",
							children: [unread ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrm-dot" }) : null, unread ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
								className: "xrm-sr",
								children: t("unread")
							}) : null]
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
							className: "xrm-from",
							children: /* @__PURE__ */ (0, react_jsx_runtime.jsx)("code", { children: highlight(from, needles) })
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
							className: "xrm-mid",
							children: [
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrm-subject",
									children: highlight(title, needles)
								}),
								isErrorEvent(e.event) ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrm-chip",
									"data-kind": "error",
									children: e.event
								}) : null,
								attachments.length > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
									className: "xrm-attach-mark",
									title: t("attachments"),
									children: ["📎 ", String(attachments.length)]
								}) : null,
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrm-snippet",
									children: highlight(snippetOf(record), needles)
								})
							]
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsx)("time", {
							className: "xrm-time",
							children: formatTime(record.at, now)
						})
					]
				}), onDelete === void 0 ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
					type: "button",
					className: "xrm-rowdel",
					title: t("delete"),
					"aria-label": `${t("delete")}: ${rowTitle(e)}`,
					onClick: (event) => {
						event.stopPropagation();
						onDelete();
					},
					children: /* @__PURE__ */ (0, react_jsx_runtime.jsx)(TrashGlyph, {})
				})]
			});
		}
		function ReaderAttachment({ file }) {
			const imageType = attachmentImageType(file);
			const download = (0, react_jsx_runtime.jsxs)("a", {
				className: "xrm-attach",
				href: `data:application/octet-stream;base64,${file.data}`,
				download: file.name,
				children: [
					(0, react_jsx_runtime.jsx)("span", { "aria-hidden": true, children: "📎" }),
					(0, react_jsx_runtime.jsx)("span", { children: file.name })
				]
			});
			if (!imageType) return download;
			return (0, react_jsx_runtime.jsxs)("figure", {
				className: "xrm-image-attachment",
				children: [
					(0, react_jsx_runtime.jsx)("img", {
						className: "xrm-attachment-image",
						src: `data:${imageType};base64,${file.data}`,
						alt: file.name,
						loading: "lazy",
						decoding: "async",
						onError: (event) => { event.currentTarget.hidden = true; }
					}),
					(0, react_jsx_runtime.jsx)("figcaption", { children: download })
				]
			});
		}
		/** 阅读栏正文:主题 / 元信息 / 内容 / 附件 / 投递 / 原始 JSON。 */
		function ReaderBody({ record, terms, t, onClose }) {
			const e = record.envelope;
			const attachments = attachmentsOf(e);
			const needles = (terms ?? []).filter((term) => !term.negate && typeof term.value === "string").map((term) => String(term.value)).filter((value) => value !== "");
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)(react_jsx_runtime.Fragment, { children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				className: "xrm-reader-head",
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
						type: "button",
						className: "xrm-close",
						title: t("close"),
						"aria-label": t("close"),
						onClick: onClose,
						children: "×"
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("h2", {
						className: "xrm-reader-subject",
						children: highlight(rowTitle(e), needles)
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
						className: "xrm-reader-meta",
						children: [
							/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
								className: "xrm-chip",
								"data-kind": isErrorEvent(e.event) ? "error" : void 0,
								title: String(e.event),
								children: String(e.event)
							}),
							e.level !== void 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
								className: "xrm-chip",
								children: [
									t("level"),
									" ",
									String(e.level)
								]
							}) : null,
							attachments.length > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
								className: "xrm-chip",
								children: [
									"📎 ",
									String(attachments.length),
									" ",
									t("attachmentsCount")
								]
							}) : null,
							/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
								className: "xrm-route",
								children: [
									/* @__PURE__ */ (0, react_jsx_runtime.jsx)("code", { children: String(e.from ?? "?") }),
									/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
										"aria-hidden": true,
										children: "→"
									}),
									/* @__PURE__ */ (0, react_jsx_runtime.jsx)("code", { children: String(e.to ?? "?") })
								]
							}),
							/* @__PURE__ */ (0, react_jsx_runtime.jsx)("time", { children: new Date(record.at).toLocaleString() })
						]
					})
				]
			}), /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				className: "xrm-reader-body",
				children: [
					typeof e.content === "string" && e.content !== "" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", {
						className: "xrm-content",
						children: highlight(e.content, needles)
					}) : attachments.length === 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", {
						className: "xrm-content xrm-content-empty",
						children: t("empty")
					}) : null,
					attachments.length > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
						className: "xrm-attachlist",
						children: attachments.map((file, index) => (0, react_jsx_runtime.jsx)(ReaderAttachment, {
							file
						}, `${file.name}:${String(index)}`))
					}) : null,
					record.delivery !== void 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("ul", {
						className: "xrm-delivery",
						children: record.delivery.map((item, index) => /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("li", {
							"data-ok": item.ok,
							children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
								"aria-hidden": true,
								children: item.ok ? "✓" : "✗"
							}), /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", { children: [
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("code", { children: item.to }),
								" — ",
								item.detail
							] })]
						}, `${item.to}:${String(index)}`))
					}) : null,
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("details", {
						className: "xrm-raw",
						children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("summary", { children: "JSON" }), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("pre", { children: JSON.stringify(record.envelope, null, 2) })]
					})
				]
			})] });
		}
		/** The compose drawer (right slide-over). */
		function Compose({ t, onSent, onClose }) {
			const [to, setTo] = (0, react.useState)("");
			const [cc, setCc] = (0, react.useState)("");
			const [subject, setSubject] = (0, react.useState)("");
			const [content, setContent] = (0, react.useState)("");
			const [files, setFiles] = (0, react.useState)([]);
			const [busy, setBusy] = (0, react.useState)(false);
			const [result, setResult] = (0, react.useState)(null);
			const dialogRef = (0, react.useRef)(null);
			const fileInputRef = (0, react.useRef)(null);
			/**
			* aria-modal 声明了「外界不可达」,就必须真的把焦点圈在里面:
			* Tab/Shift+Tab 在对话内循环,关闭后焦点交还打开它的按钮。
			*/
			(0, react.useEffect)(() => {
				const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
				const dialog = dialogRef.current;
				if (dialog === null) return;
				const focusables = () => Array.from(dialog.querySelectorAll("button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), a[href]"));
				const onKey = (event) => {
					if (event.key !== "Tab") return;
					const items = focusables();
					const first = items[0];
					const last = items[items.length - 1];
					if (first === void 0 || last === void 0) return;
					if (event.shiftKey && document.activeElement === first) {
						event.preventDefault();
						last.focus();
					} else if (!event.shiftKey && document.activeElement === last) {
						event.preventDefault();
						first.focus();
					}
				};
				dialog.addEventListener("keydown", onKey);
				return () => {
					dialog.removeEventListener("keydown", onKey);
					opener?.focus();
				};
			}, []);
			const send = async () => {
				setBusy(true);
				setResult(null);
				try {
					const attachments = await Promise.all(files.map(async (file) => ({
						name: file.name,
						data: await new Promise((resolve, reject) => {
							const reader = new FileReader();
							reader.onload = () => {
								const text = String(reader.result);
								resolve(text.slice(text.indexOf(",") + 1));
							};
							reader.onerror = () => {
								reject(/* @__PURE__ */ new Error("read failed"));
							};
							reader.readAsDataURL(file);
						})
					})));
					const response = await call("send", {
						to,
						cc,
						subject,
						content,
						attachments
					});
					if (response.ok) {
						const allOk = response.value?.delivery?.every((item) => item.ok) !== false;
						setResult(allOk ? {
							kind: "ok",
							text: t("sentOk")
						} : {
							kind: "partial",
							text: t("sentPartial")
						});
						setTo("");
						setCc("");
						setSubject("");
						setContent("");
						setFiles([]);
						if (fileInputRef.current !== null) fileInputRef.current.value = "";
						onSent();
					} else setResult({
						kind: "error",
						text: response.error?.message ?? "send failed"
					});
				} catch (e) {
					setResult({
						kind: "error",
						text: e instanceof Error ? e.message : String(e)
					});
				} finally {
					setBusy(false);
				}
			};
			const label = (text, control) => /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("label", {
				className: "xrm-field-label",
				children: [text, control]
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)(react_jsx_runtime.Fragment, { children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
				className: "xrm-veil xrm-veil-compose",
				onClick: onClose,
				"aria-hidden": true
			}), /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("section", {
				className: "xrm-compose",
				role: "dialog",
				"aria-modal": "true",
				"aria-label": t("compose"),
				ref: dialogRef,
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("header", {
						className: "xrm-compose-head",
						children: [
							/* @__PURE__ */ (0, react_jsx_runtime.jsx)(PencilGlyph, {}),
							t("compose"),
							/* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
								type: "button",
								className: "xrm-close",
								title: t("close"),
								"aria-label": t("close"),
								onClick: onClose,
								children: "×"
							})
						]
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
						className: "xrm-compose-body",
						children: [
							label(t("to"), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
								className: "xrm-field xrm-field-mono",
								autoFocus: true,
								value: to,
								onChange: (event) => {
									setTo(event.target.value);
								},
								placeholder: "x2://robot@…, x2://observer@…"
							})),
							label(t("cc"), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
								className: "xrm-field xrm-field-mono",
								value: cc,
								onChange: (event) => {
									setCc(event.target.value);
								}
							})),
							label(t("subject"), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
								className: "xrm-field",
								value: subject,
								onChange: (event) => {
									setSubject(event.target.value);
								}
							})),
							label(t("content"), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("textarea", {
								className: "xrm-field",
								value: content,
								onChange: (event) => {
									setContent(event.target.value);
								},
								rows: 10
							})),
							/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
								className: "xrm-attachrow",
								children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
									className: "xrm-attach-head",
									children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
										className: "xrm-attach-title",
										children: t("attachments")
									}), /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("label", {
										className: "xrm-pick",
										children: [
											/* @__PURE__ */ (0, react_jsx_runtime.jsx)(PaperclipGlyph, {}),
											/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { children: t("chooseFiles") }),
											/* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
												type: "file",
												multiple: true,
												className: "xrm-filepick",
												ref: fileInputRef,
												accept: "*/*",
												onChange: (event) => {
													setFiles([...event.target.files ?? []]);
													event.target.value = "";
												}
											})
										]
									})]
								}), files.length > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
									className: "xrm-filelist",
									children: files.map((file) => /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
										className: "xrm-chip",
										style: {
											padding: "3px 6px 3px 10px",
											gap: 8
										},
										children: [file.name, /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
											type: "button",
											className: "xrm-fileremove",
											title: t("removeAttachment"),
											"aria-label": `${t("removeAttachment")}: ${file.name}`,
											onClick: () => {
												setFiles((previous) => previous.filter((candidate) => candidate !== file));
											},
											children: "×"
										})]
									}, `${file.name}:${String(file.size)}`))
								}) : null]
							})
						]
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("footer", {
						className: "xrm-compose-foot",
						children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
							type: "button",
							className: "xrm-primary",
							disabled: busy || to.trim() === "",
							onClick: () => {
								send();
							},
							children: [busy ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrm-spin" }) : null, busy ? t("sending") : t("send")]
						}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
							className: "xrm-result",
							"data-kind": result?.kind,
							role: "status",
							"aria-live": "polite",
							children: result === null ? "" : `${result.kind === "ok" ? "✓ " : result.kind === "error" ? "✗ " : "⚠ "}${result.text}`
						})]
					})
				]
			})] });
		}
		/** 首次加载的骨架占位。 */
		function SkeletonList() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
				"aria-hidden": true,
				children: [
					0,
					1,
					2,
					3,
					4
				].map((index) => /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
					className: "xrm-skel",
					style: {
						display: "flex",
						gap: 10,
						alignItems: "center",
						padding: "12px 16px"
					},
					children: [
						/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
							className: "xrm-skel-line",
							style: {
								width: "14%",
								height: 11
							}
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
							className: "xrm-skel-line",
							style: {
								flex: 1,
								height: 11,
								animationDelay: `${(index * .12).toFixed(2)}s`
							}
						}),
						/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
							className: "xrm-skel-line",
							style: {
								width: "9%",
								height: 11,
								animationDelay: "0.3s"
							}
						})
					]
				}, index))
			});
		}
		/** 空状态:居中信封图 + 文案。 */
		function EmptyState({ label, hint, action }) {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				className: "xrm-empty",
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
						width: "40",
						height: "40",
						viewBox: "0 0 24 24",
						fill: "none",
						stroke: "currentColor",
						strokeWidth: "1.5",
						strokeLinecap: "round",
						strokeLinejoin: "round",
						"aria-hidden": true,
						children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("rect", {
							x: "3",
							y: "5",
							width: "18",
							height: "14",
							rx: "2"
						}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "m3 7 9 6 9-6" })]
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", { children: label }),
					hint === void 0 ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", {
						className: "xrm-empty-hint",
						children: hint
					}),
					action === void 0 ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
						type: "button",
						className: "xrm-act",
						onClick: action.run,
						children: action.label
					})
				]
			});
		}
		function EnvelopeGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("rect", {
					x: "3",
					y: "5",
					width: "18",
					height: "14",
					rx: "2"
				}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "m3 7 9 6 9-6" })]
			});
		}
		function TrayGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M3 13h4l2 3h6l2-3h4" }), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M5.6 4.8A2 2 0 0 1 7.5 4h9a2 2 0 0 1 1.9 1.4L21 13v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" })]
			});
		}
		function PlaneGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "m22 2-7 20-4-9-9-4z" }), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M22 2 11 13" })]
			});
		}
		function WarnGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" }),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M12 9v4" }),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M12 17h.01" })
				]
			});
		}
		function PaperclipGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("svg", {
				width: "14",
				height: "14",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M21.4 11.05 12.3 20.2a6 6 0 0 1-8.5-8.5l8.5-8.5a4 4 0 0 1 5.7 5.7l-8.5 8.5a2 2 0 0 1-2.8-2.8l8.1-8.1" })
			});
		}
		function TrashGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M3 6h18" }),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M8 6V4.5A1.5 1.5 0 0 1 9.5 3h5A1.5 1.5 0 0 1 16 4.5V6" }),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M19 6l-.9 13.2A2 2 0 0 1 16.1 21H7.9a2 2 0 0 1-2-1.8L5 6" }),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M10 11v6" }),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M14 11v6" })
				]
			});
		}
		function RestoreGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M3 11a9 9 0 1 0 2.6-6.4" }), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M3 4v7h7" })]
			});
		}
		function PencilGlyph() {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("svg", {
				width: "16",
				height: "16",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				strokeWidth: "1.8",
				strokeLinecap: "round",
				strokeLinejoin: "round",
				"aria-hidden": true,
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M12 20h9" }), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("path", { d: "M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z" })]
			});
		}
		// src/client/MailIcon.tsx
		/** The sidebar entry's envelope-plane icon. */
		/** Render the mail panel icon at the sidebar's requested size. */
		function MailIcon({ size }) {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)(_deepseek_ai_dsh_client_ui_primitives.IconPaperPlaneOutlineRegular, { size });
		}
		// src/client/mail.css.ts
		/**
		* XR 邮箱页面(三栏 webmail)的视觉层:每条规则都限定在 [data-xr-mail] 下,
		* 由 apply 注入/拆卸(style 标签)。扁平语言:层级只靠边框+背景,无阴影、
		* 无 hover 抬升(focus 光晕与状态圆点环除外);颜色一律走宿主 alias token
		* (带硬编码回退),跟随明暗主题。布局自适应用容器查询(按面板实际宽度,
		* 而非视口):宽=三栏;中=阅读栏滑层;窄=图标文件夹栏。
		* @module mail.css
		*/
		/** The mail page's scoped visual layer, inlined at build time. */
		const XR_MAIL_CSS = `[data-xr-mail] {
  --xrm-accent: var(--xr-blue-600, #2f6bff);
  --xrm-accent-strong: var(--xr-blue-700, #2458d8);
  --xrm-ok: var(--dsw-alias-state-success-primary, #2f8d68);
  --xrm-bad: var(--dsw-alias-state-error-primary, #c7355e);
  --xrm-warn: var(--dsw-alias-state-warn-label, #a06a08);
  --xrm-line: var(--dsw-alias-border-l2, rgba(31, 57, 112, 0.12));
  --xrm-line-soft: var(--dsw-alias-border-l1, rgba(31, 57, 112, 0.06));
  --xrm-surface: var(--dsw-alias-bg-layer-1, #ffffff);
  --xrm-surface-soft: var(--dsw-alias-bg-layer-3, #f5f7fc);
  --xrm-muted: var(--dsw-alias-label-tertiary, #74819a);
  --xrm-text: var(--dsw-alias-label-primary, #17233f);
  --xrm-fg-on-accent: var(--dsw-alias-label-primary-foreground, #fff);
  --xrm-veil: color-mix(in srgb, var(--dsw-alias-label-primary, #17233f) 26%, transparent);
  --xrm-ring: color-mix(in srgb, var(--xrm-accent) 14%, transparent);
  font-variant-numeric: tabular-nums;
}
[data-xr-mail] * { box-sizing: border-box; }
[data-xr-mail] button { font: inherit; color: inherit; }

/* ── 微交互基线:过渡 + 焦点环 + 按压(扁平:无阴影/无抬升)── */
[data-xr-mail] .xrm-btn,
[data-xr-mail] .xrm-folder,
[data-xr-mail] .xrm-newmail,
[data-xr-mail] .xrm-emptyt,
[data-xr-mail] .xrm-act,
[data-xr-mail] .xrm-rowdel,
[data-xr-mail] .xrm-row,
[data-xr-mail] .xrm-chip,
[data-xr-mail] .xrm-attach,
[data-xr-mail] .xrm-close,
[data-xr-mail] .xrm-searchclear,
[data-xr-mail] .xrm-fileremove,
[data-xr-mail] .xrm-pick {
  transition: background-color 130ms ease, border-color 130ms ease, color 130ms ease;
}
[data-xr-mail] .xrm-btn:focus-visible,
[data-xr-mail] .xrm-folder:focus-visible,
[data-xr-mail] .xrm-newmail:focus-visible,
[data-xr-mail] .xrm-emptyt:focus-visible,
[data-xr-mail] .xrm-act:focus-visible,
[data-xr-mail] .xrm-rowdel:focus-visible,
[data-xr-mail] .xrm-row:focus-visible,
[data-xr-mail] .xrm-attach:focus-visible,
[data-xr-mail] .xrm-close:focus-visible,
[data-xr-mail] .xrm-searchclear:focus-visible,
[data-xr-mail] .xrm-pick:focus-visible,
[data-xr-mail] .xrm-field:focus-visible,
[data-xr-mail] .xrm-fileremove:focus-visible {
  outline: 2px solid var(--xrm-accent);
  outline-offset: 2px;
}
[data-xr-mail] .xrm-btn:active,
[data-xr-mail] .xrm-folder:active,
[data-xr-mail] .xrm-newmail:active,
[data-xr-mail] .xrm-act:active,
[data-xr-mail] .xrm-pick:active {
  transform: scale(0.97);
}
[data-xr-mail] .xrm-sr {
  position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0;
  overflow: hidden; clip: rect(0 0 0 0); clip-path: inset(50%);
  white-space: nowrap; border: 0;
}

/* ── 骨架:frame 提供容器查询基准 ── */
[data-xr-mail] .xrm-frame {
  position: relative; display: flex; flex-direction: column;
  height: 100%; min-height: 0; container-type: inline-size;
}

/* ── 工具栏:品牌 + 搜索 + 状态 + 刷新 ── */
[data-xr-mail] .xrm-toolbar {
  display: flex; align-items: center; gap: 12px; flex: 0 0 auto; flex-wrap: wrap;
  padding: 10px 14px; border-bottom: 1px solid var(--xrm-line);
}
[data-xr-mail] .xrm-brand {
  display: inline-flex; align-items: center; gap: 8px; white-space: nowrap;
  font-size: 0.9375rem; font-weight: 600; color: var(--xrm-text);
}
[data-xr-mail] .xrm-spring { flex: 1 1 24px; }
[data-xr-mail] .xrm-search {
  display: inline-flex; align-items: center; gap: 6px;
  flex: 1 1 200px; min-width: 130px; max-width: 440px;
  padding: 4px 10px; border-radius: 999px;
  background: var(--xrm-surface-soft); border: 1px solid var(--xrm-line-soft);
  color: var(--xrm-muted); transition: border-color 150ms ease, box-shadow 150ms ease;
}
[data-xr-mail] .xrm-search:focus-within {
  border-color: var(--xrm-accent);
  box-shadow: 0 0 0 3px var(--xrm-ring);
}
[data-xr-mail] .xrm-search input {
  border: none; background: none; outline: none; flex: 1 1 auto; min-width: 0;
  font: inherit; font-size: 0.8125rem; color: var(--xrm-text);
}
[data-xr-mail] .xrm-search input::placeholder { color: var(--dsw-alias-label-caption, #9aa6b8); }
[data-xr-mail] .xrm-searchclear {
  border: none; background: none; padding: 0 3px; cursor: pointer;
  color: var(--xrm-muted); line-height: 1; border-radius: 4px; font-size: 0.875rem;
}
[data-xr-mail] .xrm-searchclear:hover { color: var(--xrm-bad); }
/* 词片:搜索表达式被解析成什么,直接摊在搜索框右边。 */
[data-xr-mail] .xrm-terms {
  display: inline-flex; align-items: center; gap: 5px; flex: 0 1 auto;
  min-width: 0; overflow: hidden; flex-wrap: nowrap;
}
[data-xr-mail] .xrm-term {
  display: inline-flex; align-items: baseline; gap: 2px; flex: 0 0 auto;
  max-width: 148px; padding: 2px 8px; border-radius: 999px;
  border: 1px solid var(--xrm-line-soft); background: var(--xrm-surface-soft);
  font-size: 0.6875rem; line-height: 1.5; color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-mail] .xrm-term b {
  font-weight: 600; color: var(--xrm-text);
  font-size: 0.625rem; letter-spacing: 0.02em;
}
[data-xr-mail] .xrm-term b::after { content: ':'; color: var(--xrm-muted); }
[data-xr-mail] .xrm-term i { font-style: normal; color: var(--xrm-bad, #d14343); }
[data-xr-mail] .xrm-term-text {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
[data-xr-mail] .xrm-term[data-negate] {
  border-style: dashed; color: var(--dsw-alias-label-caption, #9aa6b8);
}
[data-xr-mail] .xrm-listbar-filter {
  font-size: 0.6875rem; color: var(--xrm-muted);
  font-variant-numeric: tabular-nums; white-space: nowrap;
}
[data-xr-mail] .xrm-btn {
  display: inline-flex; align-items: center; gap: 6px;
  border: 1px solid var(--xrm-line); background: var(--xrm-surface);
  border-radius: 8px; padding: 5px 12px; cursor: pointer;
  font-size: 0.8125rem; line-height: 1.2; white-space: nowrap;
}
[data-xr-mail] .xrm-btn:hover { border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14)); }
[data-xr-mail] .xrm-btn[data-busy='true'] { opacity: 0.6; cursor: default; }

/* ── 状态 pill(监听圆点呼吸)── */
[data-xr-mail] .xrm-status {
  display: inline-flex; align-items: center; gap: 8px;
  padding: 3px 12px; border-radius: 999px; white-space: nowrap;
  background: var(--xrm-surface-soft); border: 1px solid var(--xrm-line-soft);
  font-size: 0.75rem; color: var(--xrm-muted);
}
[data-xr-mail] .xrm-dot {
  width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto;
  background: var(--xrm-muted); animation: xrm-breathe 2.4s ease-in-out infinite;
}
[data-xr-mail] .xrm-status[data-ok='true'] .xrm-dot {
  background: var(--xrm-ok);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--xrm-ok) 16%, transparent);
}
[data-xr-mail] .xrm-status[data-ok='false'] .xrm-dot {
  background: var(--xrm-bad);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--xrm-bad) 14%, transparent);
}
[data-xr-mail] .xrm-url {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.6875rem; max-width: 260px; overflow: hidden; text-overflow: ellipsis;
}

/* ── 三栏骨架:文件夹栏 / 列表 / 阅读栏 ── */
[data-xr-mail] .xrm-shell {
  flex: 1 1 auto; min-height: 0; min-width: 0;
  display: grid;
  grid-template-columns: 208px minmax(0, 1fr) minmax(360px, 1.15fr);
}

/* ── 可拖动分隔条(扁平:1px 线,悬停/拖动时变强调色) ── */
[data-xr-mail] .xrm-split {
  position: relative; cursor: col-resize; touch-action: none;
  background: transparent; border: none; outline: none;
}
[data-xr-mail] .xrm-split::after {
  content: ''; position: absolute; top: 0; bottom: 0; left: 2px; width: 1px;
  background: var(--xrm-line); transition: background-color 130ms ease;
}
[data-xr-mail] .xrm-split:hover::after,
[data-xr-mail] .xrm-split:focus-visible::after,
[data-xr-mail] .xrm-split[data-dragging='true']::after {
  background: var(--xrm-accent); width: 2px; left: 1.5px;
}
[data-xr-mail] .xrm-split:focus-visible { outline: 2px solid var(--xrm-accent); outline-offset: -1px; }
[data-xr-mail] .xrm-split[data-dragging='true'] { background: color-mix(in srgb, var(--xrm-accent) 5%, transparent); }

/* ── 文件夹栏 ── */
[data-xr-mail] .xrm-rail {
  display: flex; flex-direction: column; gap: 2px; min-height: 0; overflow-y: auto;
  background: var(--xrm-surface-soft); padding: 12px 10px;
}
[data-xr-mail] .xrm-newmail {
  display: flex; align-items: center; justify-content: center; gap: 8px;
  border: none; background: var(--xrm-accent); color: var(--xrm-fg-on-accent);
  border-radius: 999px; padding: 8px 14px; margin: 0 2px 12px;
  font-weight: 600; font-size: 0.8125rem; cursor: pointer; white-space: nowrap;
}
[data-xr-mail] .xrm-newmail:hover:not(:disabled) { background: var(--xrm-accent-strong); }
[data-xr-mail] .xrm-newmail:disabled { opacity: 0.45; cursor: default; }
/* 清空回收站:描边而非实心 —— 破坏性动作不该和"写邮件"抢同一个视觉重量。 */
[data-xr-mail] .xrm-emptyt {
  display: flex; align-items: center; justify-content: center; gap: 7px;
  border: 1px solid color-mix(in srgb, var(--xrm-bad) 34%, transparent); background: none;
  color: var(--xrm-bad); border-radius: 999px; padding: 7px 13px; margin: 0 2px 10px;
  font-size: 0.8125rem; font-weight: 600; cursor: pointer; white-space: nowrap;
}
[data-xr-mail] .xrm-emptyt:hover:not(:disabled) {
  background: color-mix(in srgb, var(--xrm-bad) 7%, transparent);
  border-color: var(--xrm-bad);
}
[data-xr-mail] .xrm-emptyt:disabled { opacity: 0.45; cursor: default; }
[data-xr-mail] .xrm-rail-head {
  font-size: 0.6875rem; font-weight: 600; letter-spacing: 0.05em;
  color: var(--xrm-muted); padding: 4px 10px 6px; white-space: nowrap;
}
[data-xr-mail] .xrm-folder {
  display: grid; grid-template-columns: 18px minmax(0, 1fr) auto; align-items: center; gap: 9px;
  width: 100%; border: none; background: none; border-radius: 8px;
  padding: 7px 10px; cursor: pointer; text-align: left;
  font-size: 0.8125rem; color: var(--dsw-alias-label-secondary, #4f5e78);
  white-space: nowrap;
}
[data-xr-mail] .xrm-folder svg { color: var(--xrm-muted); }
[data-xr-mail] .xrm-folder:hover {
  background: var(--dsw-alias-interactive-bg-hover, rgba(47, 107, 255, 0.05));
  color: var(--xrm-text);
}
[data-xr-mail] .xrm-folder[data-active='true'] {
  background: color-mix(in srgb, var(--xrm-accent) 10%, transparent);
  color: var(--xrm-accent-strong); font-weight: 600;
}
[data-xr-mail] .xrm-folder[data-active='true'] svg { color: var(--xrm-accent-strong); }
[data-xr-mail] .xrm-badge {
  font-size: 0.625rem; line-height: 1.5; font-weight: 600; font-variant-numeric: tabular-nums;
  min-width: 19px; text-align: center; padding: 0 5px; border-radius: 999px;
  background: var(--xrm-surface); border: 1px solid var(--xrm-line-soft);
  color: var(--xrm-muted);
}
[data-xr-mail] .xrm-badge[data-kind='error'] {
  color: var(--xrm-bad); border-color: color-mix(in srgb, var(--xrm-bad) 28%, transparent);
}
[data-xr-mail] .xrm-folder[data-active='true'] .xrm-badge { color: var(--xrm-accent-strong); }

/* ── 消息列表 ── */
[data-xr-mail] .xrm-list {
  min-height: 0; overflow-y: auto; background: var(--xrm-surface);
  container: mail-list / inline-size;
  outline: none; position: relative; display: flex; flex-direction: column;
  /* 粘顶工具条 + 粘顶日期组头要贴住滚动容器顶部,不能有内边距。 */
}
[data-xr-mail] .xrm-list:focus-visible { outline: 2px solid var(--xrm-accent); outline-offset: -2px; }
/* 列表工具条:粘顶,和日期组头同一层叠顺序(组头 1,工具条 2)。 */
[data-xr-mail] .xrm-listbar {
  position: sticky; top: 0; z-index: 2; display: flex; align-items: center; gap: 7px;
  padding: 7px 12px 7px 16px; border-bottom: 1px solid var(--xrm-line);
  background: var(--xrm-surface);
}
[data-xr-mail] .xrm-listbar-title {
  display: inline-flex; align-items: baseline; gap: 7px; min-width: 0;
  font-size: 0.75rem; font-weight: 600; color: var(--xrm-text);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
[data-xr-mail] .xrm-listbar-count {
  font-size: 0.6875rem; font-weight: 600; color: var(--xrm-muted);
  font-variant-numeric: tabular-nums;
}
[data-xr-mail] .xrm-act {
  display: inline-flex; align-items: center; gap: 5px; flex: 0 0 auto;
  margin-left: auto; padding: 4px 10px; border-radius: 7px; cursor: pointer;
  border: 1px solid var(--xrm-line); background: var(--xrm-surface);
  font-size: 0.75rem; color: var(--dsw-alias-label-secondary, #4f5e78); white-space: nowrap;
}
[data-xr-mail] .xrm-act + .xrm-act { margin-left: 0; }
[data-xr-mail] .xrm-act svg { width: 13px; height: 13px; }
[data-xr-mail] .xrm-act:hover:not(:disabled) {
  border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14));
  color: var(--xrm-text);
}
[data-xr-mail] .xrm-act[data-danger='true']:hover:not(:disabled) {
  border-color: color-mix(in srgb, var(--xrm-bad) 40%, transparent);
  color: var(--xrm-bad);
}
[data-xr-mail] .xrm-act:disabled { opacity: 0.4; cursor: default; }
[data-xr-mail] .xrm-day {
  position: sticky; top: var(--xrm-listbar-h, 37px); z-index: 1; background: var(--xrm-surface);
  font-size: 0.6875rem; font-weight: 600; letter-spacing: 0.05em; color: var(--xrm-muted);
  padding: 10px 16px 6px; border-bottom: 1px solid var(--xrm-line-soft);
}
/* 行 + 悬停删除按钮:行是按钮,删除按钮只能在行外,靠容器定位浮到行尾。 */
[data-xr-mail] .xrm-rowwrap { position: relative; display: flex; }
[data-xr-mail] .xrm-row {
  position: relative; display: grid; align-items: center; flex: 1 1 auto; min-width: 0;
  grid-template-columns: 14px minmax(90px, 160px) minmax(0, 1fr) auto;
  gap: 10px; width: 100%; border: none; border-bottom: 1px solid var(--xrm-line-soft);
  background: none; padding: 9px 16px 9px 12px; cursor: pointer; text-align: left;
  font-size: 0.8125rem; color: var(--xrm-text);
}
/* 时间列在悬停时让位给删除按钮(两者同一个行尾位置,重叠会双重信息)。 */
[data-xr-mail] .xrm-rowwrap:hover .xrm-time,
[data-xr-mail] .xrm-rowwrap:focus-within .xrm-time { opacity: 0; }
[data-xr-mail] .xrm-rowdel {
  position: absolute; top: 50%; right: 10px; transform: translateY(-50%);
  display: inline-flex; align-items: center; justify-content: center;
  width: 26px; height: 26px; padding: 0; border-radius: 6px; cursor: pointer;
  border: 1px solid transparent; background: none; color: var(--xrm-muted);
  opacity: 0; pointer-events: none;
}
[data-xr-mail] .xrm-rowwrap:hover .xrm-rowdel,
[data-xr-mail] .xrm-rowwrap:focus-within .xrm-rowdel { opacity: 1; pointer-events: auto; }
[data-xr-mail] .xrm-rowdel:hover {
  border-color: color-mix(in srgb, var(--xrm-bad) 34%, transparent);
  color: var(--xrm-bad); background: color-mix(in srgb, var(--xrm-bad) 6%, transparent);
}
[data-xr-mail] .xrm-rowdel svg { width: 14px; height: 14px; }
[data-xr-mail] .xrm-row:hover { background: var(--dsw-alias-interactive-bg-hover, rgba(47, 107, 255, 0.05)); }
/* 回收站里悬停是单薄的红底:这一栏里"删"是真的再也回不来。 */
[data-xr-mail] .xrm-list[data-folder='trash'] .xrm-row:hover {
  background: color-mix(in srgb, var(--xrm-bad) 5%, transparent);
}
[data-xr-mail] .xrm-row[aria-selected='true'] { background: color-mix(in srgb, var(--xrm-accent) 8%, transparent); }
[data-xr-mail] .xrm-row[aria-selected='true']::after {
  content: ''; position: absolute; left: 0; top: 0; bottom: 0; width: 3px;
  background: var(--xrm-accent);
}
[data-xr-mail] .xrm-unread-col { display: inline-flex; align-items: center; justify-content: center; }
[data-xr-mail] .xrm-row[data-unread='true'] .xrm-dot {
  width: 7px; height: 7px; border-radius: 50%; background: var(--xrm-accent);
  animation: none;
}
[data-xr-mail] .xrm-from {
  min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-mail] .xrm-from code { font-family: inherit; }
[data-xr-mail] .xrm-row[data-unread='true'] .xrm-from { color: var(--xrm-text); font-weight: 700; }
[data-xr-mail] .xrm-mid { display: flex; align-items: center; gap: 6px; min-width: 0; }
[data-xr-mail] .xrm-subject { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
[data-xr-mail] .xrm-row[data-unread='true'] .xrm-subject { font-weight: 700; }
[data-xr-mail] .xrm-snippet {
  flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  color: var(--xrm-muted); font-size: 0.75rem;
}
[data-xr-mail] .xrm-time { font-size: 0.6875rem; color: var(--xrm-muted); white-space: nowrap; }
[data-xr-mail] .xrm-attach-mark { font-size: 0.6875rem; color: var(--xrm-muted); flex: 0 0 auto; }
[data-xr-mail] .xrm-chip {
  display: inline-flex; align-items: center; gap: 4px; flex: 0 0 auto;
  font-size: 0.6875rem; line-height: 1.2; padding: 1px 8px;
  border-radius: 999px; white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: var(--xrm-surface-soft); border: 1px solid var(--xrm-line-soft);
  color: var(--xrm-muted);
}
[data-xr-mail] .xrm-chip[data-kind='error'] {
  color: var(--xrm-bad);
  border-color: color-mix(in srgb, var(--xrm-bad) 28%, transparent);
  background: color-mix(in srgb, var(--xrm-bad) 6%, transparent);
}

/* ── 阅读栏 ── */
[data-xr-mail] .xrm-reader {
  min-height: 0; overflow-y: auto; display: flex; flex-direction: column;
  background: var(--xrm-surface);
}
[data-xr-mail] .xrm-reader-head { position: relative; padding: 14px 18px 12px; border-bottom: 1px solid var(--xrm-line-soft); }
[data-xr-mail] .xrm-close {
  position: absolute; top: 10px; right: 12px; border: none; background: none;
  padding: 4px 7px; cursor: pointer; color: var(--xrm-muted);
  line-height: 1; border-radius: 6px; font-size: 0.9375rem;
}
[data-xr-mail] .xrm-close:hover { color: var(--xrm-bad); }
[data-xr-mail] .xrm-reader-subject {
  margin: 0; padding-right: 26px; font-size: 0.9375rem; font-weight: 600;
  line-height: 1.35; color: var(--xrm-text);
}
[data-xr-mail] .xrm-reader-meta {
  display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
  margin-top: 8px; font-size: 0.75rem; color: var(--xrm-muted);
}
[data-xr-mail] .xrm-route { display: inline-flex; align-items: center; gap: 6px; min-width: 0; }
[data-xr-mail] .xrm-route code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.6875rem; }
[data-xr-mail] .xrm-reader-body { display: flex; flex-direction: column; gap: 14px; padding: 14px 18px 20px; }
[data-xr-mail] .xrm-content {
  margin: 0; font-size: 0.8125rem; line-height: 1.65; white-space: pre-wrap; word-break: break-word;
  color: var(--xrm-text);
}
[data-xr-mail] .xrm-content-empty { color: var(--xrm-muted); }
[data-xr-mail] .xrm-attachlist { display: flex; gap: 8px; flex-wrap: wrap; align-items: start; }
[data-xr-mail] .xrm-image-attachment { flex: 0 0 100%; min-width: 0; margin: 0 0 6px; }
[data-xr-mail] .xrm-attachment-image {
  display: block; max-width: 100%; height: auto; margin-bottom: 5px;
  border-radius: 6px;
}
[data-xr-mail] .xrm-attachment-image[hidden] { display: none; }
[data-xr-mail] .xrm-attach {
  display: inline-flex; align-items: center; gap: 6px;
  max-width: 100%; overflow-wrap: anywhere;
  font-size: 0.75rem; padding: 3px 10px; border-radius: 8px;
  border: 1px solid var(--xrm-line); background: var(--xrm-surface-soft);
  color: var(--xrm-text); text-decoration: none;
}
[data-xr-mail] .xrm-attach:hover { border-color: var(--xrm-accent); color: var(--xrm-accent-strong); }
[data-xr-mail] .xrm-delivery { margin: 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 3px; }
[data-xr-mail] .xrm-delivery li { font-size: 0.75rem; display: flex; gap: 6px; align-items: baseline; }
[data-xr-mail] .xrm-delivery li[data-ok='true'] { color: var(--xrm-ok); }
[data-xr-mail] .xrm-delivery li[data-ok='false'] { color: var(--xrm-bad); }
[data-xr-mail] .xrm-raw summary { font-size: 0.6875rem; color: var(--xrm-muted); cursor: pointer; user-select: none; }
[data-xr-mail] .xrm-raw summary:hover { color: var(--xrm-text); }
[data-xr-mail] .xrm-raw pre { font-size: 0.6875rem; overflow-x: auto; margin: 4px 0; line-height: 1.5; }

/* ── 遮罩 + 撰写滑层 ── */
[data-xr-mail] .xrm-veil {
  position: absolute; inset: 0; z-index: 20; display: none;
  background: var(--xrm-veil); animation: xrm-fade 150ms ease both;
}
/* 阅读遮罩只在「阅读栏是滑层」的中等宽度下出现;宽屏三栏里阅读栏本来就常显,
   遮罩会把整页压暗。撰写层自己的遮罩单列(见下)。 */
[data-xr-mail] .xrm-veil-compose { display: block; }
[data-xr-mail] .xrm-compose {
  position: absolute; top: 0; right: 0; bottom: 0; z-index: 31;
  width: min(100%, 560px); display: flex; flex-direction: column;
  background: var(--xrm-surface); border-left: 1px solid var(--xrm-line);
  animation: xrm-slide 220ms cubic-bezier(0, 0, 0.2, 1) both;
}
[data-xr-mail] .xrm-compose-head {
  display: flex; align-items: center; gap: 9px; flex: 0 0 auto;
  padding: 12px 16px; border-bottom: 1px solid var(--xrm-line);
  font-size: 0.875rem; font-weight: 600; color: var(--xrm-text);
}
[data-xr-mail] .xrm-compose-head .xrm-close { position: static; margin-left: auto; }
[data-xr-mail] .xrm-compose-body {
  flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 16px 18px;
  display: flex; flex-direction: column; gap: 12px;
}
[data-xr-mail] .xrm-compose-foot {
  display: flex; gap: 12px; align-items: center; flex-wrap: wrap; flex: 0 0 auto;
  padding: 11px 18px 14px; border-top: 1px solid var(--xrm-line-soft);
}
[data-xr-mail] .xrm-primary {
  border: none; background: var(--xrm-accent); color: var(--xrm-fg-on-accent);
  border-radius: 8px; padding: 7px 22px; font-weight: 600; font-size: 0.875rem;
  cursor: pointer; display: inline-flex; align-items: center; gap: 8px;
}
[data-xr-mail] .xrm-primary:hover:not(:disabled) { background: var(--xrm-accent-strong); }
[data-xr-mail] .xrm-primary:active:not(:disabled) { transform: scale(0.98); }
[data-xr-mail] .xrm-primary:disabled { opacity: 0.45; cursor: default; }
[data-xr-mail] .xrm-result { font-size: 0.8125rem; }
[data-xr-mail] .xrm-result[data-kind='ok'] { color: var(--xrm-ok); }
[data-xr-mail] .xrm-result[data-kind='partial'] { color: var(--xrm-warn); }
[data-xr-mail] .xrm-result[data-kind='error'] { color: var(--xrm-bad); }

/* ── 操作横幅:底部居中,操作反馈不抢列表的中轴 ── */
[data-xr-mail] .xrm-banner {
  position: absolute; left: 50%; bottom: 18px; z-index: 32;
  transform: translate(-50%, 6px); opacity: 0; pointer-events: none;
  padding: 6px 14px; border-radius: 999px; white-space: nowrap;
  font-size: 0.75rem; font-weight: 600;
  background: var(--xrm-surface); border: 1px solid var(--xrm-line);
  color: var(--xrm-text); transition: opacity 160ms ease, transform 160ms ease;
}
[data-xr-mail] .xrm-banner:not(:empty) { opacity: 1; transform: translate(-50%, 0); }
[data-xr-mail] .xrm-banner[data-kind='ok'] { border-color: color-mix(in srgb, var(--xrm-ok) 38%, transparent); color: var(--xrm-ok); }
[data-xr-mail] .xrm-banner[data-kind='error'] { border-color: color-mix(in srgb, var(--xrm-bad) 38%, transparent); color: var(--xrm-bad); }
@media (prefers-reduced-motion: reduce) {
  [data-xr-mail] .xrm-banner { transition: none; }
}

/* ── 撰写字段 ── */
[data-xr-mail] .xrm-field-label {
  display: flex; flex-direction: column; gap: 5px;
  font-size: 0.75rem; font-weight: 600; color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-mail] .xrm-attach-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
[data-xr-mail] .xrm-attach-title {
  font-size: 0.75rem; font-weight: 600; color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-mail] .xrm-field {
  font: inherit; font-size: 0.8125rem; padding: 7px 10px; border-radius: 8px;
  border: 1px solid var(--xrm-line); background: var(--xrm-surface); color: inherit;
  width: 100%; transition: border-color 150ms ease, box-shadow 150ms ease;
}
[data-xr-mail] .xrm-field:hover { border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14)); }
[data-xr-mail] .xrm-field:focus { border-color: var(--xrm-accent); box-shadow: 0 0 0 3px var(--xrm-ring); }
[data-xr-mail] .xrm-field::placeholder { color: var(--dsw-alias-label-caption, #9aa6b8); }
[data-xr-mail] .xrm-field-mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.75rem; }
[data-xr-mail] .xrm-pick {
  display: inline-flex; align-items: center; gap: 6px; cursor: pointer;
  border: 1px dashed var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14));
  background: var(--xrm-surface); border-radius: 8px; padding: 5px 12px;
  font-size: 0.75rem; color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-mail] .xrm-pick:hover {
  border-color: var(--xrm-accent); color: var(--xrm-accent-strong);
  background: color-mix(in srgb, var(--xrm-accent) 6%, transparent);
}
[data-xr-mail] .xrm-pick input { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
[data-xr-mail] .xrm-attachrow { display: flex; flex-direction: column; gap: 6px; }
[data-xr-mail] .xrm-filelist { display: flex; flex-wrap: wrap; gap: 6px; }
[data-xr-mail] .xrm-fileremove {
  border: none; background: none; padding: 2px; cursor: pointer;
  color: var(--xrm-muted); line-height: 1; border-radius: 4px;
}
[data-xr-mail] .xrm-fileremove:hover { color: var(--xrm-bad); }

/* ── 空态 / 骨架 / 动画 ── */
[data-xr-mail] .xrm-empty {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px;
  flex: 1 1 auto; min-height: 160px; margin: auto; width: 100%; padding: 40px 16px;
  color: var(--xrm-muted); animation: xrm-enter 240ms ease both;
}
[data-xr-mail] .xrm-empty svg { opacity: 0.45; }
[data-xr-mail] .xrm-empty p { margin: 0; font-size: 0.8125rem; }
[data-xr-mail] .xrm-empty .xrm-empty-hint {
  max-width: 34ch; text-align: center; font-size: 0.75rem; line-height: 1.5;
  color: var(--dsw-alias-label-caption, #9aa6b8);
}
[data-xr-mail] .xrm-empty .xrm-act { margin: 2px 0 0; }
/* 搜索命中:只上底色,不加粗不描边——行内已经有未读/主题两种字重。 */
[data-xr-mail] .xrm-hit {
  background: var(--xrm-hit, rgba(255, 196, 61, 0.28));
  color: inherit; border-radius: 3px; padding: 0 1px;
}
[data-xr-mail] .xrm-skel { display: flex; gap: 10px; align-items: center; padding: 12px 16px; }
[data-xr-mail] .xrm-skel-line {
  height: 11px; border-radius: 6px;
  background: var(--dsw-alias-bg-skeleton, rgba(20, 37, 83, 0.06));
  animation: xrm-pulse 1.6s ease-in-out infinite;
}
[data-xr-mail] .xrm-skel:nth-child(2) .xrm-skel-line { animation-delay: 0.12s; }
[data-xr-mail] .xrm-skel:nth-child(3) .xrm-skel-line { animation-delay: 0.24s; }
[data-xr-mail] .xrm-skel:nth-child(4) .xrm-skel-line { animation-delay: 0.36s; }
[data-xr-mail] .xrm-spin {
  width: 13px; height: 13px; border-radius: 50%; flex: 0 0 auto;
  border: 2px solid color-mix(in srgb, currentColor 30%, transparent);
  border-top-color: currentColor;
  animation: xrm-rotate 800ms linear infinite;
}
@keyframes xrm-rotate { to { transform: rotate(360deg); } }
@keyframes xrm-pulse { 0%, 100% { opacity: 0.55; } 50% { opacity: 1; } }
@keyframes xrm-breathe { 0%, 100% { opacity: 1; } 50% { opacity: 0.45; } }
@keyframes xrm-enter { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
@keyframes xrm-fade { from { opacity: 0; } to { opacity: 1; } }
@keyframes xrm-slide { from { opacity: 0; transform: translateX(24px); } to { opacity: 1; transform: none; } }

/* ── 容器自适应:按面板实际宽度(非视口)── */
/* 中等:收起第三栏,阅读改为滑层(遮罩可点收起) */
@container (max-width: 1119px) {
  [data-xr-mail] .xrm-shell { grid-template-columns: 208px minmax(0, 1fr) !important; }
  [data-xr-mail] .xrm-split { display: none; }
  [data-xr-mail] .xrm-rail { border-right: 1px solid var(--xrm-line); }
  [data-xr-mail] .xrm-reader { border-left: 1px solid var(--xrm-line); }
  [data-xr-mail] .xrm-veil[data-open='true'] { display: block; }
  [data-xr-mail] .xrm-reader {
    position: absolute; top: 0; right: 0; bottom: 0; z-index: 21;
    width: min(100%, 560px); display: none;
    animation: xrm-slide 220ms cubic-bezier(0, 0, 0.2, 1) both;
  }
  [data-xr-mail] .xrm-reader[data-open='true'] { display: flex; }
}
/* 窄:文件夹栏收成图标列(名字仍在无障碍树里,靠 .xrm-sr 提供) */
@container (max-width: 719px) {
  [data-xr-mail] .xrm-shell { grid-template-columns: 54px minmax(0, 1fr) !important; }
  [data-xr-mail] .xrm-rail { padding: 10px 7px; }
  [data-xr-mail] .xrm-newmail { padding: 9px 0; margin: 0 0 10px; }
  [data-xr-mail] .xrm-rail-head,
  [data-xr-mail] .xrm-folder-label,
  [data-xr-mail] .xrm-badge,
  [data-xr-mail] .xrm-newmail-label { display: none; }
  [data-xr-mail] .xrm-folder { grid-template-columns: 18px; justify-items: center; padding: 9px 0; }
  [data-xr-mail] .xrm-emptyt { padding: 8px 0; }
  /* 窄栏只留图标:动作名仍在 title/aria-label 里。 */
  [data-xr-mail] .xrm-act { padding: 4px 8px; font-size: 0; gap: 0; }
  [data-xr-mail] .xrm-act svg { width: 14px; height: 14px; }
  [data-xr-mail] .xrm-row { grid-template-columns: minmax(64px, 130px) minmax(0, 1fr) auto; }
  [data-xr-mail] .xrm-unread-col { display: none; }
}
@container mail-list (max-width: 360px) {
  [data-xr-mail] .xrm-row {
    grid-template-columns: 12px minmax(0, 1fr) auto;
    gap: 3px 6px;
  }
  [data-xr-mail] .xrm-unread-col { display: inline-flex; grid-area: 1 / 1; }
  [data-xr-mail] .xrm-mid { grid-area: 1 / 2 / 2 / -1; }
  [data-xr-mail] .xrm-from { grid-area: 2 / 2; font-size: 0.75rem; }
  [data-xr-mail] .xrm-time { grid-area: 2 / 3; }
  [data-xr-mail] .xrm-snippet { display: none; }
  [data-xr-mail] .xrm-listbar .xrm-act { padding: 4px 8px; font-size: 0; gap: 0; }
}
`;
		// src/client/locales.ts
		/** Locale key set for the XR mail page. @module locales */
		/** The locale namespace id. */
		const NS = "xr-mail";
		// src/client/index.ts
		/** Cordis client plugin name. */
		const name = "xr-mail";
		/** Required services: the slot registry, the locale service, and the config mirror. */
		const inject = [
			"slots",
			"locale",
			"configForms"
		];
		/** 挂载本页面的 scoped 视觉层(随插件拆卸/HMR 可逆)。 */
		function installMailStyles() {
			if (typeof document === "undefined") return () => {};
			const tag = document.createElement("style");
			tag.dataset.plugin = "@x2robot/xr-mail";
			tag.dataset.pluginCss = "@x2robot/xr-mail/mail";
			tag.textContent = XR_MAIL_CSS;
			document.head.appendChild(tag);
			return () => {
				tag.remove();
			};
		}
		/** Register the sidebar entry and the mail page. */
		function apply(ctx) {
			ctx.effect(installMailStyles, "xr-mail: page styles");
			ctx.effect(() => installMailOptionsMirror(ctx), "xr-mail: options mirror");
			ctx.effect(() => ctx.locale.register(NS, XR_LOCALES), "xr-mail: locales");
			ctx.effect(() => ctx.slots.inject("main", () => ctx.slots.register({
				name: "main",
				key: MAIL_PANEL_ID,
				locale: NS
			}, MailPage)), "xr-mail: main panel");
			ctx.effect(() => ctx.slots.inject("sidebar.panellist", () => ctx.slots.register({
				name: "sidebar.panellist",
				id: MAIL_PANEL_ID,
				order: 15,
				locale: NS,
				label: () => ctx.locale.bind(NS)("panel")
			}, MailIcon)), "xr-mail: sidebar entry");
		}
		exports.apply = apply;
		exports.inject = inject;
		exports.name = name;
		return module.exports;
	}
});
