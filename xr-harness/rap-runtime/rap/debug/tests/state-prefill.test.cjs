// Only Read requests; never submit the generated motion draft.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1050}}), calls = [], errors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('request', r => { if (r.url().endsWith('/api/call')) calls.push(r.postDataJSON()); });
    await page.goto(process.env.TEST_TOOL_URL || 'http://127.0.0.1:12891');
    await page.waitForFunction(id => document.querySelector('#identity').textContent.includes(id),
    process.env.TEST_TOOL_RUNTIME_ID || 'robodojo-test');
    await page.waitForFunction(() => document.querySelectorAll('#video-grid figure[data-frames]').length === 3);
    await page.locator('[data-method=Write]').click();
    for (const side of ['left', 'right']) await page.getByRole('checkbox', {name: side + '.move_joints', exact: true}).check();
    const getDraft = async () => JSON.parse(await page.locator('#request').inputValue());
    const draft = await getDraft();
    draft[0].targets[0].values.joint_tolerance_rad = .03;
    draft[0].targets[0].values.gripper = .4;
    draft[0].targets[1].values.completion = 'commands_sent';
    await page.locator('#json-panel summary').click();
    await page.locator('#request').fill(JSON.stringify(draft));
    const readClick = async locator => {
      const response = page.waitForResponse(r => r.url().endsWith('/api/call') && r.request().postDataJSON().args.targets.some(t => t.capability === 'state'));
      await locator.click();
      const body = await (await response).text();
      await page.waitForFunction(() => !document.querySelector('#parameter-fields').disabled);
      return body.trim().split('\n').map(JSON.parse).find(e => e.kind === 'message').message;
    };
    const jointFrame = await readClick(page.getByRole('button', {name: 'Read 全部状态', exact: true}));
    let filled = await getDraft();
    for (const target of filled[0].targets) {
      const sample = jointFrame.samples.find(s => s.target.instance_id === target.instance_id);
      assert.deepEqual(target.values.joint_positions, sample.values.joints_pos);
    }
    assert.equal(filled[0].request_id, draft[0].request_id);
    assert.equal(filled[0].targets[0].values.joint_tolerance_rad, .03);
    assert.equal(filled[0].targets[0].values.gripper, .4);
    assert.equal(filled[0].targets[1].values.completion, 'commands_sent');
    assert.equal(calls.at(-1).args.targets.length, 2);
    assert.equal(await page.locator('#send').isEnabled(), true);
    // A single card updates only itself, and never touches the next batch.
    await page.getByRole('button', {name: '＋ 复制为下一批', exact: true}).click();
    filled = await getDraft();
    filled[0].targets[0].values.joint_positions = [0,0,0,0,0,0];
    filled[0].targets[1].values.joint_positions = [.1,.1,.1,.1,.1,.1];
    await page.locator('#request').fill(JSON.stringify(filled));
    const firstCard = page.locator('.parameter-card').filter({has: page.getByRole('heading', {name: 'left.move_joints', exact: true})}).first();
    const single = await readClick(firstCard.getByRole('button', {name: 'Read 当前状态', exact: true}));
    const singleFilled = await getDraft();
    assert.deepEqual(singleFilled[0].targets[0].values.joint_positions, single.samples[0].values.joints_pos);
    assert.deepEqual(singleFilled[0].targets[1], filled[0].targets[1]);
    assert.deepEqual(singleFilled[1], filled[1]);
    // Failed Read leaves the entire editable request unchanged.
    const beforeFailure = await page.locator('#request').inputValue();
    await page.route('**/api/call', route => route.fulfill({contentType: 'application/x-ndjson', body: JSON.stringify({kind: 'finished', receipt: {grpc_status: 'FAILED_PRECONDITION', error: 'test: stale state'}}) + '\n'}));
    await firstCard.getByRole('button', {name: 'Read 当前状态', exact: true}).click();
    await page.waitForFunction(() => document.querySelector('#notice').textContent.includes('test: stale state'));
    assert.equal(await page.locator('#request').inputValue(), beforeFailure);
    await page.unroute('**/api/call');
    await page.locator('[data-method=Read]').click(); await page.locator('[data-method=Write]').click();
    for (const side of ['left', 'right']) await page.getByRole('checkbox', {name: side + '.move_eef', exact: true}).check();
    const poseFrame = await readClick(page.getByRole('button', {name: 'Read 全部状态', exact: true}));
    const poses = await getDraft();
    for (const target of poses[0].targets) {
      const sample = poseFrame.samples.find(s => s.target.instance_id === target.instance_id);
      assert.deepEqual(target.values.target_pose, sample.values.end_pose);
      assert.equal(target.values.target_pose.length, 7);
      assert.equal('gripper' in target.values, false);
    }
    assert.equal(await page.locator('#video-grid img').count(), 3);
    assert.equal(await page.locator('#send').isEnabled(), true);
    assert.equal(calls.some(c => c.method.endsWith('/Write')), false);
    assert.deepEqual(errors, []);
    await page.screenshot({path: process.env.TEST_TOOL_SCREENSHOT || '/private/tmp/rap-state-prefill.png', fullPage: true});
    await page.locator('#video-stop').click();
    console.log(JSON.stringify({passed: true, calls: calls.length, scope: 'dual-arm joints and TCP poses match measured state; single-card isolation, next-batch preservation, failure preserves draft, video remains; no Write'}));
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
