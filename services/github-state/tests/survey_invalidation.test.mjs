import {test} from 'node:test';
import assert from 'node:assert/strict';
import {fixture} from './pr_refresh_fixture.mjs';

// SQLite here; PostgreSQL when the contract suite's test credentials are set.
const n='50419',oldHead='5'.repeat(40),newHead='6'.repeat(40);
const board=(id,at,head)=>({id,updated_at:at,created_at:at,user:{login:'reviewer'},body:'<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 '+JSON.stringify({head_sha:head,mode:'commit',states:{placement:'blocking_request'}})+'-->'});
const review=async(f,id,at,head,number=n)=>{await f.state.put('issue_comments',id,board(Number(id),at,head),Date.now(),false,number);await f.state.membership('issue_comments:{"number":'+number+'}',id,true);};
const older=f=>review(f,'1','2026-12-01T11:00:00Z',oldHead),newer=f=>review(f,'2','2026-12-01T16:00:00Z',newHead);
const stored=async(f,number=n)=>JSON.parse((await f.store.exec('SELECT data FROM survey_state WHERE number=?',number)).one().data).meta?.head_sha;
const surveyChanges=async(f,number,after)=>Number((await f.store.exec("SELECT COUNT(*) c FROM changes WHERE kind='survey' AND id=? AND revision>?",number,after)).one().c);
const dirty=async(f,number=n)=>(await f.store.exec('SELECT number FROM survey_dirty WHERE number=?',number)).toArray().length;
// The PostgreSQL read scope persists projections in the background.
function background(f){
 const pending=[],ctx=f.state.ctx,original=ctx.waitUntil;ctx.waitUntil=work=>{pending.push(work);return original.call(ctx,work);};
 return async()=>{while(pending.length)await Promise.allSettled(pending.splice(0));};
}
async function survey(f,settle){
 const result=await f.state.query({repository:'org/repo',operation:'survey',args:{numbers:n}});await settle();
 assert.equal(result.status,'ok');assert.equal(result.data.length,1);return result.data[0].review.meta?.head_sha;
}
// An open, hydrated PR whose earlier review is not yet in its stored projection.
async function seed(f){
 await f.state.put('pr',n,{number:50419,state:'OPEN',isDraft:false,headRefOid:newHead,labels:[]});
 await f.state.membership('open_prs:{}',n,true);
 await f.store.exec('INSERT INTO collections VALUES(?,?,?,?,?,?,?)','open_prs:{}','open_prs','{}',1,Date.now(),await f.state.revision(),null);
 for(const operation of ['issue_comments','review_comments'])await f.store.exec('INSERT INTO collections VALUES(?,?,?,?,?,?,?)',operation+':{"number":50419}',operation,'{"number":50419}',1,Date.now(),await f.state.revision(),null);
 await f.state.hydrateSurvey(n);await older(f);
 assert.equal(await dirty(f),1);
}
// The state the lost invalidation left behind: the newer review is in the
// fragments, but the stored projection still names the older one and is clean.
async function strand(f){
 await seed(f);const stale=await f.state.projectedSurvey(n);await newer(f);
 await f.store.exec('UPDATE survey_state SET data=? WHERE number=?',stale,n);await f.store.exec('DELETE FROM survey_dirty WHERE number=?',n);
 assert.equal(JSON.parse(await f.state.projectedSurvey(n)).meta.head_sha,newHead);
 return stale;
}
// Through the repository's HTTP route and its response cache, authenticated or public.
async function http(f,readOnly=false){
 const response=await f.state.fetch(new Request('https://internal/query',{method:'POST',headers:readOnly?{'x-query-readonly':'1'}:{},body:JSON.stringify({repository:'org/repo',operation:'survey',args:{numbers:n}})}));
 const result=await response.json();assert.equal(result.status,'ok');assert.equal(result.data.length,1);
 const review=result.data[0].review;assert.ok(review.issue_complete && review.review_complete);return review.meta?.head_sha;
}
// Past the ten-second aggregate grace, so only an unchanged revision allows reuse.
const age=f=>{for(const cache of [f.state.completedQueries,f.state.publicCompletedQueries])for(const entry of cache.values())entry.built=Date.now()-60000;};
async function prEvent(f,action,state,at,received){
 const id=crypto.randomUUID(),body={action,pull_request:{number:50419,title:'title',state,updated_at:at,head:{sha:newHead},base:{sha:'d'.repeat(40)},labels:[]}};
 f.objects.set(id,JSON.stringify(body));await f.state.ingest({repository:'org/repo',key:id,delivery:id,event:'pull_request',received});
}

// Adapted from the reproduction in TauCetiTools issue 431: a survey read
// derives the dirty projection, a newer review lands, and only then does the
// read's optional cache write run. It used to store the earlier value and
// erase the newer dirty mark, so later surveys served the obsolete scoreboard.
test('a delayed survey cache write must not erase a newer comment invalidation',async()=>{
 const f=await fixture();try{
  await seed(f);const settle=background(f),derive=f.state.projectedSurvey;let landed=false;
  f.state.projectedSurvey=async function(number){
   const value=await derive.call(this,number);
   if(!landed && !this.store.transactional){landed=true;await newer(f);}
   return value;
  };
  assert.equal(await survey(f,settle),oldHead,'the read itself began before the newer review');
  assert.ok(landed);
  assert.equal(await stored(f),newHead,'late cache write restored an obsolete scoreboard');
  assert.equal(await dirty(f),0);
  assert.equal(await survey(f,settle),newHead);
 }finally{await f.close();}
});

