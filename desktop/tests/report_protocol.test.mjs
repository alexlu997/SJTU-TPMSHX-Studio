import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {adjustment,editsToChanges,initialValue,canSend,reference,checkFacts,verdict,project,currentCard}=await server.ssrLoadModule('/frontend/report/protocol.ts')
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

test('edit quantities without duplicating units or accepting impossible absolute values',()=>{
  const convert=(raw,unit)=>adjustment({raw,unit})
  assert.deepEqual(initialValue(422.15,'K','149 ℃'),{raw:'149',unit:'℃'})
  assert.deepEqual(initialValue(192362,'Pa'),{raw:'192.362',unit:'kPa'})
  for(const text of ['160 ℃','160°C',' 160 ℃ '])assert.equal(convert(text,'K'),'160 ℃')
  assert.equal(convert('-20','℃'),'-20 ℃')
  assert.equal(convert('422.15 K','℃'),'422.15 K')
  for(const unit of ['Pa','MPa','kPa'])assert.equal(convert('2.1'+unit,'kPa'),'2.1 '+unit)
  for(const invalid of ['0','-1 K','-273.15 ℃','Infinity','1e400','123 ℃ K','10 mm',''])assert.throws(()=>convert(invalid,'K'))
})

test('opening and cancelling a rounded input cannot submit its display precision',()=>{
  const original=initialValue(192362.40144727776,'Pa')
  assert.deepEqual(original,{raw:'192.362',unit:'kPa'})
  assert.equal(initialValue(.000045123456,'Pa').raw,'4.512346e-8')
  const edit={a_pressure:{original,value:{...original}}}
  assert.deepEqual(editsToChanges(edit),[])
  edit.b_temperature={original:initialValue(300.15,'K','27 ℃'),value:{raw:'29',unit:'℃'}}
  assert.deepEqual(editsToChanges(edit),[{field:'b_temperature',quote:'29 ℃'}])
  edit.a_pressure.value.unit='Pa'
  assert.deepEqual(editsToChanges(edit)[0],{field:'a_pressure',quote:'192.362 Pa'})
  delete edit.a_pressure
  assert.equal(editsToChanges(edit).length,1)
})
