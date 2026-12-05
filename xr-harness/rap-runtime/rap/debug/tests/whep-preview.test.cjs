const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

// TEST_TOOL_URL may include ?machine=… or point to a workbench with a preselected
// RAP exposing three WHEP cameras and a matching RGB group. No Write is sent.
async function check(browser, url) {
  const page = await browser.newPage();
  const unexpected = [];
  const requests = [];
  page.on('pageerror', error => unexpected.push(error.message));
  await page.route('**/api/call', route => {
    const call = route.request().postDataJSON();
    requests.push(call);
    return call.method.endsWith('/Read') ? route.continue() : route.abort();
  });
  const waitForFrames = (count, fallback) => page.waitForFunction(({count, fallback}) => {
    const tiles = [...document.querySelectorAll('#video-grid figure')];
    return tiles.length === count && tiles.every(tile =>
      Number(tile.dataset.frames) >= 2 && (fallback
        ? tile.querySelector('img')?.naturalWidth > 0
        : tile.querySelector('video')?.videoWidth > 0));
  }, {count, fallback});
  try {
    await page.goto(url);
    await waitForFrames(3, false);
    const source = page.locator('#video-source');
    const group = JSON.parse(await source.inputValue());
    assert.equal(group.capability, 'rgb_stream');
    const single = await source.locator('option').evaluateAll((options, groupId) =>
      options.map(option => JSON.parse(option.value)).find(target =>
        target.capability === 'rgb_stream' && target.instance_id !== groupId), group.instance_id);
    await source.selectOption(JSON.stringify(single));
    await waitForFrames(1, false);
    await page.locator('#video-stop').click();
    assert.equal(await page.locator('#video-grid figure').count(), 0);

    await page.route('**/whep', route => route.abort());
    await source.selectOption(JSON.stringify(group));
    await page.locator('#video-start').click();
    await waitForFrames(3, true);
    assert.match(await page.locator('#video-status').textContent(), /RGB 备用预览/);
    assert.ok(requests.some(call => call.args.mode === 'CONTINUOUS' &&
      call.args.rate_hz === 2 && call.args.targets[0].instance_id === group.instance_id));
    await page.locator('#video-stop').click();
    assert.equal(await page.locator('#video-grid figure').count(), 0);
    assert.deepEqual(unexpected, []);
  } finally {
    await page.close();
  }
}

(async () => {
  const url = process.env.TEST_TOOL_URL;
  assert.ok(url, 'Set TEST_TOOL_URL to the selected WHEP workbench URL');
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    await check(browser, url);
    console.log('WHEP: three live cameras, single stream, stop, RGB fallback');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
