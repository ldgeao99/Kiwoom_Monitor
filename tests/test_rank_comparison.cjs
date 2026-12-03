const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const html = fs.readFileSync(require('path').join(__dirname,'../apps/rank_monitor/index.html'),'utf8');
const start = html.indexOf('function compareRankSnapshot(');
const code = html.slice(start,html.indexOf('\nfunction loadSnapshotText',start));
const context = vm.createContext({});
vm.runInContext(code,context);
const compare = (items,prev)=>context.compareRankSnapshot(items,prev);
const items = prefix => Array.from({length:20},(_,i)=>({stk_cd:prefix+(i+1),bigd_rank:String(i+1),rank_chg:'0'}));
const first = compare(items('a'),{});
assert(Object.values(first.changes).every(value=>value===null));
const next = items('a');next[2].stk_cd='388050';
const entered = compare(next,first.next);
assert.equal(entered.changes['388050'],18);
assert.equal(entered.minimum['388050'],true);
assert.equal(entered.changes['a1'],0);
assert.equal(entered.minimum['a1'],false);
const partial = compare(items('b').slice(0,19),entered.next);
assert.equal(partial.next,entered.next);
assert(Object.values(partial.changes).every(value=>value===null));
const outside = compare(items('b'),entered.next);
assert(!Object.hasOwn(outside.next,'388050'));
const again = items('b');again[2].stk_cd='388050';
assert.equal(compare(again,outside.next).changes['388050'],18);
for(const m of html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g))new vm.Script(m[1]);
console.log('PASS: viewer first sample, zero-API new entry, unchanged ranks, incomplete baseline and reentry');
// 미국: 받은 개수(size) 기준 비교, 신규 진입은 size+1 기준
const us = prefix => Array.from({length:15},(_,i)=>({stk_cd:prefix+(i+1),bigd_rank:String(i+1)}));
const usNext = us('u'); usNext[2].stk_cd = 'NEW';
const usCmp = context.compareRankSnapshot(usNext, context.compareRankSnapshot(us('u'), {}, 15).next, 15);
assert.equal(usCmp.changes['NEW'], 13);                       // 16 - 3
assert.equal(usCmp.minimum['NEW'], true);
assert(Object.values(context.compareRankSnapshot(us('u'), {}, 20).changes).every(v => v === null)); // 국내 기준(20)이면 불완전
// 한국시간 → 미국 동부시간(서머타임 반영)
const nyStart = html.indexOf('function toNewYorkIso(');
vm.runInContext(html.slice(nyStart, html.indexOf('\nasync function loadSelectedFile', nyStart)), context);
assert.equal(context.toNewYorkIso('2026-12-04T00:10:01+09:00'), '2026-12-03T10:10:01-05:00');
assert.equal(context.toNewYorkIso('2026-07-01T22:30:00+09:00'), '2026-07-01T09:30:00-04:00');
console.log('PASS: US viewer size-based comparison and New York time conversion');
