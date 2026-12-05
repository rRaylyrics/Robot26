/** 「接管」弹窗偏好——接管理由弹窗/浮窗的展示与语音交互专用开关，与
 *  judgeDialogPrefs（人工判定三弹窗：纠偏/完成/失败）**完全解耦**：吐司还是
 *  整页、识别自动开工、识别完成自动发送，接管与人工判定各选各的（原先接管
 *  复用 judge_dialog_* 三键，2026-XX 按「人工判定组的开关只影响人工
 *  Watcher」纪律切开；旧的接管并入键 takeover_reason_toast /
 *  takeover_reason_auto_send 已由本组三键取代，服务端仍按历史键清洗兼容）。
 *
 * 与 asr.ts / judgeDialogPrefs.ts 同一套纪律：
 *  - localStorage 持久化（每浏览器各存各的）；
 *  - RunForm「系统设置 · 接管」勾选即改、点运行/保存为默认随 settings 落
 *    平台默认（takeover_dialog_* 三键，服务端只托管不消费）；
 *  - 平台默认只水合本机空缺——localStorage 存过（含显式关掉）的值永远优先。
 */

import { ref, watch } from 'vue';

const TOAST_KEY = 'cerebellum.takeover.dialog_toast';
const AUTO_BEGIN_KEY = 'cerebellum.takeover.voice_auto_begin';
const AUTO_SEND_KEY = 'cerebellum.takeover.voice_auto_send';

function loadBool(key: string, def: boolean): boolean {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === null) return def;
    return raw === '1';
  } catch {
    return def;
  }
}

function persistBool(key: string): (on: boolean) => void {
  return (on) => {
    try {
      window.localStorage.setItem(key, on ? '1' : '0');
    } catch {
      // 隐私模式等写不进去时静默——开关仍在本次会话内生效。
    }
  };
}

/** localStorage 里这个键是否**存过**值（关掉 '0' 也算存过——水合只填完全没写过的键）。 */
function hasStoredPref(key: string): boolean {
  try {
    return window.localStorage.getItem(key) !== null;
  } catch {
    return true;
  }
}

/** 接管理由静默浮窗（缺省 false = 整页暗化弹窗）：接管理由弹窗/浮窗
 *  （必填扣门弹窗与回放调整期并行补录面板一视同仁——壳与「必填」解耦，
 *  扣门由服务端 awaiting_reason 表达）不勾 = 整页暗化弹窗（与纠偏/完成/
 *  失败那套整页壳同一份实现），勾了才是右上角静默浮窗。 */
export const takeoverDialogToast = ref(loadBool(TOAST_KEY, false));
watch(takeoverDialogToast, persistBool(TOAST_KEY));

/** 接管理由弹窗/浮窗打开自动开始语音识别（缺省 true = 开框即录音；ASR 未开 /
 *  地址未配好时内核自己不开工）。 */
export const takeoverVoiceAutoBegin = ref(loadBool(AUTO_BEGIN_KEY, true));
watch(takeoverVoiceAutoBegin, persistBool(AUTO_BEGIN_KEY));

/** 接管理由识别完成后自动发送补录（缺省 false = 识别文本填入后人工点确认；
 *  空识别绝不自动发）。 */
export const takeoverVoiceAutoSend = ref(loadBool(AUTO_SEND_KEY, false));
watch(takeoverVoiceAutoSend, persistBool(AUTO_SEND_KEY));

/** 平台持久默认（takeover_dialog_* 三键）水合本机空缺——RunForm 加载 /settings
 *  (saved_settings) 时调用；本机 localStorage 存过的值优先。 */
export function hydrateTakeoverPrefsFromSettings(defaults: {
  takeover_dialog_toast?: boolean;
  takeover_voice_auto_begin?: boolean;
  takeover_voice_auto_send?: boolean;
  /** Historical aliases written by consoles before takeover prefs split out. */
  takeover_reason_toast?: boolean;
  takeover_reason_auto_send?: boolean;
}): void {
  const toast = typeof defaults.takeover_dialog_toast === 'boolean'
    ? defaults.takeover_dialog_toast
    : defaults.takeover_reason_toast;
  const autoSend = typeof defaults.takeover_voice_auto_send === 'boolean'
    ? defaults.takeover_voice_auto_send
    : defaults.takeover_reason_auto_send;
  if (typeof toast === 'boolean' && !hasStoredPref(TOAST_KEY)) {
    takeoverDialogToast.value = toast;
  }
  if (typeof defaults.takeover_voice_auto_begin === 'boolean' && !hasStoredPref(AUTO_BEGIN_KEY)) {
    takeoverVoiceAutoBegin.value = defaults.takeover_voice_auto_begin;
  }
  if (typeof autoSend === 'boolean' && !hasStoredPref(AUTO_SEND_KEY)) {
    takeoverVoiceAutoSend.value = autoSend;
  }
}
