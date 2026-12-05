// Read-only form acceptance. Never sends Write.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
 const browser = await chromium.launch({channel:'chrome',headless:true});
 try {
  const page=await browser.newPage({viewport:{width:1440,height:1050}}), errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/api/call',r=>{assert.ok(!r.request().postDataJSON().method.endsWith('/Write'));return r.continue()});
  await page.goto(process.env.TEST_TOOL_URL || 'http://127.0.0.1:12891');
  await page.waitForFunction(id => document.querySelector('#identity').textContent.includes(id),
    process.env.TEST_TOOL_RUNTIME_ID || 'robodojo-test');
  await page.locator('[data-method=Write]').click();
  for(const side of ['left','right'])await page.getByRole('checkbox',{name:side+'.move_joints',exact:true}).check();
  const response=page.waitForResponse(r=>r.url().endsWith('/api/call')&&r.request().postDataJSON().args.targets.every(t=>t.capability==='state'));
  await page.getByRole('button',{name:'Read 全部状态',exact:true}).click();
  const events=(await (await response).text()).trim().split('\n').map(JSON.parse);
  const frame=events.find(e=>e.kind==='message').message;
  await page.waitForFunction(()=>!document.querySelector('#send').disabled);
  const before=JSON.parse(await page.locator('#request').inputValue());
  for(const side of ['left','right']) {
   const card=page.locator('.parameter-card').filter({has:page.getByRole('heading',{name:side+'.move_joints',exact:true})});
   assert.deepEqual(await card.locator('.named-array-item>span').allTextContents(),[1,2,3,4,5,6].map(i=>'关节 '+i));
   const measured=frame.samples.find(s=>s.target.instance_id===side).values.joints_pos;
   for(let i=0;i<6;i++) {
    const input=card.getByRole('spinbutton',{name:`${side}.move_joints.joint_positions · 关节 ${i+1}`,exact:true});
    const value=await input.inputValue();
    assert.doesNotMatch(value,/[eE]/); assert.equal(Number(value),measured[i]);
   }
   assert.deepEqual(before[0].targets.find(t=>t.instance_id===side).values.joint_positions,measured);
  }
  const input=page.getByRole('spinbutton',{name:'left.move_joints.joint_positions · 关节 6',exact:true});
  await input.fill('1e-9'); await input.blur();
  assert.equal(await input.inputValue(),'0.000000001');
  let after=JSON.parse(await page.locator('#request').inputValue());
  const expected=structuredClone(before); expected[0].targets.find(t=>t.instance_id==='left').values.joint_positions[5]=1e-9;
  assert.deepEqual(after,expected); // Label 6 changes only wire index 5.
  await page.locator('#json-panel summary').click();
  assert.ok((await page.locator('#request').inputValue()).includes('0.000000001'));
  assert.equal(await page.locator('#send').isEnabled(),true);
  await page.screenshot({path:process.env.TEST_TOOL_SCREENSHOT||'/private/tmp/rap-joint-display.png',fullPage:true});
  await page.locator('#video-stop').click(); assert.deepEqual(errors,[]);
  console.log(JSON.stringify({passed:true,labels:'1..6',number_roundtrip:true,index_mapping:'joint 6 -> array[5]',real_writes:0}));
 } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