test('an invalidation racing the projection write is never erased',async()=>{
 for(const writeFirst of [true,false]){
  const f=await fixture();try{
   await seed(f);const settle=background(f);
   await Promise.all(writeFirst?[f.state.rebuildSurvey(n),newer(f)]:[newer(f),f.state.rebuildSurvey(n)]);
   // Either the write saw the newer review, or that review marked it dirty again.
   assert.ok(await dirty(f) || await stored(f)===newHead,'write started first: '+writeFirst);
   assert.equal(await survey(f,settle),newHead);
   await f.state.maintenance();
   assert.equal(await stored(f),newHead);assert.equal(await dirty(f),0);
  }finally{await f.close();}
 }
});

test('maintenance rechecks stored open-PR projections once, so already-stale ones recover',async()=>{
 const f=await fixture();try{
  await seed(f);const settle=background(f),stale=await f.state.projectedSurvey(n);await newer(f);
  // A closed PR's projection is never served and is left alone.
  const closed='50420';
  await f.state.put('pr',closed,{number:50420,state:'CLOSED',headRefOid:newHead,labels:[]});await review(f,'3','2026-12-01T16:00:00Z',newHead,closed);await f.state.rebuildSurvey(closed);
  // The state the lost invalidation left behind: an obsolete projection marked clean.
  for(const number of [n,closed]){await f.store.exec('UPDATE survey_state SET data=? WHERE number=?',stale,number);await f.store.exec('DELETE FROM survey_dirty WHERE number=?',number);}
  assert.equal(await survey(f,settle),oldHead);
  const before=await f.state.revision();
  await f.state.maintenance();
  assert.equal(await f.state.meta('survey_recheck_version'),1);
  assert.equal(await surveyChanges(f,n,before),1,'the survey ETag must change with the served projection');
  assert.equal(await surveyChanges(f,closed,before),0);
  assert.equal(await stored(f),newHead);assert.equal(await dirty(f),0);
  assert.equal(await survey(f,settle),newHead);
  assert.equal(await stored(f,closed),oldHead);assert.equal(await dirty(f,closed),0);
  // The recheck runs once; later passes only rebuild PRs that are marked dirty.
  await f.store.exec('UPDATE survey_state SET data=? WHERE number=?',stale,n);
  await f.state.maintenance();
  assert.equal(await dirty(f),0);assert.equal(await stored(f),oldHead);
 }finally{await f.close();}
});

test('a PR closed during the one-time recheck has its stored projection rechecked when it reopens',async()=>{
 const f=await fixture();try{
  await seed(f);const settle=background(f),stale=await f.state.projectedSurvey(n);await newer(f);
  await f.store.exec('UPDATE survey_state SET data=? WHERE number=?',stale,n);await f.store.exec('DELETE FROM survey_dirty WHERE number=?',n);
  const status=async state=>{await f.state.put('pr',n,{number:50419,state,isDraft:false,headRefOid:newHead,labels:[]});await f.state.membership('open_prs:{}',n,state==='OPEN');};
  await status('CLOSED');
  await f.state.maintenance();
  assert.equal(await f.state.meta('survey_recheck_version'),1);
  assert.equal(await dirty(f),0,'the recheck skipped the closed PR');
  await status('OPEN');
  assert.equal(await dirty(f),1,'reopening must recheck the stored projection');
  assert.equal(await survey(f,settle),newHead);
  await f.state.maintenance();
  assert.equal(await stored(f),newHead);assert.equal(await dirty(f),0);
 }finally{await f.close();}
});

test('replacing a clean stored projection advances the revision; an identical rebuild does not',async()=>{
 const f=await fixture();try{
  await seed(f);await f.state.rebuildSurvey(n);const stale=await f.state.projectedSurvey(n);await newer(f);await f.state.rebuildSurvey(n);
  await f.store.exec('UPDATE survey_state SET data=? WHERE number=?',stale,n);
  let before=await f.state.revision();await f.state.rebuildSurvey(n);
  assert.equal(await stored(f),newHead);assert.equal(await surveyChanges(f,n,before),1);
  before=await f.state.revision();await f.state.rebuildSurvey(n);
  assert.equal(await surveyChanges(f,n,before),0);
 }finally{await f.close();}
});

test('a deferred survey cache write skips a projection another writer already rebuilt',async()=>{
 const f=await fixture();try{
  await seed(f);await f.state.rebuildSurvey(n);
  let derived=0;const derive=f.state.projectedSurvey;f.state.projectedSurvey=async function(number){derived++;return derive.call(this,number);};
  await f.state.rebuildSurvey(n,true);
  assert.equal(derived,0);assert.equal(await stored(f),oldHead);
 }finally{await f.close();}
});

