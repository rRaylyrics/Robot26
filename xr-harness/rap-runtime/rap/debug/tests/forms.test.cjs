// All writes below target the dedicated Mock test server, never RoboDojo.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  const browser = await chromium.launch({channel:'chrome', headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:1100}});
    const errors=[]; page.on('pageerror', e=>errors.push(e.message)); page.on('dialog', d=>d.accept());
    await page.goto(process.env.TEST_TOOL_URL || 'http://127.0.0.1:12890');
    await page.waitForFunction(()=>document.querySelector('#identity').textContent.includes('RAP 3'));
    assert.equal(await page.locator('#json-panel').getAttribute('open'),null);
    assert.equal(await page.locator('#tree > details[data-node=robot] > .tree-children > details[data-node=axis1]').count(),1);
    await page.locator('#collapse-tree').click();
    assert.equal(await page.locator('#tree details[open]').count(),0);
    await page.locator('#search').fill('axis2');
    assert.equal(await page.locator('#tree > details[data-node=robot][open]').count(),1);
    assert.equal(await page.locator('#tree details[data-node=axis1]').count(),0);
    await page.locator('#search').fill(''); await page.locator('#expand-tree').click();
    await page.locator('[data-method=Write]').click();
    await page.getByRole('checkbox',{name:'axis1.set_position',exact:true}).check();
    assert.equal(await page.locator('#send').isDisabled(),true);
    await page.getByRole('spinbutton',{name:'axis1.set_position.position',exact:true}).fill('.1');
    await page.getByRole('checkbox',{name:'启用 axis1.set_position.duration_s',exact:true}).check();
    assert.equal(await page.locator('#send').isDisabled(),true);
    await page.getByRole('spinbutton',{name:'axis1.set_position.duration_s',exact:true}).fill('0.02');
    await page.getByRole('checkbox',{name:'axis2.set_position',exact:true}).check();
    assert.equal(Number(await page.getByRole('spinbutton',{name:'axis1.set_position.position',exact:true}).inputValue()),.1);
    await page.getByRole('spinbutton',{name:'axis2.set_position.position',exact:true}).fill('.2');
    assert.equal(await page.locator('#send').isDisabled(),false);
    await page.getByRole('spinbutton',{name:'axis1.set_position.position',exact:true}).fill('2');
    assert.equal(await page.locator('#send').isDisabled(),true);
    await page.getByRole('spinbutton',{name:'axis1.set_position.position',exact:true}).fill('.1');
    await page.getByRole('checkbox',{name:'启用 axis1.set_position.duration_s',exact:true}).uncheck();
    let request=JSON.parse(await page.locator('#request').inputValue()); assert.equal('duration_s' in request[0].targets[0].values,false);
    await page.getByRole('button',{name:'＋ 复制为下一批',exact:true}).click();
    assert.equal(JSON.parse(await page.locator('#request').inputValue()).length,2);
    await page.locator('#send').click();
    await page.waitForFunction(()=>document.querySelector('#result-status').textContent==='succeeded');
    assert.match(await page.locator('#events').textContent(),/executed 2/);
    // Execution query is a protocol form, not a checkbox in the device tree.
    assert.equal(await page.getByRole('checkbox',{name:'robot.operations',exact:true}).count(),0);
    assert.equal(await page.getByRole('checkbox',{name:'robot.control',exact:true}).count(),0);
    await page.locator('#status').click();
    await page.waitForFunction(()=>document.querySelector('#result-status').textContent==='succeeded' && !document.querySelector('#status').disabled);
    assert.equal(await page.locator('#request-kind').inputValue(),'execution');
    assert.match(await page.locator('#latest').textContent(),/succeeded/);
    assert.equal(JSON.parse(await page.locator('#request').inputValue()).targets,undefined);
    await page.locator('[data-method=Write]').click();
    await page.locator('#request-kind').selectOption('execution');
    assert.equal(await page.getByRole('checkbox',{name:'axis1.set_position',exact:true}).isDisabled(),true);
    await page.locator('#send').click();
    await page.waitForFunction(()=>document.querySelector('#result-status').textContent==='succeeded' && !document.querySelector('#status').disabled);
    assert.ok(JSON.parse(await page.locator('#latest').textContent()).operation.control.operation.operation_id);
    await page.locator('[data-method=Write]').click();
    await page.getByRole('checkbox',{name:'speaker.audio',exact:true}).check();
    assert.equal(await page.locator('#send').isDisabled(),true);
    await page.getByLabel('speaker.audio · 数据文件',{exact:true}).setInputFiles({name:'sample.pcm',mimeType:'application/octet-stream',buffer:Buffer.alloc(640)});
    await page.waitForFunction(()=>!document.querySelector('#send').disabled);
    await page.locator('#send').click(); await page.waitForFunction(()=>document.querySelector('#result-status').textContent==='succeeded');
    assert.match(await page.locator('#latest').textContent(),/accepted_bytes/);
    // A newly described capability must produce controls without a frontend change.
    await page.route('**/api/discover',async route=>{
      const response=await route.fetch(); const value=await response.json();
      const cap=value.describe.capabilities.find(c=>c.instance_id==='axis1'&&c.capability==='set_position');
      cap.definition.input={type:'object',additionalProperties:false,properties:{
        joints:{type:'array',minItems:6,maxItems:6,items:{type:'number'}},
        mode:{enum:['plan','track'],default:'plan'},
        enabled:{type:'boolean'},
        nested:{type:'object',additionalProperties:false,properties:{gain:{type:'number',exclusiveMinimum:0,maximum:1}},required:['gain']}
      },required:['joints','enabled']};
      await route.fulfill({response,json:value});
    });
    await page.locator('#discover').click();
    await page.waitForFunction(()=>document.querySelector('#identity').textContent.includes('RAP 3') && JSON.parse(document.querySelector('#request').value)[0]?.targets?.length === 0);
    await page.getByRole('checkbox',{name:'axis1.set_position',exact:true}).check();
    assert.equal(await page.locator('.array-item input').count(),6);
    for(let i=0;i<6;i++) await page.getByRole('spinbutton',{name:`axis1.set_position.joints[${i}]`,exact:true}).fill(String(i/10));
    await page.getByRole('combobox',{name:'axis1.set_position.enabled',exact:true}).selectOption('1');
    await page.getByRole('checkbox',{name:'启用 axis1.set_position.mode',exact:true}).check();
    await page.getByRole('combobox',{name:'axis1.set_position.mode',exact:true}).selectOption('1');
    await page.getByRole('checkbox',{name:'启用 axis1.set_position.nested',exact:true}).check();
    await page.getByRole('spinbutton',{name:'axis1.set_position.nested.gain',exact:true}).fill('0');
    assert.equal(await page.locator('#send').isDisabled(),true);
    await page.getByRole('spinbutton',{name:'axis1.set_position.nested.gain',exact:true}).fill('.5');
    request=JSON.parse(await page.locator('#request').inputValue());
    assert.deepEqual(request[0].targets[0].values,{joints:[0,.1,.2,.3,.4,.5],enabled:false,mode:'track',nested:{gain:.5}});
    await page.locator('#json-panel summary').click();
    request[0].targets[0].values.joints[0]=.9;
    await page.locator('#request').fill(JSON.stringify(request));
    assert.equal(await page.getByRole('spinbutton',{name:'axis1.set_position.joints[0]',exact:true}).inputValue(),'0.9');
    await page.locator('#json-panel summary').click();
    await page.screenshot({path:'/private/tmp/rap-form-tree-desktop.png',fullPage:true});
    await page.setViewportSize({width:390,height:844});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    await page.screenshot({path:'/private/tmp/rap-form-tree-mobile.png'});
    assert.deepEqual(errors,[]);
    console.log('PASS: nested tree, ancestor-preserving search, forms-only two-target/two-batch Write, optional omission, bounds, query oneOf, PCM upload, dynamic arrays/enums/booleans/objects, JSON sync, mobile');
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
