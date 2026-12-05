import { test } from 'node:test';
import assert from 'node:assert/strict';
import { hedgeStream } from '../hedge.mjs';
const sleep = (ms, signal) => new Promise((resolve, reject) => {
  const timer = setTimeout(resolve, ms);
  signal.addEventListener('abort', () => { clearTimeout(timer); reject(new Error('aborted')); }, { once: true });
});
test('slow primary is canceled and only the backup tool call reaches the executor stream', async () => {
  let started = 0, canceled = 0; const log = [];
  const chunks = [];
  for await (const c of hedgeStream(signal => (async function* () {
    const n = ++started;
    yield { type: 'block-start', index: 0, blockType: 'tool-call' };
    try { await sleep(n === 1 ? 100 : 5, signal); }
    catch { canceled++; throw new Error('canceled'); }
    yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: String(n), name: 'motion', arguments: '{}' } };
    yield { type: 'finish', reason: { kind: 'tool-calls' } };
  })(), { afterMs: 10, signal: new AbortController().signal, note: e => log.push(e) })) chunks.push(c);
  assert.equal(started, 2); assert.equal(chunks.filter(c => c.type === 'block-end').length, 1);
  assert.equal(chunks.find(c => c.type === 'block-end').block.id, '2');
  await new Promise(r => setTimeout(r, 1)); assert.equal(canceled, 1);
  assert.equal(log.find(e => e.event === 'inference_winner').provider_attempts, 2);
});
test('fast primary creates no backup request', async () => {
  let started = 0;
  for await (const _ of hedgeStream(() => (async function* () { started++; yield { type: 'block-end', index: 0, block: { type: 'text', text: 'done' } }; yield {type:'finish',reason:{kind:'stop'}}; })(),
    { afterMs: 100, signal: new AbortController().signal })) {}
  assert.equal(started, 1);
});
test('an early empty tool-name delta does not reserve a stalled primary',async()=>{
  let started=0;const chunks=[];
  for await(const c of hedgeStream(signal=>(async function*(){
    const n=++started;yield {type:'block-start',index:0,blockType:'tool-call'};
    if(n===1)yield {type:'tool-call-delta',index:0,id:'primary',name:'motion',argumentsDelta:''};
    await sleep(n===1?150:5,signal);
    yield {type:'block-end',index:0,block:{type:'tool-call',id:String(n),name:'motion',arguments:'{}'}};
    yield {type:'finish',reason:{kind:'tool-calls'}};
  })(),{afterMs:10,signal:AbortSignal.timeout(1000)}))chunks.push(c);
  assert.equal(started,2);assert.equal(chunks.filter(c=>c.type==='block-end').length,1);
  assert.equal(chunks.find(c=>c.type==='block-end').block.id,'2');
});
test('caller cancellation settles even when both provider demands fail to observe abort',async()=>{
  const controller=new AbortController();let settled=false;
  const wait=(async()=>{try{for await(const _ of hedgeStream(()=>({[Symbol.asyncIterator](){return{next:()=>new Promise(()=>{}),return:async()=>({done:true})}}}),{afterMs:5,signal:controller.signal})){};}catch{settled=true;}})();
  await new Promise(r=>setTimeout(r,15));controller.abort();await Promise.race([wait,new Promise(r=>setTimeout(r,50))]);
  assert.equal(settled,true);
});
test('exhausted inference retains the provider terminal failure for normal recovery',async()=>{
  const chunks=[];
  for await(const c of hedgeStream(()=>(async function*(){yield {type:'usage',usage:{inputTokens:1,outputTokens:0}};yield {type:'finish',reason:{kind:'error',failure:{code:'TRANSPORT',message:'fixture drop'}}};})(),{afterMs:5,signal:AbortSignal.timeout(1000)}))chunks.push(c);
  assert.equal(chunks.filter(c=>c.type==='finish').length,1);assert.equal(chunks.at(-1).reason.failure.code,'TRANSPORT');
});
