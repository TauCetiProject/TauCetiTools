import {test} from 'node:test';
import assert from 'node:assert/strict';
import {runtime,repository,send} from './runtime.mjs';

// Each survey result carries about 3 MB of JSON; distinct roadmaps make
// distinct cache keys, as PR epochs and stage lists do in production.
const extension=`
 builds=0;
 async query(q){
  this.builds++;
  return {version:1,repository:q.repository,operation:q.operation,status:'ok',revision:await this.revision(),complete:true,coverage:'complete',data:[{build:this.builds,padding:'x'.repeat(3*1024*1024)}]};
 }
 async fetch(req){
  if(new URL(req.url).pathname==='/fixture/cache'){
   const sizes=cache=>[...cache.values()].map(entry=>entry.bytes);
   return Response.json({authenticated:sizes(this.completedQueries),public:sizes(this.publicCompletedQueries)});
  }
  return super.fetch(req);
 }
`;

test('the authenticated query cache stays within a byte budget and keeps the newest result',async()=>{
 const mf=await runtime(async()=>{throw Error('unexpected GitHub request');},{},{repositoryAlarms:false,repositoryExtension:extension});
 try{
  const ns=await mf.getDurableObjectNamespace('REPOSITORIES'),stub=ns.get(ns.idFromName(repository.id));
  await send(stub,'/configure',{repository:repository.name});
  const query=roadmap=>({repository:repository.name,operation:'survey',args:{roadmap,stages:'review'}});
  for(const roadmap of ['a','b','c','d','e'])assert.equal((await (await send(stub,'/query',query(roadmap))).json()).status,'ok');
  const cache=await (await send(stub,'/fixture/cache',{})).json();
  const total=cache.authenticated.reduce((n,bytes)=>n+bytes,0);
  assert.ok(cache.authenticated.every(bytes=>bytes>3*1024*1024),'every authenticated entry records its size');
  assert.ok(total<=8*1024*1024,'authenticated cache holds '+total+' bytes');
  assert.equal(cache.authenticated.length,2);
  const reused=await (await send(stub,'/query',query('e'))).json();
  assert.equal(reused.data[0].build,5,'the newest result is still served from the cache');
 }finally{await mf.dispose();}
});
