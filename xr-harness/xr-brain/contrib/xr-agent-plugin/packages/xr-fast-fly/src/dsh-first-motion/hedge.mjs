/** Race complete model responses; partial names/arguments never reserve the winner. */
export async function* hedgeStream(makeStream, { afterMs, signal, note = () => {}, track = p => p }) {
  const attempts=[];let timer,onAbort;
  const aborted=new Promise((_,reject)=>{
    onAbort=()=>reject(signal.reason??new Error('inference aborted'));
    if(signal.aborted)onAbort();else signal.addEventListener('abort',onAbort,{once:true});
  });
  aborted.catch(()=>{});
  const demand=p=>Promise.race([p,aborted]);
  const start=index=>{
    const controller=new AbortController();
    const a={index,controller,buffer:[],iterator:makeStream(AbortSignal.any([signal,controller.signal]))[Symbol.asyncIterator]()};
    attempts.push(a);note({event:'inference_attempt',attempt:index});
    a.ready=(async()=>{
      let completedBlock=false;
      for(;;){
        const next=await a.iterator.next();
        if(next.done)throw new Error('inference ended without a successful terminal response');
        const c=next.value;a.buffer.push(c);
        if(c.type==='block-end')completedBlock=true;
        if(c.type!=='finish')continue;
        if(c.reason?.kind==='error'||c.reason?.kind==='aborted'){
          a.failure=c;throw new Error('inference returned terminal failure');
        }
        if(!completedBlock)throw new Error('inference completed without a content block');
        return a;
      }
    })();
    a.ready.catch(()=>{});return a;
  };
  const discard=a=>{
    a.controller.abort();
    // The real adapter observes this signal. Draining runs independently of the winner.
    track(a.ready.catch(()=>{}).then(()=>a.iterator.return?.()).catch(()=>{}));
  };
  try{
    signal.throwIfAborted();const first=start(1);
    const delay=new Promise(resolve=>{timer=setTimeout(()=>resolve(null),afterMs);});
    const early=await demand(Promise.race([first.ready.catch(()=>null),delay]));
    clearTimeout(timer);signal.throwIfAborted();let winner;
    try{winner=early??await demand(Promise.any([first.ready,start(2).ready]));}
    catch(error){
      signal.throwIfAborted();
      const failed=[...attempts].reverse().find(a=>a.failure);
      if(!failed)throw error;
      note({event:'inference_exhausted',provider_attempts:attempts.length,attempt:failed.index});
      // Preserve the native terminal failure so normal agent recovery retains its error code.
      yield* failed.buffer;return;
    }
    note({event:'inference_winner',attempt:winner.index,provider_attempts:attempts.length,readiness:'completed_response'});
    for(const a of attempts)if(a!==winner)discard(a);
    yield* winner.buffer;
    for(;;){const next=await demand(winner.iterator.next());if(next.done)break;yield next.value;}
  }finally{
    clearTimeout(timer);signal.removeEventListener('abort',onAbort);
    for(const a of attempts)discard(a);
  }
}

/** Only registered startup sessions participate; requests and original planner settings stay unchanged. */
export function installHedge(ctx,activeSessions,tuning,note){
  if(!tuning.hedgeEnabled)return;
  const bypass=new WeakSet(),pending=new Set();
  const track=p=>{pending.add(p);p.finally(()=>pending.delete(p));return p;};
  ctx.effect(()=>async()=>{await Promise.allSettled([...pending]);});
  ctx.on('llm/stream',async function*(options,next){
    if(!activeSessions.has(options.sessionId)||bypass.has(options))return yield* next();
    return yield* hedgeStream(signal=>{
      const sameRequest={...options,signal};bypass.add(sameRequest);return ctx.llm.stream(sameRequest);
    },{signal:options.signal,afterMs:tuning.hedgeAfterMs,note:e=>note({...e,child_session_id:options.sessionId}),track});
  },{prepend:true});
}
