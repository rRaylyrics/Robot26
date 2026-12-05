// Intercepts every Write in the browser: no motion reaches RAP.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1050}});
    const writes = [], dialogs = [], errors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('dialog', d => { dialogs.push(d.message()); d.dismiss(); });
    await page.route('**/api/call', async route => {
      const call = route.request().postDataJSON();
      if (!call.method.endsWith('/Write')) return route.continue();
      writes.push(call);
      const id = call.args[0].request_id;
      const operation = {operation_id: 'intercepted-' + writes.length, request_id: id, status: 'succeeded', accepted_sequence: String(call.args.length), executed_sequence: String(call.args.length), result: {test_only: true}};
      await route.fulfill({contentType: 'application/x-ndjson', body: [
        {kind: 'started', call_id: call.call_id},
        {kind: 'message', message: {type: 'completed', operation}},
        {kind: 'finished', receipt: {grpc_status: 'OK', duration_ms: 1, response: {messages: [{type: 'completed', operation}]}}},
      ].map(JSON.stringify).join('\n') + '\n'});
    });
    await page.goto(process.env.TEST_TOOL_URL || 'http://127.0.0.1:12891');
    await page.waitForFunction(id => document.querySelector('#identity').textContent.includes(id),
    process.env.TEST_TOOL_RUNTIME_ID || 'robodojo-test');
    await page.locator('[data-method=Write]').click();
    for (const side of ['left', 'right']) await page.getByRole('checkbox', {name: side + '.move_joints', exact: true}).check();
    await page.getByRole('button', {name: 'Read 全部状态', exact: true}).click();
    await page.waitForFunction(() => !document.querySelector('#send').disabled);
    assert.ok((await page.locator('#parameters').textContent()).includes('joint_positions（rad）'));
    assert.equal(await page.locator('#new-id').count(), 0);
    const submit = async () => {
      const count = writes.length;
      await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#result-status').textContent === 'succeeded' && !document.querySelector('#send').disabled);
      assert.equal(writes.length, count + 1);
      const sent = writes.at(-1);
      assert.equal(new Set(sent.args.map(x => x.request_id)).size, 1);
      assert.deepEqual(JSON.parse(await page.locator('#request').inputValue()), sent.args);
      const last = JSON.parse(await page.locator('#latest').textContent());
      assert.equal(last.operation.request_id, sent.args[0].request_id);
      return sent;
    };
    const first = await submit();
    await page.locator('#json-panel summary').click();
    const modified = JSON.parse(await page.locator('#request').inputValue());
    modified[0].targets[0].values.joint_positions[0] += .01;
    await page.locator('#request').fill(JSON.stringify(modified));
    const second = await submit();
    assert.notEqual(first.args[0].request_id, second.args[0].request_id);
    assert.equal(second.args[0].targets[0].values.joint_positions[0], modified[0].targets[0].values.joint_positions[0]);
    const third = await submit(); // Same payload, explicit new execution.
    assert.notEqual(second.args[0].request_id, third.args[0].request_id);
    await page.getByRole('button', {name: '＋ 复制为下一批', exact: true}).click();
    const fourth = await submit();
    assert.equal(fourth.args.length, 2);
    assert.notEqual(third.args[0].request_id, fourth.args[0].request_id);
    assert.deepEqual(fourth.args.map(x => x.sequence), ['1', '2']);
    assert.deepEqual(dialogs, []);
    assert.deepEqual(errors, []);
    await page.screenshot({path: process.env.TEST_TOOL_SCREENSHOT || '/private/tmp/rap-write-submit.png', fullPage: true});
    await page.locator('#video-stop').click();
    console.log(JSON.stringify({passed: true, intercepted_writes: writes.length, real_writes: 0, confirmation_dialogs: dialogs.length, scope: 'fresh ID on every explicit submit, common ID across batches, edited and identical resubmission, live JSON/feedback consistency, rad label'}));
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
