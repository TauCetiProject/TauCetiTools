import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';

test('twenty concurrent 1.5 MB continuation reads hold stream buffers, not their pages',()=>{
 const output=execFileSync(process.execPath,['--expose-gc','--max-old-space-size=96','tests/continuation_memory.mjs'],{encoding:'utf8',env:{...process.env,NODE_OPTIONS:''}});
 const result=JSON.parse(output.trim().split('\n').at(-1));
 assert.ok(result.page_bytes>1400000);
 assert.ok(result.streamed_retained<6*1024*1024,'streamed pages retain under 6 MiB: '+JSON.stringify(result));
 assert.ok(result.legacy_retained>result.page_bytes*result.reads*0.8,'the measurement sees parsed legacy pages: '+JSON.stringify(result));
});
