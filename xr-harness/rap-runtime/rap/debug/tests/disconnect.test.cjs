// Synthetic discovery responses only: no robot, Write, Read stream or model call.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  let online = false, httpFailure = false;
  const device = {id: 'fixture', label: 'Test robot', address: '127.0.0.1:1'};
  const failure = 'Describe: UNAVAILABLE · fixture disconnected';
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    if (req.url === '/api/config') { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({csrf: 'fixture', devices: [device]})); return; }
    if (req.url === '/api/discover') {
      res.setHeader('Content-Type', 'application/json');
      if (httpFailure) { res.statusCode = 503; res.end(JSON.stringify({error: 'fixture HTTP failure'})); return; }
      res.end(JSON.stringify({...device, connected: online, methods: [], errors: online ? [] : [failure],
        node_map: online ? {nodes: [{instance_id: 'robot', url: '/robot'}]} : null,
        describe: online ? {protocol_version: '3', runtime_id: 'fixture-runtime', status: {healthy: true},
          devices: [{instance_id: 'robot', type: 'robot', parent_id: ''}], capabilities: [{instance_id: 'robot', capability: 'state',
            definition: {kind: 'state', access: 'read', input: {type: 'object', properties: {}}, semantics: {}}}]} : {}})); return;
    }
    if (req.url.startsWith('/api/')) { res.statusCode = 400; res.end('{}'); return; }
    const file = path.join(process.env.TEST_TOOL_ASSETS || path.resolve(__dirname, '../../rap/debug'), req.url === '/' ? 'index.html' : path.basename(req.url));
    if (!fs.existsSync(file)) { res.statusCode = 404; res.end(); return; }
    res.setHeader('Content-Type', file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html');
    res.end(fs.readFileSync(file));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage(), errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.waitForFunction(() => document.querySelector('#notice').textContent.length > 0);
    assert.equal(await page.locator('#notice').textContent(), failure);
    for (const method of ['Write', 'Describe', 'Read']) {
      await page.locator(`[data-method=${method}]`).click();
      assert.equal(await page.locator('#send').isDisabled(), true);
      assert.equal(await page.locator('#tree').textContent(), '');
    }
    online = true;
    await page.locator('#discover').click();
    await page.getByRole('checkbox', {name: 'robot.state', exact: true}).waitFor();
    assert.equal(await page.locator('#counts').textContent(), '1 节点');
    online = false;
    await page.locator('#discover').click();
    await page.waitForFunction(() => document.querySelector('#identity').textContent === '连接失败');
    assert.equal(await page.locator('#notice').textContent(), failure);
    assert.equal(await page.locator('#tree').textContent(), '');
    assert.equal(await page.locator('#counts').textContent(), '');
    assert.equal(await page.locator('#send').isDisabled(), true);
    online = true;
    await page.locator('#discover').click();
    await page.getByRole('checkbox', {name: 'robot.state', exact: true}).waitFor();
    httpFailure = true;
    await page.locator('#discover').click();
    await page.waitForFunction(() => document.querySelector('#notice').textContent === 'fixture HTTP failure');
    assert.equal(await page.locator('#tree').textContent(), '');
    assert.equal(await page.locator('#send').isDisabled(), true);
    assert.deepEqual(errors, []);
    assert.equal(requests.includes('/api/call'), false);
    console.log('PASS: initial disconnect, method switching, reconnect, stale-tree clearing and HTTP failure; no device calls');
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
})().catch(e => { console.error(e); process.exitCode = 1; });
