/** FunASRNano reference cadence: one raw PCM16 frame every 200 ms. */
export const ASR_STREAM_CHUNK_S = 0.2;

/**
 * Batch render quanta inside AudioWorkletGlobalScope. Posting each 128-sample
 * quantum floods a busy robot console with ~375 main-thread messages/second.
 */
export function pcmCaptureWorkletSource(processorName: string): string {
  return `class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.size = Math.max(128, Math.round(sampleRate * ${ASR_STREAM_CHUNK_S}));
    this.buffer = new Float32Array(this.size);
    this.offset = 0;
    this.port.onmessage = (event) => {
      if (!event.data || event.data.type !== 'flush') return;
      if (this.offset > 0) {
        const ready = this.buffer.slice(0, this.offset);
        this.buffer = new Float32Array(this.size);
        this.offset = 0;
        this.port.postMessage(ready, [ready.buffer]);
      }
      this.port.postMessage({ type: 'flushed' });
    };
  }
  process(inputs) {
    const ch = inputs[0];
    const input = ch && ch[0];
    if (!input || !input.length) return true;
    let at = 0;
    while (at < input.length) {
      const count = Math.min(input.length - at, this.size - this.offset);
      this.buffer.set(input.subarray(at, at + count), this.offset);
      this.offset += count;
      at += count;
      if (this.offset === this.size) {
        const ready = this.buffer;
        this.buffer = new Float32Array(this.size);
        this.offset = 0;
        this.port.postMessage(ready, [ready.buffer]);
      }
    }
    return true;
  }
}
registerProcessor(${JSON.stringify(processorName)}, PcmCapture);`;
}
