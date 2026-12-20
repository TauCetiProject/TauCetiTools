import spec from '../../../tauceti_tools/survey_contract.json';

export const SURVEY_CONTRACT=spec.id;
// Rebuild derived fragments from cached comments; keep the public wire contract unchanged.
// queue-recovery: rebase_authors gained tauceti-queue[bot], so cached queue comments are reprojected.
// board-author: scoreboard fragments gained the comment's author, so cached boards are reprojected.
export const SURVEY_INDEX_VERSION=spec.id+':completed-scoreboards:queue-recovery:board-author';
const object=(v:any)=>v!==null && typeof v==='object' && !Array.isArray(v);
const parse=(text:string)=>{try{return JSON.parse(text);}catch{return null;}};
const matches=(pattern:string,body:string)=>[...body.matchAll(new RegExp(pattern,'g'))];
export function targetFocuses(body:string): string[] {
  return [...new Set(matches(spec.target_pattern,body || '').map(m=>parse(m[1])?.focus).filter(v=>typeof v==='string' && !['','any','auto'].includes(v)))].sort();
}
export function consumerRoadmaps(body:string): string[] {
  const areas=new Set<string>();
  let fence:string | null=null;
  for(const line of (body || '').split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/)) {
    const marker=line.trimStart().match(/^(`{3,}|~{3,})(.*)$/);
    if(fence!==null) {
      if(marker && marker[1][0]===fence[0] && marker[1].length>=fence.length && !marker[2].trim())fence=null;
      continue;
    }
    if(marker) {
      fence=marker[1];
      continue;
    }
    const match=line.match(/^Consumer roadmap:\s*(\S+)\s*$/);
    if(match)areas.add(match[1]);
  }
  return [...areas].sort();
}
// tauceti_tools/roadmap_labels.py: a roadmap name over 42 characters labels as its first 33,
// '-', and 8 hex digits of the 32-bit FNV-1a hash of its UTF-8 bytes, within GitHub's 50.
export function roadmapLabelKey(area:string): string {
  const chars=Array.from(area);
  if(chars.length<=42) return area;
  let hash=0x811c9dc5;
  for(const byte of new TextEncoder().encode(area)) hash=Math.imul(hash^byte,0x01000193)>>>0;
  return chars.slice(0,33).join('')+'-'+hash.toString(16).padStart(8,'0');
}
// Focuses are label keys; compare a roadmap name through roadmapLabelKey.
export function roadmapFocuses(labels:string[],targets:string[]=[],branch=''): string[] | null {
  const marked=labels.filter(l=>l.startsWith('roadmap/')),areas=marked.filter(l=>!['roadmap/','roadmap/none','roadmap/Unknown'].includes(l));
  if(areas.length) return [...new Set(areas.map(l=>l.slice(8)))];
  if(marked.includes('roadmap/Unknown')) return null;
  if(marked.includes('roadmap/none')) return [];
  if(targets.length) return [...new Set(targets.map(roadmapLabelKey))];
  return !marked.length && branch.startsWith('roadmap/')?null:[];
}
export function inScope(row:any,roadmap='any',skip:string[]=[],includeConsumers=false): boolean {
  const areas=roadmapFocuses((row.labels || []).map((l:any)=>l.name),row.target_focuses || targetFocuses(row.body),row.headRefName);
  if(!areas?.length) return true;
  if(['','any','auto'].includes(roadmap)) {
    const skipped=skip.map(roadmapLabelKey);
    return areas.some(a=>!skipped.includes(a));
  }
  return areas.includes(roadmapLabelKey(roadmap)) || includeConsumers && (row.consumer_roadmaps ?? consumerRoadmaps(row.body)).includes(roadmap);
}
export function compactMeta(value:any): any {
  if(!object(value) || value.mode==='init') return null;
  const out:any=Object.fromEntries(spec.meta_fields.filter(k=>Object.hasOwn(value,k)).map(k=>[k,value[k]]));
  if(Array.isArray(out.runs)) out.runs=out.runs.filter(object).map((r:any)=>Object.fromEntries(spec.run_fields.filter(k=>Object.hasOwn(r,k)).map(k=>[k,r[k]])));
  return out;
}
// Project once on each comment mutation; never retain prose in this index.
export function issueFragment(c:any): any {
  const body=c.body || '',meta=matches(spec.meta_pattern,body);
  const parsed=meta.length?parse(meta[meta.length-1][1]):null;
  const rebase=spec.rebase_authors.includes(c.user?.login) && body.startsWith('Merge-queue recovery for head `')?body.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/).flatMap((line:string)=>line.match(/^<!--tauceti-rebase:v1 ([a-f0-9]{40})-->$/)?.slice(1) || []):[];
  const board=body.includes(spec.scoreboard)?compactMeta(parsed):null,login=c.user?.login;
  // The author is the account that posted the comment; a board's own `submitted_by` is whatever it says.
  return {id:String(c.id),updated:c.updated_at || c.created_at || '',meta:board,author:board!==null && typeof login==='string' && login?login:null,rebase_heads:rebase};
}
export function reviewFragment(c:any): any {
  const body=c.body || '',root=c.in_reply_to_id==null?matches(spec.rubric_pattern,body)[0]?.[1]:null;
  return {id:String(c.id),parent:c.in_reply_to_id==null?null:String(c.in_reply_to_id),root:root || null,reply:!body.includes('tauceti-reply:') && !body.includes('tauceti-rubric:'),created_at:c.created_at ?? null};
}
const commentId=(c:any)=>/^[0-9]+$/.test(String(c.id))?BigInt(c.id):-1n;
export function summarizeFragments(issues:any[],reviews:any[]): any {
  // Newest first: the last edit, then the larger comment id, then the later input position,
  // exactly as survey_facts.scoreboard and the queue's admission rule order them.
  const sorted=issues.map((c,index)=>({c,index})).sort((a,b)=>a.c.updated<b.c.updated?1:a.c.updated>b.c.updated?-1:commentId(b.c)<commentId(a.c)?-1:commentId(b.c)>commentId(a.c)?1:b.index-a.index).map(x=>x.c);
  const board=sorted.find(c=>c.meta!==null),meta=board?.meta ?? null;
  const roots=new Map(reviews.filter(c=>c.root).map(c=>[c.id,c.root]));
  let contest:any=null;
  for(const c of reviews) {
    const rubric=roots.get(c.parent);
    if(rubric && c.reply && /^[0-9]+$/.test(c.id) && (!contest || BigInt(c.id)>BigInt(contest.id))) contest={id:c.id,rubric,created_at:c.created_at};
  }
  return {meta,meta_author:board?.author ?? null,contest,rebase_heads:[...new Set(issues.flatMap(c=>c.rebase_heads))].sort()};
}
export function summarize(issues:any[],reviews:any[]): any {return summarizeFragments(issues.map(issueFragment),reviews.map(reviewFragment));}
export function compactPR(row:any): any {
  const {body,statusCheckRollup,...rest}=row;
  // Only fields consumed by PRInfo; exclude history, descriptions and diff data.
  const keys=['number','baseRefName','headRefOid','headRefName','headRepositoryOwner','headRepository','isDraft','mergeable','author','title','labels','updatedAt','state'];
  return {...Object.fromEntries(keys.filter(k=>Object.hasOwn(rest,k)).map(k=>[k,rest[k]])),target_focuses:row.target_focuses || targetFocuses(body),consumer_roadmaps:row.consumer_roadmaps ?? consumerRoadmaps(body),statusCheckRollup:statusCheckRollup || []};
}
