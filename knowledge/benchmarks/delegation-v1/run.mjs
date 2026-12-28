// Node 18+, built-ins only. Writes a fresh directory or checks the recorded run in place.
import { Delegation, minimum } from './delegation.mjs'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import assert from 'node:assert/strict'

const [command = 'verify', target] = process.argv.slice(2)
const create = command === 'capture'
if ((!create && command !== 'verify') || (create && !target)) {
  throw Error('Use capture NEW_DIRECTORY or verify [DIRECTORY]')
}
const dir = target || fileURLToPath(new URL('sample/', import.meta.url))
const supervisor = new Delegation()
const read = file => readFileSync(join(dir, file), 'utf8')
const write = (file, text) => writeFileSync(join(dir, file), text, {flag: 'wx'})
if (create) {
  mkdirSync(dir)
  for (const side of ['original','edited']) {
    mkdirSync(join(dir,side))
    for (const p of supervisor.pairs) write(side+'/'+p.name+'.md', p[side])
  }
}
const files = supervisor.pairs.map(({name}) => ({
  name, original:read('original/'+name+'.md'), edited:read('edited/'+name+'.md')
}))
const saved = create ? null : JSON.parse(read('index.json'))
const beats = [1,2,3].map(n => {
  const oldTime = saved?.beats[n-1].time
  if (!create) assert.equal(new Date(oldTime).toISOString(), oldTime)
  return supervisor.heartbeat(n, files, oldTime)
})
const totals = rows => ['original','edited','total','delta'].reduce((obj,k) => {
  obj[k]=rows.reduce((s,r)=>s+r[k],0)
  return obj
}, {})
const workers = supervisor.pairs.map((p,id) => {
  const rows=beats.map(b=>b.rows[id])
  return {name:p.name,regressions:rows.flatMap((r,i)=>r.delta<0?[i+1]:[]),
    reason:p.reason,from:minimum(p.original),to:minimum(p.edited),
    original:'original/'+p.name+'.md',edited:'edited/'+p.name+'.md',
    scores:totals(rows),calibration:p.observation,calibratedCorrect:p.after}
})
const report={suite:'delegation-v1',mode:'synthetic',evaluator:'Delegation',metric:'correct binary decisions',
  cohort:{original:3,edited:3},totals:totals(beats),workers,beats}
function score(r) {return [r.original+'/'+r.total,r.edited+'/'+r.total,(r.delta>0?'+':'')+r.delta].join(' | ')}
const md=[
  '# Delegation · synthetic comparison','',
  'Each worker pair receives the same eight cases per heartbeat. The difference counts additional correct decisions. A minus sign means the edit performed worse.','',
  '| Heartbeat | Original | Edited | Difference |','| --- | ---: | ---: | ---: |',
  ...beats.map(b=>'| '+b.number+' | '+score(b)+' |'),'| **All** | '+score(report.totals)+' |','',
  '## Worker instructions','',
  '| Worker | Original | Edited | Difference | Lower scores on heartbeat |','| --- | ---: | ---: | ---: | --- |',
  ...workers.map(w=>'| '+w.name+' | '+score(w.scores)+' | '+(w.regressions.join(', ')||'None')+' |'),'',
  ...workers.map(w=>'- **'+w.name+'** · '+w.reason+' Delegation changed the minimum from ['+w.from+']('+w.original+') to ['+w.to+']('+w.edited+').'),'',
  '## What to remember','',
  'Inspect each role separately. A higher combined score can hide a worse result for one worker. Keep all originals until fresh, independently judged cases support an update.','',
  '[Full case records and calibration observations](index.json) · [Method](../README.md)',''
].join('\n')
if (create) {
  write('index.json',JSON.stringify(report,null,2)+'\n')
  write('README.md',md)
} else {
  assert.deepEqual(report,saved)
  assert.equal(read('README.md'),md)
}
console.log(command, report.suite, report.totals)
