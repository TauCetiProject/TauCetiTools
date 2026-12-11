import {postgresContractFixture} from './postgres_runtime.mjs';
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {build} from 'esbuild';
const bundle=await build({entryPoints:['src/repository.ts'],bundle:true,platform:'node',format:'esm',write:false,plugins:[{
 name:'fixture',setup(b){b.onResolve({filter:/^cloudflare:workers$/},()=>({path:'context',namespace:'fixture'}));b.onLoad({filter:/.*/,namespace:'fixture'},()=>({contents:'export class DurableObject {constructor(ctx,env){this.ctx=ctx;this.env=env}}',loader:'js'}));}
}]});
const {RepositoryState}=await import('data:text/javascript;base64,'+Buffer.from(bundle.outputFiles[0].text).toString('base64'));
async function fixture(){
 if(process.env.TEST_POSTGRES_URL)return postgresContractFixture({initialized:false});
 const db=new DatabaseSync(':memory:');
 const forbidden=()=>{throw new Error('Reporting attempted upstream/scheduler access');};
 const ctx={blockConcurrencyWhile:fn=>fn(),storage:{sql:{exec(sql,...bindings){let rows=[];if(!bindings.length && sql.includes(';'))db.exec(sql);else{const st=db.prepare(sql);if(st.columns().length)rows=st.all(...bindings);else st.run(...bindings);}return {toArray:()=>rows,one:()=>rows[0]};}},async transaction(fn){db.exec('SAVEPOINT async_tx');try{const result=await fn();db.exec('RELEASE async_tx');return result;}catch(error){db.exec('ROLLBACK TO async_tx');db.exec('RELEASE async_tx');throw error;}},transactionSync(fn){db.exec('SAVEPOINT tx');try{const value=fn();db.exec('RELEASE tx');return value;}catch(error){db.exec('ROLLBACK TO tx');db.exec('RELEASE tx');throw error;}},getAlarm:forbidden,setAlarm:forbidden}};
 const state=new RepositoryState(ctx,{INSTALLATIONS:new Proxy({},{get:forbidden}),ARCHIVE:{get:forbidden},BORS_ACTIVITY:{fetch:(...args)=>globalThis.fetch(...args)}});
 for(const name of ['configure','noteDemand','enqueue','query','runAttempt'])state[name]=forbidden;
 return {db,state};
}
const query=async (state,numbers)=>(await state.fetch(new Request('https://internal/activity',{method:'POST',body:JSON.stringify({repository:'org/repo',numbers})})));
test('reporting missing/never-configured resources creates no demand, jobs, alarms or upstream calls',async()=>{
 const {db,state}=(await fixture());try{
  for(let i=0;i<3;i++){
   const result=await (await query(state,[7,8])).json();
   assert.deepEqual(result.missing,[7,8]);assert.deepEqual(result.prs,[]);assert.equal(result.coverage,'observed');
  }
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM demand').get()).n,0);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
  assert.equal((await state.meta('repository')),undefined);
 }finally{await db.close();}
});
test('stale cached closed/merged PRs remain readable without reactivating polling',async()=>{
 const {db,state}=(await fixture());try{
  const at=Date.now()-7*86400000;
  for(const p of [{number:7,state:'CLOSED',headRefOid:'head'},{number:8,state:'MERGED',mergedAt:'2026-10-18T00:00:00Z'}])
   await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr',String(p.number),'',JSON.stringify(p),'',at,1);
  const result=await (await query(state,[7,8,9])).json();
  assert.deepEqual(result.missing,[9]);assert.equal(result.prs[0].observed_at,at);
  assert.equal(result.prs[0].landed_at,null,'closed does not mean landed');
  assert.equal(result.prs[1].landed_at,'2026-10-18T00:00:00Z');
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM demand').get()).n,0);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
 }finally{await db.close();}
});
test('reporting sums cumulative counters from complete cached scoreboard fragments without collection',async()=>{
 const {db,state}=await fixture();try{
  const head='a'.repeat(40),key='issue_comments:{"number":7}';
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify({number:7,state:'CLOSED',headRefOid:head}),'',123,1);
  await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run(key,'issue_comments','{"number":7}',1,120,1,null);
  await db.prepare('INSERT INTO survey_hydrated VALUES (?,?)').run('7','tauceti-survey-facts/v1:completed-scoreboards:queue-recovery:board-author');
  for(const [id,round,sha] of [['101',3,head],['102',2,'old-head']]) {
   await db.prepare('INSERT INTO survey_fragments VALUES (?,?,?,?)').run('issue_comments',id,'7',JSON.stringify({meta:{round,head_sha:sha}}));
   await db.prepare('INSERT INTO members VALUES (?,?)').run(key,id);
  }
  const counts=(await (await query(state,[7])).json()).prs[0].review_passes;
  assert.deepEqual(counts,{count:5,boards:2,basis:'scoreboard-round-counters',observed_at:120});
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM demand').get()).n,0);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
  await db.prepare('UPDATE collections SET complete=0 WHERE key=?').run(key);
  assert.equal((await (await query(state,[7])).json()).prs[0].review_passes,null);
  await db.prepare('UPDATE collections SET complete=1 WHERE key=?').run(key);
  await db.prepare('DELETE FROM survey_hydrated WHERE number=?').run('7');
  assert.equal((await (await query(state,[7])).json()).prs[0].review_passes,null);
 }finally{await db.close();}
});
test('cached review counters require a current-head board and valid counters',async()=>{
 const {db,state}=await fixture();try{
  const key='issue_comments:{"number":7}';
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify({number:7,state:'OPEN',headRefOid:'new-head'}),'',123,1);
  await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run(key,'issue_comments','{"number":7}',1,120,1,null);
  await db.prepare('INSERT INTO survey_hydrated VALUES (?,?)').run('7','tauceti-survey-facts/v1:completed-scoreboards:queue-recovery:board-author');
  await db.prepare('INSERT INTO survey_fragments VALUES (?,?,?,?)').run('issue_comments','101','7',JSON.stringify({meta:{round:3,head_sha:'old-head'}}));
  await db.prepare('INSERT INTO members VALUES (?,?)').run(key,'101');
  assert.equal((await (await query(state,[7])).json()).prs[0].review_passes,null);
  for(const round of [null,-1,1.5,'3',Number.MAX_SAFE_INTEGER+1]) {
   await db.prepare('UPDATE survey_fragments SET data=? WHERE id=?').run(JSON.stringify({meta:{round,head_sha:'new-head'}}),'101');
   assert.equal((await (await query(state,[7])).json()).prs[0].review_passes,null);
  }
 }finally{await db.close();}
});
test('unavailable stored resource fails without falling back to upstream repair',async()=>{
 const {db,state}=(await fixture());try{
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify({$r2:'missing'}),'',Date.now(),1);
  assert.equal((await query(state,[7])).status,500);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
 }finally{await db.close();}
});
test('LOC uses complete cached files at the exact PR head without scheduling work',async()=>{
 const {db,state}=(await fixture());try{
  const head='a'.repeat(40),base='b'.repeat(40),key='files:{"number":7}';
  const p={number:7,state:'OPEN',headRefOid:head,baseRefOid:base,changedFiles:2,additions:32,deletions:5};
  const put=async ()=>(await db.prepare('INSERT OR REPLACE INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify(p),'',Date.now(),1));
  await put();
  const file=(name,added,deleted,sha=head)=>({filename:name,status:'modified',additions:added,deletions:deleted,blob_url:`https://github.com/org/repo/blob/${sha}/${name}`});
  for(const f of [file('TauCeti/A.lean',30,4),file('README.md',2,1)]){
   const id='7:'+f.filename;
   await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('files',id,'7',JSON.stringify(f),'',Date.now(),1);
   await db.prepare('INSERT INTO members VALUES (?,?)').run(key,id);
  }
  await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run(key,'files','{"number":7}',0,Date.now(),1,null);
  assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc,null);
  await db.prepare('UPDATE collections SET complete=1 WHERE key=?').run(key);
  const measured=(await (await query(state,[7])).json()).prs[0];
  assert.deepEqual(measured.lean_loc,{added:30,deleted:4,head_sha:head});
  assert.equal(measured.base_sha,base);
  assert.deepEqual(measured.diff_totals,{files:2,added:32,deleted:5});
  p.headRefOid='c'.repeat(40);await put();
  assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc,null,'an old-head diff must not count');
  const newer={filename:'TauCeti/A.lean',status:'modified',additions:30,deletions:4,blob_url:`https://github.com/org/repo/blob/${p.headRefOid}/TauCeti/A.lean`};
  await db.prepare("UPDATE resources SET data=? WHERE kind='files' AND id='7:TauCeti/A.lean'").run(JSON.stringify(newer));
  newer.filename='README.md';newer.additions=2;newer.deletions=1;newer.blob_url=`https://github.com/org/repo/blob/${p.headRefOid}/README.md`;
  await db.prepare("UPDATE resources SET data=? WHERE kind='files' AND id='7:README.md'").run(JSON.stringify(newer));
  await db.prepare('UPDATE collections SET revision=revision+1 WHERE key=?').run(key);
  assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc.added,30,'a completed new collection invalidates a negative cache');
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM demand').get()).n,0);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
 }finally{await db.close();}
});
test('removed files use merge-base URLs and old negative LOC caches are recomputed',async()=>{
 const {db,state}=await fixture();try{
  const head='a'.repeat(40),base='b'.repeat(40),mergeBase='c'.repeat(40),key='files:{"number":7}';
  const p={number:7,state:'CLOSED',headRefOid:head,baseRefOid:base,changedFiles:3,additions:12,deletions:20};
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify(p),'',Date.now(),1);
  const files=[
   {filename:'A.lean',status:'modified',additions:10,deletions:3,raw_url:`https://github.com/org/repo/raw/${head}/A.lean`},
   {filename:'Removed.lean',status:'removed',additions:0,deletions:17,raw_url:`https://github.com/org/repo/raw/${mergeBase}/Removed.lean`},
   {filename:'README.md',status:'added',additions:2,deletions:0,raw_url:`https://github.com/org/repo/raw/${head}/README.md`}
  ];
  for(const f of files){
   const id='7:'+f.filename;
   await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('files',id,'7',JSON.stringify(f),'',Date.now(),1);
   await db.prepare('INSERT INTO members VALUES (?,?)').run(key,id);
  }
  await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run(key,'files','{"number":7}',1,Date.now(),1,null);
  await db.prepare('INSERT INTO activity_loc_cache VALUES (?,?,?)').run('7',JSON.stringify([head,base,3,12,20,1]),'null');
  assert.deepEqual((await (await query(state,[7])).json()).prs[0].lean_loc,{added:10,deleted:20,head_sha:head});
  // A wrong surviving-file head remains invalid even when totals match.
  files[0].raw_url=`https://github.com/org/repo/raw/${mergeBase}/A.lean`;
  await db.prepare("UPDATE resources SET data=? WHERE kind='files' AND id='7:A.lean'").run(JSON.stringify(files[0]));
  await db.prepare('UPDATE collections SET revision=revision+1 WHERE key=?').run(key);
  assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc,null);
  files[0].raw_url=`https://github.com/org/repo/raw/${head}/A.lean`;
  files[1].raw_url='https://github.com/org/repo/raw/main/Removed.lean';
  await db.prepare("UPDATE resources SET data=? WHERE kind='files' AND id='7:A.lean'").run(JSON.stringify(files[0]));
  await db.prepare("UPDATE resources SET data=? WHERE kind='files' AND id='7:Removed.lean'").run(JSON.stringify(files[1]));
  await db.prepare('UPDATE collections SET revision=revision+1 WHERE key=?').run(key);
  assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc,null,'removed file refs must still be immutable');
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM demand').get()).n,0);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
 }finally{await db.close();}
});
test('verified LOC facts remain readable without a complete file collection',async()=>{
 const {db,state}=await fixture();try{
  const head='a'.repeat(40),base='b'.repeat(40),p={state:'CLOSED',headRefOid:head,baseRefOid:base,changedFiles:2,additions:10,deletions:3};
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify(p),'',Date.now(),1);
  const loc={added:10,deleted:3,head_sha:head};
  await db.prepare('INSERT INTO activity_loc_cache VALUES (?,?,?)').run('7',JSON.stringify([2,head,base]),JSON.stringify(loc));
  assert.deepEqual((await (await query(state,[7])).json()).prs[0].lean_loc,loc);
  await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run('files:{"number":7}','files','{"number":7}',1,Date.now(),999,null);
  assert.deepEqual((await (await query(state,[7])).json()).prs[0].lean_loc,loc,'a file refresh cannot invalidate the exact Git comparison');
  p.baseRefOid='c'.repeat(40);
  await db.prepare("UPDATE resources SET data=? WHERE kind='pr' AND id='7'").run(JSON.stringify(p));
  assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc,null,'a different comparison cannot reuse the fact');
 }finally{await db.close();}
});
test('a racing negative file validation cannot replace a Git-proven LOC fact',async()=>{
 const {db,state}=await fixture();try{
  const head='a'.repeat(40),base='b'.repeat(40),loc={added:10,deleted:3,head_sha:head};
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify({state:'CLOSED',headRefOid:head,baseRefOid:base,changedFiles:1,additions:10,deletions:3}),'',Date.now(),1);
  await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run('files:{"number":7}','files','{"number":7}',1,Date.now(),1,null);
  let inserted=false;
  state.optionalRead=async function(operation,write){
   if(operation==='activity_loc_cache' && !inserted){inserted=true;await this.store.exec('INSERT INTO activity_loc_cache VALUES (?,?,?)','7',JSON.stringify([2,head,base]),JSON.stringify(loc));}
   await write();
  };
  await query(state,[7]);
  assert.ok(inserted);
  assert.deepEqual((await (await query(state,[7])).json()).prs[0].lean_loc,loc);
 }finally{await db.close();}
});
test('a stale comparison cannot overwrite a newer Git-proven fact',async()=>{
 for(const archived of [false,true]){
  const {db,state}=await fixture();try{
   const head='a'.repeat(40),newHead='c'.repeat(40),base='b'.repeat(40);
   const before={state:'CLOSED',headRefOid:head,baseRefOid:base,changedFiles:1,additions:10,deletions:3};
   const after={...before,headRefOid:newHead,additions:20,deletions:6},loc={added:20,deleted:6,head_sha:newHead};
   const encoded=p=>JSON.stringify(archived?{$r2:p.headRefOid}:p);
   if(archived)state.env.ARCHIVE={get:async key=>({json:async()=>key===head?before:after})};
   await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',encoded(before),'',Date.now(),1);
   await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run('files:{"number":7}','files','{"number":7}',1,Date.now(),1,null);
   let inserted=false;
   state.optionalRead=async function(operation,write){
    if(operation==='activity_loc_cache' && !inserted){
     inserted=true;
     await db.prepare("UPDATE resources SET data=? WHERE kind='pr' AND id='7'").run(encoded(after));
     await this.store.exec('INSERT INTO activity_loc_cache VALUES (?,?,?)','7',JSON.stringify([2,newHead,base]),JSON.stringify(loc));
    }
    await write();
   };
   await query(state,[7]);assert.ok(inserted);
   assert.deepEqual((await (await query(state,[7])).json()).prs[0].lean_loc,loc);
  }finally{await db.close();}
 }
});
test('removed-only and mixed-merge-base cached lists cannot prove the current head',async()=>{
 for(const mixed of [false,true]){
  const {db,state}=await fixture();try{
   const head='a'.repeat(40),base='b'.repeat(40),key='files:{"number":7}';
   const files=[{filename:'Deleted.lean',status:'removed',additions:0,deletions:10,raw_url:`https://github.com/org/repo/raw/${base}/Deleted.lean`}];
   if(mixed)files.push(
    {filename:'Other.lean',status:'removed',additions:0,deletions:10,raw_url:`https://github.com/org/repo/raw/${'c'.repeat(40)}/Other.lean`},
    {filename:'Added.lean',status:'added',additions:1,deletions:0,raw_url:`https://github.com/org/repo/raw/${head}/Added.lean`});
   const p={state:'CLOSED',headRefOid:head,baseRefOid:base,changedFiles:files.length,additions:mixed?1:0,deletions:mixed?20:10};
   await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify(p),'',Date.now(),1);
   for(const f of files){await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('files',f.filename,'7',JSON.stringify(f),'',Date.now(),1);await db.prepare('INSERT INTO members VALUES (?,?)').run(key,f.filename);}
   await db.prepare('INSERT INTO collections VALUES (?,?,?,?,?,?,?)').run(key,'files','{"number":7}',1,Date.now(),1,null);
   assert.equal((await (await query(state,[7])).json()).prs[0].lean_loc,null);
  }finally{await db.close();}
 }
});
test('background Bors receipt import is shared and rate limited; activity reads never fetch',async()=>{
 const {db,state}=(await fixture()),original=globalThis.fetch;
 try{
  const head='c'.repeat(40),base='a'.repeat(40),commit='b'.repeat(40);
  await state.setMeta('repository',{name:'TauCetiProject/TauCeti'});
  await state.setMeta('activity_landings_checked',Date.now()); // Earlier public-fetch failure must not delay the transport upgrade.
  const v={schema:'tauceti-bors.candidates/v1',repo:'TauCetiProject/TauCeti',base:'main',timestamp_unit:'unix_microseconds',candidates:[{
   snapshot:{contract:'tauceti-bors.candidate/v1',base:'main',base_sha:base,members:[{pr:7,head_sha:head}]},
   events:[{kind:'constructed',details:{commit,base_sha:base}},{kind:'promoted',source:'github.base_push_response',observed_at:1792380591874607,details:{base:'main',base_sha:base,commit}}]
  }]};
  let calls=0;
  globalThis.fetch=async(url,options)=>{if(new URL(url).hostname.endsWith('.neon.tech'))return original(url,options);assert.equal(new URL(url).hostname,'bors.taucetiproject.org');calls++;return Response.json(v);};
  await state.refreshActivityLandings();await state.refreshActivityLandings();assert.equal(calls,1);
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify({state:'CLOSED',headRefOid:head}),'',Date.now(),1);
  globalThis.fetch=(url,options)=>{if(new URL(url).hostname.endsWith('.neon.tech'))return original(url,options);throw Error('No network during activity reads');};
  let result=await (await query(state,[7])).json();
  assert.equal(result.prs[0].landed_at,'2026-10-19T03:29:51.874Z');
  assert.equal(result.prs[0].landing_source,'bors-main-push-receipt');
  await db.prepare("UPDATE resources SET data=? WHERE kind='pr' AND id='7'").run(JSON.stringify({state:'CLOSED',headRefOid:'d'.repeat(40)}));
  result=await (await query(state,[7])).json();assert.equal(result.prs[0].landed_at,null,'different PR heads cannot inherit a landing');
  await state.setMeta('activity_landings_checked',Date.now()-300001);
  await state.refreshActivityLandings();assert.ok((await state.meta('activity_landings_error')));
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM activity_landings').get()).n,1,'failures retain receipts');
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM demand').get()).n,0);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
 }finally{globalThis.fetch=original;await db.close();}
});

