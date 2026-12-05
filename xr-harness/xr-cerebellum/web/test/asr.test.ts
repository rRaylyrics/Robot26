import { nextTick } from 'vue';
import { describe, expect, it } from 'vitest';
import {
  ASR_TARGET_RATE,
  applyAsrConfigValues,
  asrDeliveryMode,
  asrRecognize,
  asrUrl,
  asrVadMaxEndSilenceTime,
  describeAsrTestOutcome,
  hydrateAsrFromSettings,
  normalizeAsrUrl,
  pcmToWav16k,
} from '../src/asr';

/** ASR 服务地址归一化：操作员手工填写（默认空 = 不提供），补协议头 / 去 /asr
 *  后缀与尾斜杠，非法输入视为未填写——服务端按同一规则再验（X-Cerebellum-ASR-URL）。 */
describe('normalizeAsrUrl', () => {
  it('returns null for empty / blank input (默认不提供地址)', () => {
    expect(normalizeAsrUrl('')).toBeNull();
    expect(normalizeAsrUrl('   ')).toBeNull();
  });

  it('adds http:// when the scheme is missing', () => {
    expect(normalizeAsrUrl('192.0.2.144:8501')).toBe('http://192.0.2.144:8501');
    expect(normalizeAsrUrl(' asr-box:8501 ')).toBe('http://asr-box:8501');
  });

  it('strips trailing slashes and the /asr endpoint suffix', () => {
    expect(normalizeAsrUrl('http://10.0.0.9:8501/')).toBe('http://10.0.0.9:8501');
    expect(normalizeAsrUrl('http://10.0.0.9:8501/asr')).toBe('http://10.0.0.9:8501');
    expect(normalizeAsrUrl('http://10.0.0.9:8501/asr/')).toBe('http://10.0.0.9:8501');
  });

  it('keeps https / ports / reverse-proxy prefix paths and drops query', () => {
    expect(normalizeAsrUrl('https://asr.example.com:8443/?x=1')).toBe('https://asr.example.com:8443');
    expect(normalizeAsrUrl('http://10.0.0.9:8501/api/asr/')).toBe('http://10.0.0.9:8501/api');
  });

  it('normalizes FunASRNano demo and websocket URLs to the instance root', () => {
    const root = 'https://inference.example.org/infer/instance-1';
    expect(normalizeAsrUrl(`${root}/demo/#/`)).toBe(root);
    expect(normalizeAsrUrl(`${root}/v1/capabilities`)).toBe(root);
    expect(normalizeAsrUrl(`wss://inference.example.org/infer/instance-1/v1/ws`)).toBe(root);
  });

  it('rejects unsupported schemes and unparseable input', () => {
    expect(normalizeAsrUrl('ftp://10.0.0.9:8501')).toBeNull();
    expect(normalizeAsrUrl('http://:8501')).toBeNull();
    expect(normalizeAsrUrl('http://')).toBeNull();
  });
});

/** WAV 头 / 重采样 / 量化钳制：纠偏语音走 16k 单声道 16-bit PCM WAV，
 *  部署端 decoding 链只认这一形态——编码器契约变了服务端 400 都不知道。 */
describe('pcmToWav16k', () => {
  it('writes a well-formed RIFF/WAVE 16-bit mono header', () => {
    const pcm = new Float32Array(44100); // 1 秒静音
    const wav = new DataView(pcmToWav16k(pcm, 44100));
    expect(wav.byteLength).toBe(44 + ASR_TARGET_RATE * 2);
    const str = (off: number, n: number) =>
      Array.from({ length: n }, (_, i) => String.fromCharCode(wav.getUint8(off + i))).join('');
    expect(str(0, 4)).toBe('RIFF');
    expect(wav.getUint32(4, true)).toBe(36 + ASR_TARGET_RATE * 2);
    expect(str(8, 4)).toBe('WAVE');
    expect(wav.getUint16(22, true)).toBe(1); // mono
    expect(wav.getUint32(24, true)).toBe(ASR_TARGET_RATE);
    expect(wav.getUint16(34, true)).toBe(16); // bit depth
    expect(str(36, 4)).toBe('data');
    expect(wav.getUint32(40, true)).toBe(ASR_TARGET_RATE * 2);
  });

  it('resamples by the target/input ratio', () => {
    // 48k 输入 1 秒 → 16k 输出 1 秒；半秒 8k → 半秒 16k。
    expect((pcmToWav16k(new Float32Array(48000), 48000).byteLength - 44) / 2)
      .toBe(ASR_TARGET_RATE);
    expect((pcmToWav16k(new Float32Array(4000), 8000).byteLength - 44) / 2)
      .toBe(ASR_TARGET_RATE / 2);
  });

  it('quantizes to int16 with ±1 clamping (no wrap-around clipping)', () => {
    const wav = new DataView(pcmToWav16k(Float32Array.from([1.5, -1.5, 0.5]), ASR_TARGET_RATE));
    expect(wav.getInt16(44, true)).toBe(32767);
    expect(wav.getInt16(46, true)).toBe(-32768);
    // Int16Array 赋值向零截断（与常规 PCM 量化一致，避免 ±1 的 wrap）。
    expect(wav.getInt16(48, true)).toBe(Math.trunc(0.5 * 32767));
  });
});

