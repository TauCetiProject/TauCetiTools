// Memory held by concurrent continuation reads of large stored pages, as at
// the github-state resets of 3 Dec (15 to 20 open_prs pages of about 1.5 MB in
// flight at once). Run by continuation_memory.test.mjs in a fresh process with
// --expose-gc; prints the retained bytes for streamed and legacy pages.
import {mkdtempSync,writeFileSync,createReadStream,rmSync} from 'node:fs';
import {Readable} from 'node:stream';
import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createHash} from 'node:crypto';
import {fixture} from './migration_fixture.mjs';
const dir=mkdtempSync(join(tmpdir(),'github-state-continuation-')),objects=new Map();
// Disk-backed R2: stored pages are not counted as process memory.
const archive={
 async put(key,text,options={}){const path=join(dir,createHash('sha256').update(key).digest('hex'));writeFileSync(path,text,{mode:0o600});const value={key,path,size:Buffer.byteLength(text),customMetadata:options.customMetadata || {}};objects.set(key,value);return value;},
 async get(key){const value=objects.get(key);if(!value)return null;const {readFileSync}=await import('node:fs');
  return {...value,get body(){return Readable.toWeb(createReadStream(value.path));},text:async()=>readFileSync(value.path,'utf8'),json:async()=>JSON.parse(readFileSync(value.path,'utf8'))};},
 async head(key){return objects.get(key) || null;},async delete(){},async list({prefix=''}={}){return {objects:[...objects.values()].filter(o=>o.key.startsWith(prefix)),truncated:false};},
};
const READS=20,repo='100',key='open_prs:{}',expires=Date.now()+600000;
let f;
try{
 f=await fixture(undefined,archive);
 const revision=Number(await f.state.revision());
 // About 1.5 MB of JSON per page, 244 rows like the production first page.
 const page={version:1,repository:'org/repo',operation:'open_prs',status:'ok',revision,complete:true,coverage:'complete',
  data:Array.from({length:244},(_,i)=>({number:i+1,state:'OPEN',headRefOid:'a'.repeat(40),title:'t'.repeat(80),labels:Array.from({length:8},(_,j)=>({name:'label-'+j})),body:'b'.repeat(5600)}))};
 const text=JSON.stringify(page),keyHash=createHash('sha256').update(key).digest('hex');
 const ids={streamed:[],legacy:[]};
 for(let i=0;i<READS;i++){
  const a=crypto.randomUUID(),b=crypto.randomUUID();ids.streamed.push(a);ids.legacy.push(b);
  await archive.put(`cursors/${repo}/${a}/244.json`,text,{customMetadata:{kind:'cursor',expires:String(expires+60000),format:'page-v2',repository:repo,key_sha256:keyHash,allow_observed:'false',page_expires:String(expires),revision:String(revision),coverage:'complete'}});
  await archive.put(`cursors/${repo}/${b}/244.json`,JSON.stringify({repository:repo,key,allow_observed:false,expires,result:page}),{customMetadata:{kind:'cursor',expires:String(expires+60000)}});
 }
 const used=()=>{globalThis.gc();globalThis.gc();const m=process.memoryUsage();return m.heapUsed+m.arrayBuffers;};
 const measure=async kind=>{
  const before=used();
  const responses=await Promise.all(ids[kind].map(id=>f.request('/query',{repository:'org/repo',operation:'open_prs',cursor:id+':244'})));
  const held=used()-before;
  const bodies=[];for(const r of responses){if(r.status!==200)throw Error(kind+' status '+r.status);bodies.push(await r.text());}
  if(!bodies.every(body=>JSON.parse(body).data.length===244))throw Error(kind+' page mismatch');
  return held;
 };
 const result={page_bytes:Buffer.byteLength(text),reads:READS,streamed_retained:await measure('streamed'),legacy_retained:await measure('legacy')};
 console.log(JSON.stringify(result));
}finally{f?.db.close();rmSync(dir,{recursive:true,force:true});}
