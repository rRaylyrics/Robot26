interface SpeechCatalog {
  providers: Array<{ id: string; preparation: { phase: string } }>;
  selection: { providerId: string };
}

interface SpeechResponse<T> {
  type: 'server-response';
  rpcId: string;
  result?: { ok: true; value: T } | { ok: false; error: { message: string } };
}

const BRAIN_PATH = '/xxrh';

async function speechCall<T>(method: string, args: object, signal?: AbortSignal): Promise<T> {
  const rpcId = crypto.randomUUID();
  const send = () => fetch(BRAIN_PATH + '/api/' + method, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type: 'client-request', rpcId, method, payload: { args } }),
    signal,
  });
  let response = await send();
  if (response.status === 401) {
    await response.body?.cancel();
    const login = await fetch(BRAIN_PATH + '/', { signal });
    await login.body?.cancel();
    if (login.ok) response = await send();
  }
  if (!response.ok) {
    throw new Error('XR Brain Voice Input is unavailable (HTTP ' + response.status + '). Enable Voice Input in Brain Plugins.');
  }
  const message = await response.json() as SpeechResponse<T>;
  if (message.type !== 'server-response' || message.rpcId !== rpcId || !message.result) {
    throw new Error('Invalid response from XR Brain Voice Input.');
  }
  if (!message.result.ok) throw new Error(message.result.error.message);
  return message.result.value;
}

export async function brainSpeechReady(): Promise<boolean> {
  const catalog = await speechCall<SpeechCatalog>('speech/catalog', {});
  const selected = catalog.providers.find(({ id }) => id === catalog.selection.providerId);
  return selected?.preparation.phase === 'ready' || selected?.preparation.phase === 'standby';
}

export async function transcribeWithBrain(wav: Blob, signal?: AbortSignal): Promise<string> {
  const audio = new Uint8Array(await wav.arrayBuffer());
  signal?.throwIfAborted();
  const chunks: string[] = [];
  for (let offset = 0; offset < audio.length; offset += 8192) {
    chunks.push(String.fromCharCode(...audio.subarray(offset, offset + 8192)));
  }
  const result = await speechCall<{ text: string }>('speech/transcribe', {
    request: { audioBase64: btoa(chunks.join('')) },
  }, signal);
  return result.text.trim();
}
