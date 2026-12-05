// Read-only; safe for either the isolated preview or the deployed Test Tool.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try {
  const page=await browser.newPage({viewport:{width:1440,height:1100}}),errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(process.env.TEST_TOOL_URL||'http://127.0.0.1:12890');
  await page.waitForFunction(()=>document.querySelector('#device').options.length>0);
  const saved=await page.locator('#device').inputValue(),calls=[];
  await page.waitForTimeout(400);
  page.on('request',r=>{if(r.method()==='POST')calls.push(r.url());});
  await page.locator('#device').selectOption('__map__');
  await page.waitForFunction(()=>document.querySelector('#map-version').textContent.includes('9 个变体'));
  assert.equal(await page.locator('#rpc-workspace').isVisible(),false);
  assert.equal(await page.locator('#remove').isDisabled(),true);
  assert.equal(await page.locator('#map-coverage li').count(),9);
  await page.locator('[data-map-path="robot/arm"] > summary button').click();
  await page.locator('#map-variant').selectOption('robodojo-v3');
  await page.locator('#map-node').selectOption('left');
  await page.locator('[data-capability="move_joints"] > summary').click();
  assert.match(await page.locator('[data-capability="move_joints"]').textContent(),/"minItems": 6/);
  await page.locator('#map-variant').selectOption('ex002-v2');
  await page.locator('[data-capability="move_joints"] > summary').click();
  assert.match(await page.locator('[data-capability="move_joints"]').textContent(),/"minItems": 7/);
  assert.match(await page.locator('#map-detail').textContent(),/RAP 2/);
  await page.locator('#search').fill('microphone');
  assert.equal(await page.locator('[data-map-path="robot/microphone"]').count(),1);
  await page.locator('#search').fill('');
  await page.locator('#map-machine').selectOption('mac');
  assert.equal(await page.locator('[data-map-path="computer/display"]').count(),1);
  assert.equal(await page.locator('[data-map-path="robot/arm"]').count(),0);
  await page.locator('[data-map-path="computer/speaker"] > summary button').click();
  assert.match(await page.locator('#map-detail').textContent(),/Mac/);
  await page.locator('#map-machine').selectOption('');
  await page.locator('[data-map-path="robot/arm"] > summary button').click();
  await page.locator('#map-variant').selectOption('ex002-v2');
  await page.locator('[data-capability="move_joints"] > summary').click();
  await page.screenshot({path:process.env.TEST_TOOL_SCREENSHOT||'/private/tmp/rap-map-desktop.png',fullPage:true});
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
  assert.equal(await page.locator('#map-workspace').isVisible(),true);
  assert.deepEqual(calls,[],'Map browsing must not issue any POST/RPC');
  if(saved!=='__map__') {
   await page.locator('#device').selectOption(saved);
   await page.waitForFunction(()=>document.querySelector('#identity').textContent.includes('RAP 3'));
   assert.equal(await page.locator('#rpc-workspace').isVisible(),true);
   assert.equal(await page.locator('#map-workspace').isVisible(),false);
  }
  assert.deepEqual(errors,[]);
  console.log('PASS: 5 machine types / 9 variants, source schemas 6 vs 7 joints, search/filter, readonly isolation, mobile, return to live');
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
