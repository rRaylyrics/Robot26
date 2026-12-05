// Read-only deployment inspection: no Write, even for protocol controls.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1100}});
    const errors = [], writes = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/api/call', async route => {
      if (route.request().postDataJSON().method.endsWith('/Write')) {
        writes.push(route.request().postDataJSON());
        await route.abort();
      } else await route.continue();
    });
    await page.goto(process.env.TEST_TOOL_URL);
    await page.waitForFunction(() => document.querySelector('#identity').textContent.includes('RAP 3'));
    assert.equal(await page.getByRole('checkbox', {name: 'robot.operations', exact: true}).count(), 0);
    assert.equal(await page.getByRole('checkbox', {name: 'robot.control', exact: true}).count(), 0);
    await page.locator('#request-kind').selectOption('execution');
    assert.deepEqual(Object.keys(JSON.parse(await page.locator('#request').inputValue())).sort(), ['mode', 'operation']);
    assert.equal(await page.locator('#send').isDisabled(), true); // empty query is invalid
    await page.locator('[data-method=Write]').click();
    await page.locator('#request-kind').selectOption('execution');
    const control = JSON.parse(await page.locator('#request').inputValue());
    assert.ok(control[0].control.cancel);
    assert.equal(control[0].targets, undefined);
    await page.waitForFunction(() => {
      const imgs = [...document.querySelectorAll('#video-grid img')];
      return imgs.length === 3 && imgs.every(i => i.complete && i.naturalWidth > 0);
    });
    await page.screenshot({path: process.env.TEST_TOOL_SCREENSHOT || '/private/tmp/rap-execution-browser.png', fullPage: true});
    if (process.env.TEST_TOOL_READONLY_DEVICE_ID) {
      await page.locator('#device').selectOption(process.env.TEST_TOOL_READONLY_DEVICE_ID);
      await page.waitForFunction(() => document.querySelector('#identity').textContent.includes('RAP 3'));
      await page.waitForFunction(() => document.querySelector('#request-kind option[value=execution]').disabled);
      assert.equal(await page.locator('#request-kind option[value=execution]').evaluate(option => option.disabled), true);
      await page.locator('[data-method=Read]').click();
      assert.equal(await page.locator('#request-kind option[value=execution]').evaluate(option => option.disabled), false);
    }
    assert.deepEqual(writes, []);
    assert.deepEqual(errors, []);
    console.log('PASS: typed execution forms, three live previews, read-only control disabled; zero Write');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