test('review coordination counts starts even when cached/deleted comments precede the create webhook',async()=>{
 const {db,state}=await fixture();try{
  const at=Date.now(),base={created_at:new Date(at).toISOString()};
  const marker=(id,extra)=>({...base,id,body:'<!--tauceti-review-in-progress '+JSON.stringify({schema:'tauceti-review-in-progress/v1',expires_at:Math.floor(at/1000)+1800,...extra})+'-->'});
  const dual=marker(100,{coordination_protocol:'git+comment/v1',git_claim:true});
  await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,?)').run('issue_comments','100','7',JSON.stringify(dual),'',at,1,1);
  await state.recordReviewStart(dual,at); // delivery receipts handle retries, not resource presence
  await state.recordReviewStart(marker(101,{}),at);
  await state.recordReviewStart(marker(102,{coordination_protocol:'future'}),at);
  const result=await (await query(state,[])).json(),counts=result.review_coordination.windows['24h'];
  assert.equal(counts.dual,1);assert.equal(counts.git_held,1);assert.equal(counts.legacy,1);assert.equal(counts.unknown,1);
  assert.equal(counts.upgraded_fraction,0.5);
  assert.equal(result.review_coordination.bucket_seconds,3600);
  assert.equal(result.as_of,result.review_coordination.as_of);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM jobs').get()).n,0);
 }finally{await db.close();}
});

