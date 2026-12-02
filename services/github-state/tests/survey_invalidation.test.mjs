import {test} from 'node:test';
import assert from 'node:assert/strict';
import {fixture} from './pr_refresh_fixture.mjs';

// SQLite here; PostgreSQL when the contract suite's test credentials are set.
const n='50419',oldHead='5'.repeat(40),newHead='6'.repeat(40);
const board=(id,at,head)=>({id,updated_at:at,created_at:at,user:{login:'reviewer'},body:'<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 '+JSON.stringify({head_sha:head,mode:'commit',states:{placement:'blocking_request'}})+'-->'});
const review=async(f,id,at,head,number=n)=>{await f.state.put('issue_comments',id,board(Number(id),at,head),Date.now(),false,number);await f.state.membership('issue_comments:{"number":'+number+'}',id,true);};
const older=f=>review(f,'1','2026-12-01T11:00:00Z',oldHead),newer=f=>review(f,'2','2026-12-01T16:00:00Z',newHead);
const stored=async(f,number=n)=>JSON.parse((await f.store.exec('SELECT data FROM survey_state WHERE number=?',number)).one().data).meta?.head_sha;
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
 await f.state.hydrateSurvey(n);await older(f);
 assert.equal(await dirty(f),1);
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
  await f.state.maintenance();
  assert.equal(await f.state.meta('survey_recheck_version'),1);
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

test('a deferred survey cache write skips a projection another writer already rebuilt',async()=>{
 const f=await fixture();try{
  await seed(f);await f.state.rebuildSurvey(n);
  let derived=0;const derive=f.state.projectedSurvey;f.state.projectedSurvey=async function(number){derived++;return derive.call(this,number);};
  await f.state.rebuildSurvey(n,true);
  assert.equal(derived,0);assert.equal(await stored(f),oldHead);
 }finally{await f.close();}
});
