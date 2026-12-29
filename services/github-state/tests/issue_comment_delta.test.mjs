import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {build} from 'esbuild';
import {drainRepairs} from './repair_background.mjs';

const plugins=[{
 name:'durable-object-context',setup(builder){
  builder.onResolve({filter:/^cloudflare:workers$/},()=>({path:'context',namespace:'fixture'}));
  builder.onLoad({filter:/.*/,namespace:'fixture'},()=>({contents:'export class DurableObject {constructor(ctx,env){this.ctx=ctx;this.env=env}}',loader:'js'}));
 }
}];
const repositoryBundle=await build({entryPoints:['src/repository.ts'],bundle:true,platform:'node',format:'esm',write:false,plugins});
const catalogBundle=await build({entryPoints:['src/catalog.ts'],bundle:true,platform:'node',format:'esm',write:false});
const {RepositoryState}=await import('data:text/javascript;base64,'+Buffer.from(repositoryBundle.outputFiles[0].text).toString('base64'));
const {recipes}=await import('data:text/javascript;base64,'+Buffer.from(catalogBundle.outputFiles[0].text).toString('base64'));

async function fixture(){
 const db=new DatabaseSync(':memory:');let alarm=null;
 const objects=new Map();
 const env={ALLOWED_REPOSITORIES:JSON.stringify([{id:'100',name:'org/repo',installation:'200'}]),ARCHIVE:{
  async head(key){return objects.has(key)?{key}:null;},async put(key,text){objects.set(key,text);},async get(key){const text=objects.get(key);return text===undefined?null:{text:async()=>text,json:async()=>JSON.parse(text)};}
 }};
 const ctx={blockConcurrencyWhile:fn=>fn(),storage:{sql:{exec(sql,...bindings){
  let rows=[];
  if(!bindings.length && sql.includes(';')) db.exec(sql);
  else {const statement=db.prepare(sql);if(statement.columns().length)rows=statement.all(...bindings);else statement.run(...bindings);}
  return {toArray:()=>rows,one:()=>{assert.equal(rows.length,1);return rows[0];}};
 }},async transaction(fn){db.exec('SAVEPOINT async_tx');try{const result=await fn();db.exec('RELEASE async_tx');return result;}catch(error){db.exec('ROLLBACK TO async_tx');db.exec('RELEASE async_tx');throw error;}},transactionSync(fn){db.exec('SAVEPOINT tx');try{const value=fn();db.exec('RELEASE tx');return value;}catch(error){db.exec('ROLLBACK TO tx');db.exec('RELEASE tx');throw error;}},getAlarm:async()=>alarm,setAlarm:async value=>{alarm=value;}}};
 const state=new RepositoryState(ctx,env);
 await state.setMeta('repository',{id:'100',name:'org/repo',installation:'200'});
 return {state,db,env,objects};
}

const comment=(body,updated,id='8095780847')=>({
 id,body,created_at:'2026-12-26T14:49:48Z',updated_at:updated,user:{login:'sqrt-of-2'},
 issue_url:'https://api.github.com/repos/org/repo/issues/7'
});

test('issue comment delta lists recently updated comments rather than PR headers',()=>{
 const recipe=recipes('org/repo',{repository:'org/repo',operation:'issue_comment_delta'},undefined,1)[0];
 assert.equal(recipe.api,'core');
 assert.match(recipe.path,/\/issues\/comments\?per_page=100&page=1&sort=updated&direction=desc$/);
 assert.equal(recipe.collection,true);
});

test('a missed scoreboard edit is applied from the comment delta without a webhook',async()=>{
 const {state,db}=await fixture();
 try{
  const key='issue_comments:{"number":7}';
  await db.prepare('INSERT INTO collections VALUES(?,?,?,?,?,?,?)').run(key,'issue_comments','{"number":7}',1,Date.parse('2026-12-27T15:07:03Z'),1,null);
  await state.put('pr','7',{number:7,state:'OPEN',headRefOid:'a'.repeat(40),updatedAt:'2026-12-27T16:50:54Z'});
  await state.put('issue_comments','8095780847',comment('stale board','2026-12-27T04:01:21Z'),Date.parse('2026-12-27T15:07:03Z'),false,'7');
  await state.membership(key,'8095780847',true);
  const before=await state.query({repository:'org/repo',operation:'issue_comments',args:{number:7}});
  assert.equal(before.data[0].body,'stale board');
  assert.equal(before.verified_at,Date.parse('2026-12-27T15:07:03Z'));
  await state.enqueue({repository:'org/repo',operation:'issue_comment_delta'},0);
  const job=await state.claim((await state.nextJob()));
  assert.equal(JSON.parse(job.query).operation,'issue_comment_delta');
  await state.refresh(job,{api:'core',data:[comment('edited scoreboard','2026-12-28T11:20:19Z')]});
  const after=await state.query({repository:'org/repo',operation:'issue_comments',args:{number:7}});
  assert.equal(after.status,'ok');
  assert.equal(after.data[0].body,'edited scoreboard');
  assert.equal(after.data[0].updated_at,'2026-12-28T11:20:19Z');
  assert.equal((await db.prepare('SELECT verified FROM collections WHERE key=?').get(key)).verified,Date.parse('2026-12-27T15:07:03Z'),'delta publication is not a full history verification');
  assert.equal(await state.interval({operation:'issue_comment_delta'}),60000);
  assert.ok(await state.meta('issue_comment_delta_watermark'));
 }finally{db.close();}
});

