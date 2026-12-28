import {test} from 'node:test'
import assert from 'node:assert/strict'
import {Delegation, minimum, cases, policy, specs} from './delegation.mjs'
import {execFileSync} from 'node:child_process'
import {mkdtempSync,rmSync,writeFileSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {fileURLToPath} from 'node:url'

const d=new Delegation()
test('only half of six workers receive edits, with no changes outside the minimum',()=>{
  assert.equal(d.pairs.length,3)
  for(const [i,p] of d.pairs.entries()){
    assert.equal(p.original,policy(specs[i]))
    assert.notEqual(p.original,p.edited)
    assert.equal(p.edited.replace(/Minimum: ./,'Minimum: '+specs[i].base),p.original)
    assert.ok(p.after>p.observation.correct)
  }
})
test('independent scoring of every output and matched task across three heartbeats',()=>{
  const keys=new Set()
  for (const n of [1,2,3]){
    const beat=d.heartbeat(n)
    const counts=[0,0]
    for(const [id,row] of beat.rows.entries()){
      assert.equal(row.total,8)
      for(const [j,trial] of row.evidence.entries()){
        assert.equal(keys.has(trial.key),false)
        keys.add(trial.key)
        const label=cases(id,n)[j]
        assert.equal(trial.key,label.key)
        assert.equal(trial.expected,label.expected)
        for(const [k,side] of ['original','edited'].entries()){
          const answer=[...label.input].reduce((a,b)=>a+Number(b),0)>=minimum(d.pairs[id][side])
          assert.equal(answer,trial[side])
          counts[k]+=Number(answer===label.expected)
        }
      }
    }
    assert.deepEqual(counts,[beat.original,beat.edited])
    assert.equal(beat.delta,counts[1]-counts[0])
    assert.equal(beat.total,24)
  }
  assert.equal(keys.size,72)
})
test('reports a loss even when the combined score improves, a tie, and a repeat',()=>{
  assert.ok(d.heartbeat(1).delta>0 && d.heartbeat(1).rows[2].delta<0)
  assert.equal(d.heartbeat(3).delta,0)
  assert.equal(d.heartbeat(4).replay,true)
  assert.deepEqual(d.heartbeat(4).rows,d.heartbeat(1).rows)
})
test('refuse broken pairs, tampering and ambiguous rules',()=>{
  assert.throws(()=>d.heartbeat(0))
  assert.throws(()=>d.heartbeat(1,d.pairs.slice(1)))
  assert.throws(()=>d.heartbeat(1,d.pairs.map(p=>({...p,edited:p.original}))))
  assert.throws(()=>minimum('Minimum: 1\nMinimum: 2'))
})
test('recorded files reproduce, captures cannot overwrite, corrupt evidence fails',t=>{
  const runner=fileURLToPath(new URL('run.mjs',import.meta.url))
  const run=(...args)=>execFileSync(process.execPath,[runner,...args],{stdio:'pipe'})
  run('verify')
  const tmp=mkdtempSync(join(tmpdir(),'paired-'))
  t.after(()=>rmSync(tmp,{force:true,recursive:true}))
  const dir=join(tmp,'run')
  run('capture',dir)
  run('verify',dir)
  assert.throws(()=>run('capture',dir))
  writeFileSync(join(dir,'index.json'),'{}')
  assert.throws(()=>run('verify',dir))
})
