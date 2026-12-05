/** 「人工判定」偏好——**人工 Watcher** 三弹窗（纠偏 / 完成原因 / 失败原因）
 *  的展示与语音交互专用开关。模型 Watcher（Link 自动判定头）有自己的
 *  设计，不经过这些弹窗；接管的弹窗偏好也已解耦到 takeoverPrefs.ts——本组
 *  开关只影响人工操作。纯 WebUI 偏好键，与 asr.ts 同一套纪律：
 *  - localStorage 持久化（每浏览器各存各的）；
 *  - RunForm「Watcher 方案 · 判定方式 = 人工」勾选即改、点运行/保存为默认随
 *    settings 落平台默认（judge_dialog_* 三键，服务端只托管不消费）；
 *  - 平台默认只水合本机空缺——localStorage 存过（含显式关掉）的值永远优先。
 *
 * 三个开关只对人工判定三弹窗生效：
 *  - judgeDialogToast：静默吐司浮窗（右上角，不占整页弹窗）——纠偏黄 / 完成绿 /
 *    失败红；关 = 整页暗化弹窗。
 *  - judgeVoiceAutoBegin：弹窗打开自动开始语音识别（仅 ASR 开启且地址配好时生效；
 *    关掉 = 弹窗里手动点 🎤）。
 *  - judgeVoiceAutoSend：语音识别完成后自动发送（非空文本才发；空识别留在弹窗
 *    里等人处理——空理由「确认即终局」太危险，绝不自动发）。
 */

import { ref, watch } from 'vue';

const TOAST_KEY = 'cerebellum.judge_dialog.toast';
const AUTO_BEGIN_KEY = 'cerebellum.judge_dialog.voice_auto_begin';
const AUTO_SEND_KEY = 'cerebellum.judge_dialog.voice_auto_send';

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

/** 判定理由静默吐司浮窗（缺省 true）：纠偏/完成/失败/接管理由统一开壳。 */
export const judgeDialogToast = ref(loadBool(TOAST_KEY, true));
watch(judgeDialogToast, persistBool(TOAST_KEY));

/** 理由弹窗/浮窗打开自动开始语音识别（缺省 true = 沿用既有「开框即录音」
 *  行为；接管理由面板的开工也走这一开关）。 */
export const judgeVoiceAutoBegin = ref(loadBool(AUTO_BEGIN_KEY, true));
watch(judgeVoiceAutoBegin, persistBool(AUTO_BEGIN_KEY));

/** 识别完成后自动发送判定/纠偏/接管理由补录（缺省 false = 识别文本填入后
 *  人工点确认）。 */
export const judgeVoiceAutoSend = ref(loadBool(AUTO_SEND_KEY, false));
watch(judgeVoiceAutoSend, persistBool(AUTO_SEND_KEY));

/** 平台持久默认（judge_dialog_* 三键）水合本机空缺——RunForm 加载 /settings
 *  (saved_settings) 时调用；本机 localStorage 存过的值优先。 */
export function hydrateJudgeDialogFromSettings(defaults: {
  judge_dialog_toast?: boolean;
  judge_voice_auto_begin?: boolean;
  judge_voice_auto_send?: boolean;
}): void {
  if (typeof defaults.judge_dialog_toast === 'boolean' && !hasStoredPref(TOAST_KEY)) {
    judgeDialogToast.value = defaults.judge_dialog_toast;
  }
  if (typeof defaults.judge_voice_auto_begin === 'boolean' && !hasStoredPref(AUTO_BEGIN_KEY)) {
    judgeVoiceAutoBegin.value = defaults.judge_voice_auto_begin;
  }
  if (typeof defaults.judge_voice_auto_send === 'boolean' && !hasStoredPref(AUTO_SEND_KEY)) {
    judgeVoiceAutoSend.value = defaults.judge_voice_auto_send;
  }
}