test('comment delta pagination stops at the stored updated_at watermark',async()=>{
 const {state,db}=await fixture();
 try{
  await state.setMeta('issue_comment_delta_watermark',Date.parse('2026-12-28T11:20:19Z'));
  await state.enqueue({repository:'org/repo',operation:'issue_comment_delta'},0);
  const job=await state.claim(await state.nextJob());
  await state.refresh(job,{api:'core',cursor:'https://api.github.com/repositories/1/issues/comments?page=2',data:[
   comment('recent','2026-12-28T11:21:00Z','1'),
   comment('old','2026-12-28T11:00:00Z','2')
  ]});
  assert.equal(await state.complete({operation:'issue_comment_delta'}),true);
  assert.equal((await db.prepare('SELECT cursor FROM jobs WHERE key=?').get(job.key)).cursor,null);
 }finally{db.close();}
});

test('an older comment delta cannot overwrite a newer webhook edit',async()=>{
 const {state,db}=await fixture();
 try{
  await state.put('issue_comments','8095780847',comment('webhook edit','2026-12-28T11:20:19Z'),Date.now(),false,'7',true);
  await state.enqueue({repository:'org/repo',operation:'issue_comment_delta'},0);
  const job=await state.claim(await state.nextJob());
  await state.refresh(job,{api:'core',data:[comment('stale list','2026-12-27T04:01:21Z')]});
  const stored=JSON.parse((await db.prepare("SELECT data FROM resources WHERE kind='issue_comments' AND id='8095780847'").get()).data);
  assert.equal(stored.body,'webhook edit');
 }finally{db.close();}
});

test('a missed create is published into a complete history and served by query',async()=>{
 const {state,db,env}=await fixture();
 try{
  const key='issue_comments:{"number":7}',row=comment('recovered scoreboard','2026-12-28T11:20:19Z');
  await db.prepare('INSERT INTO collections VALUES(?,?,?,?,?,?,?)').run(key,'issue_comments','{"number":7}',1,Date.now()-60000,1,null);
  await state.put('pr','7',{number:7,state:'OPEN',headRefOid:'a'.repeat(40)});
  const query=async()=> (await state.fetch(new Request('https://internal/query',{method:'POST',body:JSON.stringify({repository:'org/repo',operation:'issue_comments',args:{number:7}})}))).json();
  const before=await query();
  assert.equal(before.status,'ok');assert.equal(before.complete,true);assert.deepEqual(before.data,[]);
  let reads=0;
  env.INSTALLATIONS={idFromName:id=>id,get:()=>({fetch:async(url,init)=>{
   reads++;
   assert.equal(url,'https://internal/read');
   const input=JSON.parse(init.body);
   assert.equal(input.query.operation,'issue_comment_delta');
   return Response.json({api:'core',data:[row]});
  }})};
  state.maintenance=async()=>{};state.startStorageMaintenance=()=>{};
  const tick=await state.fetch(new Request('https://internal/tick',{method:'POST',body:JSON.stringify({repository:'org/repo'})}));
  assert.equal(tick.status,200);
  await state.runAlarm();await drainRepairs(state);
  assert.equal(reads,1);
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM members WHERE collection=? AND id=?').get(key,row.id)).n,1);
  const after=await query();
  assert.equal(after.status,'ok');assert.equal(after.complete,true);
  assert.deepEqual(after.data.map(c=>[c.id,c.body]),[[row.id,'recovered scoreboard']]);
  const again=await query();
  assert.deepEqual(again.data.map(c=>c.id),[row.id],'a later query still serves the recovered comment');
 }finally{db.close();}
});

