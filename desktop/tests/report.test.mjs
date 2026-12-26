import {readFileSync} from 'node:fs'
import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {applyOptimisticService,customService,credential,addModels,examples,thumbnail,menuPosition,threadAction,visibleThreads,selectedThread,healthy}=await server.ssrLoadModule('/frontend/report/state.ts')
test('provider choices never copy keys between origins or prefixes',()=>{
  const base={...customService('service-1'),base_url:'https://example.org/v1'}
  assert.equal(base.trusted,false)
  const p={service:base,mask:'••••',credential_id:'ref'}
  const state={services:[p]}
  const m={id:'research/alpha',display_name:'研究模型',reasoning:true}
  const added=addModels(base,[m])
  assert.equal(added.model,m.id)
  assert.deepEqual(addModels(added,[{...m,reasoning:false}]).models,[m])
  assert.equal(credential(base,state),p)
  assert.equal(credential({...base,base_url:base.base_url+'/other'},state),undefined)
  assert.equal(credential({...base,provider_id:'custom'},state),undefined)
})
test('clear and visibility bind to the selected revision only',()=>{
  const t={id:'1',hidden:false,hash:'abc',health:'ok'}
  const h={...t,id:'2',hidden:true}
  assert.deepEqual(threadAction('visibility',h),{kind:'visibility',hidden:false,id:'2',hash:'abc'})
  assert.deepEqual(threadAction('clear',t),{kind:'clear',id:'1',hash:'abc'})
  assert.deepEqual(visibleThreads([t,h],true),[h])
  assert.equal(selectedThread([t,h],'2'),undefined)
  assert.equal(selectedThread([t,h],'1'),t)
  for(const health of ['truncated','corrupt','unavailable','newer'])assert.ok(!healthy({...t,health}))
})

test('home uses the four templates in a stable order and projects their real port windows',()=>{
  const ids=['shanghai-2d','shanghai-3d','air-2d','air-3d']
  const templates=ids.map(id=>({id})).reverse()
  assert.deepEqual(examples(templates).map(t=>t.id),ids)
  assert.equal(examples(templates)[0],templates[3])
  const read=path=>JSON.parse(readFileSync(new URL(path,import.meta.url),'utf8'))
  const shanghai=read('../fixtures/shanghai.json')
  for(const Nz of [1,10]){
    const v=thumbnail({...shanghai,solver:{Nz}})
    assert.equal(v.dimensions,Nz===1?'182×42 mm':'182×42×42 mm')
    for(const [actual,mm] of [[v.inlet,[133,175]],[v.outlet,[7,49]]]){
      assert.deepEqual(actual.map(x=>Math.round(x*182)),mm)
    }
  }
  for(const name of ['air_2d','air_3d']){
    const t=thumbnail(read('../../examples/cases/'+name+'.json'))
    assert.equal(t.dimensions,name==='air_2d'?'182×42 mm':'60×30×30 mm')
    assert.deepEqual(t.inlet,[0,1])
    assert.deepEqual(t.outlet,[0,1])
  }
})
test('thread menus fit the screen after the confirmation row changes their height',()=>{
  const viewport={width:940,height:610}
  for(const height of [78,118,164])for(const right of [110,901,940])for(const top of [18,350,570]){
    const p=menuPosition({right,top,bottom:top+28},{height,width:196},viewport)
    assert.ok(p.left>=8&&p.left+196<=932)
    assert.ok(p.top>=8&&p.top+height<=602)
    assert.ok(p.top>=top+28||p.top+height<=top)
  }
})

test('optimistic model and effort updates never mutate confirmed settings and evidenceIndex provides O(1) maps',async()=>{
  const {evidenceIndex}=await server.ssrLoadModule('/frontend/report/protocol.ts')
  const confirmed={
    version:1,active:'openai',
    services:[
      {service:{...customService('openai'),model:'gpt-6',models:[{id:'gpt-6',display_name:'GPT-6',reasoning:true,reasoning_effort:'medium'}]},mask:'••1',credential_id:'c1',health:'ok'},
      {service:{...customService('deepseek'),model:'deepseek-chat',models:[{id:'deepseek-chat',display_name:'Chat',reasoning:false},{id:'deepseek-reasoner',display_name:'Reasoner',reasoning:true,reasoning_effort:'high'}]},mask:'••2',credential_id:'c2',health:'ok'}
    ]
  }
  const updatedService={...confirmed.services[1].service,model:'deepseek-reasoner'}
  const optimistic=applyOptimisticService(confirmed,updatedService)
  assert.equal(optimistic.active,'deepseek')
  assert.equal(optimistic.services[1].service.model,'deepseek-reasoner')
  assert.equal(confirmed.active,'openai')
  assert.equal(confirmed.services[1].service.model,'deepseek-chat')

  const set1={id:'s1',seq:3,format:'FactSet/v1',origin:'binding',thread_id:'t1',runs:[{job_id:'j1'}],comparison:null}
  const set2={id:'s2',seq:5,format:'FactSet/v1',origin:'compare',thread_id:'t1',runs:[{job_id:'j2'}],comparison:null}
  const idx=evidenceIndex([
    {seq:1,kind:'sweep',data:{sweep_id:'sw1',sweep_hash:'h'},approved:{sweep_id:'sw1',sweep_hash:'h',selected_indices:[0],failure_policy:'stop_on_error',point_requests:['r1']}},
    {seq:2,kind:'binding',binding:{job_id:'j1',request_id:'r1',number:1}},
    {seq:3,kind:'evidence',set:set1},
    {seq:5,kind:'evidence',set:set2}
  ])
  assert.equal(idx.bySeq.get(3),set1)
  assert.equal(idx.bySeq.get(5),set2)
  assert.equal(idx.bindingByJob.get('j1'),set1)
  assert.deepEqual(idx.setsBySweep.get('sw1'),[set1])
})
