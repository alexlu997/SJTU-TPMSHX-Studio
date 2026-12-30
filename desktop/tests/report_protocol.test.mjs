import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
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

test('check evidence identity, column, unit and availability',async()=>{
  const {resolveFact,sealed}=await server.ssrLoadModule('/frontend/report/protocol.ts')
  const Q={status:'available',value:-3,unit:'W'}
  const r={number:5,job_id:'j',row_version:2,result_id:'r',result_sha256:'s',metrics:{Q},inlets:{B:{P_in_Pa:222222.2}}}
  const set={id:'a',seq:5,runs:[r]}
  const ref={fact_set_id:'a',seq:5,column:0,metric:'Q'}
  assert.deepEqual(sealed(r),{number:5,job_id:'j',row_version:2,expected_result_id:'r',expected_sha256:'s'})
  assert.deepEqual(resolveFact(set,ref),Q)
  assert.equal(resolveFact(set,{...ref,metric:'P_in_B'}).value,222222.2)
  for(const change of [{seq:6},{column:1},{metric:'P_in_S'},{metric:'Q:30'},{fact_set_id:'b'}])
    assert.equal(resolveFact(set,{...ref,...change}),undefined)
  Q.status='invalid'
  assert.equal(resolveFact(set,ref),undefined)
})

test('workbench shortcuts exclude composition, repeats and editors',async()=>{
  const {actionFor,workbenchKeys}=await server.ssrLoadModule('/frontend/hotkeys.ts')
  for(const key of ['1','2','3','[',']','R','I']){
    assert.equal(actionFor({key},false),key.toLowerCase())
    assert.equal(actionFor({key},true),undefined)
    for(const skip of [{keyCode:229},{repeat:true},{altKey:true},{ctrlKey:true},{isComposing:true},{shiftKey:true},{metaKey:true}])
      assert.equal(actionFor({key,...skip},false),undefined)
  }
  assert.equal(actionFor({key:'Enter',ctrlKey:true},false),'run')
  assert.equal(actionFor({key:'s',ctrlKey:true},false),'save')

  // Ordinary keystrokes, IME composition, repeats and non-hotkey combos must not query modal DOM/layout.
  let queries=0,runs=0,saves=0,modalVisible=false
  const prevDoc=globalThis.document,prevEl=globalThis.Element
  class MockEl{
    constructor(inEditor){this.inEditor=inEditor}
    closest(){return this.inEditor?this:null}
  }
  globalThis.Element=MockEl
  globalThis.document={
    querySelectorAll(sel){
      queries++
      if(sel.includes('dialog[open]'))return modalVisible?[{getClientRects:()=>[1]}]:[]
      return []
    },
    querySelector(){return null}
  }
  try{
    const handler=workbenchKeys(true,()=>{runs++},()=>{saves++})
    const stroke=(patch)=>({key:'a',repeat:false,isComposing:false,keyCode:65,ctrlKey:false,altKey:false,shiftKey:false,metaKey:false,defaultPrevented:false,preventDefault(){},...patch})
    for(const nonKey of [
      {key:'a'},{key:'Escape'},{key:'ArrowDown'},{key:'Enter'},{key:' '},
      {key:'1',repeat:true},{key:'1',isComposing:true},{key:'1',keyCode:229},{key:'r',shiftKey:true},{key:',',ctrlKey:true}
    ])handler(stroke(nonKey))
    assert.equal(queries,0,'non-hotkeys must not trigger DOM/layout modal queries')
    // Editor focus must block shortcuts before querying modals.
    handler(stroke({key:'Enter',ctrlKey:true,target:new MockEl(true)}))
    assert.equal(runs,0)
    assert.equal(queries,0)
    modalVisible=true
    handler(stroke({key:'Enter',ctrlKey:true}))
    assert.equal(runs,0)
    assert.equal(queries,1)
    modalVisible=false
    handler(stroke({key:'Enter',ctrlKey:true}))
    handler(stroke({key:'s',ctrlKey:true}))
    assert.deepEqual([runs,saves],[1,1])
  }finally{
    if(prevDoc===undefined)delete globalThis.document
    else globalThis.document=prevDoc
    if(prevEl===undefined)delete globalThis.Element
    else globalThis.Element=prevEl
  }
})

test('v5 references keep Study and QC separate from Workbench jobs',async()=>{
  const {readFile}=await import('node:fs/promises')
  const {resolveFact,evidenceIndex,sourceIdentity}=await server.ssrLoadModule('/frontend/report/protocol.ts')
  const text=await readFile(new URL('fixtures/harness_v2/mixed.jsonl',import.meta.url),'utf8')
  const events=text.trimEnd().split('\n').map(line=>JSON.parse(line).event)
  const blocks=project(events)
  const {sets,all,bySeq}=evidenceIndex(blocks)
  assert.equal(sets.length,1)
  assert.deepEqual(all.map(s=>s.seq),[4,14,15])
  const proposal=blocks.find(b=>b.kind==='study_proposal')
  assert.equal(proposal.approval.automatic,false)
  assert.equal(proposal.binding.approval_seq,proposal.approval.seq)
  assert.equal(proposal.binding.kind,'preview')
  assert.deepEqual(blocks.at(-1).data.evidence_seqs,[4,14,15])
  const segments=blocks.find(b=>b.seq===20).segments
  for(const {reference:r} of segments){
    const set=bySeq.get(r.seq)
    assert.equal(resolveFact(set,r).status,'available')
    assert.equal(resolveFact(set,{...r,column:1}),undefined)
    assert.equal(resolveFact(set,{...r,fact_set_id:'future'}),undefined)
    const copy=structuredClone(set)
    const m=(copy.columns?.[0]??copy).metrics[r.metric]
    m.value=Number.NaN
    assert.equal(resolveFact(copy,r),undefined)
    m.value=1;m.unit='kg'
    assert.equal(resolveFact(copy,r),undefined)
    m.unit=resolveFact(set,r).unit;m.status='invalid'
    assert.equal(resolveFact(copy,r),undefined)
  }
  const first=bySeq.get(14).columns[0].reference,second=structuredClone(first)
  second.pick.key.index++
  assert.notEqual(sourceIdentity(first),sourceIdentity(second))
  for(const [seq,key,value] of [[14,'thread_id','other'],[17,'user_seq',23],[18,'automatic',true],[19,'request_id','other'],[21,'evidence_seqs',[]]]){
    const copy=structuredClone(events),e=copy[seq-1]
    e.payload=JSON.stringify({...JSON.parse(e.payload),[key]:value})
    assert.throws(()=>project(copy))
  }
  events[14].schema_version=6
  assert.throws(()=>project(events))
})