// Review of PR 444, finding 1, through the real webhook path with published
// history handling: the one-time recheck marks only open PRs.
test('a reopened webhook rechecks the stale projection of a PR closed during the recheck',async()=>{
 const f=await fixture();try{
  f.state.env={...f.state.env,PUBLIC_READ_REPOSITORIES:'["org/repo"]'};
  await strand(f);const settle=background(f),received=Date.now();
  await prEvent(f,'closed','closed','2026-12-01T17:00:00Z',received+1);
  assert.equal((await f.store.exec("SELECT id FROM members WHERE collection='open_prs:{}' AND id=?",n)).toArray().length,0);
  await f.state.maintenance();assert.equal(await f.state.meta('survey_recheck_version'),1);assert.equal(await dirty(f),0);
  await prEvent(f,'reopened','open','2026-12-01T18:00:00Z',received+2);await settle();
  assert.equal((await f.store.exec("SELECT id FROM members WHERE collection='open_prs:{}' AND id=?",n)).toArray().length,1);
  assert.equal(await survey(f,settle),newHead);
  await f.state.maintenance();assert.equal(await stored(f),newHead);assert.equal(await dirty(f),0);
 }finally{await f.close();}
});

// Review of PR 444, finding 2: recovery changes what surveys serve, so it
// advances the revision (the survey ETag) and retires cached responses with
// the PR-query epoch once it commits.
test('maintenance recovery retires cached authenticated and public survey responses',async()=>{
 const f=await fixture();try{
  await strand(f);const revision=await f.state.revision();
  for(const readOnly of [false,true])assert.equal(await http(f,readOnly),oldHead);
  age(f);for(const readOnly of [false,true])assert.equal(await http(f,readOnly),oldHead,'an unchanged revision reuses the response');
  // The Worker answers 304 when the response ETag matches the client's.
  const etag=async()=>(await f.state.fetch(new Request('https://internal/query',{method:'POST',body:JSON.stringify({repository:'org/repo',operation:'survey',args:{numbers:n}})}))).headers.get('etag');
  const served=await etag();assert.ok(served);
  await f.state.maintenance();assert.equal(await stored(f),newHead);
  assert.ok(await f.state.revision()>revision);
  assert.notEqual(await etag(),served,'a conditional request must not keep the obsolete survey');
  for(const readOnly of [false,true])assert.equal(await http(f,readOnly),newHead);
 }finally{await f.close();}
});

// The PR record, metadata and comment histories are all current already.
async function unchanged(f){
 const record=JSON.parse((await f.store.exec("SELECT data FROM resources WHERE kind='pr' AND id=?",n)).one().data);delete record.__tauceti_received_at;
 f.state.env={...f.state.env,INSTALLATIONS:{idFromName:id=>id,get:()=>({fetch:async()=>Response.json({data:record,api:'core'})})}};
 return async()=>{
  const revision=await f.state.revision(),before=(await f.store.exec("SELECT data FROM resources WHERE kind='pr' AND id=?",n)).one().data;
  const refreshed=await f.state.refreshPR({repository:'org/repo',number:50419,expected_head:newHead});
  assert.equal(refreshed.outcome,'refreshed');assert.equal(await stored(f),newHead);assert.ok(await f.state.revision()>revision);
  assert.equal((await f.store.exec("SELECT data FROM resources WHERE kind='pr' AND id=?",n)).one().data,before,'the PR record itself is unchanged');
 };
}

test('a refresh that leaves the PR record unchanged retires the cached survey response',async()=>{
 // A fresh entry is reusable within the ten-second aggregate grace even after
 // the revision moves; an aged one only while the revision is unchanged.
 for(const aged of [false,true]){
  const f=await fixture();try{
   await strand(f);const refresh=await unchanged(f);
   const etag=async()=>(await f.state.fetch(new Request('https://internal/query',{method:'POST',body:JSON.stringify({repository:'org/repo',operation:'survey',args:{numbers:n}})}))).headers.get('etag');
   assert.equal(await http(f),oldHead);if(aged){age(f);assert.equal(await http(f),oldHead);}const served=await etag();
   await refresh();
   assert.equal(await http(f),newHead,'aged: '+aged);
   assert.notEqual(await etag(),served,'a conditional request must not keep the obsolete survey');
  }finally{await f.close();}
 }
});

test('a survey read in flight across the recovery cannot repopulate a reusable response',async()=>{
 const f=await fixture();try{
  await strand(f);const refresh=await unchanged(f);
  // The older read derives its rows from the stale projection before the
  // refresh commits and stores its response after.
  let release,derived;const held=new Promise(r=>release=r),started=new Promise(r=>derived=r),rows=f.state.surveyRows;
  f.state.surveyRows=async function(q){const result=await rows.call(this,q);delete f.state.surveyRows;derived();await held;return result;};
  const older=http(f);await started;
  await refresh();
  const current=http(f);release();
  assert.equal(await older,oldHead);assert.equal(await current,newHead);
  age(f);assert.equal(await http(f),newHead);
 }finally{await f.close();}
});