test('an older comment delta cannot restore a comment dropped by a newer full-history refresh',async()=>{
 const {state,db}=await fixture();
 try{
  const key='issue_comments:{"number":7}',row=comment('live scoreboard','2026-12-28T11:20:19Z');
  await db.prepare('INSERT INTO collections VALUES(?,?,?,?,?,?,?)').run(key,'issue_comments','{"number":7}',1,Date.now(),1,null);
  await state.put('pr','7',{number:7,state:'OPEN',headRefOid:'a'.repeat(40)});
  await state.put('issue_comments',row.id,row,Date.now()-1000,false,'7');
  await state.membership(key,row.id,true);
  await state.enqueue({repository:'org/repo',operation:'issue_comment_delta'},0);
  await state.enqueue({repository:'org/repo',operation:'issue_comments',args:{number:7}},0);
  const deltaJob=await state.claim((await db.prepare("SELECT * FROM jobs WHERE key='issue_comment_delta:{}'").get()));
  let enter,release;const ready=new Promise(r=>enter=r),gate=new Promise(r=>release=r);
  state.env={...state.env,INSTALLATIONS:{idFromName:id=>id,get:()=>({fetch:async()=>{enter();await gate;return Response.json({api:'core',data:[row]});}})}};
  const delta=state.refresh(deltaJob);await ready;
  const history=await state.claim((await db.prepare('SELECT * FROM jobs WHERE key=?').get(key)));
  await state.refresh(history,{api:'core',data:[]});
  assert.deepEqual(await state.rows({repository:'org/repo',operation:'issue_comments',args:{number:7}}),[]);
  release();await delta;
  assert.deepEqual(await state.rows({repository:'org/repo',operation:'issue_comments',args:{number:7}}),[],'a completed deletion must survive the older overlapping delta');
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM members WHERE collection=? AND id=?').get(key,row.id)).n,0);
 }finally{db.close();}
});

test('a same-millisecond older comment delta cannot restore a comment dropped by a full-history refresh',async()=>{
 const {state,db}=await fixture();
 try{
  const key='issue_comments:{"number":7}',row=comment('live scoreboard','2026-12-28T11:20:19Z');
  await db.prepare('INSERT INTO collections VALUES(?,?,?,?,?,?,?)').run(key,'issue_comments','{"number":7}',1,Date.now(),1,null);
  await state.put('pr','7',{number:7,state:'OPEN',headRefOid:'a'.repeat(40)});
  await state.put('issue_comments',row.id,row,Date.now()-1000,false,'7');
  await state.membership(key,row.id,true);
  await state.enqueue({repository:'org/repo',operation:'issue_comment_delta'},0);
  await state.enqueue({repository:'org/repo',operation:'issue_comments',args:{number:7}},0);
  const deltaJob=await state.claim((await db.prepare("SELECT * FROM jobs WHERE key='issue_comment_delta:{}'").get()));
  const history=await state.claim((await db.prepare('SELECT * FROM jobs WHERE key=?').get(key)));
  const started=Date.now();
  await db.prepare("UPDATE resources SET observed=? WHERE kind='issue_comments' AND id=?").run(started-1,row.id);
  await state.refresh({...history,started},{api:'core',data:[]});
  assert.deepEqual(await state.rows({repository:'org/repo',operation:'issue_comments',args:{number:7}}),[]);
  await state.refresh({...deltaJob,started},{api:'core',data:[row]});
  assert.deepEqual(await state.rows({repository:'org/repo',operation:'issue_comments',args:{number:7}}),[],'a same-millisecond older listing must not restore the removed comment');
  assert.equal((await db.prepare('SELECT COUNT(*) n FROM members WHERE collection=? AND id=?').get(key,row.id)).n,0);
 }finally{db.close();}
});

test('cron recreates a missing comment delta job on an already configured repository',async()=>{
 const {state,db}=await fixture();
 try{
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM jobs WHERE key='issue_comment_delta:{}'").get()).n,0);
  await state.ensureCommentDelta();
  const job=await db.prepare("SELECT query,priority,lane FROM jobs WHERE key='issue_comment_delta:{}'").get();
  assert.equal(JSON.parse(job.query).operation,'issue_comment_delta');
  assert.equal(job.priority,0);
  assert.equal(job.lane,'active');
  await state.ensureCommentDelta();
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM jobs WHERE key='issue_comment_delta:{}'").get()).n,1);
 }finally{db.close();}
});
