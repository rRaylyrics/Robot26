import { addTraffic } from './netStats';

/** RAP HTTP MJPEG: binary frames, bounded buffering, no Base64/SSE proxy. */
export async function* jpegFrames(response: Response, onChunk?: (bytes: number) => void): AsyncGenerator<Uint8Array<ArrayBuffer>> {
  if (!response.ok || !response.body || !response.headers.get('content-type')?.startsWith('multipart/x-mixed-replace')) {
    throw new Error(`MJPEG 请求失败: HTTP ${response.status}`);
  }
  const reader = response.body.getReader();
  let buffer: Uint8Array<ArrayBuffer> = new Uint8Array();
  let length = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error('视频流已断开');
      onChunk?.(value.byteLength);
      const next = new Uint8Array(buffer.length + value.length);
      next.set(buffer); next.set(value, buffer.length); buffer = next;
      if (buffer.length > 8 * 1024 * 1024) throw new Error('MJPEG 帧超过大小上限');
      let latest: Uint8Array<ArrayBuffer> | undefined;
      while (buffer.length) {
        if (!length) {
          const end = buffer.findIndex((byte, i) => byte === 13 && buffer[i + 1] === 10
            && buffer[i + 2] === 13 && buffer[i + 3] === 10);
          if (end < 0) break;
          const header = new TextDecoder().decode(buffer.subarray(0, end));
          length = Number(/content-length:\s*(\d+)/i.exec(header)?.[1]);
          if (!length || length > 8 * 1024 * 1024) throw new Error('无效的 MJPEG 帧长度');
          buffer = buffer.slice(end + 4);
        }
        if (buffer.length < length) break;
        latest = buffer.slice(0, length);
        buffer = buffer.slice(length);
        length = 0;
      }
      if (latest) yield latest; // Skip intermediate frames already in this chunk.
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

export function connectMjpeg(url: string, onFrame: (src: string) => void,
  onError: (error: string) => void): () => void {
  let closed = false;
  let request: AbortController | undefined;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let watchdog: ReturnType<typeof setTimeout> | undefined;
  let displayed = '';
  const run = async () => {
    request = new AbortController();
    const armWatchdog = () => {
      clearTimeout(watchdog);
      watchdog = setTimeout(() => request?.abort(), 5000);
    };
    try {
      armWatchdog();
      const response = await fetch(url, { signal: request.signal, cache: 'no-store' });
      for await (const jpeg of jpegFrames(response, size => addTraffic('video', size))) {
        if (closed) break;
        armWatchdog();
        const src = URL.createObjectURL(new Blob([jpeg], { type: 'image/jpeg' }));
        try {
          const image = new Image(); image.src = src;
          await image.decode();
        } catch (error) { URL.revokeObjectURL(src); throw error; }
        if (closed) { URL.revokeObjectURL(src); break; }
        const previous = displayed;
        displayed = src;
        onFrame(src);
        if (previous) URL.revokeObjectURL(previous);
      }
    } catch (error) {
      if (!closed) onError(`视频连接中断，保留上一帧，正在重连：${String(error)}`);
    } finally {
      clearTimeout(watchdog);
      if (!closed) retry = setTimeout(() => { void run(); }, 1000);
    }
  };
  void run();
  return () => {
    closed = true;
    request?.abort();
    clearTimeout(watchdog); clearTimeout(retry);
    if (displayed) URL.revokeObjectURL(displayed);
  };
}
