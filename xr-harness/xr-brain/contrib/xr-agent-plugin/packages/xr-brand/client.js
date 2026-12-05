window.__ModuleLoader__.load({
	id: "@x2robot/xr-brand",
	factory: (require) => {
		var module = { exports: {} };
		var exports = module.exports;
// XR_LOCALES_BEGIN
const XR_LOCALES = {
  "en": {
    "fields": "parameters",
    "save": "Save",
    "saved": "Saved; applies live",
    "unavailable": "This plugin exposes no configuration here.",
    "loading": "Loading configuration…",
    "saveFailed": "Save failed (revision conflict or invalid value)",
    "nothing": "No configurable fields.",
    "field.overridden": "Overridden: this row-level value shadows the bundle default.",
    "field.reset": "Clear override, restore the inherited value",
    "field.changed": "Modified, not saved yet",
    "changes": "Unsaved changes: {n}",
    "discard": "Discard changes",
    "rowReset": "Restore all defaults",
    "export": "Copy config",
    "exported": "Copied",
    "field.xr-brand.topBar": "Top gradient bar",
    "field.xr-brand.themePreset": "Theme",
    "field.xr-brand.newSessionStyle": "New-chat button",
    "field.xr-brand.brandTitle": "Product title",
    "field.xr-brand.brandName": "Brand name",
    "field.xr-brand.slogan": "Slogan",
    "field.xr-brand.logoUrl": "Custom logo URL",
    "field.xr-brand.sidebarSide": "Sidebar side",
    "field.xr-brand.contentWidth": "Chat width",
    "field.xr-preset.timeoutMs": "Request timeout (ms)",
    "field.xr-preset.cooldownThreshold": "Failure cooldown threshold",
    "field.xr-preset.personaOverride": "Custom persona",
    "field.xr-preset.taskPlanningSkill": "Task planning skill",
    "field.xr-mail.mailHost": "Mailbox host",
    "field.xr-mail.mailPort": "Mailbox port",
    "field.xr-mail.brainId": "Sender identity",
    "field.xr-mail.brainUrl": "Return URL",
    "field.xr-mail.maxRecords": "Retained messages",
    "field.xr-mail.maxAttachmentBytes": "Attachment limit (bytes)",
    "field.xr-mail.notify": "Desktop notifications",
    "field.xr-mail.quietHours": "Quiet hours (HH:MM-HH:MM)",
    "field.xr-mail.hideBelowLevel": "Inbox level filter",
    "field.xr-mail.sendTimeoutMs": "Delivery timeout (ms)",
    "field.xr-mail.sendRetryCount": "Network retries",
    "field.xr-cerebellum.cerebellumUrl": "Platform URL",
    "field.xr-cerebellum.controlUrl": "Control URL",
    "field.xr-cerebellum.probeTimeoutMs": "Probe timeout (ms)",
    "field.xr-cerebellum.healthCheckMs": "Health-check interval (ms, 0 = off)",
    "field.xr-cerebellum.mcpUrl": "MCP URL",
    "field.xr-cerebellum.serviceEnabled": "Task launch endpoint",
    "field.xr-cerebellum.sessionIdPrefix": "Session ID prefix",
    "field.xr-cerebellum.maxPromptChars": "Prompt limit (characters)",
    "field.xr-cerebellum.healthRoute": "Readiness endpoint",
    "field.xr-cerebellum.productLabel": "Product identifier",
    "field.xr-fast-fly.enabled": "Fast fly",
    "field.xr-fast-fly.cerebellumUrl": "Platform URL override",
    "field.xr-fast-fly.startupProvider": "Startup provider (inherit = current)",
    "field.xr-fast-fly.startupModel": "Startup model (inherit = current)",
    "field.xr-fast-fly.reasoningEffort": "Startup reasoning",
    "field.xr-fast-fly.startupMaxTokens": "Startup output tokens",
    "field.xr-fast-fly.startupTimeoutMs": "Startup timeout (ms)",
    "field.xr-fast-fly.requestTimeoutMs": "Read timeout (ms)",
    "field.xr-fast-fly.hedgeEnabled": "Competing request",
    "field.xr-fast-fly.hedgeAfterMs": "Competing-request delay (ms)",
    "field.xr-fast-fly.stateMaxAgeMs": "Maximum state age (ms)",
    "field.xr-fast-fly.imageMaxAgeMs": "Maximum image age (ms)",
    "field.xr-fast-fly.captureMaxSkewMs": "Maximum capture skew (ms)",
    "field.xr-fast-fly.maxPlanSteps": "Maximum queue length",
    "field.xr-fast-fly.requiredStreams": "Required camera streams",
    "field.xr-fast-fly.sceneRules": "Site constraints",
    "field.xr-runtime.cerebellumUrl": "Platform URL",
    "field.xr-runtime.controlUrl": "Control URL",
    "field.xr-runtime.cerebellumCaCertPath": "CA certificate path",
    "field.xr-runtime.tlsVerify": "TLS verification",
    "field.xr-runtime.mcpPath": "MCP path",
    "field.xr-runtime.toolAllowlist": "Allowed tools (empty = all)",
    "field.xr-runtime.toolDenylist": "Blocked tools",
    "field.xr-runtime.cooldownThreshold": "Failure cooldown threshold",
    "field.xr-runtime.statePollMs": "State interval (ms)",
    "field.xr-runtime.timeoutMs": "Request timeout (ms)",
    "option.xr-brand.themePreset.blue-pink": "Blue and pink",
    "option.xr-brand.themePreset.blue": "Blue",
    "option.xr-brand.themePreset.mono": "Monochrome",
    "option.xr-brand.newSessionStyle.gradient": "Gradient",
    "option.xr-brand.newSessionStyle.flat": "Flat",
    "option.xr-brand.sidebarSide.left": "Left",
    "option.xr-brand.sidebarSide.right": "Right",
    "option.xr-brand.contentWidth.auto": "Automatic",
    "option.xr-brand.contentWidth.narrow": "Narrow · 760",
    "option.xr-brand.contentWidth.wide": "Wide · 920",
    "option.xr-brand.contentWidth.full": "Full width · 1120",
    "option.xr-mail.notify.off": "Off",
    "option.xr-mail.notify.level1": "Urgent only",
    "option.xr-mail.notify.all": "All",
    "option.xr-mail.hideBelowLevel.none": "Show all",
    "option.xr-mail.hideBelowLevel.level1": "Urgent only",
    "option.xr-mail.hideBelowLevel.wake": "Levels 1 and 2",
    "option.xr-fast-fly.reasoningEffort.off": "Off",
    "option.xr-fast-fly.reasoningEffort.low": "Low",
    "group.brand": "Brand",
    "group.appearance": "Appearance",
    "group.layout": "Layout",
    "group.connection": "Connection",
    "group.mail": "Mailbox",
    "group.startup": "Startup",
    "group.evidence": "Observations",
    "group.limits": "Limits",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "Make the world a dependent variable",
    "group.scheduling": "Scheduling",
    "group.cooldown": "Cooldown",
    "group.identity": "Identity",
    "group.storage": "Storage",
    "group.delivery": "Delivery",
    "field.xr-runtime.observationIntervalMs": "Observation interval during execution (ms, 0 = mail only)",
    "field.xr-runtime.observationHistorySeconds": "History window (seconds)",
    "field.xr-runtime.observationHistoryFrames": "Maximum front-camera history frames",
    "field.xr-runtime.observationJpegQuality": "Preview JPEG quality",
    "field.xr-runtime.observationContextWindows": "Visual windows in context",
    "group.home": "Conversation home",
    "field.xr-brand.heroHeadline": "Home headline (blank uses the brand slogan)",
    "field.xr-brand.heroShowBadge": "Show home badge",
    "field.xr-brand.heroBadgeText": "Home badge text (blank uses Preview)",
    "field.xr-brand.heroBackground": "Home background",
    "field.xr-brand.heroBackgroundUrl": "Custom background image URL (blank uses the tile animation)",
    "field.xr-brand.heroBackgroundOpacity": "Background opacity (0–25%)",
    "option.xr-brand.heroBackground.interactive": "Soft animation",
    "option.xr-brand.heroBackground.static": "Static",
    "option.xr-brand.heroBackground.off": "Off",
    "brand.heroBadge": "Preview"
  },
  "zh": {
    "fields": "项参数",
    "save": "保存",
    "saved": "已保存;实时生效",
    "unavailable": "此插件没有在此暴露配置。",
    "loading": "配置加载中…",
    "saveFailed": "保存失败(版本冲突或值不合法)",
    "nothing": "没有可配置字段。",
    "field.overridden": "已覆盖:该行级值遮蔽了 bundle 默认值。",
    "field.reset": "清除覆盖,恢复继承值",
    "field.changed": "已修改,尚未保存",
    "changes": "{n} 处未保存",
    "discard": "放弃修改",
    "rowReset": "整行恢复默认",
    "export": "导出配置",
    "exported": "已复制",
    "field.xr-brand.topBar": "顶部渐变条",
    "field.xr-brand.themePreset": "主题",
    "field.xr-brand.newSessionStyle": "新会话按钮",
    "field.xr-brand.brandTitle": "产品标题",
    "field.xr-brand.brandName": "品牌名",
    "field.xr-brand.slogan": "标语",
    "field.xr-brand.logoUrl": "自定义图标 URL",
    "field.xr-brand.sidebarSide": "侧栏位置",
    "field.xr-brand.contentWidth": "聊天区域宽度",
    "field.xr-preset.timeoutMs": "请求超时（毫秒）",
    "field.xr-preset.cooldownThreshold": "失败冷却阈值",
    "field.xr-preset.personaOverride": "自定义角色指令",
    "field.xr-preset.taskPlanningSkill": "任务规划技能",
    "field.xr-mail.mailHost": "邮箱监听地址",
    "field.xr-mail.mailPort": "邮箱端口",
    "field.xr-mail.brainId": "发件人标识",
    "field.xr-mail.brainUrl": "回邮 URL",
    "field.xr-mail.maxRecords": "保留邮件数",
    "field.xr-mail.maxAttachmentBytes": "附件上限（字节）",
    "field.xr-mail.notify": "桌面通知",
    "field.xr-mail.quietHours": "免打扰时段（HH:MM-HH:MM）",
    "field.xr-mail.hideBelowLevel": "收件箱级别筛选",
    "field.xr-mail.sendTimeoutMs": "投递超时（毫秒）",
    "field.xr-mail.sendRetryCount": "网络重试次数",
    "field.xr-cerebellum.cerebellumUrl": "平台 URL",
    "field.xr-cerebellum.controlUrl": "控制面 URL",
    "field.xr-cerebellum.probeTimeoutMs": "探测超时（毫秒）",
    "field.xr-cerebellum.healthCheckMs": "健康检查间隔（毫秒，0 = 关闭）",
    "field.xr-cerebellum.mcpUrl": "MCP URL",
    "field.xr-cerebellum.serviceEnabled": "任务启动入口",
    "field.xr-cerebellum.sessionIdPrefix": "会话 ID 前缀",
    "field.xr-cerebellum.maxPromptChars": "提示词上限（字符）",
    "field.xr-cerebellum.healthRoute": "就绪检查入口",
    "field.xr-cerebellum.productLabel": "产品标识",
    "field.xr-fast-fly.enabled": "快飞",
    "field.xr-fast-fly.cerebellumUrl": "覆盖平台 URL",
    "field.xr-fast-fly.startupProvider": "启动提供方（inherit = 当前）",
    "field.xr-fast-fly.startupModel": "启动模型（inherit = 当前）",
    "field.xr-fast-fly.reasoningEffort": "启动思考档位",
    "field.xr-fast-fly.startupMaxTokens": "启动输出 token 上限",
    "field.xr-fast-fly.startupTimeoutMs": "启动超时（毫秒）",
    "field.xr-fast-fly.requestTimeoutMs": "读取超时（毫秒）",
    "field.xr-fast-fly.hedgeEnabled": "竞争请求",
    "field.xr-fast-fly.hedgeAfterMs": "竞争请求延迟（毫秒）",
    "field.xr-fast-fly.stateMaxAgeMs": "状态有效期（毫秒）",
    "field.xr-fast-fly.imageMaxAgeMs": "图像有效期（毫秒）",
    "field.xr-fast-fly.captureMaxSkewMs": "采集时间差上限（毫秒）",
    "field.xr-fast-fly.maxPlanSteps": "队列长度上限",
    "field.xr-fast-fly.requiredStreams": "必需相机流",
    "field.xr-fast-fly.sceneRules": "现场约束",
    "field.xr-runtime.cerebellumUrl": "平台 URL",
    "field.xr-runtime.controlUrl": "控制面 URL",
    "field.xr-runtime.cerebellumCaCertPath": "CA 证书路径",
    "field.xr-runtime.tlsVerify": "TLS 校验",
    "field.xr-runtime.mcpPath": "MCP 路径",
    "field.xr-runtime.toolAllowlist": "允许的工具（留空 = 全部）",
    "field.xr-runtime.toolDenylist": "禁用的工具",
    "field.xr-runtime.cooldownThreshold": "失败冷却阈值",
    "field.xr-runtime.statePollMs": "状态间隔（毫秒）",
    "field.xr-runtime.timeoutMs": "请求超时（毫秒）",
    "option.xr-brand.themePreset.blue-pink": "蓝粉",
    "option.xr-brand.themePreset.blue": "纯蓝",
    "option.xr-brand.themePreset.mono": "墨色",
    "option.xr-brand.newSessionStyle.gradient": "渐变",
    "option.xr-brand.newSessionStyle.flat": "素面",
    "option.xr-brand.sidebarSide.left": "左侧",
    "option.xr-brand.sidebarSide.right": "右侧",
    "option.xr-brand.contentWidth.auto": "自动",
    "option.xr-brand.contentWidth.narrow": "窄 760",
    "option.xr-brand.contentWidth.wide": "宽 920",
    "option.xr-brand.contentWidth.full": "全宽 1120",
    "option.xr-mail.notify.off": "关闭",
    "option.xr-mail.notify.level1": "仅急件",
    "option.xr-mail.notify.all": "全部",
    "option.xr-mail.hideBelowLevel.none": "全显示",
    "option.xr-mail.hideBelowLevel.level1": "只看级别 1",
    "option.xr-mail.hideBelowLevel.wake": "级别 1 和 2",
    "option.xr-fast-fly.reasoningEffort.off": "关闭思考",
    "option.xr-fast-fly.reasoningEffort.low": "低",
    "group.brand": "品牌",
    "group.appearance": "外观",
    "group.layout": "布局",
    "group.connection": "连接",
    "group.mail": "邮箱",
    "group.startup": "快启动",
    "group.evidence": "观测",
    "group.limits": "限制",
    "brand.name": "自变量机器人 XR-Harness",
    "brand.slogan": "让世界成为因变量",
    "group.scheduling": "调度",
    "group.cooldown": "冷却",
    "group.identity": "身份",
    "group.storage": "存储",
    "group.delivery": "投递",
    "field.xr-runtime.observationIntervalMs": "执行中观测间隔（毫秒，0 = 仅邮件唤醒）",
    "field.xr-runtime.observationHistorySeconds": "回看窗口（秒）",
    "field.xr-runtime.observationHistoryFrames": "前视历史画面数量上限",
    "field.xr-runtime.observationJpegQuality": "预览 JPEG 质量",
    "field.xr-runtime.observationContextWindows": "上下文视觉窗口数",
    "group.home": "会话首页",
    "field.xr-brand.heroHeadline": "首页标语（留空使用品牌标语）",
    "field.xr-brand.heroShowBadge": "显示首页标签",
    "field.xr-brand.heroBadgeText": "首页标签文字（留空显示「预览版」）",
    "field.xr-brand.heroBackground": "首页背景",
    "field.xr-brand.heroBackgroundUrl": "自定义背景图片 URL（留空使用渐变色块）",
    "field.xr-brand.heroBackgroundOpacity": "背景不透明度（0–25%）",
    "option.xr-brand.heroBackground.interactive": "轻柔动效",
    "option.xr-brand.heroBackground.static": "静态",
    "option.xr-brand.heroBackground.off": "关闭",
    "brand.heroBadge": "预览版"
  },
  "ja": {
    "fields": "項目",
    "save": "保存",
    "saved": "保存済み、即時反映",
    "unavailable": "このプラグインには設定項目がありません。",
    "loading": "設定を読み込み中…",
    "saveFailed": "保存失敗（バージョン競合または不正な値）",
    "nothing": "設定可能な項目はありません。",
    "field.overridden": "上書き済み：この行の値がバンドルの既定値より優先されます。",
    "field.reset": "上書きを削除して継承値に戻す",
    "field.changed": "変更済み、未保存",
    "changes": "未保存の変更：{n}",
    "discard": "変更を破棄",
    "rowReset": "すべて既定値に戻す",
    "export": "設定をコピー",
    "exported": "コピー済み",
    "field.xr-brand.topBar": "上部グラデーションバー",
    "field.xr-brand.themePreset": "テーマ",
    "field.xr-brand.newSessionStyle": "新規チャットボタン",
    "field.xr-brand.brandTitle": "製品タイトル",
    "field.xr-brand.brandName": "ブランド名",
    "field.xr-brand.slogan": "スローガン",
    "field.xr-brand.logoUrl": "カスタムロゴ URL",
    "field.xr-brand.sidebarSide": "サイドバーの位置",
    "field.xr-brand.contentWidth": "チャットの幅",
    "field.xr-preset.timeoutMs": "要求タイムアウト（ms）",
    "field.xr-preset.cooldownThreshold": "連続失敗の制限",
    "field.xr-preset.personaOverride": "カスタム役割指示",
    "field.xr-preset.taskPlanningSkill": "タスク計画スキル",
    "field.xr-mail.mailHost": "メール待受ホスト",
    "field.xr-mail.mailPort": "メールポート",
    "field.xr-mail.brainId": "送信者識別子",
    "field.xr-mail.brainUrl": "返信先 URL",
    "field.xr-mail.maxRecords": "保持メール数",
    "field.xr-mail.maxAttachmentBytes": "添付上限（バイト）",
    "field.xr-mail.notify": "デスクトップ通知",
    "field.xr-mail.quietHours": "通知停止時間（HH:MM-HH:MM）",
    "field.xr-mail.hideBelowLevel": "受信レベルフィルター",
    "field.xr-mail.sendTimeoutMs": "配信タイムアウト（ms）",
    "field.xr-mail.sendRetryCount": "ネットワーク再試行",
    "field.xr-cerebellum.cerebellumUrl": "プラットフォーム URL",
    "field.xr-cerebellum.controlUrl": "制御 URL",
    "field.xr-cerebellum.probeTimeoutMs": "確認タイムアウト（ms）",
    "field.xr-cerebellum.healthCheckMs": "定期確認間隔（ms、0＝無効）",
    "field.xr-cerebellum.mcpUrl": "MCP URL",
    "field.xr-cerebellum.serviceEnabled": "タスク開始エンドポイント",
    "field.xr-cerebellum.sessionIdPrefix": "セッション ID 接頭辞",
    "field.xr-cerebellum.maxPromptChars": "プロンプト上限（文字）",
    "field.xr-cerebellum.healthRoute": "準備状態エンドポイント",
    "field.xr-cerebellum.productLabel": "製品識別子",
    "field.xr-fast-fly.enabled": "快飛",
    "field.xr-fast-fly.cerebellumUrl": "プラットフォーム URL 上書き",
    "field.xr-fast-fly.startupProvider": "起動プロバイダー（inherit＝現在）",
    "field.xr-fast-fly.startupModel": "起動モデル（inherit＝現在）",
    "field.xr-fast-fly.reasoningEffort": "起動時の思考",
    "field.xr-fast-fly.startupMaxTokens": "起動出力トークン上限",
    "field.xr-fast-fly.startupTimeoutMs": "起動タイムアウト（ms）",
    "field.xr-fast-fly.requestTimeoutMs": "読み取りタイムアウト（ms）",
    "field.xr-fast-fly.hedgeEnabled": "競合リクエスト",
    "field.xr-fast-fly.hedgeAfterMs": "競合リクエスト遅延（ms）",
    "field.xr-fast-fly.stateMaxAgeMs": "状態の有効期間（ms）",
    "field.xr-fast-fly.imageMaxAgeMs": "画像の有効期間（ms）",
    "field.xr-fast-fly.captureMaxSkewMs": "最大取得時間差（ms）",
    "field.xr-fast-fly.maxPlanSteps": "最大キュー長",
    "field.xr-fast-fly.requiredStreams": "必須カメラストリーム",
    "field.xr-fast-fly.sceneRules": "現場の制約",
    "field.xr-runtime.cerebellumUrl": "プラットフォーム URL",
    "field.xr-runtime.controlUrl": "制御 URL",
    "field.xr-runtime.cerebellumCaCertPath": "CA 証明書パス",
    "field.xr-runtime.tlsVerify": "TLS 検証",
    "field.xr-runtime.mcpPath": "MCP パス",
    "field.xr-runtime.toolAllowlist": "許可ツール（空＝すべて）",
    "field.xr-runtime.toolDenylist": "禁止ツール",
    "field.xr-runtime.cooldownThreshold": "連続失敗の制限",
    "field.xr-runtime.statePollMs": "状態間隔（ms）",
    "field.xr-runtime.timeoutMs": "要求タイムアウト（ms）",
    "option.xr-brand.themePreset.blue-pink": "青とピンク",
    "option.xr-brand.themePreset.blue": "青",
    "option.xr-brand.themePreset.mono": "モノクロ",
    "option.xr-brand.newSessionStyle.gradient": "グラデーション",
    "option.xr-brand.newSessionStyle.flat": "フラット",
    "option.xr-brand.sidebarSide.left": "左",
    "option.xr-brand.sidebarSide.right": "右",
    "option.xr-brand.contentWidth.auto": "自動",
    "option.xr-brand.contentWidth.narrow": "狭い · 760",
    "option.xr-brand.contentWidth.wide": "広い · 920",
    "option.xr-brand.contentWidth.full": "全幅 · 1120",
    "option.xr-mail.notify.off": "オフ",
    "option.xr-mail.notify.level1": "緊急のみ",
    "option.xr-mail.notify.all": "すべて",
    "option.xr-mail.hideBelowLevel.none": "すべて表示",
    "option.xr-mail.hideBelowLevel.level1": "緊急のみ",
    "option.xr-mail.hideBelowLevel.wake": "レベル 1 と 2",
    "option.xr-fast-fly.reasoningEffort.off": "オフ",
    "option.xr-fast-fly.reasoningEffort.low": "低",
    "group.brand": "ブランド",
    "group.appearance": "外観",
    "group.layout": "レイアウト",
    "group.connection": "接続",
    "group.mail": "メールボックス",
    "group.startup": "起動",
    "group.evidence": "観測",
    "group.limits": "制限",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "世界を従属変数に",
    "group.scheduling": "スケジュール",
    "group.cooldown": "クールダウン",
    "group.identity": "識別情報",
    "group.storage": "保存",
    "group.delivery": "配信",
    "field.xr-runtime.observationIntervalMs": "実行中の観測間隔（ミリ秒、0 = メールのみ）",
    "field.xr-runtime.observationHistorySeconds": "履歴の時間幅（秒）",
    "field.xr-runtime.observationHistoryFrames": "正面カメラ履歴の最大フレーム数",
    "field.xr-runtime.observationJpegQuality": "プレビュー JPEG 品質",
    "field.xr-runtime.observationContextWindows": "コンテキスト内の視覚ウィンドウ数",
    "group.home": "会話ホーム",
    "field.xr-brand.heroHeadline": "ホームの見出し（空欄ならブランドのスローガン）",
    "field.xr-brand.heroShowBadge": "ホームのバッジを表示",
    "field.xr-brand.heroBadgeText": "バッジの文字（空欄ならプレビュー）",
    "field.xr-brand.heroBackground": "ホームの背景",
    "field.xr-brand.heroBackgroundUrl": "背景画像 URL（空欄ならグラデーションタイル）",
    "field.xr-brand.heroBackgroundOpacity": "背景の不透明度（0～25%）",
    "option.xr-brand.heroBackground.interactive": "穏やかなアニメーション",
    "option.xr-brand.heroBackground.static": "静止",
    "option.xr-brand.heroBackground.off": "オフ",
    "brand.heroBadge": "プレビュー"
  },
  "es": {
    "fields": "parámetros",
    "save": "Guardar",
    "saved": "Guardado; se aplica al instante",
    "unavailable": "Este complemento no tiene configuración aquí.",
    "loading": "Cargando configuración…",
    "saveFailed": "Error al guardar (conflicto de versión o valor no válido)",
    "nothing": "No hay campos configurables.",
    "field.overridden": "Anulado: el valor de esta fila sustituye al valor del paquete.",
    "field.reset": "Quitar anulación y restaurar el valor heredado",
    "field.changed": "Modificado, sin guardar",
    "changes": "Cambios sin guardar: {n}",
    "discard": "Descartar cambios",
    "rowReset": "Restaurar valores predeterminados",
    "export": "Copiar configuración",
    "exported": "Copiado",
    "field.xr-brand.topBar": "Barra superior degradada",
    "field.xr-brand.themePreset": "Tema",
    "field.xr-brand.newSessionStyle": "Botón de nuevo chat",
    "field.xr-brand.brandTitle": "Título del producto",
    "field.xr-brand.brandName": "Nombre de marca",
    "field.xr-brand.slogan": "Eslogan",
    "field.xr-brand.logoUrl": "URL del logotipo personalizado",
    "field.xr-brand.sidebarSide": "Posición de la barra lateral",
    "field.xr-brand.contentWidth": "Ancho del chat",
    "field.xr-preset.timeoutMs": "Tiempo de espera de solicitud (ms)",
    "field.xr-preset.cooldownThreshold": "Umbral de pausa por fallos",
    "field.xr-preset.personaOverride": "Rol personalizado",
    "field.xr-preset.taskPlanningSkill": "Habilidad de planificación",
    "field.xr-mail.mailHost": "Host del buzón",
    "field.xr-mail.mailPort": "Puerto del buzón",
    "field.xr-mail.brainId": "Identidad del remitente",
    "field.xr-mail.brainUrl": "URL de respuesta",
    "field.xr-mail.maxRecords": "Mensajes conservados",
    "field.xr-mail.maxAttachmentBytes": "Límite de adjuntos (bytes)",
    "field.xr-mail.notify": "Notificaciones de escritorio",
    "field.xr-mail.quietHours": "Horario silencioso (HH:MM-HH:MM)",
    "field.xr-mail.hideBelowLevel": "Filtro de nivel de entrada",
    "field.xr-mail.sendTimeoutMs": "Tiempo de espera de entrega (ms)",
    "field.xr-mail.sendRetryCount": "Reintentos de red",
    "field.xr-cerebellum.cerebellumUrl": "URL de plataforma",
    "field.xr-cerebellum.controlUrl": "URL de control",
    "field.xr-cerebellum.probeTimeoutMs": "Tiempo de espera de prueba (ms)",
    "field.xr-cerebellum.healthCheckMs": "Intervalo de comprobación (ms, 0 = desactivado)",
    "field.xr-cerebellum.mcpUrl": "URL de MCP",
    "field.xr-cerebellum.serviceEnabled": "Punto de inicio de tareas",
    "field.xr-cerebellum.sessionIdPrefix": "Prefijo del ID de sesión",
    "field.xr-cerebellum.maxPromptChars": "Límite de instrucciones (caracteres)",
    "field.xr-cerebellum.healthRoute": "Punto de comprobación de disponibilidad",
    "field.xr-cerebellum.productLabel": "Identificador de producto",
    "field.xr-fast-fly.enabled": "Vuelo rápido",
    "field.xr-fast-fly.cerebellumUrl": "Sustitución de URL de plataforma",
    "field.xr-fast-fly.startupProvider": "Proveedor inicial (inherit = actual)",
    "field.xr-fast-fly.startupModel": "Modelo inicial (inherit = actual)",
    "field.xr-fast-fly.reasoningEffort": "Razonamiento inicial",
    "field.xr-fast-fly.startupMaxTokens": "Tokens de salida iniciales",
    "field.xr-fast-fly.startupTimeoutMs": "Tiempo de espera inicial (ms)",
    "field.xr-fast-fly.requestTimeoutMs": "Tiempo de espera de lectura (ms)",
    "field.xr-fast-fly.hedgeEnabled": "Solicitud competidora",
    "field.xr-fast-fly.hedgeAfterMs": "Retraso de solicitud competidora (ms)",
    "field.xr-fast-fly.stateMaxAgeMs": "Antigüedad máxima del estado (ms)",
    "field.xr-fast-fly.imageMaxAgeMs": "Antigüedad máxima de imagen (ms)",
    "field.xr-fast-fly.captureMaxSkewMs": "Desfase máximo de captura (ms)",
    "field.xr-fast-fly.maxPlanSteps": "Longitud máxima de cola",
    "field.xr-fast-fly.requiredStreams": "Flujos de cámara requeridos",
    "field.xr-fast-fly.sceneRules": "Restricciones del sitio",
    "field.xr-runtime.cerebellumUrl": "URL de plataforma",
    "field.xr-runtime.controlUrl": "URL de control",
    "field.xr-runtime.cerebellumCaCertPath": "Ruta del certificado CA",
    "field.xr-runtime.tlsVerify": "Verificación TLS",
    "field.xr-runtime.mcpPath": "Ruta de MCP",
    "field.xr-runtime.toolAllowlist": "Herramientas permitidas (vacío = todas)",
    "field.xr-runtime.toolDenylist": "Herramientas bloqueadas",
    "field.xr-runtime.cooldownThreshold": "Umbral de pausa por fallos",
    "field.xr-runtime.statePollMs": "Intervalo de estado (ms)",
    "field.xr-runtime.timeoutMs": "Tiempo de espera de solicitud (ms)",
    "option.xr-brand.themePreset.blue-pink": "Azul y rosa",
    "option.xr-brand.themePreset.blue": "Azul",
    "option.xr-brand.themePreset.mono": "Monocromo",
    "option.xr-brand.newSessionStyle.gradient": "Degradado",
    "option.xr-brand.newSessionStyle.flat": "Plano",
    "option.xr-brand.sidebarSide.left": "Izquierda",
    "option.xr-brand.sidebarSide.right": "Derecha",
    "option.xr-brand.contentWidth.auto": "Automático",
    "option.xr-brand.contentWidth.narrow": "Estrecho · 760",
    "option.xr-brand.contentWidth.wide": "Ancho · 920",
    "option.xr-brand.contentWidth.full": "Ancho completo · 1120",
    "option.xr-mail.notify.off": "Desactivado",
    "option.xr-mail.notify.level1": "Solo urgentes",
    "option.xr-mail.notify.all": "Todos",
    "option.xr-mail.hideBelowLevel.none": "Mostrar todos",
    "option.xr-mail.hideBelowLevel.level1": "Solo urgentes",
    "option.xr-mail.hideBelowLevel.wake": "Niveles 1 y 2",
    "option.xr-fast-fly.reasoningEffort.off": "Desactivado",
    "option.xr-fast-fly.reasoningEffort.low": "Bajo",
    "group.brand": "Marca",
    "group.appearance": "Apariencia",
    "group.layout": "Diseño",
    "group.connection": "Conexión",
    "group.mail": "Buzón",
    "group.startup": "Inicio",
    "group.evidence": "Observaciones",
    "group.limits": "Límites",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "Haz del mundo una variable dependiente",
    "group.scheduling": "Programación",
    "group.cooldown": "Pausa",
    "group.identity": "Identidad",
    "group.storage": "Almacenamiento",
    "group.delivery": "Entrega",
    "field.xr-runtime.observationIntervalMs": "Intervalo de observación durante la ejecución (ms, 0 = solo correo)",
    "field.xr-runtime.observationHistorySeconds": "Ventana de historial (segundos)",
    "field.xr-runtime.observationHistoryFrames": "Máximo de fotogramas históricos de la cámara frontal",
    "field.xr-runtime.observationJpegQuality": "Calidad JPEG de vista previa",
    "field.xr-runtime.observationContextWindows": "Ventanas visuales en contexto",
    "group.home": "Inicio de conversación",
    "field.xr-brand.heroHeadline": "Titular de inicio (vacío: eslogan de la marca)",
    "field.xr-brand.heroShowBadge": "Mostrar la etiqueta de inicio",
    "field.xr-brand.heroBadgeText": "Texto de la etiqueta (vacío: Vista previa)",
    "field.xr-brand.heroBackground": "Fondo de inicio",
    "field.xr-brand.heroBackgroundUrl": "URL de imagen de fondo (vacía: mosaico animado)",
    "field.xr-brand.heroBackgroundOpacity": "Opacidad del fondo (0–25 %)",
    "option.xr-brand.heroBackground.interactive": "Animación suave",
    "option.xr-brand.heroBackground.static": "Estático",
    "option.xr-brand.heroBackground.off": "Desactivado",
    "brand.heroBadge": "Vista previa"
  },
  "fr": {
    "fields": "paramètres",
    "save": "Enregistrer",
    "saved": "Enregistré ; appliqué immédiatement",
    "unavailable": "Cette extension n’expose aucun réglage ici.",
    "loading": "Chargement de la configuration…",
    "saveFailed": "Échec de l’enregistrement (conflit de version ou valeur incorrecte)",
    "nothing": "Aucun champ configurable.",
    "field.overridden": "Remplacé : la valeur de cette ligne prime sur celle du paquet.",
    "field.reset": "Supprimer le remplacement et rétablir la valeur héritée",
    "field.changed": "Modifié, non enregistré",
    "changes": "Modifications non enregistrées : {n}",
    "discard": "Ignorer les modifications",
    "rowReset": "Rétablir tous les réglages par défaut",
    "export": "Copier la configuration",
    "exported": "Copié",
    "field.xr-brand.topBar": "Barre supérieure en dégradé",
    "field.xr-brand.themePreset": "Thème",
    "field.xr-brand.newSessionStyle": "Bouton de nouveau chat",
    "field.xr-brand.brandTitle": "Titre du produit",
    "field.xr-brand.brandName": "Nom de marque",
    "field.xr-brand.slogan": "Slogan",
    "field.xr-brand.logoUrl": "URL du logo personnalisé",
    "field.xr-brand.sidebarSide": "Position de la barre latérale",
    "field.xr-brand.contentWidth": "Largeur du chat",
    "field.xr-preset.timeoutMs": "Délai de requête (ms)",
    "field.xr-preset.cooldownThreshold": "Seuil de pause après échecs",
    "field.xr-preset.personaOverride": "Rôle personnalisé",
    "field.xr-preset.taskPlanningSkill": "Compétence de planification",
    "field.xr-mail.mailHost": "Hôte de messagerie",
    "field.xr-mail.mailPort": "Port de messagerie",
    "field.xr-mail.brainId": "Identité de l’expéditeur",
    "field.xr-mail.brainUrl": "URL de réponse",
    "field.xr-mail.maxRecords": "Messages conservés",
    "field.xr-mail.maxAttachmentBytes": "Limite des pièces jointes (octets)",
    "field.xr-mail.notify": "Notifications du bureau",
    "field.xr-mail.quietHours": "Heures silencieuses (HH:MM-HH:MM)",
    "field.xr-mail.hideBelowLevel": "Filtre de niveau de réception",
    "field.xr-mail.sendTimeoutMs": "Délai de distribution (ms)",
    "field.xr-mail.sendRetryCount": "Nouvelles tentatives réseau",
    "field.xr-cerebellum.cerebellumUrl": "URL de la plateforme",
    "field.xr-cerebellum.controlUrl": "URL de contrôle",
    "field.xr-cerebellum.probeTimeoutMs": "Délai de vérification (ms)",
    "field.xr-cerebellum.healthCheckMs": "Intervalle de contrôle (ms, 0 = désactivé)",
    "field.xr-cerebellum.mcpUrl": "URL MCP",
    "field.xr-cerebellum.serviceEnabled": "Point de lancement des tâches",
    "field.xr-cerebellum.sessionIdPrefix": "Préfixe d’ID de session",
    "field.xr-cerebellum.maxPromptChars": "Limite du prompt (caractères)",
    "field.xr-cerebellum.healthRoute": "Point de contrôle de disponibilité",
    "field.xr-cerebellum.productLabel": "Identifiant du produit",
    "field.xr-fast-fly.enabled": "Vol rapide",
    "field.xr-fast-fly.cerebellumUrl": "Remplacement de l’URL de plateforme",
    "field.xr-fast-fly.startupProvider": "Fournisseur initial (inherit = actuel)",
    "field.xr-fast-fly.startupModel": "Modèle initial (inherit = actuel)",
    "field.xr-fast-fly.reasoningEffort": "Raisonnement initial",
    "field.xr-fast-fly.startupMaxTokens": "Tokens de sortie initiaux",
    "field.xr-fast-fly.startupTimeoutMs": "Délai de démarrage (ms)",
    "field.xr-fast-fly.requestTimeoutMs": "Délai de lecture (ms)",
    "field.xr-fast-fly.hedgeEnabled": "Requête concurrente",
    "field.xr-fast-fly.hedgeAfterMs": "Retard de requête concurrente (ms)",
    "field.xr-fast-fly.stateMaxAgeMs": "Âge maximal de l’état (ms)",
    "field.xr-fast-fly.imageMaxAgeMs": "Âge maximal de l’image (ms)",
    "field.xr-fast-fly.captureMaxSkewMs": "Écart maximal de capture (ms)",
    "field.xr-fast-fly.maxPlanSteps": "Longueur maximale de file",
    "field.xr-fast-fly.requiredStreams": "Flux de caméra requis",
    "field.xr-fast-fly.sceneRules": "Contraintes du site",
    "field.xr-runtime.cerebellumUrl": "URL de la plateforme",
    "field.xr-runtime.controlUrl": "URL de contrôle",
    "field.xr-runtime.cerebellumCaCertPath": "Chemin du certificat CA",
    "field.xr-runtime.tlsVerify": "Vérification TLS",
    "field.xr-runtime.mcpPath": "Chemin MCP",
    "field.xr-runtime.toolAllowlist": "Outils autorisés (vide = tous)",
    "field.xr-runtime.toolDenylist": "Outils bloqués",
    "field.xr-runtime.cooldownThreshold": "Seuil de pause après échecs",
    "field.xr-runtime.statePollMs": "Intervalle d’état (ms)",
    "field.xr-runtime.timeoutMs": "Délai de requête (ms)",
    "option.xr-brand.themePreset.blue-pink": "Bleu et rose",
    "option.xr-brand.themePreset.blue": "Bleu",
    "option.xr-brand.themePreset.mono": "Monochrome",
    "option.xr-brand.newSessionStyle.gradient": "Dégradé",
    "option.xr-brand.newSessionStyle.flat": "Uni",
    "option.xr-brand.sidebarSide.left": "Gauche",
    "option.xr-brand.sidebarSide.right": "Droite",
    "option.xr-brand.contentWidth.auto": "Automatique",
    "option.xr-brand.contentWidth.narrow": "Étroit · 760",
    "option.xr-brand.contentWidth.wide": "Large · 920",
    "option.xr-brand.contentWidth.full": "Pleine largeur · 1120",
    "option.xr-mail.notify.off": "Désactivé",
    "option.xr-mail.notify.level1": "Urgents uniquement",
    "option.xr-mail.notify.all": "Tous",
    "option.xr-mail.hideBelowLevel.none": "Tout afficher",
    "option.xr-mail.hideBelowLevel.level1": "Urgents uniquement",
    "option.xr-mail.hideBelowLevel.wake": "Niveaux 1 et 2",
    "option.xr-fast-fly.reasoningEffort.off": "Désactivé",
    "option.xr-fast-fly.reasoningEffort.low": "Faible",
    "group.brand": "Marque",
    "group.appearance": "Apparence",
    "group.layout": "Disposition",
    "group.connection": "Connexion",
    "group.mail": "Messagerie",
    "group.startup": "Démarrage",
    "group.evidence": "Observations",
    "group.limits": "Limites",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "Faites du monde une variable dépendante",
    "group.scheduling": "Planification",
    "group.cooldown": "Pause",
    "group.identity": "Identité",
    "group.storage": "Stockage",
    "group.delivery": "Distribution",
    "field.xr-runtime.observationIntervalMs": "Intervalle d’observation pendant l’exécution (ms, 0 = courrier seul)",
    "field.xr-runtime.observationHistorySeconds": "Fenêtre d’historique (secondes)",
    "field.xr-runtime.observationHistoryFrames": "Nombre maximal d’images historiques de la caméra avant",
    "field.xr-runtime.observationJpegQuality": "Qualité JPEG des aperçus",
    "field.xr-runtime.observationContextWindows": "Fenêtres visuelles en contexte",
    "group.home": "Accueil de la conversation",
    "field.xr-brand.heroHeadline": "Titre d’accueil (vide : slogan de la marque)",
    "field.xr-brand.heroShowBadge": "Afficher le badge d’accueil",
    "field.xr-brand.heroBadgeText": "Texte du badge (vide : Aperçu)",
    "field.xr-brand.heroBackground": "Arrière-plan d’accueil",
    "field.xr-brand.heroBackgroundUrl": "URL de l’image de fond (vide : mosaïque animée)",
    "field.xr-brand.heroBackgroundOpacity": "Opacité du fond (0 à 25 %)",
    "option.xr-brand.heroBackground.interactive": "Animation douce",
    "option.xr-brand.heroBackground.static": "Statique",
    "option.xr-brand.heroBackground.off": "Désactivé",
    "brand.heroBadge": "Aperçu"
  },
  "de": {
    "fields": "Parameter",
    "save": "Speichern",
    "saved": "Gespeichert; sofort wirksam",
    "unavailable": "Dieses Plugin bietet hier keine Einstellungen.",
    "loading": "Konfiguration wird geladen…",
    "saveFailed": "Speichern fehlgeschlagen (Versionskonflikt oder ungültiger Wert)",
    "nothing": "Keine konfigurierbaren Felder.",
    "field.overridden": "Überschrieben: Dieser Zeilenwert ersetzt den Paketstandard.",
    "field.reset": "Überschreibung löschen und geerbten Wert wiederherstellen",
    "field.changed": "Geändert, noch nicht gespeichert",
    "changes": "Ungespeicherte Änderungen: {n}",
    "discard": "Änderungen verwerfen",
    "rowReset": "Alle Standardwerte wiederherstellen",
    "export": "Konfiguration kopieren",
    "exported": "Kopiert",
    "field.xr-brand.topBar": "Obere Verlaufsleiste",
    "field.xr-brand.themePreset": "Design",
    "field.xr-brand.newSessionStyle": "Schaltfläche für neuen Chat",
    "field.xr-brand.brandTitle": "Produkttitel",
    "field.xr-brand.brandName": "Markenname",
    "field.xr-brand.slogan": "Slogan",
    "field.xr-brand.logoUrl": "Eigene Logo-URL",
    "field.xr-brand.sidebarSide": "Position der Seitenleiste",
    "field.xr-brand.contentWidth": "Chatbreite",
    "field.xr-preset.timeoutMs": "Anfragezeitlimit (ms)",
    "field.xr-preset.cooldownThreshold": "Fehlerschwelle für Pause",
    "field.xr-preset.personaOverride": "Eigene Rollenbeschreibung",
    "field.xr-preset.taskPlanningSkill": "Aufgabenplanungsskill",
    "field.xr-mail.mailHost": "Postfachhost",
    "field.xr-mail.mailPort": "Postfachport",
    "field.xr-mail.brainId": "Absenderidentität",
    "field.xr-mail.brainUrl": "Antwort-URL",
    "field.xr-mail.maxRecords": "Aufbewahrte Nachrichten",
    "field.xr-mail.maxAttachmentBytes": "Anhangslimit (Bytes)",
    "field.xr-mail.notify": "Desktopbenachrichtigungen",
    "field.xr-mail.quietHours": "Ruhezeiten (HH:MM-HH:MM)",
    "field.xr-mail.hideBelowLevel": "Eingangsstufenfilter",
    "field.xr-mail.sendTimeoutMs": "Zustellungszeitlimit (ms)",
    "field.xr-mail.sendRetryCount": "Netzwerkwiederholungen",
    "field.xr-cerebellum.cerebellumUrl": "Plattform-URL",
    "field.xr-cerebellum.controlUrl": "Steuerungs-URL",
    "field.xr-cerebellum.probeTimeoutMs": "Prüfzeitlimit (ms)",
    "field.xr-cerebellum.healthCheckMs": "Prüfintervall (ms, 0 = aus)",
    "field.xr-cerebellum.mcpUrl": "MCP-URL",
    "field.xr-cerebellum.serviceEnabled": "Aufgabenstart-Endpunkt",
    "field.xr-cerebellum.sessionIdPrefix": "Sitzungs-ID-Präfix",
    "field.xr-cerebellum.maxPromptChars": "Promptlimit (Zeichen)",
    "field.xr-cerebellum.healthRoute": "Bereitschafts-Endpunkt",
    "field.xr-cerebellum.productLabel": "Produktkennung",
    "field.xr-fast-fly.enabled": "Schnellflug",
    "field.xr-fast-fly.cerebellumUrl": "Plattform-URL überschreiben",
    "field.xr-fast-fly.startupProvider": "Startanbieter (inherit = aktuell)",
    "field.xr-fast-fly.startupModel": "Startmodell (inherit = aktuell)",
    "field.xr-fast-fly.reasoningEffort": "Startdenken",
    "field.xr-fast-fly.startupMaxTokens": "Ausgabetokens beim Start",
    "field.xr-fast-fly.startupTimeoutMs": "Startzeitlimit (ms)",
    "field.xr-fast-fly.requestTimeoutMs": "Lesezeitlimit (ms)",
    "field.xr-fast-fly.hedgeEnabled": "Konkurrierende Anfrage",
    "field.xr-fast-fly.hedgeAfterMs": "Verzögerung der konkurrierenden Anfrage (ms)",
    "field.xr-fast-fly.stateMaxAgeMs": "Maximales Zustandsalter (ms)",
    "field.xr-fast-fly.imageMaxAgeMs": "Maximales Bildalter (ms)",
    "field.xr-fast-fly.captureMaxSkewMs": "Maximaler Aufnahmeversatz (ms)",
    "field.xr-fast-fly.maxPlanSteps": "Maximale Warteschlangenlänge",
    "field.xr-fast-fly.requiredStreams": "Erforderliche Kamerastreams",
    "field.xr-fast-fly.sceneRules": "Standortvorgaben",
    "field.xr-runtime.cerebellumUrl": "Plattform-URL",
    "field.xr-runtime.controlUrl": "Steuerungs-URL",
    "field.xr-runtime.cerebellumCaCertPath": "CA-Zertifikatspfad",
    "field.xr-runtime.tlsVerify": "TLS-Prüfung",
    "field.xr-runtime.mcpPath": "MCP-Pfad",
    "field.xr-runtime.toolAllowlist": "Erlaubte Werkzeuge (leer = alle)",
    "field.xr-runtime.toolDenylist": "Gesperrte Werkzeuge",
    "field.xr-runtime.cooldownThreshold": "Fehlerschwelle für Pause",
    "field.xr-runtime.statePollMs": "Zustandsintervall (ms)",
    "field.xr-runtime.timeoutMs": "Anfragezeitlimit (ms)",
    "option.xr-brand.themePreset.blue-pink": "Blau und Rosa",
    "option.xr-brand.themePreset.blue": "Blau",
    "option.xr-brand.themePreset.mono": "Monochrom",
    "option.xr-brand.newSessionStyle.gradient": "Verlauf",
    "option.xr-brand.newSessionStyle.flat": "Einfarbig",
    "option.xr-brand.sidebarSide.left": "Links",
    "option.xr-brand.sidebarSide.right": "Rechts",
    "option.xr-brand.contentWidth.auto": "Automatisch",
    "option.xr-brand.contentWidth.narrow": "Schmal · 760",
    "option.xr-brand.contentWidth.wide": "Breit · 920",
    "option.xr-brand.contentWidth.full": "Volle Breite · 1120",
    "option.xr-mail.notify.off": "Aus",
    "option.xr-mail.notify.level1": "Nur dringend",
    "option.xr-mail.notify.all": "Alle",
    "option.xr-mail.hideBelowLevel.none": "Alle anzeigen",
    "option.xr-mail.hideBelowLevel.level1": "Nur dringend",
    "option.xr-mail.hideBelowLevel.wake": "Stufen 1 und 2",
    "option.xr-fast-fly.reasoningEffort.off": "Aus",
    "option.xr-fast-fly.reasoningEffort.low": "Niedrig",
    "group.brand": "Marke",
    "group.appearance": "Darstellung",
    "group.layout": "Layout",
    "group.connection": "Verbindung",
    "group.mail": "Postfach",
    "group.startup": "Start",
    "group.evidence": "Beobachtungen",
    "group.limits": "Grenzen",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "Die Welt zur abhängigen Variable machen",
    "group.scheduling": "Zeitplanung",
    "group.cooldown": "Abkühlung",
    "group.identity": "Identität",
    "group.storage": "Speicher",
    "group.delivery": "Zustellung",
    "field.xr-runtime.observationIntervalMs": "Beobachtungsintervall während der Ausführung (ms, 0 = nur Post)",
    "field.xr-runtime.observationHistorySeconds": "Verlaufsfenster (Sekunden)",
    "field.xr-runtime.observationHistoryFrames": "Maximale Anzahl historischer Frontkamerabilder",
    "field.xr-runtime.observationJpegQuality": "JPEG-Vorschauqualität",
    "field.xr-runtime.observationContextWindows": "Visuelle Fenster im Kontext",
    "group.home": "Unterhaltungsstart",
    "field.xr-brand.heroHeadline": "Überschrift (leer: Markenslogan)",
    "field.xr-brand.heroShowBadge": "Startseiten-Badge anzeigen",
    "field.xr-brand.heroBadgeText": "Badge-Text (leer: Vorschau)",
    "field.xr-brand.heroBackground": "Startseitenhintergrund",
    "field.xr-brand.heroBackgroundUrl": "URL des Hintergrundbilds (leer: animierte Farbkacheln)",
    "field.xr-brand.heroBackgroundOpacity": "Deckkraft (0–25 %)",
    "option.xr-brand.heroBackground.interactive": "Sanfte Animation",
    "option.xr-brand.heroBackground.static": "Statisch",
    "option.xr-brand.heroBackground.off": "Aus",
    "brand.heroBadge": "Vorschau"
  },
  "ru": {
    "fields": "параметров",
    "save": "Сохранить",
    "saved": "Сохранено; действует сразу",
    "unavailable": "Здесь нет настроек этого плагина.",
    "loading": "Загрузка настроек…",
    "saveFailed": "Ошибка сохранения (конфликт версий или неверное значение)",
    "nothing": "Нет настраиваемых полей.",
    "field.overridden": "Переопределено: значение строки заменяет значение пакета.",
    "field.reset": "Убрать переопределение и вернуть наследуемое значение",
    "field.changed": "Изменено, ещё не сохранено",
    "changes": "Несохранённых изменений: {n}",
    "discard": "Отменить изменения",
    "rowReset": "Восстановить все значения по умолчанию",
    "export": "Копировать настройки",
    "exported": "Скопировано",
    "field.xr-brand.topBar": "Верхняя градиентная полоса",
    "field.xr-brand.themePreset": "Тема",
    "field.xr-brand.newSessionStyle": "Кнопка нового чата",
    "field.xr-brand.brandTitle": "Название продукта",
    "field.xr-brand.brandName": "Название бренда",
    "field.xr-brand.slogan": "Слоган",
    "field.xr-brand.logoUrl": "URL своего логотипа",
    "field.xr-brand.sidebarSide": "Положение боковой панели",
    "field.xr-brand.contentWidth": "Ширина чата",
    "field.xr-preset.timeoutMs": "Тайм-аут запроса (мс)",
    "field.xr-preset.cooldownThreshold": "Порог ошибок для паузы",
    "field.xr-preset.personaOverride": "Своя роль",
    "field.xr-preset.taskPlanningSkill": "Навык планирования задач",
    "field.xr-mail.mailHost": "Хост почтового ящика",
    "field.xr-mail.mailPort": "Порт почтового ящика",
    "field.xr-mail.brainId": "Идентификатор отправителя",
    "field.xr-mail.brainUrl": "URL для ответа",
    "field.xr-mail.maxRecords": "Хранимые сообщения",
    "field.xr-mail.maxAttachmentBytes": "Лимит вложений (байты)",
    "field.xr-mail.notify": "Уведомления рабочего стола",
    "field.xr-mail.quietHours": "Тихие часы (HH:MM-HH:MM)",
    "field.xr-mail.hideBelowLevel": "Фильтр уровня входящих",
    "field.xr-mail.sendTimeoutMs": "Тайм-аут доставки (мс)",
    "field.xr-mail.sendRetryCount": "Повторы сетевого запроса",
    "field.xr-cerebellum.cerebellumUrl": "URL платформы",
    "field.xr-cerebellum.controlUrl": "URL управления",
    "field.xr-cerebellum.probeTimeoutMs": "Тайм-аут проверки (мс)",
    "field.xr-cerebellum.healthCheckMs": "Интервал проверки (мс, 0 = выкл.)",
    "field.xr-cerebellum.mcpUrl": "URL MCP",
    "field.xr-cerebellum.serviceEnabled": "Точка запуска задач",
    "field.xr-cerebellum.sessionIdPrefix": "Префикс ID сеанса",
    "field.xr-cerebellum.maxPromptChars": "Лимит запроса (символы)",
    "field.xr-cerebellum.healthRoute": "Проверка готовности",
    "field.xr-cerebellum.productLabel": "Идентификатор продукта",
    "field.xr-fast-fly.enabled": "Быстрый запуск",
    "field.xr-fast-fly.cerebellumUrl": "Переопределить URL платформы",
    "field.xr-fast-fly.startupProvider": "Провайдер запуска (inherit = текущий)",
    "field.xr-fast-fly.startupModel": "Модель запуска (inherit = текущая)",
    "field.xr-fast-fly.reasoningEffort": "Размышление при запуске",
    "field.xr-fast-fly.startupMaxTokens": "Лимит выходных токенов запуска",
    "field.xr-fast-fly.startupTimeoutMs": "Тайм-аут запуска (мс)",
    "field.xr-fast-fly.requestTimeoutMs": "Тайм-аут чтения (мс)",
    "field.xr-fast-fly.hedgeEnabled": "Конкурирующий запрос",
    "field.xr-fast-fly.hedgeAfterMs": "Задержка конкурирующего запроса (мс)",
    "field.xr-fast-fly.stateMaxAgeMs": "Максимальный возраст состояния (мс)",
    "field.xr-fast-fly.imageMaxAgeMs": "Максимальный возраст изображения (мс)",
    "field.xr-fast-fly.captureMaxSkewMs": "Максимальное смещение съёмки (мс)",
    "field.xr-fast-fly.maxPlanSteps": "Максимальная длина очереди",
    "field.xr-fast-fly.requiredStreams": "Обязательные потоки камер",
    "field.xr-fast-fly.sceneRules": "Ограничения площадки",
    "field.xr-runtime.cerebellumUrl": "URL платформы",
    "field.xr-runtime.controlUrl": "URL управления",
    "field.xr-runtime.cerebellumCaCertPath": "Путь к сертификату CA",
    "field.xr-runtime.tlsVerify": "Проверка TLS",
    "field.xr-runtime.mcpPath": "Путь MCP",
    "field.xr-runtime.toolAllowlist": "Разрешённые инструменты (пусто = все)",
    "field.xr-runtime.toolDenylist": "Запрещённые инструменты",
    "field.xr-runtime.cooldownThreshold": "Порог ошибок для паузы",
    "field.xr-runtime.statePollMs": "Интервал состояния (мс)",
    "field.xr-runtime.timeoutMs": "Тайм-аут запроса (мс)",
    "option.xr-brand.themePreset.blue-pink": "Синий и розовый",
    "option.xr-brand.themePreset.blue": "Синий",
    "option.xr-brand.themePreset.mono": "Монохромный",
    "option.xr-brand.newSessionStyle.gradient": "Градиент",
    "option.xr-brand.newSessionStyle.flat": "Однотонный",
    "option.xr-brand.sidebarSide.left": "Слева",
    "option.xr-brand.sidebarSide.right": "Справа",
    "option.xr-brand.contentWidth.auto": "Автоматически",
    "option.xr-brand.contentWidth.narrow": "Узкий · 760",
    "option.xr-brand.contentWidth.wide": "Широкий · 920",
    "option.xr-brand.contentWidth.full": "Полная ширина · 1120",
    "option.xr-mail.notify.off": "Выкл.",
    "option.xr-mail.notify.level1": "Только срочные",
    "option.xr-mail.notify.all": "Все",
    "option.xr-mail.hideBelowLevel.none": "Показать все",
    "option.xr-mail.hideBelowLevel.level1": "Только срочные",
    "option.xr-mail.hideBelowLevel.wake": "Уровни 1 и 2",
    "option.xr-fast-fly.reasoningEffort.off": "Выкл.",
    "option.xr-fast-fly.reasoningEffort.low": "Низкое",
    "group.brand": "Бренд",
    "group.appearance": "Оформление",
    "group.layout": "Макет",
    "group.connection": "Подключение",
    "group.mail": "Почтовый ящик",
    "group.startup": "Запуск",
    "group.evidence": "Наблюдения",
    "group.limits": "Ограничения",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "Сделать мир зависимой переменной",
    "group.scheduling": "Планирование",
    "group.cooldown": "Пауза",
    "group.identity": "Идентификация",
    "group.storage": "Хранение",
    "group.delivery": "Доставка",
    "field.xr-runtime.observationIntervalMs": "Интервал наблюдения при выполнении (мс, 0 = только почта)",
    "field.xr-runtime.observationHistorySeconds": "Окно истории (секунды)",
    "field.xr-runtime.observationHistoryFrames": "Максимум кадров истории фронтальной камеры",
    "field.xr-runtime.observationJpegQuality": "Качество JPEG предпросмотра",
    "field.xr-runtime.observationContextWindows": "Визуальные окна в контексте",
    "group.home": "Начальный экран беседы",
    "field.xr-brand.heroHeadline": "Заголовок (если пусто, используется слоган бренда)",
    "field.xr-brand.heroShowBadge": "Показывать метку на главном экране",
    "field.xr-brand.heroBadgeText": "Текст метки (если пусто: Предпросмотр)",
    "field.xr-brand.heroBackground": "Фон начального экрана",
    "field.xr-brand.heroBackgroundUrl": "URL фонового изображения (если пусто: анимация плиток)",
    "field.xr-brand.heroBackgroundOpacity": "Непрозрачность фона (0–25 %)",
    "option.xr-brand.heroBackground.interactive": "Плавная анимация",
    "option.xr-brand.heroBackground.static": "Статичный",
    "option.xr-brand.heroBackground.off": "Выключен",
    "brand.heroBadge": "Предпросмотр"
  },
  "pt": {
    "fields": "parâmetros",
    "save": "Salvar",
    "saved": "Salvo; aplicado imediatamente",
    "unavailable": "Este plugin não oferece configurações aqui.",
    "loading": "Carregando configurações…",
    "saveFailed": "Falha ao salvar (conflito de versão ou valor inválido)",
    "nothing": "Não há campos configuráveis.",
    "field.overridden": "Substituído: o valor desta linha prevalece sobre o padrão do pacote.",
    "field.reset": "Limpar substituição e restaurar o valor herdado",
    "field.changed": "Modificado, ainda não salvo",
    "changes": "Alterações não salvas: {n}",
    "discard": "Descartar alterações",
    "rowReset": "Restaurar todos os padrões",
    "export": "Copiar configurações",
    "exported": "Copiado",
    "field.xr-brand.topBar": "Barra superior em gradiente",
    "field.xr-brand.themePreset": "Tema",
    "field.xr-brand.newSessionStyle": "Botão de novo chat",
    "field.xr-brand.brandTitle": "Título do produto",
    "field.xr-brand.brandName": "Nome da marca",
    "field.xr-brand.slogan": "Slogan",
    "field.xr-brand.logoUrl": "URL do logo personalizado",
    "field.xr-brand.sidebarSide": "Posição da barra lateral",
    "field.xr-brand.contentWidth": "Largura do chat",
    "field.xr-preset.timeoutMs": "Tempo limite da solicitação (ms)",
    "field.xr-preset.cooldownThreshold": "Limite de falhas para pausa",
    "field.xr-preset.personaOverride": "Papel personalizado",
    "field.xr-preset.taskPlanningSkill": "Habilidade de planejamento",
    "field.xr-mail.mailHost": "Host da caixa de correio",
    "field.xr-mail.mailPort": "Porta da caixa de correio",
    "field.xr-mail.brainId": "Identidade do remetente",
    "field.xr-mail.brainUrl": "URL de resposta",
    "field.xr-mail.maxRecords": "Mensagens retidas",
    "field.xr-mail.maxAttachmentBytes": "Limite de anexos (bytes)",
    "field.xr-mail.notify": "Notificações da área de trabalho",
    "field.xr-mail.quietHours": "Horário silencioso (HH:MM-HH:MM)",
    "field.xr-mail.hideBelowLevel": "Filtro de nível da entrada",
    "field.xr-mail.sendTimeoutMs": "Tempo limite de entrega (ms)",
    "field.xr-mail.sendRetryCount": "Novas tentativas de rede",
    "field.xr-cerebellum.cerebellumUrl": "URL da plataforma",
    "field.xr-cerebellum.controlUrl": "URL de controle",
    "field.xr-cerebellum.probeTimeoutMs": "Tempo limite da verificação (ms)",
    "field.xr-cerebellum.healthCheckMs": "Intervalo de verificação (ms, 0 = desativado)",
    "field.xr-cerebellum.mcpUrl": "URL do MCP",
    "field.xr-cerebellum.serviceEnabled": "Ponto de início de tarefas",
    "field.xr-cerebellum.sessionIdPrefix": "Prefixo do ID da sessão",
    "field.xr-cerebellum.maxPromptChars": "Limite do prompt (caracteres)",
    "field.xr-cerebellum.healthRoute": "Ponto de verificação de prontidão",
    "field.xr-cerebellum.productLabel": "Identificador do produto",
    "field.xr-fast-fly.enabled": "Voo rápido",
    "field.xr-fast-fly.cerebellumUrl": "Substituir URL da plataforma",
    "field.xr-fast-fly.startupProvider": "Provedor inicial (inherit = atual)",
    "field.xr-fast-fly.startupModel": "Modelo inicial (inherit = atual)",
    "field.xr-fast-fly.reasoningEffort": "Raciocínio inicial",
    "field.xr-fast-fly.startupMaxTokens": "Tokens de saída iniciais",
    "field.xr-fast-fly.startupTimeoutMs": "Tempo limite de início (ms)",
    "field.xr-fast-fly.requestTimeoutMs": "Tempo limite de leitura (ms)",
    "field.xr-fast-fly.hedgeEnabled": "Solicitação concorrente",
    "field.xr-fast-fly.hedgeAfterMs": "Atraso da solicitação concorrente (ms)",
    "field.xr-fast-fly.stateMaxAgeMs": "Idade máxima do estado (ms)",
    "field.xr-fast-fly.imageMaxAgeMs": "Idade máxima da imagem (ms)",
    "field.xr-fast-fly.captureMaxSkewMs": "Diferença máxima de captura (ms)",
    "field.xr-fast-fly.maxPlanSteps": "Comprimento máximo da fila",
    "field.xr-fast-fly.requiredStreams": "Fluxos de câmera obrigatórios",
    "field.xr-fast-fly.sceneRules": "Restrições do local",
    "field.xr-runtime.cerebellumUrl": "URL da plataforma",
    "field.xr-runtime.controlUrl": "URL de controle",
    "field.xr-runtime.cerebellumCaCertPath": "Caminho do certificado CA",
    "field.xr-runtime.tlsVerify": "Verificação TLS",
    "field.xr-runtime.mcpPath": "Caminho MCP",
    "field.xr-runtime.toolAllowlist": "Ferramentas permitidas (vazio = todas)",
    "field.xr-runtime.toolDenylist": "Ferramentas bloqueadas",
    "field.xr-runtime.cooldownThreshold": "Limite de falhas para pausa",
    "field.xr-runtime.statePollMs": "Intervalo do estado (ms)",
    "field.xr-runtime.timeoutMs": "Tempo limite da solicitação (ms)",
    "option.xr-brand.themePreset.blue-pink": "Azul e rosa",
    "option.xr-brand.themePreset.blue": "Azul",
    "option.xr-brand.themePreset.mono": "Monocromático",
    "option.xr-brand.newSessionStyle.gradient": "Gradiente",
    "option.xr-brand.newSessionStyle.flat": "Simples",
    "option.xr-brand.sidebarSide.left": "Esquerda",
    "option.xr-brand.sidebarSide.right": "Direita",
    "option.xr-brand.contentWidth.auto": "Automático",
    "option.xr-brand.contentWidth.narrow": "Estreito · 760",
    "option.xr-brand.contentWidth.wide": "Largo · 920",
    "option.xr-brand.contentWidth.full": "Largura total · 1120",
    "option.xr-mail.notify.off": "Desativado",
    "option.xr-mail.notify.level1": "Somente urgentes",
    "option.xr-mail.notify.all": "Todos",
    "option.xr-mail.hideBelowLevel.none": "Mostrar todos",
    "option.xr-mail.hideBelowLevel.level1": "Somente urgentes",
    "option.xr-mail.hideBelowLevel.wake": "Níveis 1 e 2",
    "option.xr-fast-fly.reasoningEffort.off": "Desativado",
    "option.xr-fast-fly.reasoningEffort.low": "Baixo",
    "group.brand": "Marca",
    "group.appearance": "Aparência",
    "group.layout": "Layout",
    "group.connection": "Conexão",
    "group.mail": "Caixa de correio",
    "group.startup": "Início",
    "group.evidence": "Observações",
    "group.limits": "Limites",
    "brand.name": "X2Robotics XR-Harness",
    "brand.slogan": "Torne o mundo uma variável dependente",
    "group.scheduling": "Agendamento",
    "group.cooldown": "Pausa",
    "group.identity": "Identidade",
    "group.storage": "Armazenamento",
    "group.delivery": "Entrega",
    "field.xr-runtime.observationIntervalMs": "Intervalo de observação durante a execução (ms, 0 = apenas correio)",
    "field.xr-runtime.observationHistorySeconds": "Janela de histórico (segundos)",
    "field.xr-runtime.observationHistoryFrames": "Máximo de imagens históricas da câmara frontal",
    "field.xr-runtime.observationJpegQuality": "Qualidade JPEG da prévia",
    "field.xr-runtime.observationContextWindows": "Janelas visuais no contexto",
    "group.home": "Início da conversa",
    "field.xr-brand.heroHeadline": "Título inicial (em branco: slogan da marca)",
    "field.xr-brand.heroShowBadge": "Mostrar selo no início",
    "field.xr-brand.heroBadgeText": "Texto do selo (em branco: Prévia)",
    "field.xr-brand.heroBackground": "Fundo do início",
    "field.xr-brand.heroBackgroundUrl": "URL da imagem de fundo (em branco: mosaico animado)",
    "field.xr-brand.heroBackgroundOpacity": "Opacidade do fundo (0–25%)",
    "option.xr-brand.heroBackground.interactive": "Animação suave",
    "option.xr-brand.heroBackground.static": "Estático",
    "option.xr-brand.heroBackground.off": "Desativado",
    "brand.heroBadge": "Prévia"
  }
};
// XR_LOCALES_END
		Object.defineProperty(exports, Symbol.toStringTag, { value: "Module" });
		let react = require("react");
		let react_jsx_runtime = require("react/jsx-runtime");
		const { IconSettingsOutlineMedium, Tooltip } = require("@deepseek-ai/dsh-client-ui-primitives");
		// src/client/options.ts
		/**
		* 品牌外观选项的实时快照(Plugins 页 xr-brand 面板写入 → settings 镜像 →
		* 各组件经 useBrandOptions 重渲染)。模块级存储 + 监听者,与
		* xr-robot-ui 的画廊选项同一模式。
		* @module options
		*/
		const DEFAULTS = {
			topBar: true,
			themePreset: "blue-pink",
			newSessionStyle: "gradient",
			brandTitle: "XR-Harness",
			brandName: "自变量机器人 XR-Harness",
			slogan: "让世界成为因变量",
			heroHeadline: "",
			heroShowBadge: true,
			heroBadgeText: "",
			heroBackground: "interactive",
			heroBackgroundUrl: "",
			heroBackgroundOpacity: 13,
			logoUrl: "",
			sidebarSide: "right",
			contentWidth: "auto"
		};
		/** Embedded chrome is a local presentation mode, never a saved preference. */
		function isPlatformEmbed() {
			try {
				if (window.parent === window || window.parent.location.origin !== window.location.origin) return false;
				if (new URLSearchParams(window.location.search).get("xrEmbed") === "platform") return true;
				// Native authentication removes launch query parameters. The same-origin
				// host frame retains the explicit presentation opt-in across that redirect.
				const source = window.frameElement?.getAttribute("src");
				if (!source) return false;
				const url = new URL(source, window.location.origin);
				return url.origin === window.location.origin && url.searchParams.get("xrEmbed") === "platform";
			} catch { return false; }
		}
		const platformEmbed = isPlatformEmbed();
		let optionsSource = DEFAULTS;
		const listeners = /* @__PURE__ */ new Set();
		/** Read the current appearance options reactively. */
		function useBrandOptions() {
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
		function installBrandOptionsMirror(ctx) {
			const form = ctx.configForms.get("xr-brand");
			const apply = (value) => {
				optionsSource = {
					topBar: value?.topBar !== false,
					themePreset: value?.themePreset === "blue" || value?.themePreset === "mono" ? value.themePreset : "blue-pink",
					newSessionStyle: value?.newSessionStyle === "flat" ? "flat" : "gradient",
					brandTitle: typeof value?.brandTitle === "string" && value.brandTitle.trim() !== "" ? value.brandTitle : DEFAULTS.brandTitle,
					brandName: typeof value?.brandName === "string" ? value.brandName : DEFAULTS.brandName,
					slogan: typeof value?.slogan === "string" ? value.slogan : DEFAULTS.slogan,
					heroHeadline: value?.heroHeadline?.trim() ?? DEFAULTS.heroHeadline,
					heroShowBadge: value?.heroShowBadge !== false,
					heroBadgeText: value?.heroBadgeText?.trim() ?? DEFAULTS.heroBadgeText,
					heroBackground: value?.heroBackground === "static" || value?.heroBackground === "off" ? value.heroBackground : DEFAULTS.heroBackground,
					heroBackgroundUrl: value?.heroBackgroundUrl?.trim() ?? DEFAULTS.heroBackgroundUrl,
					heroBackgroundOpacity: Number.isFinite(value?.heroBackgroundOpacity)
						? Math.min(25, Math.max(0, value.heroBackgroundOpacity)) : DEFAULTS.heroBackgroundOpacity,
					logoUrl: typeof value?.logoUrl === "string" ? value.logoUrl.trim() : "",
					sidebarSide: value?.sidebarSide === "left" ? "left" : "right",
					contentWidth: value?.contentWidth === "narrow" || value?.contentWidth === "wide" || value?.contentWidth === "full" ? value.contentWidth : "auto"
				};
				for (const listener of listeners) listener();
			};
			apply(form.getSnapshot().value);
			return form.subscribe(() => {
				apply(form.getSnapshot().value);
			});
		}
		// src/client/locales.ts
		/**
		* Locale-owned copy for the XR brand presentation. Only the letter-mark
		* glyphs live here — the display brand name is operator-editable
		* (`brandName` config), so it is not a dictionary string.
		* @module locales
		*/
		/** Chinese dictionary (key-set source of truth). */
		const zh = {
			heroMark: "XR",
			markX: "X",
			markR: "R"
		};
		// src/client/Brand.tsx
		/** Brand letter colors: the XR mark is a blue X beside a rose-pink R. */
		const X_COLOR = "var(--xr-blue-600)";
		const R_COLOR = "var(--xr-pink-500)";
		/** XR letter-mark presentation: two tight capitals scaled to the host size. */
		const MARK_STYLE = {
			display: "inline-flex",
			alignItems: "baseline",
			fontWeight: 800,
			letterSpacing: "-0.03em",
			lineHeight: 1,
			whiteSpace: "nowrap"
		};
		/** Expanded-name presentation: weight and tracking tuned for the sidebar row.
		* lineHeight must be explicit: the host .brandName pins line-height to 24px,
		* which would balloon the two-line column past the row's clip box. */
		const NAME_STYLE = {
			color: "var(--xr-ink)",
			fontWeight: 600,
			fontSize: "0.9375rem",
			letterSpacing: "0.01em",
			lineHeight: 1.2,
			whiteSpace: "nowrap",
			overflow: "hidden",
			textOverflow: "ellipsis"
		};
		/** Hero wordmark presentation: the XR mark sits beside the Chinese headline. */
		const HERO_STYLE = {
			display: "inline-flex",
			alignItems: "baseline",
			fontWeight: 800,
			letterSpacing: "-0.04em",
			lineHeight: 1,
			whiteSpace: "nowrap"
		};
		/** Slogan presentation: muted small text under the brand name. */
		const SLOGAN_STYLE = {
			color: "var(--dsw-alias-label-tertiary, #74819a)",
			fontSize: "0.6875rem",
			letterSpacing: "0.02em",
			lineHeight: 1.3,
			maxWidth: 180,
			overflow: "hidden",
			textOverflow: "ellipsis",
			whiteSpace: "nowrap"
		};
		/** Render the custom logo image at the requested size. */
		function LogoImage({ url, size, className }) {
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("img", {
				src: url,
				alt: "",
				"aria-hidden": "true",
				className,
				style: {
					height: `${Math.round(size)}px`,
					width: "auto",
					maxWidth: `${Math.round(size * 2.4)}px`,
					objectFit: "contain",
					display: "inline-block"
				}
			});
		}
		/**
		* Render the XR mark — the letters X and R in the brand blue and rose pink —
		* or the operator's custom logo image when one is configured.
		* @param props - Host-supplied mark presentation.
		* @returns the XR mark.
		*/
		function XrBrandMark({ size }) {
			const options = useBrandOptions();
			if (platformEmbed) return null;
			if (options.logoUrl !== "") return /* @__PURE__ */ (0, react_jsx_runtime.jsx)(LogoImage, {
				url: options.logoUrl,
				size
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
				"aria-hidden": "true",
				style: {
					...MARK_STYLE,
					fontSize: `${Math.round(size * .72)}px`
				},
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					style: { color: X_COLOR },
					children: zh.markX
				}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					style: { color: R_COLOR },
					children: zh.markR
				})]
			});
		}
		/**
		* Render the brand name in the sidebar's expanded brand row, with the slogan
		* as a muted subtitle when one is set. Both strings are operator-editable and
		* each is omitted when blank, so a logo-only row is possible.
		* @returns the name text presentation.
		*/
		function XrBrandName({ t }) {
			const options = useBrandOptions();
			if (platformEmbed) return react_jsx_runtime.jsx("span", { children: "XR Harness", style: { fontSize: 13, fontWeight: 600 } });
			const name = options.brandName === DEFAULTS.brandName ? t("brand.name") : options.brandName.trim();
			const slogan = options.slogan === DEFAULTS.slogan ? t("brand.slogan") : options.slogan.trim();
			if (name === "" && slogan === "") return null;
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
				style: {
					display: "inline-flex",
					flexDirection: "column",
					minWidth: 0
				},
				children: [name === "" ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					style: NAME_STYLE,
					title: name,
					children: name
				}), slogan === "" ? null : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					style: SLOGAN_STYLE,
					title: slogan,
					children: slogan
				})]
			});
		}
		/**
		* Render the conversation hero's brand wordmark — the XR letters or the custom
		* logo — in the brand blue.
		* @param props - Host-supplied mark presentation (size and geometry class).
		* @returns the hero wordmark.
		*/
		function XrHeroMark({ size, className, t }) {
			const options = useBrandOptions();
			const [welcomeRef, welcomeIndex] = useHomeVariant(HOME_WELCOME.length, platformEmbed);
			if (platformEmbed) return react_jsx_runtime.jsxs("span", {
				ref: welcomeRef, className: "xr-embedded-welcome",
				children: [react_jsx_runtime.jsx("strong", { children: t(`welcome.${welcomeIndex}`) }),
					react_jsx_runtime.jsx("span", { children: t(`hint.${welcomeIndex}`) })]
			});
			if (options.logoUrl !== "") return /* @__PURE__ */ (0, react_jsx_runtime.jsx)(LogoImage, {
				url: options.logoUrl,
				size,
				className
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
				className,
				"aria-label": zh.heroMark,
				style: {
					...HERO_STYLE,
					fontSize: `${Math.round(size * .92)}px`
				},
				children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					style: { color: X_COLOR },
					children: zh.markX
				}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
					style: { color: R_COLOR },
					children: zh.markR
				})]
			});
		}
		function XrHeroCopy({ t, className, badgeClassName }) {
			const options = useBrandOptions();
			const headline = options.heroHeadline || (options.slogan === DEFAULTS.slogan ? t("brand.slogan") : options.slogan.trim());
			const badge = options.heroShowBadge ? options.heroBadgeText || t("brand.heroBadge") : "";
			if (!headline && !badge) return null;
			return react.createElement("span", { className },
				headline && react.createElement("span", { "data-xr-hero-headline": "" }, headline),
				badge && react.createElement("span", { className: badgeClassName, "data-xr-hero-badge": "" }, badge));
		}

		const AGENT_ROBOT = require.asset("plugins/@x2robot/xr-brand/assets/agent-robot.svg");
		const HOME_ROBOT = require.asset("plugins/@x2robot/xr-brand/assets/home-robot-474e8f9e48a3.webp");
		const HOME_ARTWORK = [
			"", HOME_ROBOT,
			...["biped", "cobot", "quadruped", "warehouse-rover", "dual-arm", "companion",
				"mobile-manipulator", "aerial-inspector", "dexterous-hand", "tracked-rover"]
				.map(name => require.asset(`plugins/@x2robot/xr-brand/assets/home-line-${name}.webp`)),
		];

		// Each row contains Chinese, English, and Japanese copy for the same variant.
		const HOME_WELCOME = [
            ["今天要完成什么？", "描述目标，与 Agent 一起规划、执行和检查结果。", "What’s the goal today?", "Describe the result you want. We’ll plan, act, and check it together.", "今日は何をしましょうか？", "目標を教えてください。エージェントと一緒に計画し、実行して結果を確認できます。"],
            ["从一个目标开始", "说说你想改变什么，我们一起拆成可执行的步骤。", "Start with a goal", "Tell me what you want to change. We’ll break it into steps.", "目標から始めましょう", "変えたいことを教えてください。実行できる手順に分けていきましょう。"],
            ["先观察，再行动", "给我一个观察重点，我们从看清现场开始。", "Look before acting", "Tell me what to look for.", "まずは観察から", "注目したい場所や物を教えてください。"],
            ["机器人今天学什么？", "给我一个动作目标，或描述一次你想验证的实验。", "What should the robot learn?", "Suggest a move or an experiment.", "ロボットに何を試させますか？", "試したい動作や実験を教えてください。"],
            ["想让现场变成什么样？", "描述你希望看到的结果，再一起规划怎么做到。", "Picture the result", "Describe how the scene should look when we’re done.", "目指す結果を思い描く", "作業が終わったとき、現場がどうなっていてほしいか教えてください。"],
            ["把日常小事交给我", "告诉我想整理、检查或记下的事。", "Hand me a small task", "Tell me what to organize, check, or note down.", "ちょっとした作業を任せる", "整理したいこと、確認したいこと、記録しておきたいことを教えてください。"],
            ["把下一步想清楚", "带上问题、观察或日志，我们一起找个切入点。", "Work out the next step", "Bring a question, observation, or log.", "次の一手を考える", "気になる点や観察結果、ログから始めましょう。"],
            ["一起读懂现场", "从物体、位置和相互关系入手，再决定下一步。", "Read the scene", "Look at what’s where before choosing the next move.", "現場を把握する", "物の位置や関係を確認してから、次の動作を決めましょう。"],
            ["给我一个操作任务", "可以从一个抓取目标或一次位置调整开始。", "Give the robot a task", "Start with something to pick up or move.", "ロボットに作業を頼む", "まずはつかむ物や移動させたい物を指定してください。"],
            ["今天从哪件小事开始？", "告诉我你想省下的那一步。", "Where should we start?", "Pick one step you’d like help with.", "何から始めましょうか？", "手を借りたい作業を一つ選んでください。"],
            ["你想验证哪个想法？", "说说你的预期，我们一起设计一个小实验。", "Test an idea", "Tell me what you expect. We’ll design a small experiment.", "アイデアを試す", "期待する結果を教えてください。小さな実験を一緒に考えましょう。"],
            ["先说说你的计划", "我可以帮你整理步骤、依赖和验收条件。", "Share your plan", "We’ll sort out the steps and checks.", "計画を共有する", "手順や前提条件、合格の基準を整理できます。"],
            ["在动手前推演一遍", "描述动作顺序，我们先看看是否缺少关键条件。", "Walk through the steps", "Let’s check what’s missing before the robot moves.", "動かす前に確認する", "手順を確認し、不足している条件を洗い出しましょう。"],
            ["让每一步更可验证", "告诉我什么算完成，什么情况应该停下来检查。", "Make each step checkable", "Define what counts as done and when to stop and look.", "一つずつ確かめる", "完了の条件と、止めて確認するタイミングを決めましょう。"],
            ["这次希望机器人看到什么？", "指定关心的区域或物体，先做一轮观察。", "What should the robot look for?", "Choose an area or object to inspect.", "何を観察させますか？", "確認したい範囲や物を指定してください。"],
            ["一起做一轮调试", "从预期和实际的差异开始，逐步缩小范围。", "Debug a run", "Start with what didn’t match your expectations.", "実行をデバッグする", "予想と違ったところから、原因を絞り込みましょう。"],
            ["这次要记录什么？", "说说要采集的画面、状态或执行结果。", "Choose what to record", "Pick the views, states, or results that matter.", "記録する内容を選ぶ", "残したい映像やロボットの状態、実行結果を選んでください。"],
            ["把过程连起来", "从目标、步骤到结果，我可以帮你理清顺序。", "Connect the steps", "Trace how the plan leads from the goal to the result.", "流れを整理する", "目標から手順、結果までのつながりを確認しましょう。"],
            ["准备下一次运行", "说说这轮要改什么，以及哪些条件需要确认。", "Plan the next run", "Tell me what to change and what to check first.", "次の実行を準備する", "変更したい点と、事前に確かめたい条件を教えてください。"],
            ["从回放里找答案", "带上任务记录，我们一起看看哪里开始偏离预期。", "Review a run", "Open a task record and find where things changed.", "実行を振り返る", "タスクの履歴から、予想と違い始めたところを探します。"],
            ["哪一步值得再试一次？", "告诉我上次发生了什么，我们一起调整下一轮。", "Pick a step to retry", "Tell me what happened so we can adjust the next run.", "どの手順をやり直しますか？", "前回の結果をもとに、次の実行を調整しましょう。"],
            ["手边有什么需要理顺？", "零散的笔记、待办和观察，都可以从这里开始。", "Clear up the loose ends", "Start with notes, to-dos, or observations.", "やり残したことを整理する", "メモ、やること、観察結果から始められます。"],
            ["今天想把什么做得更顺？", "描述一个重复的过程，我们一起看看能省掉哪些步骤。", "Make a routine easier", "Describe a repeated task. We’ll look for steps to save.", "いつもの作業を簡単に", "繰り返しの作業を教えてください。省ける手順を探しましょう。"],
            ["把模糊的想法说具体", "给我一个例子，或直接描述你希望得到的结果。", "Make the goal concrete", "Give an example or describe the outcome you want.", "目標を具体的にする", "例を挙げるか、期待する結果を教えてください。"],
            ["一起检查完成条件", "说说哪些变化必须看见、哪些细节需要保留。", "Agree on what ‘done’ means", "Tell me what must change and what should stay as it is.", "完了の条件をそろえる", "変える必要がある点と、そのまま残したい点を教えてください。"],
            ["需要一个搭档吗？", "从任务清单、实验计划或一次简短复盘开始。", "Work with a partner", "Start with a checklist, plan, or quick review.", "一緒に進めましょう", "チェックリスト、実験計画、短い振り返りから始められます。"],
		];
		function randomVariant(count, previous) {
			return previous === undefined
				? Math.floor(Math.random() * count)
				: (previous + 1 + Math.floor(Math.random() * (count - 1))) % count;
		}
		function useHomeVariant(count, enabled) {
			const anchor = react.useRef(null);
			const lastSession = react.useRef(undefined);
			const [index, setIndex] = react.useState(() => enabled ? randomVariant(count) : 0);
			react.useLayoutEffect(() => {
				if (!enabled) return;
				const conversation = anchor.current?.closest("[data-conversation-content]");
				if (!conversation) return;
				const sync = () => {
					const session = conversation.dataset.conversationSession;
					if (!session || conversation.dataset.contentPhase !== "hero" || session === lastSession.current) return;
					if (lastSession.current !== undefined) setIndex(previous => randomVariant(count, previous));
					lastSession.current = session;
				};
				sync();
				const observer = new MutationObserver(sync);
				observer.observe(conversation, { attributes: true, attributeFilter: ["data-conversation-session", "data-content-phase"] });
				return () => observer.disconnect();
			}, [count, enabled]);
			return [anchor, index];
		}
		// A small, decorative field of tiles; staggered motion never shifts the form.
		const HOME_TILES = [
			[0, 2], [1, 1], [1, 2], [1, 3], [2, 0], [2, 1], [2, 2], [2, 3], [2, 4],
			[3, 1], [3, 2], [3, 3], [4, 2], [0, 4], [4, 0]
		];
		const HOME_CONTROLS = 'button, a, input, textarea, select, label, [contenteditable], [role="button"], [role="dialog"], [role="menu"], [role="listbox"], [data-composer-card]';

		function homeImageUrl(value) {
			if (!value) return "";
			try {
				const url = new URL(value, document.baseURI);
				if (url.username || url.password) return "";
				if (url.protocol === "https:" || (url.protocol === "http:" && url.origin === window.location.origin)) return url.href;
			} catch { /* Invalid image URLs use the bundled artwork. */ }
			return "";
		}

		function XrHeroFrame({ hero, children }) {
			const options = useBrandOptions();
			const [frameRef, artworkIndex] = useHomeVariant(HOME_ARTWORK.length, platformEmbed);
			const image = react.useRef(null);
			const lineFilterId = react.useId();
			const playing = react.useRef(null);
			const [failedUrls, setFailedUrls] = react.useState(() => new Set());
			const mode = options.heroBackground;
			const opacity = options.heroBackgroundOpacity / 100;
			const custom = hero && mode !== "off" ? homeImageUrl(options.heroBackgroundUrl) : "";
			const artwork = HOME_ARTWORK[artworkIndex];
			const effectiveCustom = custom && !failedUrls.has(custom) ? custom : "";
			const source = effectiveCustom || (!failedUrls.has(artwork) ? artwork : "");
			const lineArt = !!source && !effectiveCustom && source !== HOME_ROBOT;
			const shown = hero && mode !== "off" && opacity > 0;

			react.useEffect(() => {
				if (!shown || mode !== "interactive") return;
				const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
				const stop = () => {
					playing.current?.cancel();
					playing.current = null;
				};
				preference.addEventListener("change", stop);
				return () => {
					preference.removeEventListener("change", stop);
					stop();
				};
			}, [shown, mode, opacity, source]);

			const onClick = (event) => {
				const backdrop = image.current;
				if (event.button !== 0 || !backdrop || typeof backdrop.animate !== "function"
					|| playing.current?.playState === "running" || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
				const target = event.target;
				const frame = event.currentTarget;
				const selection = window.getSelection();
				if (!(target instanceof Element) || !frame.contains(target) || target.closest(HOME_CONTROLS)
					|| (selection && !selection.isCollapsed && frame.contains(selection.anchorNode))) return;
				playing.current = backdrop.animate([
					{ transform: "none" },
					{ transform: "translateY(-4px) scale(1.04)", offset: 0.42 },
					{ transform: "none" }
				], { duration: 2400, easing: "ease-in-out" });
			};
			return react.createElement("div", {
				ref: frameRef, className: "xr-hero-frame",
				onClick: shown && mode === "interactive" ? onClick : undefined
			}, shown && react.createElement("div", {
				className: "xr-hero-backdrop", "aria-hidden": "true", "data-motion": mode
			},
			// Convert the WebP's white matte to transparency and tint only the detected strokes.
			lineArt && react.createElement("svg", { className: "xr-hero-filter", width: 0, height: 0, focusable: false },
				react.createElement("filter", {
					id: lineFilterId, x: 0, y: 0, width: "100%", height: "100%", colorInterpolationFilters: "sRGB"
				},
					react.createElement("feColorMatrix", { in: "SourceGraphic", type: "matrix", result: "strokes",
						values: "0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  -0.4252 -1.4304 -0.1444 1.96 0" }),
					react.createElement("feFlood", { className: "xr-hero-ink", result: "ink" }),
					react.createElement("feComposite", { in: "ink", in2: "strokes", operator: "in" }))),
			source ? react.createElement("img", {
				ref: image, src: source, alt: "", referrerPolicy: "no-referrer", draggable: false,
				className: lineArt ? "xr-home-line" : undefined,
				style: lineArt ? { opacity: Math.min(1, opacity * 4), filter: `url("#${lineFilterId}")` } : { opacity },
				onError: () => setFailedUrls(previous => new Set([...previous, source]))
			}) : react.createElement("div", {
				ref: image, className: "xr-ambient-tiles", style: { opacity }, "data-xr-home-ambient": ""
			}, HOME_TILES.map(([row, column], index) => react.createElement("span", {
				key: `${row}-${column}`, className: "xr-ambient-tile",
				style: {
					gridRow: row + 1, gridColumn: column + 1,
					"--tile-delay": `${-(row * 1.3 + column * 0.8)}s`,
					"--tile-duration": `${7 + index % 4}s`,
					"--tile-tone": `${215 + row * 8 + column * 7}`
				}
			})))), children);
		}

        // The native Chat clock supplies duration and holding; this layer owns only XR presentation.
        const RUNNING_PHRASES = [
            ["正在梳理目标", "Clarifying the goal", "目標を整理中"],
            ["正在推演下一步", "Planning the next step", "次の手順を検討中"],
            ["在把线索连起来", "Reviewing the clues", "手がかりを整理中"],
            ["正在整理动作顺序", "Ordering actions", "動作の順序を整理中"],
            ["在对照场景和目标", "Checking the scene", "現場を目標と照合中"],
            ["正在拆分操作步骤", "Breaking down the task", "作業を手順に分解中"],
            ["正在理清动作之间的关系", "Connecting the actions", "動作のつながりを確認中"],
            ["在为下一轮整理方案", "Preparing the next run", "次の実行を準備中"],
            ["正在回顾刚才的上下文", "Reviewing context", "直前の内容を確認中"],
            ["正在琢磨怎么下手", "Finding a starting point", "着手する箇所を検討中"],
            ["正在准备一份可执行的计划", "Drafting a plan", "実行計画を作成中"],
            ["正在推演不同做法", "Comparing approaches", "進め方を比較中"],
            ["正在梳理观察重点", "Choosing what to observe", "観察するポイントを検討中"],
            ["正在理清完成条件", "Defining completion", "完了条件を整理中"],
            ["正在比较下一步的选项", "Weighing the options", "次の選択肢を比較中"],
            ["正在整理有用的信息", "Gathering details", "必要な情報を整理中"],
            ["正在考虑如何验证结果", "Planning a check", "結果の確認方法を検討中"],
            ["在给复杂的任务分出先后", "Setting priorities", "作業の優先順位を整理中"],
        ];
        function XrRunningStatus({ startTime, duration, holding, t }) {
            const [phrase, setPhrase] = react.useState(() => randomVariant(RUNNING_PHRASES.length));
            const previousStart = react.useRef(startTime);
            react.useEffect(() => {
                if (previousStart.current !== undefined && startTime !== undefined && previousStart.current !== startTime) {
                    setPhrase(value => randomVariant(RUNNING_PHRASES.length, value));
                }
                if (startTime !== undefined) previousStart.current = startTime;
            }, [startTime]);
            const label = t(`running.${phrase}`);
            return react.createElement(react.Fragment, null,
                !holding && react.createElement("span", { className: "xr-running-announcement", role: "status", "aria-live": "polite", "aria-atomic": "true" }, label),
                react.createElement("span", { className: "xr-running-content", "aria-hidden": "true" },
                    react.createElement("span", { className: "xr-running-robot" }),
                    react.createElement("span", { className: "xr-running-label" }, label, duration === undefined ? " …" : t("running.duration", { duration }))));
        }

		/** XR sidebar footer opens the shell-owned settings dialog directly. */
		function XrSettingsLauncher({ wide, settingsOpen, settingsShortcut, openSettings, closeSettings, t }) {
			// The parent owns navigation; the shell still owns the editor and its drafts.
			const control = react.useRef({ settingsOpen, openSettings, closeSettings });
			control.current = { settingsOpen, openSettings, closeSettings };
			const previousOpen = react.useRef(false);
			react.useEffect(() => {
				if (!platformEmbed) return;
				const onMessage = event => {
					if (event.origin !== window.location.origin || event.source !== window.parent
						|| event.data?.type !== "xr-platform-settings" || typeof event.data.open !== "boolean") return;
					if (event.data.open) {
						document.documentElement.setAttribute("data-xr-settings-page", "");
						const section = event.data.section;
						if (section !== undefined && !["general", "models", "plugins", "agent-presets"].includes(section)) return;
						if (!control.current.settingsOpen || section !== undefined) control.current.openSettings(section);
					} else {
						control.current.closeSettings();
						document.documentElement.removeAttribute("data-xr-settings-page");
					}
				};
				window.addEventListener("message", onMessage);
				window.parent.postMessage({ type: "xr-platform-settings-ready" }, window.location.origin);
				return () => {
					window.removeEventListener("message", onMessage);
					document.documentElement.removeAttribute("data-xr-settings-page");
				};
			}, []);
			react.useEffect(() => {
				if (!platformEmbed || previousOpen.current === settingsOpen) return;
				previousOpen.current = settingsOpen;
				if (settingsOpen) document.documentElement.setAttribute("data-xr-settings-page", "");
				window.parent.postMessage({ type: settingsOpen ? "xr-platform-settings-open" : "xr-platform-settings-close" }, window.location.origin);
			}, [settingsOpen]);
			// Embedded clients use the single application-level Settings entrance.
			if (platformEmbed) return null;
			return react_jsx_runtime.jsx(Tooltip, {
				label: t("settings"), shortcutKeys: settingsShortcut?.keys,
				disabled: settingsOpen, portal: true,
				children: react_jsx_runtime.jsxs("button", {
					type: "button", className: "xr-settings-launcher", "data-collapsed": !wide,
					"aria-label": t("settings"), "aria-keyshortcuts": settingsShortcut?.aria,
					"aria-haspopup": "dialog", "aria-expanded": settingsOpen,
					onClick: () => openSettings(),
					children: [react_jsx_runtime.jsx(IconSettingsOutlineMedium, { size: 16 }),
						wide && react_jsx_runtime.jsx("span", { children: t("settings") })]
				})
			});
		}
		/** Embedded settings edit the platform preference, never a separate Harness value. */
		function XrSystemLanguage({ language, t }) {
			const state = react.useSyncExternalStore(language.subscribe, language.getSnapshot);
			return react_jsx_runtime.jsxs("div", { className: "xr-system-language", children: [
				react_jsx_runtime.jsx("label", { htmlFor: "xr-system-language", children: t("systemLanguage") }),
				react_jsx_runtime.jsxs("select", { id: "xr-system-language", "aria-label": t("systemLanguage"),
					value: state.locale, disabled: !state.ready || state.saving, "aria-busy": state.saving,
					onChange: event => language.select(event.target.value),
                    children: PLATFORM_LANGUAGES.map(([value, , label]) =>
                        react_jsx_runtime.jsx("option", { value, children: label }, value)) })
			] });
		}
		// src/client/WelcomeStep.tsx
		/** Product-posture shadows over the settings onboarding chain. */
		/**
		* Complete a shadowed upstream onboarding step without rendering it. The XR
		* product ships as a finished deployment: it carries no internal-testing
		* disclaimer (upstream's `welcome-notice`) and never steers users to the
		* official DeepSeek credential route (upstream's `deepseek-official`, which
		* also pops whenever the operator's own provider is unreachable or missing
		* its credential). Each shadow registers under the upstream entry id at
		* `priority: -1`, so the slot registry's shadowing election renders this
		* step in place of upstream's, whatever the activation order. Providers are
		* configured in Settings → Models instead.
		*
		* @param props - coordinator owner share (completion transfer).
		* @returns nothing — the step holds no UI.
		*/
		function XrWelcomeStep({ complete }) {
			(0, react.useEffect)(() => {
				complete();
			}, [complete]);
			return null;
		}
		// src/client/theme.ts
		/**
		* XR 视觉层(DSH 保持组件系统;本表只供给 XR 产品色板与少量稳定的表面措辞)。
		* 从 theme.css 内联,装载由 apply 内的 style 注入完成。
		* @module theme
		*/
		/** The XR product palette and surface affordances, inlined at build time. */
		const XR_THEME_CSS = `/* XR-Harness visual layer. */
.xr-hero-frame { display: contents; }
.xr-hero-backdrop {
  position: absolute;
  inset: 0;
  z-index: -1;
  overflow: hidden;
  display: grid;
  align-items: start;
  justify-items: center;
  padding-top: clamp(0px, 7vh, 60px);
  pointer-events: none;
}
.xr-hero-backdrop img {
  display: block;
  width: min(76%, 600px);
  height: auto;
  max-height: min(55vh, 490px);
  object-fit: contain;
  object-position: top center;
}
.xr-hero-backdrop .xr-home-line { width: min(76%, 55vh, 490px); }
.xr-hero-filter { position: absolute; }
.xr-hero-ink { flood-color: var(--xr-selected-text); }
@media (max-width: 520px), (max-height: 540px) {
  .xr-hero-backdrop { padding-top: min(4vh, 28px); }
  .xr-hero-backdrop img { max-height: min(43vh, 360px); }
  .xr-hero-backdrop .xr-home-line { width: min(76%, 43vh, 360px); }
}
.xr-ambient-tiles {
  position: absolute;
  top: clamp(28px, 9vh, 84px);
  right: clamp(24px, 12%, 100px);
  width: clamp(140px, 22vw, 200px);
  aspect-ratio: 1;
  display: grid;
  grid-template: repeat(5, 1fr) / repeat(5, 1fr);
  gap: 8px;
  transform-origin: center;
}
.xr-ambient-tile {
  border-radius: 6px;
  background: linear-gradient(135deg, hsl(var(--tile-tone) 86% 62%), hsl(calc(var(--tile-tone) + 22) 72% 75%));
  opacity: .65;
}
.xr-hero-backdrop[data-motion='interactive'] .xr-ambient-tile {
  animation: xr-tile-breathe var(--tile-duration) ease-in-out var(--tile-delay) infinite;
}
@keyframes xr-tile-breathe {
  0%, 100% { opacity: .12; transform: translate(3px, -3px) scale(.84); }
  50% { opacity: 1; transform: translate(0, 0) scale(1); }
}
@media (prefers-reduced-motion: reduce) {
  .xr-hero-backdrop[data-motion='interactive'] .xr-ambient-tile { animation: none; }
}
[data-xr-hero-headline] { text-align: center; overflow-wrap: anywhere; min-width: 0; }
[data-xr-hero-badge] { white-space: normal; overflow-wrap: anywhere; }
/* XR-Harness visual layer.
 *
 * DSH remains the component system: this sheet only supplies the XR product
 * palette and a few stable surface affordances. The selector suffixes below
 * are intentionally limited to public UI roles emitted by the host packages;
 * the functional components remain untouched and can still evolve upstream.
 */
.xr-system-language {
  display: flex; align-items: center; gap: 8px; padding: 16px 0;
  border-bottom: .5px solid var(--dsw-alias-border-l2);
  font-size: 14px; line-height: 22px; color: var(--dsw-alias-label-primary);
}
.xr-system-language label { flex: 1; min-width: 0; font-weight: 400; }
.xr-system-language select {
  height: 36px; padding: 0 14px; border: none; border-radius: var(--dsw-radius-md);
  background: var(--dsw-alias-bg-module-platform); color: var(--dsw-alias-label-primary);
  font: inherit; cursor: pointer;
}
.xr-system-language select:disabled { cursor: wait; opacity: .6; }
.xr-system-language select:focus-visible { outline: 2px solid var(--dsw-alias-label-primary); outline-offset: 2px; }
.xr-settings-launcher {
  display: flex; align-items: center; flex: 1; min-width: 0; width: 100%; height: 32px;
  gap: 8px; padding: 6px calc(var(--dsh-sidebar-row-padding) - var(--dsh-sidebar-paint-inset));
  border: 0; border-inline: var(--dsh-sidebar-paint-inset) solid transparent;
  box-sizing: border-box; border-radius: var(--dsw-radius-md);
  background: transparent; background-clip: padding-box;
  color: var(--dsw-alias-label-primary); font: inherit; font-size: 14px; line-height: 20px;
  cursor: pointer;
}
.xr-settings-launcher[data-collapsed='true'] {
  flex: none; width: 36px; height: 36px; justify-content: center; gap: 0; padding: 0; border-inline: 0;
}
.xr-settings-launcher:focus-visible { outline: 2px solid var(--dsw-alias-label-primary); outline-offset: -2px; }
@media (hover: hover) {
  .xr-settings-launcher:hover { background-color: var(--dsw-alias-interactive-bg-hover); }
}

:root {
  --xr-blue-950: #142553;
  --xr-blue-900: #1b3b86;
  --xr-blue-700: #2458d8;
  --xr-blue-600: #2f6bff;
  --xr-blue-500: #5b88ff;
  --xr-blue-100: #e9f0ff;
  --xr-blue-050: #f3f6ff;
  --xr-pink-700: #b82f70;
  --xr-pink-600: #d63d82;
  --xr-pink-500: #ec4f9a;
  --xr-pink-100: #fdeaf3;
  --xr-pink-050: #fff7fb;
  --xr-ink: #17233f;
  --xr-text: #2c3a55;
  --xr-muted: #75829a;
  --xr-line: #e3e8f2;
  --xr-line-strong: #d4ddec;
}

html[data-dsh-product='xr-harness'] body {
  color-scheme: light;
  background: #f7f9fc;
  color: var(--xr-text);

  --dsw-alias-bg-base: #f7f9fc;
  --dsw-alias-bg-layer-1: #ffffff;
  --dsw-alias-bg-layer-2: #fbfcff;
  --dsw-alias-bg-layer-3: #f5f7fc;
  --dsw-alias-bg-module-platform: #f4f7fd;
  --dsw-alias-bg-multi-select: #f3f6fc;
  --dsw-alias-bg-overlay: #eef3fb;
  --dsw-alias-bg-skeleton: rgba(20, 37, 83, 0.045);

  --dsw-alias-border-l1: rgba(31, 57, 112, 0.055);
  --dsw-alias-border-l2: rgba(31, 57, 112, 0.1);
  --dsw-alias-border-l2-darkmode-thin: rgba(31, 57, 112, 0.08);
  --dsw-alias-border-l3: rgba(31, 57, 112, 0.14);
  --dsw-alias-border-l4: rgba(31, 57, 112, 0.2);

  --dsw-alias-brand-primary: var(--xr-ink);
  --dsw-alias-brand-primary-invert: #ffffff;
  --dsw-alias-brand-text: var(--xr-ink);
  --dsw-alias-brand-primary-new-colorprimary-new-color: var(--xr-blue-600);
  --dsw-alias-button-info-fill: var(--xr-blue-600);
  --dsw-alias-button-info-hover: var(--xr-blue-700);
  --dsw-alias-button-primary-dimmed: var(--xr-blue-100);
  --dsw-alias-button-primary-hover: #20345f;
  --dsw-alias-button-floating-fill: #ffffff;
  --dsw-alias-button-floating-hover: var(--xr-blue-050);
  --dsw-alias-button-elevated-fill: #ffffff;
  --dsw-alias-button-contrast-fill: var(--xr-ink);

  --dsw-alias-interactive-bg-hover: rgba(47, 107, 255, 0.06);
  --dsw-alias-interactive-bg-hover-accent: rgba(236, 79, 154, 0.1);
  --dsw-alias-interactive-bg-hover-solid: #eef3ff;
  --dsw-alias-interactive-bg-active: rgba(47, 107, 255, 0.11);
  --dsw-alias-interactive-bg-hover-danger: rgba(214, 61, 130, 0.07);

  --dsw-alias-label-primary: var(--xr-ink);
  --dsw-alias-label-primary-bluish: var(--xr-blue-900);
  --dsw-alias-label-primary-dimmed: #53617a;
  --dsw-alias-label-primary-foreground: #ffffff;
  --dsw-alias-label-primary-inverted: #ffffff;
  --dsw-alias-label-secondary: #4f5e78;
  --dsw-alias-label-tertiary: #74819a;
  --dsw-alias-label-caption: #9aa6b8;
  --dsw-alias-label-dimmed: #d6deeb;

  --dsw-alias-state-business-primary: var(--xr-blue-600);
  --dsw-alias-state-business-tertiary: var(--xr-blue-100);
  --dsw-alias-state-error-primary: #c7355e;
  --dsw-alias-state-error-secondary: #e36b8c;
  --dsw-alias-state-success-primary: #2f8d68;
  --dsw-alias-state-success-secondary: #63bd98;
  --dsw-alias-state-success-tertiary: #e8f7f0;
  --dsw-alias-state-warn-label: #a36b28;
  --dsw-alias-state-warn-primary: #e6a64c;
  --dsw-alias-state-warn-secondary: #f3c982;
  --dsw-alias-state-warn-tertiary: #fff6e7;
  --dsw-alias-scrollbar-bg-l1: #d5deed;
  --dsw-alias-scrollbar-bg-l2: #c5d1e5;
  --dsw-alias-scrollbar-hover-l1: #b4c4df;
  --dsw-alias-scrollbar-hover-l2: #a6b8d7;
  --dsw-alias-toast-bg: #223256;
  --dsw-alias-tooltip-bg: #1d2b4c;

  --dsw-specific-bubble: #eef3ff;
  --dsw-specific-bubble-highlight: #dce7ff;
  --dsw-specific-input-major: #ffffff;
  --dsw-specific-login-input: #f8faff;
  --dsw-specific-menu: #ffffff;
  --dsw-specific-selector: #f1f4fa;
  --dsw-specific-sidebar-fill: #f8faff;
  --dsw-specific-sidebar-nav-item-active-accent: #fbeaf3;
  --dsw-specific-sidebar-nav-item-active: #eef3ff;
  --dsw-specific-sidebar-nav-item-hover: #f3f6fc;
  --dsw-specific-tip: #f1f4fa;
}

html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] {
  color-scheme: dark;
  background: #111a31;

  --dsw-alias-bg-base: #111a31;
  --dsw-alias-bg-layer-1: #18233e;
  --dsw-alias-bg-layer-2: #1d2947;
  --dsw-alias-bg-layer-3: #223052;
  --dsw-alias-bg-module-platform: #1c2845;
  --dsw-alias-bg-multi-select: #202d4b;
  --dsw-alias-bg-overlay: #2a3a60;
  --dsw-alias-bg-skeleton: rgba(255, 255, 255, 0.07);
  --dsw-alias-border-l1: rgba(220, 231, 255, 0.07);
  --dsw-alias-border-l2: rgba(220, 231, 255, 0.13);
  --dsw-alias-border-l2-darkmode-thin: rgba(220, 231, 255, 0.08);
  --dsw-alias-border-l3: rgba(220, 231, 255, 0.18);
  --dsw-alias-border-l4: rgba(220, 231, 255, 0.24);
  --dsw-alias-brand-primary: #f3f6ff;
  --dsw-alias-brand-primary-invert: #111a31;
  --dsw-alias-brand-text: #f3f6ff;
  --dsw-alias-brand-primary-new-colorprimary-new-color: #6f98ff;
  --dsw-alias-button-info-fill: #5b88ff;
  --dsw-alias-button-info-hover: #81a3ff;
  --dsw-alias-button-primary-dimmed: #2a3a60;
  --dsw-alias-button-primary-hover: #dbe5ff;
  --dsw-alias-button-floating-fill: #1d2947;
  --dsw-alias-button-floating-hover: #263657;
  --dsw-alias-button-elevated-fill: #1d2947;
  --dsw-alias-button-contrast-fill: #f3f6ff;
  --dsw-alias-interactive-bg-hover: rgba(255, 255, 255, 0.08);
  --dsw-alias-interactive-bg-hover-accent: rgba(236, 79, 154, 0.18);
  --dsw-alias-interactive-bg-hover-solid: #2a3a60;
  --dsw-alias-interactive-bg-active: rgba(111, 152, 255, 0.2);
  --dsw-alias-interactive-bg-hover-danger: rgba(236, 79, 154, 0.15);
  --dsw-alias-label-primary: #f3f6ff;
  --dsw-alias-label-primary-bluish: #e2eaff;
  --dsw-alias-label-primary-dimmed: #c0cce4;
  --dsw-alias-label-primary-foreground: #111a31;
  --dsw-alias-label-primary-inverted: #1a2744;
  --dsw-alias-label-secondary: #c0cce4;
  --dsw-alias-label-tertiary: #9eacc8;
  --dsw-alias-label-caption: #7787a6;
  --dsw-alias-label-dimmed: #425271;
  --dsw-alias-state-business-primary: #6f98ff;
  --dsw-alias-state-business-tertiary: #2a3a60;
  --dsw-alias-state-error-primary: #ff7fa3;
  --dsw-alias-state-error-secondary: #ff9db8;
  --dsw-alias-state-success-primary: #67c69d;
  --dsw-alias-state-success-secondary: #8ad8b6;
  --dsw-alias-state-success-tertiary: #1d443b;
  --dsw-alias-state-warn-label: #f2bd67;
  --dsw-alias-state-warn-primary: #e6a64c;
  --dsw-alias-state-warn-secondary: #f3c982;
  --dsw-alias-state-warn-tertiary: #4a3b26;
  --dsw-alias-scrollbar-bg-l1: #425271;
  --dsw-alias-scrollbar-bg-l2: #536587;
  --dsw-alias-scrollbar-hover-l1: #5f73a0;
  --dsw-alias-scrollbar-hover-l2: #6e83b2;
  --dsw-alias-toast-bg: #0b1226;
  --dsw-alias-tooltip-bg: #0b1226;
  --dsw-specific-bubble: #243455;
  --dsw-specific-bubble-highlight: #30456f;
  --dsw-specific-input-major: #1a2744;
  --dsw-specific-login-input: #17233e;
  --dsw-specific-menu: #202f50;
  --dsw-specific-selector: #263657;
  --dsw-specific-sidebar-fill: #141f38;
  --dsw-specific-sidebar-nav-item-active-accent: #4a2947;
  --dsw-specific-sidebar-nav-item-active: #263657;
  --dsw-specific-sidebar-nav-item-hover: #202f50;
  --dsw-specific-tip: #263657;
}

html[data-dsh-product='xr-harness'] body::before {
  position: fixed;
  z-index: 1000;
  top: 0;
  right: 0;
  left: 0;
  height: 2px;
  background: linear-gradient(90deg, var(--xr-blue-600), var(--xr-pink-500));
  content: '';
  pointer-events: none;
}

html[data-dsh-product='xr-harness'] button,
html[data-dsh-product='xr-harness'] input,
html[data-dsh-product='xr-harness'] textarea,
html[data-dsh-product='xr-harness'] select {
  -webkit-font-smoothing: antialiased;
}

/* Sidebar */
/* The name slot carries a two-line column (name + slogan); the host pins both
   boxes to height/line-height 24px inside an overflow:hidden .brand, which
   shaves the glyphs. Let them grow to the column's real height instead. */
html[data-dsh-product='xr-harness'] [class*='_brandName'] {
  color: var(--xr-ink) !important;
  letter-spacing: 0.015em;
  height: auto;
  min-height: 24px;
  line-height: 1.25;
}

html[data-dsh-product='xr-harness'] [class*='_brandIdentity'] {
  gap: 9px;
  height: auto;
  min-height: 24px;
}

html[data-dsh-product='xr-harness'] button[class*='_newSession'] {
  border-color: #cbd8f2 !important;
  border-radius: 10px !important;
  background: linear-gradient(135deg, #f5f8ff, #fff8fc) !important;
  color: var(--xr-blue-700) !important;
  box-shadow: none !important;
}

html[data-dsh-product='xr-harness'] button[class*='_newSession']:hover {
  border-color: #aabff0 !important;
  background: linear-gradient(135deg, #edf3ff, #fff0f7) !important;
}

html[data-dsh-product='xr-harness'] [class*='_regionArea'] {
  scrollbar-color: #c8d4e8 transparent;
}

/* Conversation header and tabs */
html[data-dsh-product='xr-harness'] [class\$='_header'] {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.78), rgba(255, 255, 255, 0)) !important;
}

html[data-dsh-product='xr-harness'] [class\$='_crumbCurrent'] {
  color: var(--xr-ink) !important;
  font-weight: 600;
}

html[data-dsh-product='xr-harness'] [class\$='_tabActive'] {
  color: var(--xr-blue-700) !important;
}

html[data-dsh-product='xr-harness'] [class\$='_tabActive']::after {
  background: var(--xr-action) !important;
}

html[data-dsh-product='xr-harness'] [class*='_headerActions'] [class*='_label'] {
  color: var(--xr-muted) !important;
}

html[data-dsh-product='xr-harness'] [class*='_headerActions'] svg {
  color: var(--xr-muted);
}

html[data-dsh-product='xr-harness'] [class*='_sessionLogButton'] {
  border-color: var(--xr-line-strong) !important;
  border-radius: 9px !important;
  background: #ffffff !important;
  color: var(--xr-blue-700) !important;
}

/* Conversation surfaces */
html[data-dsh-product='xr-harness'] [class*='_bubble']:not([role='tooltip']) {
  border: 1px solid rgba(47, 107, 255, 0.08);
  background: var(--dsw-specific-bubble) !important;
}

/* Tooltip bubbles are a separate DSH primitive, not conversation content.
   Keep their dark surface so the primitive's light label remains readable. */
html[data-dsh-product='xr-harness'] [role='tooltip'] {
  background: var(--dsw-alias-tooltip-bg) !important;
  color: var(--dsw-static-neutral-bluish-00) !important;
}

/* 卡片一律扁平:描边分层,不带投影。 */
html[data-dsh-product='xr-harness'] [class*='_card'] {
  border-color: var(--xr-line) !important;
  box-shadow: none !important;
}

html[data-dsh-product='xr-harness'] [class*='_primary'] {
  background: var(--xr-blue-600) !important;
}

html[data-dsh-product='xr-harness'] [class*='_primary']:hover:not(:disabled) {
  background: var(--xr-blue-700) !important;
}

html[data-dsh-product='xr-harness'] [class*='_iconButton']:hover:not(:disabled) {
  background: var(--xr-hover-bg) !important;
}

html[data-dsh-product='xr-harness'] [class*='_input'] {
  caret-color: var(--xr-blue-600);
}

html[data-dsh-product='xr-harness'] [class*='_placeholder'] {
  color: #9aa6b8 !important;
}

/* Keep the dark mode readable while preserving the same brand signal. */
html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] [class\$='_header'] {
  background: linear-gradient(180deg, rgba(24, 35, 62, 0.82), rgba(24, 35, 62, 0)) !important;
}

html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] button[class*='_newSession'],
html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] [class*='_sessionLogButton'] {
  background: #1d2947 !important;
  color: #9bb5ff !important;
}

html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] [class*='_themeCube'][class*='_selected'] {
  border-color: #81a3ff !important;
  background: #2a3a60 !important;
  color: #f3f6ff !important;
}

/* ── 外观选项(Plugins 页 xr-brand 配置面板;data 属性由 client/index.ts 订阅写入) ── */

html[data-dsh-product='xr-harness'][data-xr-topbar='off'] body::before {
  display: none;
}

html[data-dsh-product='xr-harness'][data-xr-new-session='flat'] button[class*='_newSession'] {
  background: #ffffff !important;
  box-shadow: none !important;
}

/* 内容区宽度与侧边栏方位都挂在 html 的 data 属性上(见"外观选项")。
   内容区宽度:宿主把会话栏宽度收在一个 CSS 变量里(默认 748px),
   :root 上一个声明即可全局生效;auto 不写变量,原样沿用宿主默认。 */
html[data-dsh-product='xr-harness'][data-xr-content-width='narrow'] { --dsh-chat-content-width: 760px; }
html[data-dsh-product='xr-harness'][data-xr-content-width='wide'] { --dsh-chat-content-width: 920px; }
html[data-dsh-product='xr-harness'][data-xr-content-width='full'] { --dsh-chat-content-width: 1120px; }

/* ── 侧边栏方位:右侧 ──
   宿主 AppFrame 的列顺序由内联网格 + DOM 顺序决定(侧栏 → 中栏 → 右栏),
   没有方位开关。整帧 direction:rtl 会让网格按视觉从右往左排布,侧栏就
   落到右缘;每个子列再复位成 ltr,文字、图标、滚动方向不受影响。
   宿主列容器按物理方向写死边线,翻转后按左右互换补偿。

   选择器为什么不写类名:宿主帧的类名是构建工具按模块随机化生成的
   (ipz14a_frame / host_sidebarCol_xxx),前缀不稳定;面板刷新和宿主升版
   都可能换一份。这里只认结构——窗口最外层那个带内联 grid-template-columns
   的容器就是帧,帧的直接子元素即侧栏/中栏/右栏/底栏/浮层。 */
[data-xr-sidebar-side-frame] { direction: rtl; }
[data-xr-sidebar-side-frame] > * { direction: ltr; }
[data-xr-sidebar-side-frame] > :first-child {
  border-right: none !important;
  border-left: 0.5px solid var(--dsw-alias-border-l3) !important;
}
[data-xr-sidebar-side-frame] > :nth-child(2) {
  border-left: none !important;
  border-right: 0.5px solid var(--dsw-alias-border-l3) !important;
}

/* 纯蓝预设:粉位让给蓝系。 */
html[data-dsh-product='xr-harness'][data-xr-preset='blue'] body {
  --xr-pink-500: #5b88ff;
  --xr-pink-700: #2458d8;
  --xr-pink-100: #e9f0ff;
  --xr-pink-050: #f3f6ff;
  --dsw-alias-interactive-bg-hover-accent: rgba(47, 107, 255, 0.08);
  --dsw-alias-state-error-primary: #2458d8;
}

/* 墨色预设:低饱和的蓝灰双色。 */
html[data-dsh-product='xr-harness'][data-xr-preset='mono'] body {
  --xr-blue-600: #3f5175;
  --xr-blue-700: #2c3a57;
  --xr-blue-100: #e7eaf1;
  --xr-blue-050: #f2f4f8;
  --xr-pink-500: #5d6b87;
  --xr-pink-700: #3f4d68;
  --xr-pink-100: #e9ebf1;
  --xr-pink-050: #f4f5f9;
  --dsw-alias-state-business-primary: #3f5175;
}

/* ── 暗色主题的 XR 品牌调色板 ──
 * 浅色值定义在 :root,但暗色块只重定义过 --dsw-alias-*;品牌变量若不跟
 * 随,会出现:侧栏品牌名(--xr-ink 深墨色)沉进深底、工具 chip hover 的
 * --xr-blue-050(#f3f6ff)近白爆闪、主按钮/开关保持过饱和浅蓝。此块在
 * 上方预设之后声明:预设与其同为 (0,3,2),此处按源序胜出;各预设的暗色
 * 伴随值再在其后补齐。 */
html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] {
  --xr-blue-950: #0b1226;
  --xr-blue-900: #e2eaff;
  --xr-blue-700: #81a3ff;
  --xr-blue-600: #5b88ff;
  --xr-blue-500: #6f98ff;
  --xr-blue-100: #2a3a60;
  --xr-blue-050: #263657;
  --xr-pink-700: #ff9db8;
  --xr-pink-600: #ff7fa3;
  --xr-pink-500: #ec4f9a;
  --xr-pink-100: #4a2947;
  --xr-pink-050: #3a2340;
  --xr-ink: #f3f6ff;
  --xr-text: #c9d4ea;
  --xr-muted: #9eacc8;
  --xr-line: #2a3a60;
  --xr-line-strong: #3a4d75;
}

/* 纯蓝预设的暗色伴随值(粉位继续让给蓝系)。 */
html[data-dsh-product='xr-harness'][data-xr-preset='blue'] body[data-ds-dark-theme] {
  --xr-pink-500: #6f98ff;
  --xr-pink-700: #9bb5ff;
  --xr-pink-100: #2a3a60;
  --xr-pink-050: #263657;
  --dsw-alias-interactive-bg-hover-accent: rgba(111, 152, 255, 0.16);
  --dsw-alias-state-error-primary: #81a3ff;
}

/* 墨色预设的暗色伴随值(低饱和蓝灰在深底上提亮)。 */
html[data-dsh-product='xr-harness'][data-xr-preset='mono'] body[data-ds-dark-theme] {
  --xr-blue-600: #7d8fae;
  --xr-blue-700: #97a7c4;
  --xr-blue-100: #2a3450;
  --xr-blue-050: #242e48;
  --xr-pink-500: #8b99b5;
  --xr-pink-700: #c0cce4;
  --xr-pink-100: #2e3448;
  --xr-pink-050: #283048;
  --dsw-alias-state-business-primary: #7d8fae;
}

/* ── 插件配置表单(Plugins 页四个组件行共用的配置面板)── */

[data-xr-config-form] {
  --xrcf-line: var(--dsw-alias-border-l2, rgba(31, 57, 112, 0.12));
  --xrcf-line-soft: var(--dsw-alias-border-l1, rgba(31, 57, 112, 0.07));
  --xrcf-surface: var(--dsw-alias-bg-layer-1, #ffffff);
  --xrcf-sunken: var(--dsw-alias-bg-layer-2, var(--xrcf-surface));
  font-variant-numeric: tabular-nums;
}
[data-xr-config-form] * { box-sizing: border-box; }
[data-xr-config-form] .xrcf-hint, [data-xr-config-form].xrcf-hint { opacity: 0.6; font-size: 0.8125rem; margin: 4px 0; }
[data-xr-config-form] .xrcf-summary, [data-xr-config-form].xrcf-summary { opacity: 0.7; font-size: 0.8125rem; }

/* 表单骨架:分组卡片双列平铺(窄容器自动回落单列,≤2 列封顶);保存条独立成块以便吸附 */
[data-xr-config-form] .xrcf-body { display: block; max-width: 920px; }
[data-xr-config-form] .xrcf-groups {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(400px, 1fr));
  gap: 12px; align-items: start;
}

/* 分组 = 边框卡片(扁平:层次只用边框+背景,无阴影、无 hover 抬升) */
[data-xr-config-form] .xrcf-group {
  border: 1px solid var(--xrcf-line-soft); border-radius: 12px;
  background: var(--xrcf-surface); overflow: hidden;
}
/* 无头首组(未入组的字段)不做成卡片,保持平铺 */
[data-xr-config-form] .xrcf-group[data-named='false'] {
  border: none; border-radius: 0; background: none; overflow: visible;
}
[data-xr-config-form] .xrcf-group-head {
  display: flex; align-items: center; gap: 8px;
  padding: 10px 16px; border-bottom: 1px solid var(--xrcf-line-soft);
  background: var(--xrcf-sunken);
  font-size: 0.8125rem; font-weight: 600; letter-spacing: 0.02em;
  color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-config-form] .xrcf-group-head::before {
  content: ''; width: 3px; height: 12px; border-radius: 2px; flex: 0 0 auto;
  background: var(--xr-blue-600, #2f6bff);
}

/* 字段行:标签列 / 控件列 / 恢复继承 */
[data-xr-config-form] .xrcf-row {
  position: relative;
  display: grid; grid-template-columns: minmax(148px, 208px) minmax(168px, 1fr) 26px;
  gap: 12px; align-items: center; padding: 11px 16px;
  transition: background-color 120ms ease;
}
[data-xr-config-form] .xrcf-group[data-named='false'] .xrcf-row { padding: 11px 2px; }
[data-xr-config-form] .xrcf-row + .xrcf-row { border-top: 1px solid var(--xrcf-line-soft); }
[data-xr-config-form] .xrcf-group[data-named='false'] .xrcf-row + .xrcf-row { border-top: none; }
[data-xr-config-form] .xrcf-row:hover { background: var(--dsw-alias-interactive-bg-hover, rgba(47, 107, 255, 0.05)); }
/* 本次会话有未保存修改的字段:行左缘细竖条 */
[data-xr-config-form] .xrcf-row[data-dirty='true']::after {
  content: ''; position: absolute; left: 0; top: 9px; bottom: 9px; width: 3px; border-radius: 2px;
  background: var(--xr-blue-600, #2f6bff);
}
[data-xr-config-form] .xrcf-label {
  display: flex; flex-direction: column; align-items: flex-start; gap: 3px;
  cursor: default; min-width: 0;
}
[data-xr-config-form] .xrcf-label-line {
  display: flex; gap: 6px; align-items: center; flex-wrap: wrap;
  font-size: 0.8125rem; color: var(--dsw-alias-label-primary, #17233f);
}
[data-xr-config-form] .xrcf-desc {
  font-size: 0.6875rem; font-weight: 400; line-height: 1.45;
  color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-config-form] .xrcf-label em {
  font-style: normal; font-size: 0.625rem; letter-spacing: 0.05em;
  padding: 0 5px; border-radius: 4px; line-height: 1.5;
  background: var(--dsw-alias-bg-layer-3, #f5f7fc);
  border: 1px solid var(--xrcf-line-soft); opacity: 0.75;
}
[data-xr-config-form] .xrcf-override-dot {
  width: 6px; height: 6px; border-radius: 3px; flex: 0 0 auto;
  background: var(--xr-blue-600, #2f6bff);
}
/* 视觉隐藏:覆盖 / 未保存状态的无障碍文本(进标签 → 控件可读名) */
[data-xr-config-form] .xrcf-sr {
  position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0;
  overflow: hidden; clip: rect(0 0 0 0); clip-path: inset(50%);
  white-space: nowrap; border: 0;
}
[data-xr-config-form] .xrcf-row[data-desc='true'] { align-items: start; }
[data-xr-config-form] .xrcf-row[data-desc='true'] .xrcf-control,
[data-xr-config-form] .xrcf-row[data-desc='true'] .xrcf-reset { padding-top: 2px; }
[data-xr-config-form] .xrcf-control { min-width: 0; }

[data-xr-config-form] .xrcf-input {
  font: inherit; font-size: 0.8125rem; padding: 6px 10px; border-radius: 8px;
  border: 1px solid var(--xrcf-line); background: var(--xrcf-surface); color: inherit;
  width: 100%; transition: border-color 150ms ease, box-shadow 150ms ease;
}
[data-xr-config-form] .xrcf-input:hover { border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14)); }
[data-xr-config-form] .xrcf-input:focus {
  border-color: var(--xr-blue-600, #2f6bff);
  box-shadow: 0 0 0 3px rgba(47, 107, 255, 0.12); outline: none;
}
[data-xr-config-form] .xrcf-json { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.75rem; }
[data-xr-config-form] select.xrcf-input {
  appearance: none; -webkit-appearance: none;
  padding: 6px 28px 6px 10px; cursor: pointer;
  background-image: url("data:image/svg+xml;charset=utf-8,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%2374819a' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
  background-repeat: no-repeat; background-position: right 10px center;
}
[data-xr-config-form] input[type='number'].xrcf-input::-webkit-outer-spin-button,
[data-xr-config-form] input[type='number'].xrcf-input::-webkit-inner-spin-button {
  -webkit-appearance: none; margin: 0;
}
[data-xr-config-form] input[type='number'].xrcf-input { -moz-appearance: textfield; appearance: textfield; }

/* 开关(toggle 字段) */
[data-xr-config-form] .xrcf-switch { position: relative; display: inline-block; width: 38px; height: 22px; }
[data-xr-config-form] .xrcf-switch input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; }
[data-xr-config-form] .xrcf-track {
  display: block; width: 100%; height: 100%; border-radius: 999px;
  background: var(--dsw-alias-bg-layer-3, #f5f7fc); border: 1px solid var(--xrcf-line);
  transition: background-color 180ms ease, border-color 180ms ease; pointer-events: none;
}
[data-xr-config-form] .xrcf-knob {
  position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%;
  background: #ffffff; box-shadow: 0 1px 3px rgba(23, 35, 63, 0.25);
  transition: transform 200ms cubic-bezier(0.34, 1.56, 0.64, 1);
}
[data-xr-config-form] .xrcf-switch input:checked + .xrcf-track {
  background: var(--xr-blue-600, #2f6bff); border-color: var(--xr-blue-700, #2458d8);
}
[data-xr-config-form] .xrcf-switch input:checked + .xrcf-track .xrcf-knob { transform: translateX(16px); }
[data-xr-config-form] .xrcf-switch input:focus-visible + .xrcf-track {
  outline: 2px solid var(--xr-blue-600, #2f6bff); outline-offset: 2px;
}

/* 恢复继承按钮 */
[data-xr-config-form] .xrcf-reset {
  border: none; background: none; padding: 4px; font: inherit; font-size: 0.9375rem;
  line-height: 1; border-radius: 6px; cursor: pointer; color: inherit;
  opacity: 0.2; transition: opacity 150ms ease, color 150ms ease, background-color 150ms ease;
}
/* 启用态保持可见(对比度 ≥3:1);行悬停或行内聚焦时再提亮 */
[data-xr-config-form] .xrcf-reset:not(:disabled) { opacity: 0.55; }
[data-xr-config-form] .xrcf-row:hover .xrcf-reset:not(:disabled),
[data-xr-config-form] .xrcf-row:focus-within .xrcf-reset:not(:disabled) { opacity: 0.75; }
[data-xr-config-form] .xrcf-reset:not(:disabled):hover {
  opacity: 1; color: var(--dsw-alias-state-error-primary, #c7355e);
  background: color-mix(in srgb, var(--dsw-alias-state-error-primary, #c7355e) 8%, transparent);
}
[data-xr-config-form] .xrcf-reset:not(:disabled):focus-visible { outline: 2px solid var(--xr-blue-600, #2f6bff); opacity: 1; }
[data-xr-config-form] .xrcf-reset:disabled { cursor: default; }

/* 保存条:吸附底缘(滚动容器不支持时回落为表单尾部的静态条) */
[data-xr-config-form] .xrcf-footer {
  position: sticky; bottom: 0; z-index: 2;
  display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
  margin-top: 12px; padding: 10px 14px;
  background: var(--xrcf-surface);
  border: 1px solid var(--xrcf-line-soft); border-radius: 10px;
}
[data-xr-config-form] .xrcf-save {
  display: inline-flex; align-items: center; gap: 8px;
  border: none; background: var(--xr-blue-600, #2f6bff);
  color: var(--dsw-alias-label-primary-foreground, #fff);
  border-radius: 8px; padding: 6px 18px; font: inherit; font-weight: 600;
  cursor: pointer; transition: background-color 150ms ease, transform 150ms ease;
}
[data-xr-config-form] .xrcf-save:hover:not(:disabled) { background: var(--xr-blue-700, #2458d8); }
[data-xr-config-form] .xrcf-save:active:not(:disabled) { transform: scale(0.98); }
[data-xr-config-form] .xrcf-save:disabled { opacity: 0.45; cursor: default; }
[data-xr-config-form] .xrcf-save:focus-visible { outline: 2px solid var(--xr-blue-600, #2f6bff); outline-offset: 2px; }
[data-xr-config-form] .xrcf-discard {
  border: 1px solid var(--xrcf-line); background: none;
  border-radius: 8px; padding: 6px 14px; font: inherit; font-size: 0.8125rem; font-weight: 500;
  cursor: pointer; color: var(--dsw-alias-label-secondary, #4f5e78);
  transition: border-color 150ms ease, color 150ms ease;
}
[data-xr-config-form] .xrcf-discard:hover { border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14)); color: var(--dsw-alias-label-primary, #17233f); }
[data-xr-config-form] .xrcf-discard:focus-visible { outline: 2px solid var(--xr-blue-600, #2f6bff); outline-offset: 2px; }

[data-xr-config-form] .xrcf-rowreset,
[data-xr-config-form] .xrcf-export {
  border: 1px solid var(--xrcf-line); background: none;
  border-radius: 8px; padding: 6px 14px; font: inherit; font-size: 0.8125rem; font-weight: 500;
  cursor: pointer; color: var(--dsw-alias-label-secondary, #4f5e78);
  transition: border-color 150ms ease, color 150ms ease;
}
[data-xr-config-form] .xrcf-rowreset:hover,
[data-xr-config-form] .xrcf-export:hover { border-color: var(--dsw-alias-border-l3, rgba(31, 57, 112, 0.14)); color: var(--dsw-alias-label-primary, #17233f); }
[data-xr-config-form] .xrcf-rowreset:focus-visible,
[data-xr-config-form] .xrcf-export:focus-visible { outline: 2px solid var(--xr-blue-600, #2f6bff); outline-offset: 2px; }
[data-xr-config-form] .xrcf-export { margin-left: auto; }
[data-xr-config-form] .xrcf-ok { color: var(--dsw-alias-state-success-primary, #2f8d68); font-size: 0.8125rem; }
[data-xr-config-form] .xrcf-changes {
  font-size: 0.8125rem; font-variant-numeric: tabular-nums;
  color: var(--dsw-alias-label-secondary, #4f5e78);
}
[data-xr-config-form] .xrcf-bad { color: var(--dsw-alias-state-error-primary, #c7355e); font-size: 0.8125rem; }
[data-xr-config-form] .xrcf-spin {
  width: 12px; height: 12px; border-radius: 50%; flex: 0 0 auto;
  border: 2px solid rgba(255, 255, 255, 0.35); border-top-color: #fff;
  animation: xrcf-rotate 800ms linear infinite;
}
@keyframes xrcf-rotate { to { transform: rotate(360deg); } }
`;
		// src/client/configui/schema.ts
		/** 读一个数字引用 id。 */
		function refId(value) {
			return typeof value === "number" ? value : void 0;
		}
		/**
		* 解析一个命名空间 schema 的顶层字段。
		* @param schemaJson - 镜像下发的 schema.toJSON() 文档({uid, refs})。
		* @returns 可渲染字段,按 dict 声明顺序;解析失败返回空表(页面退化为原始 JSON 视图)。
		*/
		function fieldsOf(schemaJson) {
			if (typeof schemaJson !== "object" || schemaJson === null) return [];
			const doc = schemaJson;
			const uid = refId(doc.uid);
			const refs = doc.refs;
			if (uid === void 0 || typeof refs !== "object" || refs === null) return [];
			const table = refs;
			const root = table[String(uid)];
			if (root === void 0 || root.type !== "object" || root.meta?.hidden === true) return [];
			const fields = [];
			for (const [key, ref] of Object.entries(root.dict ?? {})) {
				const id = refId(ref);
				if (id === void 0) continue;
				const field = fieldOf(table, id, key);
				if (field !== void 0) fields.push(field);
			}
			return fields;
		}
		/** 解析单个字段节点(union 递归到 const 列表)。 */
		function fieldOf(table, id, key) {
			const node = table[String(id)];
			if (node === void 0 || node.meta?.hidden === true) return void 0;
			const label = typeof node.meta?.description === "string" && node.meta.description !== "" ? node.meta.description : key;
			const fallback = node.meta?.default;
			switch (node.type) {
				case "boolean": return {
					key,
					label,
					control: "toggle",
					fallback
				};
				case "string": return {
					key,
					label,
					control: node.meta?.role === "secret" ? "text" : "text",
					fallback
				};
				case "number": return {
					key,
					label,
					control: "number",
					fallback
				};
				case "union": {
					const options = [];
					for (const member of node.list ?? []) {
						const memberId = refId(member);
						if (memberId === void 0) continue;
						const constNode = table[String(memberId)];
						if (constNode?.type === "const" && (typeof constNode.value === "string" || typeof constNode.value === "number" || typeof constNode.value === "boolean")) {
							const value = String(constNode.value);
							options.push({
								value,
								label: value
							});
						}
					}
					if (options.length === 0) return void 0;
					return {
						key,
						label,
						control: "select",
						options,
						fallback
					};
				}
				default: return {
					key,
					label,
					control: "json",
					fallback
				};
			}
		}
		// src/client/configui/values.ts
		/** 两个配置值是否等价(JSON 序列化比较)。 */
		function sameValue(a, b) {
			return JSON.stringify(a) === JSON.stringify(b);
		}
		/**
		* 生效值:控件展示与脏标记共用的口径 —— 草稿优先;草稿无此键
		* (未设置 / 刚恢复继承)时回退组合基线,再回退 schema 默认。
		*/
		function effectiveValue(field, draft, base) {
			if (field.key in draft) return draft[field.key];
			if (base !== void 0 && field.key in base) return base[field.key];
			return field.fallback;
		}
		// src/client/configui/XrConfigForm.tsx
		/**
		* 通用插件配置表单:Plugins 行详情页 `plugins.row.config` 占位渲染器。
		* 字段与控件由宿主 schema(镜像下发)驱动;值与写入来自页面供应的
		* ConfigPageForm(state + mutate,修订号栅栏)。分组与中文补注来自
		* labels.ts(GROUPS / ZH_LABELS / OPTION_LABELS),组序与组内键序即
		* 交互顺序。草稿 + 保存 + 逐字段恢复继承 + 整体放弃修改;分组渲染为
		* 边框卡片双列平铺(无阴影),未保存修改以行左缘竖条 + 底部计数
		* 呈现,恢复继承后控件直接展示继承值(组合基线,缺省回退 schema 默认),保存条吸附
		* 底缘。视觉层挂在 [data-xr-config-form](样式由 xr-brand 主题表供应)。
		*/
		/** 渲染一个插件行配置(summary 一句话 / 完整表单)。 */
		function XrConfigForm({ view, form, namespace, copyFor, optionFor, groups, preface, pluginName, t }) {
			const ns = namespace();
			const fields = (0, react.useMemo)(() => fieldsOf(ns?.schema), [ns?.schema]);
			if (view === "summary") return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
				"data-xr-config-form": "",
				className: "xrcf-summary",
				children: [
					"⚙ ",
					t("fields"),
					": ",
					String(fields.length)
				]
			});
			if (ns === void 0 || form === void 0) return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", {
				"data-xr-config-form": "",
				className: "xrcf-hint",
				children: t("unavailable")
			});
			if (form.state.status !== "ready") return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", {
				"data-xr-config-form": "",
				className: "xrcf-hint",
				children: t("loading")
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsx)(FormBody, {
				fields,
				form,
				copyFor,
				optionFor,
				groups: groups(),
				preface: preface?.(),
				pluginName,
				t
			});
		}
		/**
		* 按分组元数据把字段切成有序组;组序与组内键序都取自元数据(交互
		* 顺序),schema 只决定字段存在性与控件类型。不在任何组里的字段进
		* 无头首组。
		*/
		function groupFields(fields, groups) {
			if (groups === void 0) return [{
				name: void 0,
				fields
			}];
			const byKey = new Map(fields.map((field) => [field.key, field]));
			const grouped = /* @__PURE__ */ new Set();
			for (const group of groups) for (const key of group.keys) grouped.add(key);
			const rest = fields.filter((field) => !grouped.has(field.key));
			const ordered = [];
			if (rest.length > 0) ordered.push({
				name: void 0,
				fields: rest
			});
			for (const group of groups) {
				const bucket = group.keys.map((key) => byKey.get(key)).filter((field) => field !== void 0);
				if (bucket.length > 0) ordered.push({
					name: group.name,
					fields: bucket
				});
			}
			return ordered;
		}
		/** 完整表单体:草稿态 + 分组卡片双列 + 吸附式保存条 + 逐字段恢复继承。 */
		function FormBody({ fields, form, copyFor, optionFor, groups, preface, pluginName, t }) {
			const initial = form.state.value;
			const userLayer = form.state.user;
			const baseLayer = typeof form.state.base === "object" && form.state.base !== null ? form.state.base : void 0;
			const [draft, setDraft] = (0, react.useState)(() => ({ ...initial ?? {} }));
			const [cleared, setCleared] = (0, react.useState)(() => /* @__PURE__ */ new Set());
			const [busy, setBusy] = (0, react.useState)(false);
			const [saved, setSaved] = (0, react.useState)(false);
			const [error, setError] = (0, react.useState)(null);
			const [copied, setCopied] = (0, react.useState)(false);
			const overridden = (key) => userLayer !== void 0 && key in userLayer && !cleared.has(key);
			/** 本次会话里被改过或被清除继承的字段(保存前提示;与控件展示的生效值对齐)。 */
			const isDirty = (field) => cleared.has(field.key) || !sameValue(effectiveValue(field, draft, baseLayer), initial?.[field.key]);
			const dirtyCount = fields.filter(isDirty).length;
			const change = (key, value) => {
				setCleared((previous) => {
					if (!previous.has(key)) return previous;
					const next = new Set(previous);
					next.delete(key);
					return next;
				});
				setDraft((previous) => ({
					...previous,
					[key]: value
				}));
				setSaved(false);
			};
			const reset = (key) => {
				if (userLayer !== void 0 && key in userLayer) setCleared((previous) => new Set(previous).add(key));
				setDraft((previous) => {
					const next = { ...previous };
					delete next[key];
					return next;
				});
				setSaved(false);
			};
			/**
			* 整行恢复默认:把所有在用户层有覆盖的字段一次性标为清除,保存时统一发
			* unset。复用逐字段的清除语义(而不是直接恢复 schema 默认值),所以
			* 组合基线层(profile 补丁/预设)给出的值依然生效,不会被打回出厂值。
			*/
			const resetRow = () => {
				if (userLayer === void 0) return;
				setCleared((previous) => {
					const next = new Set(previous);
					for (const key of Object.keys(userLayer)) next.add(key);
					return next;
				});
				setDraft({ ...initial ?? {} });
				setSaved(false);
			};
			/** 该行当前是否存在任何行级覆盖(决定"整行恢复默认"是否可用)。 */
			const rowOverridden = userLayer !== void 0 && Object.keys(userLayer).length > 0;
			/**
			* 导出当前生效值:一段可直接贴进 profile 补丁的片段。取草稿层(即
			* 面板上看到的生效值),而不是用户层 —— 操作员要抄走的是"现在实际
			* 在跑的东西",包含继承来的默认值。
			*/
			const exportPatch = () => {
				const body = Object.entries(draft).filter(([key, value]) => !key.startsWith("__") && typeof value !== "function").map(([key, value]) => `      ${key}: ${JSON.stringify(value) ?? "null"}`);
				const text = [
					"plugins:",
					`  - name: ${pluginName()}`,
					"    config:",
					...body
				].join("\n");
				navigator.clipboard.writeText(text).then(() => {
					setCopied(true);
				}, () => {
					const blob = new Blob([text], { type: "text/yaml" });
					const url = URL.createObjectURL(blob);
					const anchor = document.createElement("a");
					anchor.href = url;
					anchor.download = "xr-config-patch.yml";
					anchor.click();
					URL.revokeObjectURL(url);
				});
			};
			/** 放弃本次会话的全部草稿改动,回到加载时的值。 */
			const discard = () => {
				setDraft({ ...initial ?? {} });
				setCleared(/* @__PURE__ */ new Set());
				setSaved(false);
				setError(null);
			};
			const save = async () => {
				setBusy(true);
				setError(null);
				try {
					const ops = [];
					for (const field of fields) {
						if (cleared.has(field.key)) {
							if (overridden(field.key) || userLayer !== void 0 && field.key in userLayer) ops.push({
								op: "unset",
								path: [field.key]
							});
							continue;
						}
						if (field.key in draft && !sameValue(draft[field.key], initial?.[field.key])) ops.push({
							op: "set",
							path: [field.key],
							value: draft[field.key]
						});
					}
					if (ops.length === 0) {
						setSaved(true);
						return;
					}
					if (fieldJsonInvalid(fields, draft)) {
						setError(t("saveFailed"));
						return;
					}
					if (!await form.mutate(ops, form.state.revision)) {
						setError(t("saveFailed"));
						return;
					}
					setCleared(/* @__PURE__ */ new Set());
					setSaved(true);
				} catch (e) {
					setError(`${t("saveFailed")}: ${e instanceof Error ? e.message : String(e)}`);
				} finally {
					setBusy(false);
				}
			};
			if (fields.length === 0 && preface === void 0) return /* @__PURE__ */ (0, react_jsx_runtime.jsx)("p", {
				"data-xr-config-form": "",
				className: "xrcf-hint",
				children: t("nothing")
			});
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				"data-xr-config-form": "",
				className: "xrcf-body",
				children: [
					preface,
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
						className: "xrcf-groups",
						children: groupFields(fields, groups).map((group, index) => /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("section", {
							className: "xrcf-group",
							"data-named": group.name !== void 0,
							children: [group.name !== void 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
								className: "xrcf-group-head",
								children: group.name
							}) : null, group.fields.map((field) => /* @__PURE__ */ (0, react_jsx_runtime.jsx)(FieldRow, {
								field,
								copy: copyFor(field.key, field.label),
								draft,
								base: baseLayer,
								overridden: overridden(field.key),
								dirty: isDirty(field),
								optionFor,
								onChange: change,
								onReset: reset,
								t
							}, field.key))]
						}, group.name ?? `_${String(index)}`))
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
						className: "xrcf-footer",
						children: [
							/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("button", {
								type: "button",
								className: "xrcf-save",
								disabled: busy || dirtyCount === 0,
								onClick: () => {
									save();
								},
								children: [busy ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrcf-spin" }) : null, t("save")]
							}),
							dirtyCount > 0 && !busy ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
								type: "button",
								className: "xrcf-discard",
								onClick: discard,
								children: t("discard")
							}) : null,
							rowOverridden && !busy ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
								type: "button",
								className: "xrcf-rowreset",
								onClick: resetRow,
								children: t("rowReset")
							}) : null,
							!busy ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
								type: "button",
								className: "xrcf-export",
								onClick: exportPatch,
								children: copied ? t("exported") : t("export")
							}) : null,
							saved && !busy ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
								className: "xrcf-ok",
								role: "status",
								children: ["✓ ", t("saved")]
							}) : dirtyCount > 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
								className: "xrcf-changes",
								role: "status",
								children: t("changes").replace("{n}", String(dirtyCount))
							}) : null,
							error !== null ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
								className: "xrcf-bad",
								role: "alert",
								children: error
							}) : null
						]
					})
				]
			});
		}
		/** JSON 字段在保存前做一次可解析检查。 */
		function fieldJsonInvalid(fields, draft) {
			for (const field of fields) {
				if (field.control !== "json" || clearedOut(field.key, draft)) continue;
				const value = draft[field.key];
				if (value === void 0 || typeof value !== "string") continue;
				try {
					JSON.parse(value);
				} catch {
					return true;
				}
			}
			return false;
		}
		/** 字段是否已被本次会话清除(草稿中无值即视为未设置)。 */
		function clearedOut(key, draft) {
			return !(key in draft);
		}
		/** 一行字段控件(标签+补注列 / 控件列 / 恢复继承)。 */
		function FieldRow({ field, copy, draft, base, overridden, dirty, optionFor, onChange, onReset, t }) {
			const raw = effectiveValue(field, draft, base);
			return /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("div", {
				className: "xrcf-row",
				"data-overridden": overridden,
				"data-dirty": dirty,
				"data-desc": copy.desc !== void 0,
				title: dirty ? t("field.changed") : void 0,
				children: [
					/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("label", {
						className: "xrcf-label",
						htmlFor: `xrcf-${field.key}`,
						children: [/* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
							className: "xrcf-label-line",
							children: [
								/* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { children: copy.label }),
								field.control === "json" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("em", { children: "JSON" }) : null,
								overridden ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrcf-override-dot",
									title: t("field.overridden")
								}) : null,
								overridden ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrcf-sr",
									children: t("field.overridden")
								}) : null,
								dirty ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
									className: "xrcf-sr",
									children: t("field.changed")
								}) : null
							]
						}), copy.desc !== void 0 ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
							className: "xrcf-desc",
							children: copy.desc
						}) : null]
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("div", {
						className: "xrcf-control",
						children: field.control === "toggle" ? /* @__PURE__ */ (0, react_jsx_runtime.jsxs)("span", {
							className: "xrcf-switch",
							children: [/* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
								id: `xrcf-${field.key}`,
								type: "checkbox",
								checked: raw === true,
								onChange: (event) => {
									onChange(field.key, event.target.checked);
								}
							}), /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", {
								className: "xrcf-track",
								children: /* @__PURE__ */ (0, react_jsx_runtime.jsx)("span", { className: "xrcf-knob" })
							})]
						}) : field.control === "select" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("select", {
							className: "xrcf-input",
							id: `xrcf-${field.key}`,
							value: String(raw ?? ""),
							onChange: (event) => {
								onChange(field.key, event.target.value);
							},
							children: (field.options ?? []).map((option) => /* @__PURE__ */ (0, react_jsx_runtime.jsx)("option", {
								value: option.value,
								children: optionFor(field.key, option.value)
							}, option.value))
						}) : field.control === "number" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
							className: "xrcf-input",
							id: `xrcf-${field.key}`,
							type: "number",
							value: String(raw ?? ""),
							onChange: (event) => {
								if (event.target.value === "") {
									onReset(field.key);
									return;
								}
								onChange(field.key, Number(event.target.value));
							}
						}) : field.control === "json" ? /* @__PURE__ */ (0, react_jsx_runtime.jsx)("textarea", {
							className: "xrcf-input xrcf-json",
							id: `xrcf-${field.key}`,
							rows: 3,
							value: typeof draft[field.key] === "string" ? draft[field.key] : JSON.stringify(raw ?? null),
							onChange: (event) => {
								onChange(field.key, event.target.value);
							}
						}) : /* @__PURE__ */ (0, react_jsx_runtime.jsx)("input", {
							className: "xrcf-input",
							id: `xrcf-${field.key}`,
							type: "text",
							value: typeof raw === "string" ? raw : "",
							onChange: (event) => {
								onChange(field.key, event.target.value);
							}
						})
					}),
					/* @__PURE__ */ (0, react_jsx_runtime.jsx)("button", {
						type: "button",
						className: "xrcf-reset",
						disabled: !overridden,
						title: t("field.reset"),
						"aria-label": `${t("field.reset")}: ${copy.label}`,
						onClick: () => {
							onReset(field.key);
						},
						children: "↺"
					})
				]
			});
		}
		// src/client/configui/labels.ts
		/** rowId → 字段 → 中文文案。 */

		/** rowId → 字段 → 选项值 → 中文文案(select 选项;英文回退原值)。 */

		/**
		* rowId → 有序分组;组序与组内键序即交互顺序(xr-preset:
		* 安全姿态 → 调度预算 → 冷却恢复 → 观测呈现;xr-mail: 监听 → 身份 → 存储)。
		*/

		/** 一行一字段在当前语言下的文案(zh 用词典,en 用 schema 描述、无补注)。 */
		function copyFor(t, rowId, key, fallback) {
    const token = 'field.' + rowId + '.' + key;
    const label = t(token);
    return { label: label === token ? fallback : label };
  }
  const CONFIG_GROUPS = {"xr-brand": [{"name": "group.brand", "keys": ["brandName", "brandTitle", "slogan", "logoUrl"]}, {"name": "group.home", "keys": ["heroHeadline", "heroShowBadge", "heroBadgeText", "heroBackground", "heroBackgroundUrl", "heroBackgroundOpacity"]}, {"name": "group.appearance", "keys": ["themePreset", "topBar", "newSessionStyle"]}, {"name": "group.layout", "keys": ["sidebarSide", "contentWidth"]}], "xr-preset": [{"name": "group.scheduling", "keys": ["timeoutMs"]}, {"name": "group.cooldown", "keys": ["cooldownThreshold"]}, {"name": "group.connection", "keys": ["personaOverride", "taskPlanningSkill"]}], "xr-mail": [{"name": "group.connection", "keys": ["mailHost", "mailPort"]}, {"name": "group.identity", "keys": ["brainId", "brainUrl"]}, {"name": "group.storage", "keys": ["maxRecords", "maxAttachmentBytes"]}, {"name": "group.appearance", "keys": ["notify", "quietHours", "hideBelowLevel"]}, {"name": "group.delivery", "keys": ["sendTimeoutMs", "sendRetryCount"]}], "xr-cerebellum": [{"name": "group.connection", "keys": ["cerebellumUrl", "controlUrl"]}, {"name": "group.connection", "keys": ["probeTimeoutMs", "healthCheckMs"]}, {"name": "group.connection", "keys": ["mcpUrl"]}, {"name": "group.startup", "keys": ["serviceEnabled", "sessionIdPrefix", "maxPromptChars"]}, {"name": "group.connection", "keys": ["healthRoute", "productLabel"]}], "xr-fast-fly": [{"name": "group.startup", "keys": ["enabled", "cerebellumUrl", "startupProvider", "startupModel", "reasoningEffort", "startupMaxTokens", "startupTimeoutMs", "requestTimeoutMs", "hedgeEnabled", "hedgeAfterMs", "stateMaxAgeMs", "imageMaxAgeMs", "captureMaxSkewMs", "maxPlanSteps", "requiredStreams", "sceneRules"]}], "xr-runtime": [{"name": "group.scheduling", "keys": ["observationIntervalMs", "observationHistorySeconds", "observationHistoryFrames"]}, {"name": "group.connection", "keys": ["cerebellumUrl", "controlUrl", "cerebellumCaCertPath", "tlsVerify", "mcpPath", "toolAllowlist", "toolDenylist", "cooldownThreshold", "statePollMs", "timeoutMs"]}]};
  function groupsOf(rowId) { return CONFIG_GROUPS[rowId]; }
  function optionLabelFor(t, rowId, key, value) {
    const token = 'option.' + rowId + '.' + key + '.' + value;
    const label = t(token);
    return label === token ? value : label;
  }

		// src/client/configui/preface.ts
		const KEY = Symbol.for("@x2robot/xr-config-form.preface-renderers");
		function registry() {
			const holder = globalThis;
			let existing = holder[KEY];
			if (existing === void 0) {
				existing = /* @__PURE__ */ new Map();
				holder[KEY] = existing;
			}
			return existing;
		}
		/** 取某一行配置表单的首区块渲染函数(未注册返回 undefined)。 */
		function configPrefaceOf(rowId) {
			return registry().get(rowId);
		}
		// src/client/index.ts
		/** Required services: the UI slot registry, session list, and navigation owner. */
		const inject = [
			"slots",
			"sessions",
			"uiWorkspace",
			"configForms",
			"locale",
			"theme"
		];
		/** The platform owns the shared preference; embedded settings submit requests to it. */
		const XR_LANGUAGES = [
            ["zh-CN", "zh", "简体中文"],
            ["en-US", "en", "English"],
            ["ja-JP", "ja", "日本語"],
            ["de-DE", "de", "Deutsch"],
            ["fr-FR", "fr", "Français"],
            ["ar", "ar", "العربية"],
            ["ko-KR", "ko", "한국어"],
            ["es-ES", "es", "Español"],
            ["pt-BR", "pt", "Português (Brasil)"],
            ["ru-RU", "ru", "Русский"],
            ["it-IT", "it", "Italiano"],
        ];
        const PLATFORM_LANGUAGES = XR_LANGUAGES.filter(([, id]) => id === "zh" || id === "en");
        const PLATFORM_LOCALES = new Map(PLATFORM_LANGUAGES.map(([value, id]) => [value, id]));
        const XR_WORKSPACE_COPY = {
            "de": {"welcome": [["Was steht heute an?", "Nennen Sie ein Ziel. Wir planen die Schritte und prüfen das Ergebnis."], ["Erst hinschauen", "Welchen Gegenstand oder Bereich soll der Roboter prüfen?"], ["Eine Bewegung ausprobieren", "Beschreiben Sie, was der Roboter greifen, bewegen oder überprüfen soll."], ["Den Lauf auswerten", "Wählen Sie einen Lauf und sehen Sie sich an, was passiert ist."]], "activity": ["Ziel wird geklärt", "Nächster Schritt wird geplant", "Umgebung wird geprüft", "Beobachtungen werden ausgewertet", "Bedingungen werden geprüft", "Ergebnisprüfung wird vorbereitet"]},
            "fr": {"welcome": [["Quel objectif aujourd’hui ?", "Décrivez le résultat attendu. L’agent vous aide à préparer les étapes et à les vérifier."], ["Observer avant d’agir", "Indiquez l’objet ou la zone à examiner."], ["Essayer un geste", "Dites ce que le robot doit saisir, déplacer ou vérifier."], ["Revoir un essai", "Ouvrez un essai pour comprendre ce qui s’est passé."]], "activity": ["Précision de l’objectif", "Préparation de la prochaine étape", "Examen de la scène", "Analyse des observations", "Vérification des conditions", "Préparation du contrôle du résultat"]},
            "ar": {"welcome": [["ما هدفك اليوم؟", "صِف النتيجة التي تريدها. سنخطط للخطوات ونتحقق من النتيجة معًا."], ["راقب قبل التنفيذ", "حدّد الجسم أو المنطقة التي تريد فحصها."], ["جرّب حركة", "أخبر الوكيل بما تريد أن يلتقطه الروبوت أو ينقله أو يفحصه."], ["راجع مهمة سابقة", "اختر مهمة لترى كيف جرى تنفيذها."]], "activity": ["تحديد الهدف", "تخطيط الخطوة التالية", "فحص المشهد", "تحليل الملاحظات", "التحقق من الشروط", "التحضير للتحقق من النتيجة"]},
            "ko": {"welcome": [["오늘은 무엇을 할까요?", "원하는 결과를 알려주세요. 함께 계획을 세우고 실행 결과를 확인할 수 있어요."], ["먼저 현장을 살펴보세요", "확인할 물체나 영역을 알려주세요."], ["동작을 시험해 보세요", "로봇이 무엇을 집거나 옮기거나 확인해야 하는지 알려주세요."], ["지난 실행을 돌아보세요", "작업 기록에서 실제로 어떤 일이 있었는지 확인해 보세요."]], "activity": ["목표 정리 중", "다음 단계 계획 중", "현장 확인 중", "관찰 결과 분석 중", "실행 조건 확인 중", "결과 확인 방법 검토 중"]},
            "es": {"welcome": [["¿Qué quieres conseguir hoy?", "Describe el resultado que buscas. Podemos preparar el plan y comprobar cómo sale."], ["Observa antes de actuar", "Indica qué objeto o zona hay que revisar."], ["Prueba un movimiento", "Di qué debe recoger, mover o comprobar el robot."], ["Revisa una ejecución", "Abre el historial y comprueba qué ocurrió."]], "activity": ["Aclarando el objetivo", "Preparando el siguiente paso", "Examinando la escena", "Revisando las observaciones", "Comprobando las condiciones", "Preparando la verificación del resultado"]},
            "pt": {"welcome": [["Qual é o objetivo de hoje?", "Descreva o resultado que você quer. Vamos planejar as etapas e conferir o resultado."], ["Observe antes de agir", "Indique o objeto ou a área que precisa de inspeção."], ["Experimente um movimento", "Diga o que o robô deve pegar, mover ou verificar."], ["Revise uma execução", "Abra o histórico e veja o que aconteceu."]], "activity": ["Detalhando o objetivo", "Preparando a próxima etapa", "Examinando a cena", "Analisando as observações", "Verificando as condições", "Preparando a conferência do resultado"]},
            "ru": {"welcome": [["Какая задача на сегодня?", "Опишите желаемый результат. Вместе составим план и проверим, что получилось."], ["Сначала осмотрите сцену", "Укажите предмет или область, которую нужно проверить."], ["Проверьте движение", "Скажите, что робот должен взять, переместить или осмотреть."], ["Разберите прошлый запуск", "Откройте историю и посмотрите, как выполнялась задача."]], "activity": ["Уточняем цель", "Планируем следующий шаг", "Осматриваем сцену", "Анализируем наблюдения", "Проверяем условия", "Готовим проверку результата"]},
            "it": {"welcome": [["Qual è l’obiettivo di oggi?", "Descrivi il risultato che vuoi ottenere. Prepariamo i passaggi e verifichiamo insieme l’esito."], ["Osserva prima di agire", "Indica l’oggetto o l’area da esaminare."], ["Prova un movimento", "Spiega cosa deve afferrare, spostare o controllare il robot."], ["Rivedi un’esecuzione", "Apri la cronologia per vedere com’è andata."]], "activity": ["Definizione dell’obiettivo", "Preparazione del prossimo passo", "Esame della scena", "Analisi delle osservazioni", "Verifica delle condizioni", "Preparazione del controllo finale"]},
        };
        const XR_CHAT_LABELS = {"zh": "会话", "en": "Chats", "ja": "チャット", "de": "Chats", "fr": "Conversations", "ar": "المحادثات", "ko": "채팅", "es": "Chats", "pt": "Conversas", "ru": "Чаты", "it": "Conversazioni"};
        const XR_LANGUAGE_SETTINGS = {
            "zh": {"settings": "设置", "systemLanguage": "系统语言"},
            "en": {"settings": "Settings", "systemLanguage": "Language"},
            "ja": {"settings": "設定", "systemLanguage": "表示言語"},
            "de": {"settings": "Einstellungen", "systemLanguage": "Sprache"},
            "fr": {"settings": "Paramètres", "systemLanguage": "Langue"},
            "ar": {"settings": "الإعدادات", "systemLanguage": "اللغة"},
            "ko": {"settings": "설정", "systemLanguage": "언어"},
            "es": {"settings": "Ajustes", "systemLanguage": "Idioma"},
            "pt": {"settings": "Ajustes", "systemLanguage": "Idioma"},
            "ru": {"settings": "Настройки", "systemLanguage": "Язык"},
            "it": {"settings": "Impostazioni", "systemLanguage": "Lingua"},
        };
		let systemLanguageState = { locale: "zh-CN", ready: false, saving: false };
		const systemLanguageListeners = new Set();
		function publishSystemLanguage(state) {
			systemLanguageState = state;
			for (const listener of systemLanguageListeners) listener();
		}
		const systemLanguage = {
			getSnapshot: () => systemLanguageState,
			subscribe: listener => { systemLanguageListeners.add(listener); return () => systemLanguageListeners.delete(listener); },
			select(value) {
				if (!platformEmbed || !systemLanguageState.ready || systemLanguageState.saving || !PLATFORM_LOCALES.has(value)) return;
				publishSystemLanguage({ ...systemLanguageState, saving: true });
				window.parent.postMessage({ type: "xr-platform-locale-request", locale: value }, window.location.origin);
			}
		};
        const XR_EXTRA_LANGUAGES = {
            "ar": {"cancel": "إلغاء", "close": "إغلاق", "copy": "نسخ", "copied": "تم النسخ", "retry": "إعادة المحاولة", "loading": "جارٍ التحميل…", "delete": "حذف", "edit": "تعديل", "save": "حفظ", "search": "بحث", "more": "المزيد", "collapse": "طي", "expand": "توسيع", "back": "رجوع", "unknown": "غير معروف", "none": "لا شيء", "ok": "تأكيد", "workspace.defaultName": "مساحة العمل الافتراضية"},
            "ko": {"cancel": "취소", "close": "닫기", "copy": "복사", "copied": "복사됨", "retry": "다시 시도", "loading": "불러오는 중…", "delete": "삭제", "edit": "편집", "save": "저장", "search": "검색", "more": "더 보기", "collapse": "접기", "expand": "펼치기", "back": "뒤로", "unknown": "알 수 없음", "none": "없음", "ok": "확인", "workspace.defaultName": "기본 작업 공간"},
            "it": {"cancel": "Annulla", "close": "Chiudi", "copy": "Copia", "copied": "Copiato", "retry": "Riprova", "loading": "Caricamento…", "delete": "Elimina", "edit": "Modifica", "save": "Salva", "search": "Cerca", "more": "Altro", "collapse": "Comprimi", "expand": "Espandi", "back": "Indietro", "unknown": "Sconosciuto", "none": "Nessuno", "ok": "Conferma", "workspace.defaultName": "Area di lavoro predefinita"},
        };
        function installExtraLanguages(locale) {
            const dispose = [];
            for (const [, id, label] of XR_LANGUAGES) {
                if (!XR_EXTRA_LANGUAGES[id] || locale.getSnapshot().locales.some(item => item.id === id)) continue;
                dispose.push(locale.addLanguage({ id, label, fallback: "en" }));
                dispose.push(locale.register("common", id, XR_EXTRA_LANGUAGES[id]));
            }
            return () => { for (const remove of dispose.reverse()) remove(); };
        }
		function installPlatformLocale(locale) {
			if (!platformEmbed) return () => {};
			let accepted, applying = false;
            const root = typeof document === "undefined" ? undefined : document.documentElement;
            const previousDirection = root?.dir;
			const apply = (language) => {
				applying = true;
				try {
					if (locale.getSnapshot().active !== language) locale.setLocale(language);
                    if (root) root.dir = "ltr";
				} finally { applying = false; }
			};
			const unsubscribe = locale.subscribe(() => {
				if (applying || !accepted) return;
				// Late host hydration must not overwrite the system preference.
				if (locale.getSnapshot().active !== accepted) apply(accepted);
			});
			const onMessage = (event) => {
				if (event.source !== window.parent || event.origin !== window.location.origin) return;
				const data = event.data;
				if (!data || data.type !== "xr-platform-locale") return;
				const language = PLATFORM_LOCALES.get(data.locale);
				if (language) {
					accepted = language;
					apply(language);
					publishSystemLanguage({ locale: data.locale, ready: true, saving: false });
				}
			};
			window.addEventListener("message", onMessage);
			window.parent.postMessage({ type: "xr-platform-ready" }, window.location.origin);
			return () => {
				unsubscribe(); window.removeEventListener("message", onMessage);
                if (root) root.dir = previousDirection;
				publishSystemLanguage({ ...systemLanguageState, ready: false, saving: false });
			};
		}
		const XR_PLATFORM_THEME_ROLES = [
			"ink", "text", "muted", "line", "line-control", "hover-bg", "pressed-bg",
			"selected-bg", "selected-hover-bg", "selected-text", "selected-line", "focus",
			"control-bg", "control-hover-line", "disabled-bg", "disabled-text",
			"action", "action-strong", "sidebar-surface", "sidebar-divider", "menu-shadow"
		];
		const XR_PLATFORM_THEME_ALIASES = {
			"alias-bg-base": "surface",
			"alias-bg-layer-1": "surface",
			"alias-bg-layer-2": "surface-soft",
			"alias-bg-layer-3": "surface-2",
			"alias-bg-module-platform": "surface-2",
			"alias-bg-multi-select": "selected-bg",
			"alias-bg-overlay": "surface-3",
			"alias-border-l1": "line-soft",
			"alias-border-l2": "line",
			"alias-label-primary-dimmed": "text-soft",
			"alias-label-tertiary": "text-3",
			"alias-label-caption": "caption",
			"alias-button-primary-fill": "action-fill",
			"alias-button-primary-hover": "action-fill-hover",
			"alias-button-info-fill": "action-fill",
			"alias-button-info-hover": "action-fill-hover",
			"alias-button-floating-fill": "control-bg",
			"alias-button-elevated-fill": "control-bg",
			"specific-input-major": "control-bg",
			"specific-menu": "surface-3",
			"specific-sidebar-fill": "sidebar-surface",
			"specific-bubble-highlight": "selected-hover-bg"
		};
		const XR_PLATFORM_THEME_TOKENS = new Set([
			...XR_PLATFORM_THEME_ROLES, ...Object.values(XR_PLATFORM_THEME_ALIASES)
		]);

		/** Read the resolved palette from the same-origin platform. The saved Brain preference belongs to standalone use. */
		function installPlatformTheme(theme) {
			if (typeof window === "undefined" || !window.frameElement) return () => {};
			const frame = window.frameElement;
			const attribute = "data-xr-platform-theme";
			if (!frame.hasAttribute(attribute)) return () => {};
			const hostDocument = frame.ownerDocument;
			const root = document.documentElement;
			const clear = () => {
				root.removeAttribute(attribute);
				for (const token of XR_PLATFORM_THEME_TOKENS) root.style.removeProperty(`--xr-platform-${token}`);
				theme.setPresentationScheme(undefined);
			};
			const sync = () => {
				const host = hostDocument.documentElement;
				const palette = frame.getAttribute(attribute);
				if (!palette || host.dataset.xrTheme !== palette) { clear(); return; }
				const styles = hostDocument.defaultView.getComputedStyle(host);
				const scheme = styles.colorScheme;
				if (scheme !== "light" && scheme !== "dark") { clear(); return; }
				for (const token of XR_PLATFORM_THEME_TOKENS) {
					root.style.setProperty(`--xr-platform-${token}`, styles.getPropertyValue(`--xr-${token}`));
				}
				root.setAttribute(attribute, palette);
				theme.setPresentationScheme(scheme);
			};
			sync();
			const observer = new MutationObserver(sync);
			observer.observe(frame, { attributes: true, attributeFilter: [attribute] });
			return () => {
				observer.disconnect();
				clear();
			};
		}
		/** Select a console-created session without remounting the managed WebUI. */
		function installExternalSessionNavigation(sessions, navigation) {
			if (typeof window === "undefined") return () => {};
			let pending;
			const openExternalSession = (sessionId) => {
				const openIfPresent = () => {
					if (!sessions.list.getSnapshot().ids.includes(sessionId)) return false;
					try {
						navigation.openSession(sessionId);
					} catch (error) {
						console.warn("xr external session open failed:", error);
						return false;
					}
					pending = void 0;
					return true;
				};
				if (openIfPresent()) return;
				pending = sessionId;
				Promise.resolve(sessions.refresh()).then(() => {
					if (pending === sessionId) openIfPresent();
				}, (reason) => {
					if (pending === sessionId) console.warn("xr external session refresh failed:", reason);
				});
			};
			const onMessage = (event) => {
				if (event.source !== window.parent) return;
				const data = event.data;
				if (typeof data !== "object" || data === null || Array.isArray(data)) return;
				if (data.type !== "xr-agent-session") return;
				const sessionId = data.sessionId;
				if (typeof sessionId !== "string" || sessionId.trim() === "") return;
				openExternalSession(sessionId);
			};
			window.addEventListener("message", onMessage);
			return () => {
				pending = void 0;
				window.removeEventListener("message", onMessage);
			};
		}
		/**
		* DOM-level product marker shared by independently loaded UI bundles.
		*
		* The XR composition intentionally reuses the upstream conversation,
		* workspace, and permission surfaces. A product marker gives those generic
		* components a stable, optional hook for XR-owned vocabulary and styling
		* without making the upstream UI packages depend on this package. It is
		* reversible during plugin teardown/HMR.
		*/
		const PRODUCT_ATTRIBUTE = "data-dsh-product";
		const PRODUCT_VALUE = "xr-harness";
		function markXrProduct() {
			if (typeof document === "undefined") return () => {};
			const root = document.documentElement;
			const previous = root.getAttribute(PRODUCT_ATTRIBUTE);
			const previousTitle = document.title;
			root.setAttribute(PRODUCT_ATTRIBUTE, PRODUCT_VALUE);
			if (platformEmbed) root.setAttribute("data-xr-embed", "platform");
			document.title = "XR-Harness";
			return () => {
				if (previous === null) root.removeAttribute(PRODUCT_ATTRIBUTE);
				else root.setAttribute(PRODUCT_ATTRIBUTE, previous);
				document.title = previousTitle;
				if (platformEmbed) root.removeAttribute("data-xr-embed");
			};
		}
		const XR_EMBED_CSS = `
html[data-xr-embed='platform'] {
  /* Match the platform's workspace headings and sidebar palette. */
  --xr-sidebar-heading-height: 52px;
  --xr-sidebar-surface: #fbfaff; --xr-sidebar-divider: #e9e5f1;
  --xr-ink: #29272f; --xr-text: #45414d; --xr-muted: #827c8b;
  --xr-blue-950: #29272f; --xr-blue-900: #453c68;
  --xr-blue-700: #5849be; --xr-blue-600: #6e5fe8; --xr-blue-500: #8b7feb;
  --xr-blue-100: #eeebfb; --xr-blue-050: #f5f3fc;
  --xr-pink-500: #f154b1; --xr-line: #e8e7eb; --xr-line-strong: #dddce2;
}
html[data-xr-embed='platform'] body {
  background: var(--dsw-alias-bg-base);
  --dsw-alias-bg-base: #fff;
  --dsw-alias-bg-layer-2: #fafafa;
  --dsw-alias-bg-layer-3: #f7f7f8;
  --dsw-specific-sidebar-fill: var(--xr-sidebar-surface);
  --dsw-alias-label-primary: #302d37;
  --dsw-alias-label-secondary: #696371;
  --dsw-alias-label-tertiary: #827c8b;
  --dsw-alias-label-caption: #827c8b;
  --dsw-alias-label-primary-bluish: #5849be;
  --dsw-alias-border-l3: #e8e7eb;
  --dsw-alias-border-l4: #dddce2;
  --dsh-composer-card-max-width: 720px;
}
html[data-xr-embed='platform'] body[data-ds-dark-theme] {
  --xr-sidebar-surface: #272530; --xr-sidebar-divider: #403c49;
}
html[data-xr-embed='platform'] [class*='_sidebarCol'],
html[data-xr-embed='platform'] [class*='_sidebarCol'] > div { background: var(--dsw-specific-sidebar-fill) !important; }
html[data-xr-embed='platform'] [class*='_sidebarCol'] { border-color: var(--xr-sidebar-divider); }
html[data-xr-embed='platform'] [class*='_centerCol'] { background: var(--dsw-alias-bg-base); }
html[data-xr-embed='platform'] [class*='_brandMark'],
html[data-xr-embed='platform'] [class*='_titleGroup'] { display: none; }
html[data-xr-embed='platform'] [class*='_root']:has(> [class*='_logoRow']) {
  padding-top: 0;
  background: linear-gradient(to bottom,
    var(--xr-control-bg) calc(var(--xr-sidebar-heading-height) - 1px),
    var(--xr-sidebar-divider) 0 var(--xr-sidebar-heading-height),
    var(--xr-sidebar-surface) 0) !important;
}
html[data-xr-embed='platform'] [class*='_root'] > [class*='_logoRow'] { height: var(--xr-sidebar-heading-height); padding-block: 0; }
html[data-xr-embed='platform'] [class*='_root']:not([class*='_collapsed']) > button[class*='_newSession'] { margin-top: 8px; }
html[data-xr-embed='platform'] [data-sidebar-workspace-header] { border-top: 1px solid var(--xr-sidebar-divider); border-radius: 0; }
html[data-xr-embed='platform'] [class*='_scrollArea'] [aria-selected='true'] {
  background-color: var(--xr-selected-bg); color: var(--xr-selected-text);
}
html[data-xr-embed='platform'] [class*='_scrollArea'] [aria-selected='true']:hover { background-color: var(--xr-selected-hover-bg); }
html[data-xr-embed='platform'] :is([class*='_scrollArea'], [data-conversation-scroll]) {
  scrollbar-width: none; scrollbar-gutter: auto;
}
html[data-xr-embed='platform'] button[class*='_newSession'] { background: #fff; border-color: #e2dfe8; box-shadow: none; }
html[data-xr-embed='platform'] [class*='_headline'] { justify-content: flex-start; }
html[data-xr-settings-page] [data-shortcut-modal="settings"] {
  width: 100%; height: 100%; max-width: none; max-height: none;
  border: 0; border-radius: 0; box-shadow: none;
  grid-template-columns: minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); grid-template-areas: none;
  background: var(--dsw-alias-bg-base);
}
html[data-xr-settings-page] [data-shortcut-modal="settings"] > nav,
html[data-xr-settings-page] [data-shortcut-modal="settings"] > [class*='_navTitle'],
html[data-xr-settings-page] [data-shortcut-modal="settings"] > [class*='_header'] { display: none; }
html[data-xr-settings-page] [data-shortcut-modal="settings"] > [class*='_options'] {
  /* The full pane scrolls; only its content is centered. Keep the scrollbar at the window edge. */
  grid-area: 1 / 1; min-width: 0; min-height: 0; width: 100%; max-width: none; box-sizing: border-box; margin: 0;
  padding: 0 max(40px, calc((100% - 880px) / 2)) 40px;
  --dsh-scrollbar-width: 4px;
  --dsh-scrollbar-thumb: var(--dsw-alias-scrollbar-bg-l1);
  --dsh-scrollbar-thumb-hover: var(--dsw-alias-scrollbar-hover-l1);
}
html[data-xr-settings-page] .xr-system-language,
html[data-xr-settings-page] [data-slot="settings.section"] > :is(div, section) > h2:first-child { display: none; }
@media (max-width: 700px) {
  html[data-xr-settings-page] [data-shortcut-modal="settings"] > [class*='_options'] { padding: 0 18px 28px; }
}
.xr-embedded-welcome { display: flex; flex-direction: column; gap: 10px; }
[data-xr-getting-started-seat] { width: 100%; min-width: 0; }
.xr-embedded-welcome strong { font-size: 25px; font-weight: 560; letter-spacing: -.025em; color: var(--dsw-alias-label-primary); }
.xr-embedded-welcome > span { font-size: 13px; line-height: 1.7; color: var(--dsw-alias-label-secondary); }
html[data-xr-embed='platform'] [class*='_inputBar'],
html[data-xr-embed='platform'] [class*='_composerCard'] { box-shadow: none; }
html[data-xr-embed='platform'] [class*='_card']:has([contenteditable='true']) {
  border: 1px solid var(--xr-line-control); border-radius: 16px; background: var(--dsw-alias-bg-layer-1);
  box-shadow: 0 3px 14px #33244306;
}
html[data-xr-embed='platform'] [class*='_card']:has([contenteditable='true']):focus-within { border-color: #b7addd; }
html[data-xr-embed='platform'] [data-sidebar-toggle] [class*='_panelIcon'] { display: inline; opacity: 1; }
html[data-xr-embed='platform'] [data-sidebar-toggle] [class*='_railMark'] { display: none; }
html[data-xr-embed='platform'] [data-sidebar-right-expand] { display: none; }
/* The operator strip sits above the composer card, inside the same sticky seat.
   Cover the entire seat; the upstream 36px transparent ramp used to expose chat
   text through the operator controls. Keep the fade outside the occupied area. */
html[data-xr-embed='platform'] [class*='_composerSeat']:has([data-xr-device-seat='active']:not(:empty)) {
  background: var(--xr-control-bg); isolation: isolate;
}
html[data-xr-embed='platform'] [class*='_composerSeat']:has([data-xr-device-seat='active']:not(:empty))::before {
  content: ''; position: absolute; inset: -20px 0 auto; height: 20px; pointer-events: none;
  background: linear-gradient(to bottom, transparent, var(--xr-control-bg));
}
[data-content-phase='hero'] [data-xr-device-seat='active'],
[data-xr-device-seat]:empty { display: none; }
[data-content-phase='active'] [data-xr-device-seat='active']:not(:empty) {
  --xr-composer-control-radius: 7px;
  display: flex; align-items: center; align-self: center; flex-wrap: wrap; gap: 4px 8px;
  box-sizing: border-box; padding: 4px 8px; border-radius: 8px; background: color-mix(in srgb, var(--xr-muted) 5%, var(--xr-control-bg));
  width: min(var(--dsh-composer-card-max-width), calc(100% - 2 * var(--dsh-composer-side-clearance)));
}
[data-xr-device-seat] .ui-tooltip-anchor { display: inline-flex; align-items: center; }
[data-xr-device-seat] .device-control-actions {
  display: flex; order: 2; min-width: 0; flex-wrap: wrap; gap: 2px; align-items: center;
  justify-content: flex-end; margin-inline-start: auto; padding-inline-start: 8px; border-inline-start: 1px solid var(--xr-line); position: relative;
}
[data-xr-device-seat] :is(.zero-btn, .stop-btn, .device-task-btn) {
  display: inline-flex; align-items: center; justify-content: center; gap: 0; padding: 0; width: 28px; height: 28px; min-height: 28px;
  border: 0; border-radius: var(--xr-composer-control-radius); background: transparent;
  color: var(--xr-muted); font: inherit; font-size: 12px; font-weight: 600; white-space: nowrap; cursor: pointer;
}
[data-xr-device-seat] .stop-btn { color: #b4232a; background: #b4232a0b; }
[data-xr-device-seat] .terminate-task { color: var(--xr-muted); }
[data-xr-device-seat] .pause-task { color: var(--xr-muted); }
[data-xr-device-seat] .pause-task.paused { color: #197244; }
body[data-ds-dark-theme] [data-xr-device-seat] .terminate-task { color: var(--xr-muted); }
body[data-ds-dark-theme] [data-xr-device-seat] .pause-task { color: var(--xr-muted); }
body[data-ds-dark-theme] [data-xr-device-seat] .pause-task.paused { color: #87d4a7; }
body[data-ds-dark-theme] [data-xr-device-seat] .zero-btn { color: var(--xr-muted); }
body[data-ds-dark-theme] [data-xr-device-seat] .stop-btn { color: #ff959a; }
[data-xr-device-seat] :is(.zero-btn, .stop-btn, .device-task-btn) svg { flex: none; width: 15px; height: 15px; }
[data-xr-device-seat] :is(.zero-btn, .stop-btn, .device-task-btn):hover:not(:disabled) { background: var(--xr-hover-bg); }
[data-xr-device-seat] :is(.zero-btn, .stop-btn, .device-task-btn):disabled { opacity: .35; cursor: not-allowed; }
[data-xr-device-seat] .safety-stop { position: relative; }
[data-xr-device-seat] :is(.ctl-note, .stop-note) {
  position: absolute; bottom: calc(100% + 6px); right: 0; z-index: 20; width: min(240px, calc(100vw - 40px));
  padding: 8px 10px; border-radius: var(--xr-menu-radius); background: var(--xr-control-bg);
  box-shadow: var(--xr-menu-shadow); color: var(--xr-text); font-size: 12px; line-height: 1.45;
}
[data-xr-device-seat] .composer-run-status {
  order: 1; flex: 1 1 min(180px, 100%); min-width: 0;
  display: grid; grid-template-columns: max-content max-content minmax(0, 1fr); align-items: center; gap: 10px;
  color: var(--xr-text); font-size: 12px; line-height: 1.25;
}
.composer-run-status :is(.rec-timer, .vla-instruction-banner, .flow-chip) {
  display: flex; align-items: center; justify-content: center;
  min-width: 0; min-height: 28px; box-sizing: border-box; padding: 2px 0;
  border: 0; border-radius: 4px; white-space: nowrap;
}
.composer-run-status .chip-inner { display: inline-flex; align-items: center; gap: 4px; }
.composer-run-status :is(.rec-dot, .flow-dot) {
  width: 5px; height: 5px; border-radius: 50%; background: currentColor; flex: none;
}
.composer-run-status .rec-clock { font-variant-numeric: tabular-nums; font-weight: 500; }
.composer-run-status .rec-timer:not(.recording) .rec-dot { display: none; }
.composer-run-status .rec-timer.recording, .composer-run-status .flow-chip:not(.tone-slate) { padding-inline: 6px; }
.composer-run-status .rec-timer.recording { background: #197244; border-color: #197244; color: #fff; }
.composer-run-status .rec-timer.recording.simulation { background: #1d4ed8; border-color: #1d4ed8; }
.composer-run-status .vla-instruction-banner { grid-column: 3; justify-content: flex-start; border-inline-start: 1px solid var(--xr-line); border-radius: 0; padding-inline-start: 10px; }
.composer-run-status .vla-instruction-banner.idle { color: var(--xr-muted); font-size: 11px; }
.composer-run-status .vla-instruction-text { overflow: hidden; text-overflow: ellipsis; }
.composer-run-status .flow-detail { display: none; }
.composer-run-status .tone-blue { background: #eff6ff; border-color: #93c5fd; color: #1d4ed8; }
.composer-run-status .tone-violet { background: #f5f3ff; border-color: #c4b5fd; color: #6d28d9; }
.composer-run-status .tone-amber { background: #fffbeb; border-color: #fbbf24; color: #92400e; }
.composer-run-status .tone-orange { background: #fff7ed; border-color: #fdba74; color: #9a3412; }
.composer-run-status .tone-red { background: #b91c1c; border-color: #b91c1c; color: #fff; }
.composer-run-status .tone-red-soft { background: #fef2f2; border-color: #fca5a5; color: #b91c1c; }
.composer-run-status .tone-slate { color: var(--xr-muted); }
`;
		const XR_INTERACTION_CSS = `
/* One foreground treatment, no colored container. Native elapsed-time behavior is preserved. */
.xr-running-content {
  --xr-running-gradient: linear-gradient(105deg, #455cc7, #6645b3, #a23880, #945033, #4364b5);
  display: inline-flex; align-items: center; gap: 8px; max-width: 100%;
}
body[data-ds-dark-theme] .xr-running-content {
  --xr-running-gradient: linear-gradient(105deg, #90a8ff, #c4a3ff, #f698c8, #ffb187, #9fbcff);
}
.xr-running-label, .xr-running-robot {
  background-image: var(--xr-running-gradient); background-size: 240% 100%;
  animation: xr-running-breathe 22s ease-in-out infinite alternate;
}
.xr-running-label { color: transparent; background-clip: text; -webkit-background-clip: text; font-weight: 500; }
.xr-running-robot { flex: none; width: 18px; height: 18px; mask: url("${AGENT_ROBOT}") center / contain no-repeat; }
@keyframes xr-running-breathe {
  0% { background-position: 0% 50%; }
  100% { background-position: 100% 50%; }
}
@media (prefers-reduced-motion: reduce) { .xr-running-label, .xr-running-robot { animation: none; } }
.xr-running-announcement { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
@media (forced-colors: active) { .xr-running-label, .xr-running-robot { animation: none; } .xr-running-label { color: CanvasText; background: none; } .xr-running-robot { background: CanvasText; } }
/* Mirrors Cerebellum web/src/interactions.css. Status colors keep their own roles. */
html[data-dsh-product='xr-harness'] {
  --xr-hover-bg: #e9e8ee;
  --xr-pressed-bg: #e6e4eb;
  --xr-selected-bg: #eeebfb;
  --xr-selected-hover-bg: #e5e0f7;
  --xr-selected-text: #5141ba;
  --xr-selected-line: #c9c1eb;
  --xr-focus: #8b82ae;
  --xr-control-bg: #fff;
  --xr-control-hover-line: #b8b4c2;
  --xr-disabled-bg: #f2f1f4;
  --xr-disabled-text: #9c98a4;
  --xr-menu-radius: 10px;
  --xr-menu-shadow: 0 8px 28px #2423291a, 0 2px 6px #24232908;
  --xr-action: #6453d7; --xr-action-strong: #5141ba;
  --xr-blue-600: var(--xr-action); --xr-blue-700: var(--xr-action-strong);
  --xr-blue-100: var(--xr-selected-bg); --xr-blue-050: var(--xr-selected-bg);
  --xr-ink: #302f36; --xr-text: #39383f; --xr-muted: #77747e;
  --xr-line: #e8e7eb; --xr-line-control: #d3d1d9;
}
html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] {
  --xr-hover-bg: #383741; --xr-pressed-bg: #3b3947;
  --xr-selected-bg: #383149; --xr-selected-hover-bg: #443956;
  --xr-selected-text: #c4baff; --xr-selected-line: #665786;
  --xr-focus: #a397c4; --xr-control-bg: #24232c;
  --xr-control-hover-line: #77717e; --xr-line: #403c49; --xr-line-control: #575160;
  --xr-disabled-bg: #302c37; --xr-disabled-text: #81798e;
  --xr-action: #806de0; --xr-action-strong: #947fee;
  --xr-ink: #f2eff7; --xr-text: #ddd7e7; --xr-muted: #afa5bb;
}
html[data-dsh-product='xr-harness'] body,
html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] {
  --dsw-alias-interactive-bg-hover: var(--xr-hover-bg);
  --dsw-alias-interactive-bg-hover-accent: var(--xr-hover-bg);
  --dsw-alias-interactive-bg-hover-solid: var(--xr-hover-bg);
  --dsw-alias-interactive-bg-active: var(--xr-pressed-bg);
  --dsw-alias-button-primary-fill: var(--xr-action);
  --dsw-alias-button-primary-hover: var(--xr-action-strong);
  --dsw-alias-button-primary-dimmed: var(--xr-disabled-bg);
  --dsw-alias-button-info-fill: var(--xr-action);
  --dsw-alias-button-info-hover: var(--xr-action-strong);
  --dsw-alias-button-floating-hover: var(--xr-hover-bg);
  --dsw-alias-state-business-primary: var(--xr-action);
  --dsw-alias-state-business-tertiary: var(--xr-selected-bg);
  --dsw-alias-label-primary: var(--xr-ink);
  --dsw-alias-label-primary-bluish: var(--xr-text);
  --dsw-alias-label-secondary: var(--xr-muted);
  --dsw-alias-label-dimmed: var(--xr-disabled-text);
  --dsw-specific-selector: var(--xr-hover-bg);
  --dsw-specific-sidebar-nav-item-active: var(--xr-selected-bg);
  --dsw-specific-sidebar-nav-item-active-accent: var(--xr-selected-bg);
  --dsw-specific-sidebar-nav-item-hover: var(--xr-hover-bg);
  --dsw-specific-bubble: var(--xr-selected-bg);
  --dsw-alias-border-l3: var(--xr-line);
  --dsw-alias-border-l4: var(--xr-line-control);
  --dsw-alias-scrollbar-bg-l1: var(--xr-line-control);
  --dsw-alias-scrollbar-bg-l2: var(--xr-line-control);
  --dsw-alias-scrollbar-hover-l1: var(--xr-control-hover-line);
  --dsw-alias-scrollbar-hover-l2: var(--xr-control-hover-line);
  --dsw-menu-surface-fill: var(--xr-control-bg);
  --dsw-menu-backdrop-filter: none;
  --dsw-elevation-prominent: 0 0 0 1px var(--xr-line), var(--xr-menu-shadow);
  --dsw-radius-lg: var(--xr-menu-radius);
  --dsw-focus-ring-color: var(--xr-focus);
}
html[data-dsh-product='xr-harness'] button[class*='_newSession'],
html[data-dsh-product='xr-harness'][data-xr-new-session='flat'] button[class*='_newSession'],
html[data-dsh-product='xr-harness'] body[data-ds-dark-theme] button[class*='_newSession'] {
  background: var(--xr-control-bg) !important;
  border-color: var(--xr-line-control) !important;
  color: var(--xr-text) !important;
  border-radius: 7px !important;
}
html[data-dsh-product='xr-harness'] button[class*='_newSession']:hover:not(:disabled),
html[data-dsh-product='xr-harness'][data-xr-new-session='flat'] button[class*='_newSession']:hover:not(:disabled) {
  background: var(--xr-hover-bg) !important; border-color: var(--xr-line-control) !important;
}
html[data-dsh-product='xr-harness'] :is([role='menuitemradio'], [role='menuitemcheckbox'])[aria-checked='true'],
html[data-dsh-product='xr-harness'] [role='option'][aria-selected='true'],
html[data-dsh-product='xr-harness'] [role='menuitem'][class*='_selected'] {
  color: var(--xr-selected-text); background: var(--xr-selected-bg) !important;
}
html[data-dsh-product='xr-harness'] :is([role='menuitemradio'], [role='menuitemcheckbox'])[aria-checked='true']:hover,
html[data-dsh-product='xr-harness'] [role='option'][aria-selected='true']:hover,
html[data-dsh-product='xr-harness'] [role='menuitem'][class*='_selected']:hover {
  background: var(--xr-selected-hover-bg) !important;
}
html[data-dsh-product='xr-harness'] [class*='_card']:has([contenteditable='true']):focus-within {
  border-color: var(--xr-focus) !important;
}
html[data-dsh-product='xr-harness'] :is(button, input, textarea, select):focus-visible {
  outline: 2px solid var(--dsw-focus-ring-color); outline-offset: 2px; box-shadow: none;
}
html[data-dsh-product='xr-harness'] button:disabled { cursor: not-allowed; }
html[data-dsh-product='xr-harness'] button[class*='_primary']:disabled {
  background: var(--xr-disabled-bg) !important; color: var(--xr-disabled-text) !important;
}
html[data-dsh-product='xr-harness'] [data-xr-fast-fly]:hover:not(:disabled) { background: var(--xr-hover-bg) !important; }
html[data-dsh-product='xr-harness'] [data-xr-fast-fly][aria-checked='true']:hover:not(:disabled) { background: var(--xr-selected-hover-bg) !important; }
/* Managed frames share the platform palette across the sidebar, composer and overlays. */
html[data-xr-platform-theme] [data-theme-preference] { display: none; }
html[data-xr-platform-theme][data-dsh-product='xr-harness'] body,
html[data-xr-platform-theme][data-dsh-product='xr-harness'] body[data-ds-dark-theme] {
${XR_PLATFORM_THEME_ROLES.map(role => `  --xr-${role}: var(--xr-platform-${role});`).join("\n")}
${Object.entries(XR_PLATFORM_THEME_ALIASES).map(([alias, role]) => `  --dsw-${alias}: var(--xr-platform-${role});`).join("\n")}
  --xr-blue-600: var(--xr-action);
  --xr-blue-700: var(--xr-action-strong);
  --xr-blue-100: var(--xr-selected-bg);
  --xr-blue-050: var(--xr-selected-bg);
  background-color: var(--dsw-alias-bg-base);
}
`;
		/** Mount the XR palette after the generic DSH token sheet. */
		function installXrThemeStyles() {
			if (typeof document === "undefined") return () => {};
			const tag = document.createElement("style");
			tag.dataset.plugin = "@x2robot/xr-brand";
			tag.dataset.pluginCss = "@x2robot/xr-brand/theme";
			tag.textContent = XR_THEME_CSS + (platformEmbed ? XR_EMBED_CSS : "") + XR_INTERACTION_CSS;
			document.head.appendChild(tag);
			return () => {
				tag.remove();
			};
		}
		/** 侧栏已标记的宿主帧(翻转撤下时按同一节点清属性)。 */
		let markedFrame = void 0;
		/**
		* 找到宿主 AppFrame 并标记它——侧栏换到右缘靠给它加 direction:rtl。
		*
		* 宿主帧的类名是构建产物随机化的(ipz14a_frame),框架也可能在渲染完成
		* 前先挂一个空的根节点,所以不能按类名或"当前位置"判断。判定依据是
		* 结构:窗口里从 body 往下的第一个直接子元素,其内联样式里带
		* grid-template-columns(列宽由宿主布局状态实时写入)。找不到就留一个
		* MutationObserver 等它出现,组件卸载时一并断开。
		* @param on - 是否启用右侧方位。
		*/
		function markSidebarFrame(on) {
			if (typeof document === "undefined") return;
			const clear = () => {
				markedFrame?.removeAttribute("data-xr-sidebar-side-frame");
				markedFrame = void 0;
			};
			if (!on) {
				clear();
				frameWatcher?.disconnect();
				frameWatcher = void 0;
				return;
			}
			const find = () => {
				for (const el of (document.body ?? document.documentElement).querySelectorAll(":scope > *")) {
					if (/grid-template-columns/u.test(el.getAttribute("style") ?? "")) return el;
					const inner = el.querySelector("[style*=\"grid-template-columns\"]");
					if (inner !== null) return inner;
				}
			};
			const attach = () => {
				const frame = find();
				if (frame === void 0) return;
				if (markedFrame !== frame) {
					clear();
					markedFrame = frame;
					frame.setAttribute("data-xr-sidebar-side-frame", "");
				}
				frameWatcher?.disconnect();
				frameWatcher = void 0;
			};
			attach();
			if (markedFrame !== void 0 || frameWatcher !== void 0) return;
			frameWatcher = new MutationObserver(() => {
				attach();
			});
			frameWatcher.observe(document.body ?? document.documentElement, {
				childList: true,
				subtree: true,
				attributes: true,
				attributeFilter: ["style", "class"]
			});
		}
		/** 等宿主帧出现的一次性观察器。 */
		let frameWatcher = void 0;
		/**
		* Subscribe to this row's configuration mirror (the Plugins page edits it)
		* and apply the appearance options live as data attributes + the title.
		*/
		function installBrandOptions(ctx) {
			const form = ctx.configForms.get("xr-brand");
			const applyOptions = (value) => {
				if (typeof document === "undefined" || value === void 0) return;
				const root = document.documentElement;
				root.dataset.xrTopbar = platformEmbed || value.topBar === false ? "off" : "on";
				root.dataset.xrPreset = typeof value.themePreset === "string" ? value.themePreset : "blue-pink";
				root.dataset.xrNewSession = platformEmbed || value.newSessionStyle === "flat" ? "flat" : "gradient";
				root.dataset.xrSidebarSide = !platformEmbed && value.sidebarSide === "right" ? "right" : "left";
				markSidebarFrame(!platformEmbed && value.sidebarSide === "right");
				root.dataset.xrContentWidth = typeof value.contentWidth === "string" ? value.contentWidth : "auto";
				const title = typeof value.brandTitle === "string" && value.brandTitle.trim() !== "" ? value.brandTitle : typeof value.brandName === "string" && value.brandName.trim() !== "" ? value.brandName : "";
				if (title !== "") {
					root.dataset.xrTitle = title;
					document.title = title;
				} else delete root.dataset.xrTitle;
			};
			applyOptions(form.getSnapshot().value);
			return form.subscribe(() => {
				applyOptions(form.getSnapshot().value);
			});
		}
		/**
		* Fill the brand and home slots in every build profile. Both upstream
		* onboarding steps are shadowed away (see {@link XrWelcomeStep}), so the XR
		* product face opens straight to chat.
		* @param ctx - Client root context.
		*/
		function apply(ctx) {
            ctx.effect(() => ctx.locale.register("xr-workspace", Object.fromEntries(
                XR_LANGUAGES.map(([, id], localeIndex) => [id, Object.fromEntries(HOME_WELCOME.flatMap((row, i) => {
                    const variants = XR_WORKSPACE_COPY[id]?.welcome;
                    const [welcome, hint] = variants ? variants[i % variants.length] : row.slice(localeIndex * 2, localeIndex * 2 + 2);
                    return [[`welcome.${i}`, welcome], [`hint.${i}`, hint]];
                }))])
            )), "xr-brand: workspace locale");
            if (!platformEmbed) ctx.effect(() => installExtraLanguages(ctx.locale), "xr-brand: extra language packs");
            ctx.effect(() => installPlatformLocale(ctx.locale), "xr-brand: platform language");
            ctx.effect(() => ctx.locale.register("xr-settings-launcher", XR_LANGUAGE_SETTINGS), "xr-brand: settings launcher locale");
            ctx.effect(() => ctx.locale.register("xr-activity", Object.fromEntries(
                XR_LANGUAGES.map(([, id], localeIndex) => [id, {
                    ...Object.fromEntries(RUNNING_PHRASES.map((row, i) => {
                        const phrases = XR_WORKSPACE_COPY[id]?.activity;
                        return [`running.${i}`, phrases ? phrases[i % phrases.length] : row[localeIndex]];
                    })),
                    "running.duration": " · {duration} …"
                }])
            )), "xr-brand: activity locale");
            ctx.slots.inject("conversation.chat.flow.running", () => ctx.slots.register({
                name: "conversation.chat.flow.running", id: "xr-brand", order: 0, locale: "xr-activity"
            }, XrRunningStatus));

			if (platformEmbed) ctx.slots.inject("settings.general.item", () => ctx.slots.register({
				name: "settings.general.item", id: "language", order: 0, priority: -1,
				locale: "xr-settings-launcher", inject: () => ({ language: systemLanguage })
			}, XrSystemLanguage));
			ctx.slots.inject("settings.launcher", () => ctx.slots.register({
				name: "settings.launcher", locale: "xr-settings-launcher", priority: -1
			}, XrSettingsLauncher));
			ctx.effect(markXrProduct, "xr-brand: product vocabulary marker");
			ctx.effect(() => installPlatformTheme(ctx.theme), "xr-brand: platform theme");
			ctx.effect(installXrThemeStyles, "xr-brand: visual theme stylesheet");
			ctx.effect(() => installBrandOptionsMirror(ctx), "xr-brand: options mirror");
			ctx.effect(() => installBrandOptions(ctx), "xr-brand: appearance options");
			ctx.effect(() => installExternalSessionNavigation(ctx.sessions, ctx.uiWorkspace), "xr-brand: external session navigation");
			ctx.slots.inject("sidebar.brand.mark", () => ctx.slots.inject("sidebar.brand.name", () => ctx.slots.inject("conversation.hero.brand.mark", function* () {
				yield ctx.slots.register({ name: "sidebar.brand.mark", priority: -1 }, XrBrandMark);
				yield ctx.slots.register({ name: "sidebar.brand.name", locale: "xr-config", priority: -1 }, XrBrandName);
				yield ctx.slots.register({ name: "conversation.hero.brand.mark", locale: "xr-workspace" }, XrHeroMark);
			})));
			ctx.slots.inject("conversation.hero.brand.copy", () => ctx.slots.register({
				name: "conversation.hero.brand.copy", locale: "xr-config"
			}, XrHeroCopy));
			ctx.slots.inject("conversation.hero.frame", () => ctx.slots.register({
				name: "conversation.hero.frame", id: "pixel-whale", priority: -1
			}, XrHeroFrame));
            if (platformEmbed) ctx.slots.inject("sidebar.footer.action", () => ctx.slots.register({
                name: "sidebar.footer.action", id: "xr-getting-started", order: 0
            }, ({ wide }) => react.createElement("div", { "data-xr-getting-started-seat": "", "data-wide": String(wide) })));
			if (platformEmbed) {
				ctx.slots.inject("conversation.input.dock", () => ctx.slots.register({
					name: "conversation.input.dock", id: "xr-platform-device-seat", order: 90
				}, () => react.createElement("div", { "data-xr-device-seat": "active" })));
			}

			ctx.slots.inject("settings.onboarding", () => ctx.slots.register({
				name: "settings.onboarding",
				id: "welcome-notice",
				order: -100,
				priority: -1
			}, XrWelcomeStep));
			ctx.slots.inject("settings.onboarding", () => ctx.slots.register({
				name: "settings.onboarding",
				id: "deepseek-official",
				order: 0,
				priority: -1
			}, XrWelcomeStep));
			const XR_CONFIG_KEYS = [
				"xr-brand",
				"xr-preset",
				"xr-cerebellum",
				"xr-mail", "xr-fast-fly", "xr-runtime"
			];
            ctx.effect(() => ctx.locale.register("xr-config", Object.fromEntries(
                Object.entries(XR_CHAT_LABELS).map(([id, sessions]) => [id, { ...XR_LOCALES[id], sessions }])
            )), "xr-brand: config panel locales");
			for (const rowId of XR_CONFIG_KEYS) ctx.effect(() => ctx.slots.inject("plugins.row.config", () => ctx.slots.register({
				name: "plugins.row.config",
				key: `@x2robot/xr-app#${rowId}`,
				locale: "xr-config",
				inject: () => ({
					rowId,
					preface: () => configPrefaceOf(rowId)?.(rowId) ?? null,
					language: () => ctx.locale.getSnapshot().active,
					copyFor: (key, fallback) => copyFor(ctx.locale.bind("xr-config"), rowId, key, fallback),
					optionFor: (key, value) => optionLabelFor(ctx.locale.bind("xr-config"), rowId, key, value),
					groups: () => groupsOf(rowId)?.map(group => ({ ...group, name: ctx.locale.bind("xr-config")(group.name) })),
					namespace: () => {
						const row = ctx.configForms.describe().getSnapshot().view?.namespaces.find((candidate) => candidate.ns === rowId);
						return row === void 0 ? void 0 : {
							schema: row.schema,
							value: row.value
						};
					},
					pluginName: () => `@x2robot/${rowId}`
				})
			}, XrConfigForm)), `xr-brand: ${rowId} panel`);
		}
		exports.apply = apply;
		exports.inject = inject;
		return module.exports;
	}
});
