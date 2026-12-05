// Read-only acceptance: no Write/Reset, safe for the dedicated v3 simulator.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1050}});
    const calls = [], cancellations = [], errors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('request', r => {
      if (r.url().endsWith('/api/call')) calls.push(r.postDataJSON());
      if (r.url().endsWith('/api/cancel')) cancellations.push(r.postDataJSON());
    });
    const base = process.env.TEST_TOOL_URL || 'http://127.0.0.1:12891';
    await page.goto(base + '/');
    await page.waitForFunction(id => document.querySelector('#identity').textContent.includes(id),
    process.env.TEST_TOOL_RUNTIME_ID || 'robodojo-test');
    const choose = (instance_id, capability) => page.locator('#video-source').selectOption(JSON.stringify({instance_id, capability}));
    const frames = (n, min = 2) => page.waitForFunction(({n, min}) => {
      const figures = [...document.querySelectorAll('#video-grid figure')];
      return figures.length === n && figures.every(f => Number(f.dataset.frames) >= min && f.querySelector('img').naturalWidth > 0);
    }, {n, min});
    await frames(3, 3); // Connected devices start their default camera preview.
    assert.equal(await page.locator('#video-source').inputValue(), JSON.stringify({instance_id: 'cam', capability: 'rgb_stream'}));
    await page.locator('#video-stop').click();
    const stoppedCalls = calls.length;
    await page.locator('#discover').click();
    await page.waitForFunction(() => document.querySelector('#video-start').disabled === false);
    await page.waitForTimeout(300);
    assert.equal(await page.locator('#video-grid img').count(), 0);
    assert.equal(calls.length, stoppedCalls); // Refresh respects an explicit stop.
    await page.reload(); await frames(3, 3); // A fresh page defaults to preview on.
    assert.deepEqual(await page.locator('#video-grid strong').allTextContents(), ['camera.left_wrist', 'camera.front', 'camera.right_wrist']);
    assert.equal(await page.locator('#video-hint').count(), 0);
    assert.ok(!(await page.locator('#video-grid').innerText()).includes('已接收'));
    const sizes = await page.locator('#video-grid img').evaluateAll(xs => xs.map(x => [x.naturalWidth, x.naturalHeight]));
    assert.ok(sizes.every(([w,h]) => w === 640 && h === 480));
    await page.locator('[data-method=Write]').click();
    await page.getByRole('checkbox', {name: 'left.move_joints', exact: true}).check();
    await page.getByRole('checkbox', {name: 'right.move_joints', exact: true}).check();
    assert.equal(JSON.parse(await page.locator('#request').inputValue())[0].targets.length, 2);
    await frames(3, 5); // Editing a dual-arm Write does not destroy the preview.
    await page.screenshot({path: process.env.TEST_TOOL_SCREENSHOT || '/private/tmp/rap-video-panel.png', fullPage: true});
    await choose('camera.left_wrist', 'rgb_stream'); await frames(1, 3);
    assert.deepEqual(await page.locator('#video-grid strong').allTextContents(), ['camera.left_wrist']);
    await page.locator('#video-stop').click(); assert.equal(await page.locator('#video-grid img').count(), 0);
    await choose('cam', 'rgb'); await page.locator('#video-start').click(); await frames(3, 3);
    const previewCall = calls.at(-1).call_id;
    await page.locator('[data-method=Read]').click();
    await page.getByRole('checkbox', {name: 'left.state', exact: true}).check();
    await page.locator('#read-mode').selectOption('CONTINUOUS'); await page.locator('#send').click();
    await page.waitForFunction(() => document.querySelector('#events').children.length >= 2);
    const stateCall = calls.at(-1).call_id;
    await page.locator('#video-stop').click();
    await page.waitForTimeout(500);
    assert.ok(cancellations.some(c => c.call_id === previewCall));
    assert.ok(!cancellations.some(c => c.call_id === stateCall));
    assert.equal(await page.locator('#cancel').isEnabled(), true);
    await page.locator('#cancel').click();
    await page.waitForFunction(() => document.querySelector('#result-status').textContent === 'CANCELLED');
    // An unavailable stream must not report that camera as playing.
    await page.route('**/rgb/camera.front.mjpg', route => route.abort('failed'));
    await choose('cam', 'rgb_stream'); await page.locator('#video-start').click();
    await page.waitForFunction(() => document.querySelector('#video-grid .stale')?.textContent.includes('CORS'));
    await page.waitForFunction(() => [...document.querySelectorAll('#video-grid figure')].filter(f => Number(f.dataset.frames) >= 2).length === 2);
    await page.locator('#video-stop').click(); await page.unroute('**/rgb/camera.front.mjpg');
    await choose('cam', 'rgb_stream'); await page.locator('#video-start').click(); await frames(3, 2);
    await page.setViewportSize({width: 390, height: 844});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({path: '/private/tmp/rap-video-panel-mobile.png', fullPage: true});
    await page.locator('#device').selectOption('__map__');
    assert.equal(await page.locator('#video-grid img').count(), 0);
    assert.equal(calls.some(c => c.method.endsWith('/Write')), false);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({passed: true, sizes, read_calls: calls.length, scope: '3 MJPEG streams, single camera, continuous RGB, independent stop, stream failure, device switch and mobile; no Write'}));
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