test('public activity timestamps are sampled after stored PR reads',async()=>{
 const {db,state}=await fixture();try{
  const prime=state.primeActivity;
  state.primeActivity=async function(numbers){
   await new Promise(r=>setTimeout(r,25));
   await db.prepare('INSERT INTO resources VALUES (?,?,?,?,?,?,?,0)').run('pr','7','',JSON.stringify({number:7,state:'OPEN'}),'',Date.now(),1);
   return prime.call(this,numbers);
  };
  const result=await (await query(state,[7])).json();
  assert.equal(result.prs.length,1);
  assert.ok(result.as_of>=result.prs[0].observed_at);
 }finally{await db.close();}
});

test('public activity timestamps follow delayed coordination metadata',async()=>{
 const {db,state}=await fixture();try{
  await state.setMeta('review_coordination',{observed_since:0,buckets:{}});
  const meta=state.meta;
  state.meta=async function(key){
   if(key==='review_coordination'){
    await new Promise(r=>setTimeout(r,25));
    await db.prepare('UPDATE meta SET value=? WHERE key=?').run(JSON.stringify({observed_since:Date.now(),buckets:{}}),key);
   }
   return meta.call(this,key);
  };
  const result=await (await query(state,[])).json();
  assert.ok(result.as_of>=result.review_coordination.observed_since);
  assert.equal(result.as_of,result.review_coordination.as_of);
 }finally{await db.close();}
});
