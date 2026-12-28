// Delegation owns reference labels, scoring, edits, and evidence. Workers see only the inputs.
export const specs=[
 {name:'Scout',job:'Keep a related patent for review',cues:['same problem','same mechanism','same use','same material'],base:3},
 {name:'Forge',job:'Advance a concept to prototyping',cues:['addresses need','available parts','testable','within budget'],base:2},
 {name:'Atlas',job:'Flag a design for an overlap check',cues:['same component','same sequence','same function','same geometry'],base:3}
]
// Each role has an initial observation set followed by three separate evaluation sets.
// In each record the first four bits are input cues. Only Delegation sees the final label.
const data=[
 ['11001 11101 10000 10101 01000 11111 00000 00110',
  '11111 11001 01101 00100 10000 10011 01010 00000',
  '10101 11011 11111 10100 01100 00100 11001 10000',
  '01101 01010 10010 11111 00000 10000 11001 01111'],
 ['11111 00110 10111 10010 11101 10000 00000 11001',
  '11101 01010 10000 11111 11001 01100 00000 11011',
  '01000 00110 10100 11011 11101 11111 10010 00010',
  '10011 00110 11001 01000 11111 11101 11011 00000'],
 ['11111 11001 11011 00100 10000 10101 00000 10010',
  '11001 10010 11111 00000 01100 11101 10000 01000',
  '10101 10011 11011 01010 00010 10000 11111 01101',
  '10000 11001 00000 11111 01010 10011 11101 00010']
]
export function cases(id,set){
 return data[id][set].split(' ').map((v,i)=>({key:specs[id].name+'-'+set+'-'+(i+1),input:v.slice(0,4),expected:v[4]==='1'}))
}
export function policy(s){
 return ['# '+s.name,'',s.job+' when the number of matching cues meets the minimum.','','## Cues','',...s.cues.map(c=>'- '+c),'','Minimum: '+s.base,''].join('\n')
}
export function minimum(md){
 const lines=md.split('\n').filter(l=>l.startsWith('Minimum:'))
 if(lines.length!==1||!/^Minimum: [1-4]$/.test(lines[0])) throw Error('Invalid Markdown policy')
 return Number(lines[0].slice(-1))
}
function worker(md,input){
 if(!/^[01]{4}$/.test(input))throw Error('Invalid input')
 return input.split('').filter(x=>x==='1').length>=minimum(md)
}
function grade(md,batch){
 const results=batch.map(({key,input,expected})=>({key,input,expected,answer:worker(md,input)}))
 const correct=results.filter(r=>r.answer===r.expected).length
 const misses=results.filter(r=>!r.answer&&r.expected).length
 return {correct,misses,falsePositives:batch.length-correct-misses,results}
}
export class Delegation {
 constructor(){
  this.pairs=specs.map((spec,id)=>{
   const original=policy(spec), observations=cases(id,0)
   const before=grade(original,observations)
   const candidates=[1,2,3,4].map(n=>{
    const text=original.replace('Minimum: '+spec.base,'Minimum: '+n)
    return {text,points:grade(text,observations).correct,change:Math.abs(n-spec.base)}
   }).sort((a,b)=>b.points-a.points||a.change-b.change)
   const best=candidates[0]
   if(best.points<=before.correct) throw Error('No supported edit for '+spec.name)
   const reason=spec.base>minimum(best.text)?'Missed '+before.misses+' positive cases.':'Accepted '+before.falsePositives+' negative cases.'
   return Object.freeze({name:spec.name,original,edited:best.text,reason,observation:before,after:best.points})
  })
  Object.freeze(this.pairs)
 }
 heartbeat(number,files=this.pairs,time=new Date().toISOString()){
  if(!Number.isSafeInteger(number)||number<1||!Array.isArray(files)||files.length!==3) throw Error('Invalid run')
  const set=1+(number-1)%3
  const rows=this.pairs.map((p,id)=>{
   const file=files[id],batch=cases(id,set)
   if(file.name!==p.name||file.original!==p.original||file.edited!==p.edited||file.original===file.edited)throw Error('File integrity check failed for '+p.name)
   const a=grade(file.original,batch),b=grade(file.edited,batch)
   return {name:p.name,original:a.correct,edited:b.correct,total:batch.length,delta:b.correct-a.correct,
    evidence:a.results.map((r,i)=>({key:r.key,input:r.input,expected:r.expected,original:r.answer,edited:b.results[i].answer}))}
  })
  const sum=k=>rows.reduce((s,r)=>s+r[k],0)
  return {number,time,set,replay:number>3,rows,original:sum('original'),edited:sum('edited'),total:sum('total'),delta:sum('delta')}
 }
}