/** 「识别为文字」子开关：缺省 true（出字）；平台默认只水合本机空缺——
 *  localStorage 存过（含显式关掉）的值永远优先。录音留存与它解耦。
 *  测试环境是 node（无 window）：桩一个最小 localStorage 驱动 hydrate。 */
const RECOGNIZE_KEY = 'cerebellum.asr.recognize';
const storage = new Map<string, string>();
(globalThis as Record<string, unknown>).window = {
  localStorage: {
    getItem: (k: string) => (storage.has(k) ? storage.get(k)! : null),
    setItem: (k: string, v: string) => { storage.set(k, v); },
    removeItem: (k: string) => { storage.delete(k); },
  },
};

describe('asrRecognize switch', () => {
  it('defaults to ON when nothing is stored', () => {
    storage.clear();
    asrRecognize.value = true;
    hydrateAsrFromSettings({});
    expect(asrRecognize.value).toBe(true);
    expect(storage.has(RECOGNIZE_KEY)).toBe(false); // 缺省不落盘
  });

  it('hydrates platform default into absence, never overwrites stored choice', async () => {
    storage.clear();
    asrRecognize.value = true;
    hydrateAsrFromSettings({ asr_recognize: false });
    expect(asrRecognize.value).toBe(false);
    // 平台默认 false 水合后 ref 变更异步落盘 localStorage（vue watch 默认
    // flush）——等一拍再验「本机存过即不再被平台默认覆盖」。
    await nextTick();
    hydrateAsrFromSettings({ asr_recognize: true });
    expect(asrRecognize.value).toBe(false);
    storage.clear();
    asrRecognize.value = true;
  });
});

describe('task-card ASR persistence', () => {
  it('applies carried values and leaves missing values untouched', async () => {
    storage.clear();
    asrUrl.value = '';
    asrDeliveryMode.value = 'offline';
    asrVadMaxEndSilenceTime.value = 1200;
    expect(applyAsrConfigValues({
      asr_url: 'https://infer.example/infer/card-asr/demo/#/',
      asr_delivery_mode: 'realtime',
      asr_vad_max_end_silence_time: 800,
    })).toBe(true);
    expect(asrUrl.value).toBe('https://infer.example/infer/card-asr');
    expect(asrDeliveryMode.value).toBe('realtime');
    expect(asrVadMaxEndSilenceTime.value).toBe(800);
    await nextTick();
    expect(storage.get('cerebellum.asr.url')).toBe('https://infer.example/infer/card-asr');
    expect(storage.get('cerebellum.asr.deliveryMode')).toBe('realtime');

    expect(applyAsrConfigValues({
      asr_url: 'https://infer.example/infer/next-card',
      asr_delivery_mode: 'offline',
    })).toBe(true);
    expect(asrUrl.value).toBe('https://infer.example/infer/next-card');
    expect(asrDeliveryMode.value).toBe('offline');
    expect(applyAsrConfigValues({})).toBe(false);
    expect(asrUrl.value).toBe('https://infer.example/infer/next-card');
    expect(asrDeliveryMode.value).toBe('offline');
  });
});

/** 「测试连接」结果解读：识别出文字才算真通；空文本 = 服务可达但没听出内容；
 *  业务错误原样透出（地址错 / 模型没起，操作员要自己看得懂）。 */
describe('describeAsrTestOutcome', () => {
  it('treats recognized text as a real success and echoes it back', () => {
    const out = describeAsrTestOutcome({ ok: true, text: ' 往左一点 ' });
    expect(out.ok).toBe(true);
    expect(out.message).toContain('往左一点');
    expect(out.message).toContain('✓');
  });

  it('flags empty transcription as reachable-but-nothing-heard (not a failure)', () => {
    const out = describeAsrTestOutcome({ ok: true, text: '   ' });
    expect(out.ok).toBe(true);
    expect(out.message).toContain('没听出内容');
    expect(out.message).not.toContain('✓');
  });

  it('blames the mic (not the service) when the recording peak is ~silent', () => {
    const out = describeAsrTestOutcome({ ok: true, text: '' }, 0.002);
    expect(out.ok).toBe(false);
    expect(out.message).toContain('几乎没检测到声音');
    expect(out.message).toContain('识别服务本身没问题');
  });

  it('keeps the heard-something reading when the peak shows real voice; text always wins', () => {
    const out = describeAsrTestOutcome({ ok: true, text: '' }, 0.3);
    expect(out.ok).toBe(true);
    expect(out.message).toContain('没听出内容');
    const spoken = describeAsrTestOutcome({ ok: true, text: '停' }, 0.0);
    expect(spoken.ok).toBe(true);
    expect(spoken.message).toContain('✓');
  });

  it('passes business errors through verbatim for diagnosis', () => {
    const out = describeAsrTestOutcome({ ok: false, error: '532: upstream connect refused' });
    expect(out.ok).toBe(false);
    expect(out.message).toContain('532: upstream connect refused');
    expect(describeAsrTestOutcome({ ok: false }).message).toContain('服务返回异常');
  });
});
