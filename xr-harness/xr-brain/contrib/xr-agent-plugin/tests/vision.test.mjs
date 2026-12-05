/** Verify the private HTTP route against changing Brain model settings. */
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';
import test from 'node:test';
import { visionHandler } from '../packages/xr-cerebellum/src/vision.mjs';

test('vision uses the live Brain default, validates images and requires service authentication', async t => {
  let selection = { provider: 'fixture', model: 'text-only' };
  const seen = [];
  const services = {
    agentDefaultModel: { currentSelection: () => selection },
    attachments: {
      withRequestImages(images, complete) {
        assert.deepEqual(images, [{ mediaType: 'image/jpeg', data: Buffer.from('pixels') }]);
        return complete([{ attachmentId: 'image-ref' }]);
      },
    },
    llm: {
      async prepareCall(config) {
        return { config, stream: this.stream,
          inputModalities: config.model === 'text-only' ? ['text'] : ['text', 'image'] };
      },
      async *stream(options) {
        seen.push(options);
        yield { type: 'block-end', block: { type: 'text', text: '{"status":"ongoing"}' } };
        yield { type: 'usage', usage: { inputTokens: 4, cacheReadTokens: 2, outputTokens: 3 } };
        yield { type: 'finish', reason: { kind: 'stop' } };
      },
    },
  };
  const server = createServer(visionHandler({ get: key => services[key] }, 'fixture-bridge-token'));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => server.close(resolve)));
  const url = `http://127.0.0.1:${server.address().port}/xr-cerebellum/internal/vision`;
  const headers = { authorization: 'Bearer fixture-bridge-token', 'content-type': 'application/json' };
  assert.equal((await fetch(url)).status, 404);
  assert.equal((await fetch(url, { headers })).status, 422);
  assert.equal(seen.length, 0);

  selection = { provider: 'operator-provider', model: 'current-vision' };
  assert.deepEqual(await (await fetch(url, { headers })).json(), selection);
  const input = { messages: [{ role: 'user', content: [
    { type: 'text', text: 'Watch' },
    { type: 'image_url', image_url: { url: 'data:image/jpeg;base64,cGl4ZWxz' } },
  ] }] };
  const response = await fetch(url, { method: 'POST', headers, body: JSON.stringify(input) });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {
    model: 'current-vision',
    choices: [{ message: { content: '{"status":"ongoing"}' }, finish_reason: 'stop' }],
    usage: { prompt_tokens: 6, completion_tokens: 3, completion_tokens_details: {} },
  });
  assert.deepEqual(seen[0].messages, [{ role: 'user', content: [
    { type: 'text', text: 'Watch' }, { type: 'image', attachment: { attachmentId: 'image-ref' } },
  ] }]);
  assert.equal(seen[0].provider, 'operator-provider');
  const invalid = await fetch(url, { method: 'POST', headers,
    body: JSON.stringify({ messages: [{ role: 'user', content: [{ type: 'image_url', image_url: { url: 'https://invalid.test/pixel' } }] }] }) });
  assert.equal(invalid.status, 400);
  assert.equal(seen.length, 1);
});

test('P12a preserves the upstream scores and distinguishes unsupported routes from transient failures', async t => {
  let configured = true;
  let status = 200;
  const upstream = { model: 'image-model', choices: [{ logprobs: { content: [{ token: 'B', logprob: -0.1 }] } }] };
  const routes = [];
  const services = {
    agentDefaultModel: { currentSelection: () => ({ provider: 'fixture', model: 'image-model' }) },
    attachments: { withRequestImages: async () => assert.fail('P12a uses the supplied ordered inputs') },
    llm: {
      async prepareCall(config) {
        return {
          config, inputModalities: ['image'],
          scoreVisionChoice: configured ? async messages => {
            routes.push(messages);
            return Response.json(upstream, { status });
          } : undefined,
        };
      },
    },
  };
  const server = createServer(visionHandler({ get: key => services[key] }, 'fixture-bridge-token'));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => server.close(resolve)));
  const url = `http://127.0.0.1:${server.address().port}/xr-cerebellum/internal/vision`;
  const headers = { authorization: 'Bearer fixture-bridge-token', 'content-type': 'application/json' };
  const messages = [
    { role: 'system', content: 'Pick A, B, C or D' },
    { role: 'user', content: Array.from({ length: 10 }, () => ({
      type: 'image_url', image_url: { url: 'data:image/jpeg;base64,cGl4ZWxz' },
    })) },
  ];
  const post = () => fetch(url, { method: 'POST', headers,
    body: JSON.stringify({ vision_protocol: 'p12a', model: 'ignored', messages }) });
  const scored = await post();
  assert.equal(scored.status, 200);
  assert.deepEqual(await scored.json(), { expected_model: 'image-model', completion: upstream });
  assert.deepEqual(routes[0], messages);
  status = 400;
  assert.equal((await post()).status, 501);
  status = 429;
  assert.equal((await post()).status, 429);
  configured = false;
  assert.equal((await post()).status, 501);
});

test('text uses the live default without requiring image support or attachments', async t => {
  let selection = { provider: 'fixture', model: 'text-only' };
  const seen = [];
  const services = {
    agentDefaultModel: { currentSelection: () => selection },
    llm: {
      async prepareCall(config) {
        seen.push(config);
        return { config, inputModalities: ['text'],
          async *stream() {
            yield { type: 'block-end', block: { type: 'text', text: '{"title":"Fold towel"}' } };
            yield { type: 'finish', reason: { kind: 'stop' } };
          },
        };
      },
    },
  };
  const server = createServer(visionHandler({ get: key => services[key] },
    'fixture-bridge-token', { textOnly: true }));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => server.close(resolve)));
  const url = `http://127.0.0.1:${server.address().port}/xr-cerebellum/internal/text`;
  const headers = { authorization: 'Bearer fixture-bridge-token', 'content-type': 'application/json' };
  const post = content => fetch(url, { method: 'POST', headers,
    body: JSON.stringify({ model: 'client-override', messages: [{ role: 'user', content }] }) });
  assert.equal((await fetch(url)).status, 404);
  assert.equal((await post([{ type: 'image_url', image_url: { url: 'data:image/jpeg;base64,cGl4ZWxz' } }])).status, 400);
  const first = await post('Fold a towel');
  assert.equal(first.status, 200);
  assert.equal((await first.json()).model, 'text-only');
  selection = { provider: 'new-provider', model: 'another-text-model' };
  const second = await post('Fold a towel');
  assert.equal((await second.json()).model, selection.model);
  assert.deepEqual(seen.map(call => call.provider), ['fixture', 'new-provider']);
});
