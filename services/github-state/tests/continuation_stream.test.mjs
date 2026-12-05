import {test} from 'node:test';
import assert from 'node:assert/strict';
import {runtime,repository,send} from './runtime.mjs';

const extension=`
 parsed=0;
 async continuation(q,key){this.parsed++;return super.continuation(q,key);}
 async fetch(req){
  const path=new URL(req.url).pathname;
  if(path==='/fixture/seed'){
   await this.setMeta('repository',${JSON.stringify(repository)});
   const now=Date.now(),key='issue_comments:{"number":7}';
   await this.store.exec('INSERT INTO collections VALUES(?,?,?,?,?,?,?)',key,'issue_comments',JSON.stringify({number:7}),1,now,0,null);
   for(let offset=1;offset<=601;offset+=12){
    const ids=Array.from({length:Math.min(12,602-offset)},(_,i)=>String(offset+i));
    await this.store.exec('INSERT INTO resources VALUES '+ids.map(()=>'(?,?,?,?,?,?,?,?)').join(','),...ids.flatMap(id=>['issue_comments',id,'7',JSON.stringify({id:Number(id),body:'mirrored'+'x'.repeat(8192)}),'',now,0,0]));
    await this.store.exec('INSERT INTO members VALUES '+ids.map(()=>'(?,?)').join(','),...ids.flatMap(id=>[key,id]));
   }
   return Response.json({ok:true});
  }
  if(path==='/fixture/parsed')return Response.json({parsed:this.parsed});
  return super.fetch(req);
 }
`;

test('continuation pages stream their stored bytes; validation still refuses mismatches and expiry',async()=>{
 const mf=await runtime(async()=>{throw Error('unexpected upstream request');},{PUBLIC_READ_REPOSITORIES:'["org/repo"]'},{repositoryAlarms:false,repositoryExtension:extension});
 try {
  const ns=await mf.getDurableObjectNamespace('REPOSITORIES'),stub=ns.get(ns.idFromName(repository.id)),archive=await mf.getR2Bucket('ARCHIVE');
  await (await send(stub,'/fixture/seed',{})).json();
  const read=(number,cursor)=>mf.dispatchFetch('https://test/v1/query?repository=org/repo&operation=issue_comments&args='+encodeURIComponent(JSON.stringify({number}))+(cursor?'&cursor='+encodeURIComponent(cursor):''));
  const first=await (await read(7)).json();
  assert.equal(first.status,'ok');assert.ok(first.cursor);
  const objects=(await archive.list({prefix:'cursors/',include:['customMetadata']})).objects;
  assert.ok(objects.length>1);
  for(const o of objects){
   assert.equal(o.customMetadata.format,'page-v2');assert.equal(o.customMetadata.kind,'cursor');
   assert.equal(o.customMetadata.repository,repository.id);assert.equal(o.customMetadata.revision,String(first.revision));
   assert.ok(Number(o.customMetadata.expires)>Number(o.customMetadata.page_expires),'retention keeps a page past its read expiry');
  }
  const rows=[...first.data];let next=first.cursor;
  while(next){
   const [id,offset]=next.split(':');
   const response=await read(7,next),text=await response.text(),stored=await (await archive.get(`cursors/${repository.id}/${id}/${offset}.json`)).text();
   assert.equal(response.status,200);assert.equal(text,stored,'the response body is the stored object');
   assert.equal(response.headers.get('etag'),'"'+first.revision+'"');assert.match(response.headers.get('content-type'),/application\/json/);
   const page=JSON.parse(text);assert.equal(page.revision,first.revision);rows.push(...page.data);next=page.cursor;
  }
  assert.deepEqual(rows.map(r=>r.id),Array.from({length:601},(_,i)=>i+1));
  assert.equal((await (await send(stub,'/fixture/parsed',{})).json()).parsed,0,'valid pages are never parsed');
  assert.equal((await (await read(8,first.cursor)).json()).reason,'cursor_query_mismatch');
  const [id,offset]=first.cursor.split(':'),key=`cursors/${repository.id}/${id}/${offset}.json`,object=await archive.get(key),body=await object.text();
  await archive.put(key,body,{customMetadata:{...object.customMetadata,page_expires:String(Date.now()-1)}});
  assert.equal((await (await read(7,first.cursor)).json()).reason,'cursor_expired');
  // Pages written before this format still continue until they expire.
  const legacy=crypto.randomUUID(),page=JSON.parse(body),expires=Date.now()+600000;
  await archive.put(`cursors/${repository.id}/${legacy}/${offset}.json`,JSON.stringify({repository:repository.id,key:'issue_comments:{"number":7}',allow_observed:false,expires,result:page}),{customMetadata:{kind:'cursor',expires:String(expires+60000)}});
  const old=await read(7,legacy+':'+offset);
  assert.equal(old.headers.get('etag'),'"'+first.revision+'"');assert.deepEqual(await old.json(),page);
 } finally {await mf.dispose();}
});
