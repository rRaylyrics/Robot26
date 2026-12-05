/** 浏览器偏好影子同步——把「localStorage 现行 = 页面真值」的纯 WebUI 偏好
 *  键防抖 POST 到平台托管账本（GET /ui-prefs），Agent/大脑据此回答「页面
 *  上这个开关现在是什么」。黑暗点与解法：这些键页面现行值 = localStorage
 *  优先、settings 只水合空缺，平台侧原本读不到；影子账本只在白名单键
 *  （param_registry.UI_PREF_KEYS，服务端单一声明）上托管现行值，平台只
 *  托管不消费，服务端永不会把偏好回推给页面，所以这里只写不读、无回环。
 *
 * 与 plan-draft 同款纪律：
 *  - 失败静默——本机偏好照旧，平台只是读到旧影子；
 *  - 防抖 400 ms 合并连击；
 *  - 首开先影子一把（localStorage 现值），此后任何 ref 变化（勾选即改、
 *    平台默认水合填空缺）都会再同步——最后一次写入恒为现行值；
 *  - 键清单与白名单严格对齐：服务端白名单外的键一律 400 前就被丢，本模块
 *    是唯一写方，清单与 param_registry.UI_PREF_KEYS 逐键同步更新。
 */

import { watch } from 'vue';
import type { CerebellumClient } from './api';
import {
  asrDeliveryMode,
  asrAutoStopMinMs,
  asrAutoStopRmsThreshold,
  asrAutoStopSilenceMs,
  asrEnabled,
  asrPartialMode,
  asrRecognize,
  asrStreaming,
  asrUrl,
  asrVadBackend,
  asrVadMaxEndSilenceTime,
  asrVadMaxSingleSegmentTime,
  asrVadMaxStartSilenceTime,
  asrVadSilToSpeechTimeThres,
  asrVadSpeechNoiseThres,
  asrVadSpeechToSilTimeThres,
} from './asr';
import {
  judgeDialogToast,
  judgeVoiceAutoBegin,
  judgeVoiceAutoSend,
} from './judgeDialogPrefs';
import {
  takeoverDialogToast,
  takeoverVoiceAutoBegin,
  takeoverVoiceAutoSend,
} from './takeoverPrefs';

let started = false;

export function startUiPrefsSync(client: CerebellumClient): void {
  if (started) return; // RunForm 重挂载不叠第二组 watch/定时器
  started = true;

  const snapshot = (): Record<string, boolean | number | string> => ({
    asr_url: asrUrl.value,
    asr_enabled: asrEnabled.value,
    asr_recognize: asrRecognize.value,
    asr_streaming: asrStreaming.value,
    asr_delivery_mode: asrDeliveryMode.value,
    asr_partial_mode: asrPartialMode.value,
    asr_vad_backend: asrVadBackend.value,
    asr_vad_max_end_silence_time: asrVadMaxEndSilenceTime.value,
    asr_vad_max_start_silence_time: asrVadMaxStartSilenceTime.value,
    asr_vad_max_single_segment_time: asrVadMaxSingleSegmentTime.value,
    asr_vad_speech_noise_thres: asrVadSpeechNoiseThres.value,
    asr_vad_sil_to_speech_time_thres: asrVadSilToSpeechTimeThres.value,
    asr_vad_speech_to_sil_time_thres: asrVadSpeechToSilTimeThres.value,
    asr_auto_stop_silence_ms: asrAutoStopSilenceMs.value,
    asr_auto_stop_min_ms: asrAutoStopMinMs.value,
    asr_auto_stop_rms_threshold: asrAutoStopRmsThreshold.value,
    judge_dialog_toast: judgeDialogToast.value,
    judge_voice_auto_begin: judgeVoiceAutoBegin.value,
    judge_voice_auto_send: judgeVoiceAutoSend.value,
    takeover_dialog_toast: takeoverDialogToast.value,
    takeover_voice_auto_begin: takeoverVoiceAutoBegin.value,
    takeover_voice_auto_send: takeoverVoiceAutoSend.value,
  });

  let timer: number | undefined;
  const flush = (): void => {
    void client.saveUiPrefs(snapshot()).catch(() => {
      /* 平台不可达/拒绝时静默降级,本机偏好不受影响 */
    });
  };
  const schedule = (): void => {
    if (timer !== undefined) window.clearTimeout(timer);
    timer = window.setTimeout(flush, 400);
  };
  watch(
    [asrUrl, asrEnabled, asrRecognize, asrStreaming,
      asrDeliveryMode, asrPartialMode, asrVadBackend,
      asrVadMaxEndSilenceTime, asrVadMaxStartSilenceTime,
      asrVadMaxSingleSegmentTime, asrVadSpeechNoiseThres,
      asrVadSilToSpeechTimeThres, asrVadSpeechToSilTimeThres,
      asrAutoStopSilenceMs, asrAutoStopMinMs, asrAutoStopRmsThreshold,
      judgeDialogToast, judgeVoiceAutoBegin, judgeVoiceAutoSend,
      takeoverDialogToast, takeoverVoiceAutoBegin, takeoverVoiceAutoSend],
    schedule,
  );
  flush();
}
