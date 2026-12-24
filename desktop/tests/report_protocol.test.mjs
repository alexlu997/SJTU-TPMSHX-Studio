import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {canSend,reference,checkFacts,verdict,project,currentCard}=await server.ssrLoadModule('/frontend/report/protocol.ts')
test('IME, Shift and non-Enter keys cannot send',()=>{
  const enter={key:'Enter',shiftKey:false,isComposing:false,keyCode:13}
  assert.ok(canSend(enter))
  for(const modifier of [{shiftKey:true},{keyCode:229},{isComposing:true},{key:' '}])
    assert.equal(canSend({...enter,...modifier}),false)
})
test('project only display events and require an approval for the exact last revision',()=>{
  const card={hash:'revision',proposal:{proposal_hash:'new'},token:'one-shot'}
  const events=['created','user','assistant','tool','proposal','proposal'].map((kind,i)=>({
    kind,seq:i+1,payload:JSON.stringify(i===5?card.proposal:{text:'<img>',proposal_hash:'old',private:'hidden'})
  }))
  const blocks=project(events),last=blocks.at(-1)
  assert.deepEqual(blocks.map(b=>b.kind),['user','assistant','proposal'])
  assert.deepEqual(blocks[1],{seq:3,kind:'assistant',text:'<img>'})
  const doc={events,hash:'revision'}
  assert.equal(currentCard(card,doc,last),card)
  assert.equal(currentCard(card,{...doc,hash:'stale'},last),undefined)
  assert.equal(currentCard(card,doc,{...last,data:{proposal_hash:'old'}}),undefined)
  events.push({seq:7,kind:'approved',payload:'{}'})
  assert.equal(currentCard(card,doc,last),undefined)
})
test('report references bind to the run, revision and physical unit',()=>{
  const ref=reference({number:2,job_id:'id',row_version:3,path:'never'})
  assert.equal('path' in ref,false)
  const facts={...ref,state:'completed',format:'RunFacts/v1',dimension:2,metrics:{Q:{unit:'W/m'},T_out_A:{unit:'K'},T_out_B:{unit:'K'},dP_A:{unit:'Pa'},dP_B:{unit:'Pa'},energy_imbalance_rel:{unit:'1'}}}
  assert.equal(checkFacts(ref,facts),facts)
  for(const change of [{number:1},{row_version:2},{job_id:'other'},{state:'failed'},{dimension:3}])
    assert.throws(()=>checkFacts(ref,{...facts,...change}))
  assert.deepEqual(['eligible','rejected','unverified','other'].map(verdict),['通过计算门槛','不可用于设计','未核实','未核实'])
})
