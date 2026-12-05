import { afterEach, expect, it, vi } from 'vitest';
import { connectMjpeg, jpegFrames } from '../src/mjpeg';

const encoder = new TextEncoder();
const part = (data: string) => `--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ${data.length}\r\n\r\n${data}\r\n`;
function response(chunks: string[]) {
  return new Response(new ReadableStream({ start(controller) {
    chunks.forEach(chunk => controller.enqueue(encoder.encode(chunk)));
    controller.close();
  } }), { headers: { 'content-type': 'multipart/x-mixed-replace; boundary=frame' } });
}
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it('handles split headers/body and drops older frames within one network chunk', async () => {
  const first = part('first');
  const stream = jpegFrames(response([first.slice(0, 20), first.slice(20, -4),
    first.slice(-4) + part('second') + part('latest')]));
  expect(new TextDecoder().decode((await stream.next()).value!)).toBe('latest');
  await expect(stream.next()).rejects.toThrow('断开');
});

it('rejects non-video responses and unbounded frame sizes', async () => {
  await expect(jpegFrames(new Response('error', { status: 503 })).next()).rejects.toThrow('503');
  await expect(jpegFrames(response(['--frame\r\nContent-Length: 999999999\r\n\r\n'])).next())
    .rejects.toThrow('长度');
});

it('decodes before display, retries EOF and releases connections and blob URLs', async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn(async (_url: string, _options: RequestInit) => response([part('jpeg')]));
  vi.stubGlobal('fetch', fetcher);
  vi.stubGlobal('Image', class { src = ''; decode = () => Promise.resolve(); });
  let count = 0;
  const revoke = vi.fn();
  vi.spyOn(URL, 'createObjectURL').mockImplementation(() => `blob:${++count}`);
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(revoke);
  const onFrame = vi.fn(), onError = vi.fn();
  const stop = connectMjpeg('http://robot/rgb/camera.front.mjpg', onFrame, onError);
  await vi.advanceTimersByTimeAsync(0);
  expect(onFrame).toHaveBeenLastCalledWith('blob:1');
  expect(onError).toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1000);
  expect(onFrame).toHaveBeenLastCalledWith('blob:2');
  expect(revoke).toHaveBeenCalledWith('blob:1');
  stop();
  expect(fetcher.mock.calls[1]![1].signal?.aborted).toBe(true);
  expect(revoke).toHaveBeenCalledWith('blob:2');
  await vi.advanceTimersByTimeAsync(6000);
  expect(fetcher).toHaveBeenCalledTimes(2);
  vi.restoreAllMocks();
});
