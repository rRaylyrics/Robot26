/** Browser composer contribution using the shared settings locale. */
window.__ModuleLoader__.load({
  id: '@x2robot/xr-fast-fly',
  factory(require) {
    const React = require('react');
    const { Button } = require('@deepseek-ai/dsh-client-ui-primitives');
    const h = React.createElement;
    const NS = 'xr-fast-fly';
    // XR_LOCALES_BEGIN
const XR_LOCALES = {
  "en": {
    "busy": "Switching…",
    "unknown": "Fast fly unavailable",
    "loading": "Loading fast fly…",
    "off": "Fast fly off",
    "on": "Fast fly on",
    "noQueue": "Fast-fly: no queue access",
    "pending": "Fast fly connecting",
    "readFailed": "Could not read fast-fly status",
    "switchFailed": "Could not change fast fly",
    "saveFailed": "Could not save fast-fly settings",
    "failed": "Change failed",
    "aria": "Fast fly: {state}",
    "enabled": "on",
    "disabled": "off",
    "masterOff": "Enable the fast-fly master switch in Plugins first.",
    "onHint": "Fast fly is on for this chat. Tasks use fresh observations and native permissions. Turn off; accepted queues keep running.",
    "offHint": "Fast fly is off for this chat; full planning is active. Click to turn on.",
    "reason.disabled": "Fast fly is off",
    "reason.unconfigured": "Platform connection is not configured",
    "reason.queue_unavailable": "This session cannot queue motion. Using normal planning.",
    "reason.tools_pending": "Waiting for platform tools",
    "reason.loading": "Loading fast fly"
  },
  "zh": {
    "busy": "切换中…",
    "unknown": "快飞状态未知",
    "loading": "快飞加载中",
    "off": "快飞关",
    "on": "快飞开",
    "noQueue": "快飞无队列权限",
    "pending": "快飞待连接",
    "readFailed": "无法读取快飞状态",
    "switchFailed": "快飞切换失败",
    "saveFailed": "快飞设置未保存",
    "failed": "切换失败",
    "aria": "快飞：{state}",
    "enabled": "已开启",
    "disabled": "已关闭",
    "masterOff": "请先在插件列表打开快飞总开关",
    "onHint": "本会话快飞已开启；发送任务时检查观测与原生权限。点击关闭，已受理队列继续执行",
    "offHint": "本会话快飞已关闭，使用完整规划；点击开启",
    "reason.disabled": "快飞已关闭",
    "reason.unconfigured": "尚未配置平台连接",
    "reason.queue_unavailable": "本会话未获准调用 motion.run，使用普通规划",
    "reason.tools_pending": "等待平台工具就绪",
    "reason.loading": "正在加载快飞"
  },
  "ja": {
    "busy": "切り替え中…",
    "unknown": "快飛の状態が不明",
    "loading": "快飛を読み込み中…",
    "off": "快飛オフ",
    "on": "快飛オン",
    "noQueue": "快飛：キュー権限なし",
    "pending": "快飛に接続中",
    "readFailed": "快飛の状態を取得できません",
    "switchFailed": "快飛を切り替えられません",
    "saveFailed": "快飛の設定を保存できません",
    "failed": "切り替え失敗",
    "aria": "快飛：{state}",
    "enabled": "オン",
    "disabled": "オフ",
    "masterOff": "先にプラグイン一覧で快飛の全体スイッチをオンにしてください。",
    "onHint": "このチャットの快飛はオンです。新しい観測と標準の権限確認を使います。オフにしても受理済みのキューは続行します。",
    "offHint": "このチャットの快飛はオフで、通常の計画を使います。クリックでオンにします。",
    "reason.disabled": "快飛はオフです",
    "reason.unconfigured": "プラットフォーム接続が未設定です",
    "reason.queue_unavailable": "このセッションでは motion.run を使用できないため、通常の計画を使用します",
    "reason.tools_pending": "プラットフォームのツールを待機中",
    "reason.loading": "快飛を読み込み中"
  },
  "es": {
    "busy": "Cambiando…",
    "unknown": "Vuelo rápido no disponible",
    "loading": "Cargando vuelo rápido…",
    "off": "Vuelo rápido desactivado",
    "on": "Vuelo rápido activado",
    "noQueue": "Fast-fly sin acceso a la cola",
    "pending": "Conectando vuelo rápido",
    "readFailed": "No se pudo leer el estado del vuelo rápido",
    "switchFailed": "No se pudo cambiar el vuelo rápido",
    "saveFailed": "No se pudo guardar la configuración del vuelo rápido",
    "failed": "Error al cambiar",
    "aria": "Vuelo rápido: {state}",
    "enabled": "activado",
    "disabled": "desactivado",
    "masterOff": "Activa primero el interruptor general de vuelo rápido en Complementos.",
    "onHint": "El vuelo rápido está activado para este chat. Usa observaciones recientes y permisos nativos. Al desactivarlo, las colas aceptadas siguen ejecutándose.",
    "offHint": "El vuelo rápido está desactivado; se usa la planificación completa. Haz clic para activarlo.",
    "reason.disabled": "Vuelo rápido desactivado",
    "reason.unconfigured": "La conexión con la plataforma no está configurada",
    "reason.queue_unavailable": "Esta sesión no puede usar motion.run. Se usa la planificación normal.",
    "reason.tools_pending": "Esperando las herramientas de la plataforma",
    "reason.loading": "Cargando vuelo rápido"
  },
  "fr": {
    "busy": "Changement…",
    "unknown": "Vol rapide indisponible",
    "loading": "Chargement du vol rapide…",
    "off": "Vol rapide désactivé",
    "on": "Vol rapide activé",
    "noQueue": "Fast-fly : accès à la file indisponible",
    "pending": "Connexion du vol rapide",
    "readFailed": "Impossible de lire l’état du vol rapide",
    "switchFailed": "Impossible de modifier le vol rapide",
    "saveFailed": "Impossible d’enregistrer les paramètres du vol rapide",
    "failed": "Échec du changement",
    "aria": "Vol rapide : {state}",
    "enabled": "activé",
    "disabled": "désactivé",
    "masterOff": "Activez d’abord le commutateur général du vol rapide dans Extensions.",
    "onHint": "Le vol rapide est activé pour ce chat. Il utilise des observations récentes et les autorisations natives. Les files acceptées continuent après sa désactivation.",
    "offHint": "Le vol rapide est désactivé ; la planification complète est utilisée. Cliquez pour l’activer.",
    "reason.disabled": "Vol rapide désactivé",
    "reason.unconfigured": "La connexion à la plateforme n’est pas configurée",
    "reason.queue_unavailable": "Cette session ne peut pas utiliser motion.run. La planification normale reste active.",
    "reason.tools_pending": "En attente des outils de la plateforme",
    "reason.loading": "Chargement du vol rapide"
  },
  "de": {
    "busy": "Wird umgeschaltet…",
    "unknown": "Schnellflug nicht verfügbar",
    "loading": "Schnellflug wird geladen…",
    "off": "Schnellflug aus",
    "on": "Schnellflug an",
    "noQueue": "Fast-fly ohne Warteschlangenzugriff",
    "pending": "Schnellflug verbindet",
    "readFailed": "Schnellflugstatus konnte nicht gelesen werden",
    "switchFailed": "Schnellflug konnte nicht geändert werden",
    "saveFailed": "Schnellflugeinstellungen konnten nicht gespeichert werden",
    "failed": "Änderung fehlgeschlagen",
    "aria": "Schnellflug: {state}",
    "enabled": "an",
    "disabled": "aus",
    "masterOff": "Aktiviere zuerst den Schnellflug-Hauptschalter unter Plugins.",
    "onHint": "Schnellflug ist für diesen Chat aktiviert. Aktuelle Beobachtungen und native Berechtigungen gelten. Bereits angenommene Warteschlangen laufen nach dem Ausschalten weiter.",
    "offHint": "Schnellflug ist aus; die vollständige Planung ist aktiv. Zum Einschalten klicken.",
    "reason.disabled": "Schnellflug ist aus",
    "reason.unconfigured": "Plattformverbindung ist nicht konfiguriert",
    "reason.queue_unavailable": "Diese Sitzung kann motion.run nicht verwenden. Die normale Planung ist aktiv.",
    "reason.tools_pending": "Warten auf Plattformwerkzeuge",
    "reason.loading": "Schnellflug wird geladen"
  },
  "ru": {
    "busy": "Переключение…",
    "unknown": "Быстрый запуск недоступен",
    "loading": "Загрузка быстрого запуска…",
    "off": "Быстрый запуск выкл.",
    "on": "Быстрый запуск вкл.",
    "noQueue": "Fast-fly: очередь недоступна",
    "pending": "Подключение быстрого запуска",
    "readFailed": "Не удалось прочитать состояние быстрого запуска",
    "switchFailed": "Не удалось переключить быстрый запуск",
    "saveFailed": "Не удалось сохранить настройки быстрого запуска",
    "failed": "Ошибка переключения",
    "aria": "Быстрый запуск: {state}",
    "enabled": "вкл.",
    "disabled": "выкл.",
    "masterOff": "Сначала включите общий переключатель быстрого запуска в разделе плагинов.",
    "onHint": "Быстрый запуск включён для этого чата. Используются свежие наблюдения и штатные разрешения. Принятые очереди продолжат работу после выключения.",
    "offHint": "Быстрый запуск выключен; используется полное планирование. Нажмите, чтобы включить.",
    "reason.disabled": "Быстрый запуск выключен",
    "reason.unconfigured": "Подключение к платформе не настроено",
    "reason.queue_unavailable": "В этой сессии недоступен motion.run. Используется обычное планирование.",
    "reason.tools_pending": "Ожидание инструментов платформы",
    "reason.loading": "Загрузка быстрого запуска"
  },
  "pt": {
    "busy": "Alterando…",
    "unknown": "Voo rápido indisponível",
    "loading": "Carregando voo rápido…",
    "off": "Voo rápido desativado",
    "on": "Voo rápido ativado",
    "noQueue": "Fast-fly sem acesso à fila",
    "pending": "Conectando voo rápido",
    "readFailed": "Não foi possível ler o estado do voo rápido",
    "switchFailed": "Não foi possível alterar o voo rápido",
    "saveFailed": "Não foi possível salvar as configurações do voo rápido",
    "failed": "Falha na alteração",
    "aria": "Voo rápido: {state}",
    "enabled": "ativado",
    "disabled": "desativado",
    "masterOff": "Ative primeiro o interruptor geral do voo rápido em Plugins.",
    "onHint": "O voo rápido está ativado neste chat. Usa observações recentes e permissões nativas. As filas aceitas continuam após a desativação.",
    "offHint": "O voo rápido está desativado; o planejamento completo está ativo. Clique para ativar.",
    "reason.disabled": "Voo rápido desativado",
    "reason.unconfigured": "A conexão com a plataforma não está configurada",
    "reason.queue_unavailable": "Esta sessão não pode usar motion.run. O planejamento normal está ativo.",
    "reason.tools_pending": "Aguardando as ferramentas da plataforma",
    "reason.loading": "Carregando voo rápido"
  }
};
// XR_LOCALES_END
    const TOGGLE_CSS = `
[data-xr-fast-fly] {
  min-width: 0;
  max-width: 220px;
  padding: 0 8px;
  font-size: 13px;
  line-height: 20px;
  font-weight: 500;
  white-space: nowrap;
  color: var(--dsw-alias-label-secondary);
}
[data-xr-fast-fly][aria-checked='true'] {
  color: var(--dsw-alias-state-success-primary);
  background: var(--dsw-alias-state-success-tertiary);
}
@media (hover: hover) {
  [data-xr-fast-fly]:hover:not(:disabled) { background: var(--dsw-alias-interactive-bg-hover); }
  [data-xr-fast-fly][aria-checked='true']:hover:not(:disabled) { background: color-mix(in srgb, var(--dsw-alias-state-success-primary) 16%, var(--dsw-alias-state-success-tertiary)); }
}
[data-xr-fast-fly]:focus-visible {
  outline: none;
  box-shadow: 0 0 0 2px var(--dsw-focus-ring-color, var(--dsw-alias-state-business-primary));
}
[data-xr-fast-fly]:disabled { color: var(--dsw-alias-label-dimmed); opacity: 1; cursor: default; }
[data-xr-fast-fly][data-state='pending'] { color: var(--dsw-alias-state-warn-label); }
[data-xr-fast-fly][data-state='error'] { color: var(--dsw-alias-state-error-primary); }
.xr-fast-fly__icon { display: inline-flex; align-items: center; justify-content: center; flex: 0 0 14px; width: 14px; height: 14px; font-size: 14px; line-height: 1; }
.xr-fast-fly__label { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
@container (max-width: 460px) { .xr-fast-fly__label { display: none; } }
`;
    function Toggle({ useProjection, toggle, useAccess, sessionId, t }) {
      const preset = useProjection('agentPreset');
      const allowed = useAccess('settings/mutate');
      const [value, setValue] = React.useState(null);
      const [busy, setBusy] = React.useState(false);
      const [error, setError] = React.useState(null);
      const currentSession = React.useRef(sessionId);
      currentSession.current = sessionId;
      const read = async () => {
        const url = new URL('xr-fast-fly/state', document.baseURI);
        url.searchParams.set('sessionId', sessionId);
        const response = await fetch(url, { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      };
      React.useEffect(() => {
        if (preset !== 'xr-agent') return;
        setValue(null); setError(null); setBusy(false);
        let live = true;
        const refresh = () => read().then(state => { if (live) { setValue(state); setError(old => old?.key === 'readFailed' ? null : old); } })
          .catch(() => { if (live) setError({ key: 'readFailed' }); });
        refresh();
        const timer = setInterval(refresh, 2000);
        return () => { live = false; clearInterval(timer); };
      }, [preset, sessionId]);
      if (preset !== 'xr-agent') return null;
      const enabled = value?.enabled === true;
      const ready = value?.ready === true;
      const unavailable = value?.reason_code === 'queue_unavailable' ? 'noQueue' : 'pending';
      const label = t(busy ? 'busy' : error ? 'unknown' : !value ? 'loading' : !enabled ? 'off' : ready ? 'on' : unavailable);
      const change = async () => {
        if (busy || !value) return;
        const targetSession = sessionId;
        setBusy(true); setError(null);
        try { await toggle(!enabled); const next = await read(); if (currentSession.current === targetSession) setValue(next); }
        catch (failure) { if (currentSession.current === targetSession) setError({ key: 'switchFailed', detail: failure instanceof Error ? failure.message : '' }); }
        finally { if (currentSession.current === targetSession) setBusy(false); }
      };
      return h(Button, {
        variant: 'ghost', size: 'sm',
        type: 'button', role: 'switch', 'aria-checked': enabled,
        'aria-label': t('aria', { state: t(enabled ? 'enabled' : 'disabled') }),
        'data-xr-fast-fly': '', disabled: busy || !value || !allowed || !value.masterEnabled,
        'data-state': error ? 'error' : enabled && !ready ? 'pending' : 'ready',
        'aria-busy': busy,
        title: error ? t(error.key) + (error.detail ? ': ' + error.detail : '')
          : value && !value.masterEnabled ? t('masterOff') : enabled
            ? ready ? t('onHint') : t('reason.' + value.reason_code)
            : t('offHint'),
        onMouseDown: event => event.preventDefault(), onClick: change,
      }, h('span', { className: 'xr-fast-fly__icon', 'aria-hidden': true }, '⚡\uFE0E'),
      h('span', { className: 'xr-fast-fly__label' }, label),
      error ? h('span', { role: 'status' }, ' · ' + t('failed')) : null);
    }
    return {
      name: 'xr-fast-fly', inject: ['slots', 'remote', 'remote.settings', 'locale'],
      apply(ctx) {
        ctx.effect(() => {
          const style = document.createElement('style');
          style.textContent = TOGGLE_CSS;
          document.head.appendChild(style);
          return () => style.remove();
        });
        ctx.effect(() => ctx.locale.register(NS, XR_LOCALES));
        ctx.slots.inject('conversation.input.left', () => ctx.slots.register({
          name: 'conversation.input.left', id: 'xr-fast-fly', order: -100, locale: NS,
          inject: sessionId => ({ toggle: async enabled => {
            const result = await ctx.remote.settings.mutate(NS, [{ op: 'set', path: ['sessionModes', sessionId], value: enabled }], undefined);
            if (!result.ok) throw new Error(result.error?.message || ctx.locale.bind(NS)('saveFailed'));
          } }),
        }, Toggle));
      },
    };
  },
});
