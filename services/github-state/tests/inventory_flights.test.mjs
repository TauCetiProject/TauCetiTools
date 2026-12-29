import {test} from 'node:test';
import assert from 'node:assert/strict';
import {runtime,repository,send} from './runtime.mjs';

// Builds wait for /fixture/release, so tests control which builds overlap.
const extension=`
 builds=0;running=0;peak=0;gates=[];
 async stableQuery(q){
  const build=++this.builds,epoch=this.prQueryEpoch;this.running++;this.peak=Math.max(this.peak,this.running);
  try{await new Promise(resolve=>this.gates.push(resolve));}finally{this.running--;}
  return {version:1,repository:q.repository,operation:q.operation,status:'ok',revision:await this.revision(),complete:true,coverage:'complete',data:[{build,epoch}]};
 }
 async refreshPR(){return {version:1,status:'ok',outcome:'already-changed'};}
 async fetch(req){
  const path=new URL(req.url).pathname;
  if(path==='/fixture/stats')return Response.json({builds:this.builds,running:this.running,peak:this.peak,waiting:this.gates.length,variants:this.inventoryFlights.size});
  if(path==='/fixture/release'){const gates=this.gates.splice(0);for(const resolve of gates)resolve();return Response.json({released:gates.length});}
  if(path==='/fixture/epoch'){const {fenced}=await req.json();this.prQueryEpoch++;if(fenced)this.prQueryFence=this.prQueryEpoch;return Response.json({epoch:this.prQueryEpoch});}
  if(path==='/fixture/age'){const {ms}=await req.json();for(const entry of this.inventoryFlights.values())if(entry.current.started!==undefined)entry.current.started-=ms;return Response.json({ok:true});}
  return super.fetch(req);
 }
`;

async function fixture(){
 const mf=await runtime(async()=>{throw Error('unexpected GitHub request');},{},{repositoryAlarms:false,repositoryExtension:extension});
 const ns=await mf.getDurableObjectNamespace('REPOSITORIES'),stub=ns.get(ns.idFromName(repository.id));
 await (await send(stub,'/configure',{repository:repository.name})).text();
 const stats=async()=>await (await send(stub,'/fixture/stats',{})).json();
 const until=async(check,message)=>{
  const deadline=Date.now()+5000;
  for(;;){const s=await stats();if(check(s))return s;if(Date.now()>deadline)assert.fail(message+': '+JSON.stringify(s));await new Promise(r=>setTimeout(r,10));}
 };
 const settle=()=>new Promise(r=>setTimeout(r,100));
 const query=(args={roadmap:'auto'})=>send(stub,'/query',{repository:repository.name,operation:'survey',args}).then(r=>r.json());
 const release=()=>send(stub,'/fixture/release',{}).then(r=>r.json());
 return {mf,stub,stats,until,settle,query,release,epoch:fenced=>send(stub,'/fixture/epoch',{fenced}).then(r=>r.json())};
}

test('a webhook-driven PR epoch change shares the running inventory build',async()=>{
 const f=await fixture();
 try{
  const first=f.query();await f.until(s=>s.running===1,'first build starts');
  await f.epoch(false);
  const second=f.query();await f.settle();
  assert.equal((await f.stats()).builds,1,'a request within the share window joins the running build');
  await f.release();
  const [a,b]=await Promise.all([first,second]);
  assert.deepEqual(a.data,[{build:1,epoch:0}]);assert.deepEqual(b.data,a.data);
  const third=f.query();await f.until(s=>s.running===1,'a later request at the new epoch builds again');
  await f.release();assert.deepEqual((await third).data,[{build:2,epoch:1}],'a completed result is reused only at its own epoch');
 }finally{await f.mf.dispose();}
});

test('a build older than the share window is not shared; later requests share one follow-up',async()=>{
 const f=await fixture();
 try{
  const first=f.query();await f.until(s=>s.running===1,'first build starts');
  await (await send(f.stub,'/fixture/age',{ms:10001})).json();await f.epoch(false);
  const second=f.query(),third=f.query();await f.settle();
  assert.deepEqual(await f.stats(),{builds:1,running:1,peak:1,waiting:1,variants:1},'the follow-up waits for the running build of its variant');
  await f.release();
  assert.deepEqual((await first).data,[{build:1,epoch:0}]);
  await f.until(s=>s.running===1 && s.builds===2,'the follow-up starts after the first settles');
  await f.release();
  const [b,c]=await Promise.all([second,third]);
  assert.deepEqual(b.data,[{build:2,epoch:1}]);assert.deepEqual(c.data,b.data,'requests waiting for a follow-up share it');
  assert.equal((await f.stats()).peak,1);
 }finally{await f.mf.dispose();}
});

for(const [name,fence] of [['a fenced survey projection change',async f=>{await f.epoch(true);}],
 ['a /refresh-pr reply',async f=>{await f.epoch(false);await (await send(f.stub,'/refresh-pr',{repository:repository.name,number:1,expected_head:'a'.repeat(40)})).json();}]])
 test(name+' is never answered by a build begun before it',async()=>{
  const f=await fixture();
  try{
   const first=f.query();await f.until(s=>s.running===1,'first build starts');
   await fence(f);
   const second=f.query();await f.settle();
   assert.equal((await f.stats()).builds,1,'no second concurrent build of the variant');
   await f.release();
   assert.deepEqual((await first).data,[{build:1,epoch:0}]);
   await f.until(s=>s.running===1 && s.builds===2,'a follow-up build starts after the fence');
   await f.release();
   assert.deepEqual((await second).data,[{build:2,epoch:1}]);
  }finally{await f.mf.dispose();}
 });

test('at most two inventory builds run at once across variants, in arrival order',async()=>{
 const f=await fixture();
 try{
  // Requests sent together may arrive in any order, so each is sent once the one before it is queued.
  const reads=[];
  for(const roadmap of ['auto','a','b','c','d']){reads.push(f.query({roadmap}));await f.until(s=>s.variants===reads.length,'variant '+roadmap+' is queued');}
  await f.until(s=>s.running===2,'two builds start');await f.settle();
  assert.equal((await f.stats()).builds,2,'the other variants wait for a build slot');
  const extra=f.query({roadmap:'c'});await f.settle();
  for(let done=0;done<5;){const {released}=await f.release();done+=released;if(done<5)await f.until(s=>s.running>0,'next builds start');}
  const results=await Promise.all([...reads,extra]);
  assert.ok(results.every(r=>r.status==='ok'));
  assert.deepEqual(results.slice(0,5).map(r=>r.data[0].build),[1,2,3,4,5],'waiting builds start in arrival order');
  assert.equal(results[5].data[0].build,4,'a request for a variant waiting for a slot joins that build');
  const s=await f.stats();assert.equal(s.peak,2);assert.equal(s.builds,5);
 }finally{await f.mf.dispose();}
});
