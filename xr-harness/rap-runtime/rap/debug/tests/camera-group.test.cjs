// Read-only: may run against the dedicated fake preview or the deployed v3 instance.
const assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try {
  const page=await browser.newPage({viewport:{width:1440,height:1100}}),errors=[],calls=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(r.url().endsWith('/api/call'))calls.push(JSON.parse(r.postData()));});
  await page.goto(process.env.TEST_TOOL_URL||'http://127.0.0.1:12892');
  if(process.env.TEST_TOOL_DEVICE_ID) {
   await page.waitForFunction(()=>document.querySelector('#identity').textContent!=='尚未连接');
   if(await page.locator('#device').inputValue() !== process.env.TEST_TOOL_DEVICE_ID) {
    const [response]=await Promise.all([
     page.waitForResponse(r=>r.url().endsWith('/api/discover')&&r.request().postDataJSON().device===process.env.TEST_TOOL_DEVICE_ID),
     page.locator('#device').selectOption(process.env.TEST_TOOL_DEVICE_ID),
    ]);
    const discovered=await response.json();
    assert.equal(discovered.connected,true);
    await page.waitForFunction(id=>document.querySelector('#identity').textContent.includes(id),discovered.describe.runtime_id);
   }
  }
  await page.waitForFunction(()=>document.querySelector('#identity').textContent.includes('RAP 3'));
  assert.equal(await page.locator('#tree > details[data-node="robot"]').count(),1);
  assert.equal(await page.locator('#tree > details[data-node="environment"]').count(),1);
  assert.equal(await page.locator('#tree details[data-node="runtime"]').count(),0);
  assert.equal(await page.getByRole('checkbox',{name:'robot.operations',exact:true}).count(),0);
  for(const camera of ['camera.front','camera.left_wrist','camera.right_wrist']) {
   assert.equal(await page.locator(`details[data-node="cam"] > .tree-children > details[data-node="${camera}"]`).count(),1);
   assert.equal(await page.locator(`details[data-node="left"] details[data-node="${camera}"]`).count(),0);
  }
  await page.getByRole('checkbox',{name:'cam.rgb',exact:true}).check();
  const detail=JSON.parse(await page.locator('#contracts').textContent());
  const cap=detail.instances.find(c=>c.instance_id==='cam'&&c.capability==='rgb');
  if(process.env.TEST_TOOL_EXPECT_EVIDENCE === '1') {
   assert.equal(cap.binding.implementation,process.env.TEST_TOOL_EXPECT_PROVIDER||'rap.adapters.robodojo.adapter.RoboDojoAdapter');
   assert.equal(cap.verification_status.status,'current');
   assert.equal(cap.evidence.length,1);
   assert.equal(cap.evidence[0].subject_digest,cap.binding_digest);
   assert.match(cap.evidence[0].suite,/^rap:\/\/conformance\/camera-rgb-read\/v1@sha256:[a-f0-9]{64}$/);
  }
  const request=JSON.parse(await page.locator('#request').inputValue());
  assert.deepEqual(request.targets,[{instance_id:'cam',capability:'rgb'}]);
  await page.locator('#send').click();
  await page.waitForFunction(()=>document.querySelector('#result-status').textContent==='读取完成');
  assert.equal(await page.locator('#previews img').count(),3);
  await page.waitForFunction(()=>[...document.querySelectorAll('#previews img')].every(i=>i.complete&&i.naturalWidth>0));
  const frame=JSON.parse(await page.locator('#latest').textContent());
  assert.equal(frame.samples.length,1);
  assert.equal(frame.samples[0].target.instance_id,'cam');
  assert.equal(frame.samples[0].values.images.length,3);
  assert.deepEqual(new Set(frame.samples[0].values.images.map(i=>i.target.instance_id)),new Set(['camera.front','camera.left_wrist','camera.right_wrist']));
  const stamps=frame.samples[0].values.images.map(i=>BigInt(i.timestamp_unix_ns));
  const low=stamps.reduce((a,b)=>a<b?a:b),high=stamps.reduce((a,b)=>a>b?a:b);
  const skew=Number(high-low)/1e6;
  assert.ok(skew <= (cap.definition.semantics.max_skew_ms ?? 0));
  if(frame.samples[0].values.skew_ms !== undefined)assert.equal(frame.samples[0].values.skew_ms,skew);
  assert.equal((await page.locator('#previews figcaption').allTextContents()).length,3);
  await page.screenshot({path:process.env.TEST_TOOL_SCREENSHOT||'/private/tmp/rap-cam-browser.png',fullPage:true});
  await page.locator('#read-mode').selectOption('CONTINUOUS');
  await page.locator('#send').click();
  await page.waitForFunction(()=>document.querySelector('#events').children.length>=3);
  await page.locator('#cancel').click();
  await page.waitForFunction(()=>document.querySelector('#result-status').textContent==='CANCELLED');
  assert.equal(calls.some(c=>c.method.endsWith('/Write')),false);
  assert.deepEqual(errors,[]);
  console.log('PASS: cam logical tree, one cam.rgb target → three labelled decoded images, declared timestamp alignment, continuous Read + cancel; no Write');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
