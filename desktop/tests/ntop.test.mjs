import {test} from 'node:test'
import assert from 'node:assert/strict'
import {setImmediate} from 'node:timers/promises'
import {connect,load} from './fixtures/study_v1/server.mjs'
import {fixtures} from './fixtures/study_v1/mock.mjs'

const {sampleCount,matchesPlan,validReceipt}=await load('study/projection.ts')
const api=await load('study/api.ts')
const {validationQueue}=await load('workbench/validation.ts')
const {preview,receipt,snap,job,pick}=fixtures()
const {source}=preview.stamp

test('all active axes and safe integer product are checked before preview',()=>{
  for(const n of [0,-1,1.5,true,Number.MAX_SAFE_INTEGER+1,1000001])assert.throws(()=>sampleCount([n,1,1],'cell_centres',2,1000000))
  assert.equal(sampleCount([1000,1000,1],'boundaries',2,1000000),1000000)
  assert.equal(sampleCount([100,100,100],'cell_centres',3,1000000),1000000)
  assert.throws(()=>sampleCount([100,100,100],'cell_centres',3,999999))
  assert.throws(()=>sampleCount([2,3,1],'boundaries',3,1000000))
  assert.throws(()=>sampleCount([2,3,2],'boundaries',2,1000000))
  assert.equal(sampleCount([1,1,1],'cell_centres',3,100),1)
})
test('depth, sampling, source, generation-bound token lifetime and hard checks invalidate save',()=>{
  const valid=(p=preview,s=source,sample=preview.sample)=>matchesPlan(p,s,sample,2,1000000)
  assert.equal(valid(),true)
  for(const patch of [{sampling:'cell_centres'},{counts:[10,20,1]},{extrusion_depth_mm:31}])
    assert.equal(valid(preview,source,{...preview.sample,...patch}),false)
  for(const patch of [{row_version:4},{result_id:'another'},{kind:'candidate',pick}])assert.equal(valid(preview,{...source,...patch}),false)
  assert.equal(valid({...preview,expires_utc:'2000-01-01T00:00:00Z'}),false)
  for(const k of Object.keys(preview.checks))assert.equal(valid({...preview,checks:{...preview.checks,[k]:false}}),false)
  const candidate={...preview,stamp:{...preview.stamp,source:{kind:'candidate',pick}}}
  assert.equal(valid(candidate,{kind:'candidate',pick:{...pick,variant:'rounded'}}),false)
})
test('single-flight preview retains only the latest input during a pending job',async()=>{
  const q=validationQueue(300),started=[],seen=[]
  let release,version=0
  const wait=new Promise(done=>{release=done})
  function enqueue(value){
    const id=++version
    q.schedule(async()=>{started.push(value);await wait;if(id===version)seen.push(value)})
    q.flush()
  }
  enqueue(1);enqueue(2);enqueue(3)
  assert.deepEqual(started,[1])
  release()
  await setImmediate()
  assert.deepEqual(started,[1,3])
  assert.deepEqual(seen,[3])
})
test('cancelled folder picker, accepted save, publishing, exact phase package receipt and token-only reveal',async()=>{
  const sent=[]
  const request={request_id:job.request_id,preview_token:preview.preview_token,plan_sha256:preview.plan_sha256}
  const data=[null,{...snap,kind:'export'},{...snap,kind:'export',state:'publishing',seq:2},
    {...snap,kind:'export',state:'completed',settled:true,seq:3,result:{type:'export',value:receipt}},{shown:true}]
  await connect((name,args)=>{sent.push([name,args]);return {v:1,ok:true,data:data.shift()}})
  assert.equal(await api.save(31,{...request,request_id:source.job_id}),null)
  assert.equal((await api.save(31,request)).settled,false)
  assert.equal((await api.study(31,{op:'status',job})).state,'publishing')
  const result=await api.study(31,{op:'status',job})
  assert.equal(validReceipt(result.result.value,job.request_id,preview.plan_sha256),true)
  for(const patch of [{request_id:'changed'},{plan_sha256:'different'},{files:receipt.files.slice(1)},{files:[...receipt.files,receipt.files[0]]},
    {files:receipt.files.toReversed()},{provenance_sha256:'0'.repeat(64)}])
    assert.equal(validReceipt({...receipt,...patch},job.request_id,preview.plan_sha256),false)
  await api.reveal(31,receipt.reveal_token)
  assert.deepEqual(sent[1],['ntop_save',{request:{v:1,...request},generation:31}])
  assert.deepEqual(sent.at(-1),['ntop_reveal',{request:{v:1,reveal_token:receipt.reveal_token},generation:31}])
  await assert.rejects(api.save(31,{...request,path:'forbidden'}))
  await assert.rejects(api.reveal(31,'folder'))
})

test('GeometryQuality exposes screening, walls, connectivity, ports and the blocked implicit plan',async()=>{
  const {GeometryQuality}=await load('study/GeometryQuality.tsx')
  const {createElement}=await import('react')
  const {renderToStaticMarkup}=await import('react-dom/server')
  const {phase,blocked}=fixtures()
  const html=p=>renderToStaticMarkup(createElement(GeometryQuality,{plan:p}))
  for(const label of ['全域体素检查','最小法向壁厚','最小对壁间隙','可达半径下界','雅可比','孤岛','对侧暴露','加密复核',
    'tpms_implicit.csv','15 件',phase.phase_plan_sha256])assert.ok(html(phase).includes(label),label)
  const rejected={...phase,...blocked,qc:{...phase.qc,coverage:'screening',failures:['failed-wall'],unresolved:['thin']},
    implicit:{...phase.implicit,eligible:false,over_limit:true,reasons_zh:['需要更密的隐式图']}}
  const result=html(rejected)
  for(const label of ['抽样筛查','failed-wall','thin','需要更密的隐式图','请取消勾选隐式场后重新预览','已阻断'])assert.ok(result.includes(label),label)
})
test('NtopDialog never downgrades an implicit plan and confirms only the exact warnings and source',async()=>{
  const {canPublish,samePreview,phaseFiles,saveRequest,packageNames,warningDigest}=await load('study/projection.ts')
  const {phase,blocked}=fixtures()
  const id=job.request_id
  const plan={...phase,preview_token:'8'.repeat(64)}
  assert.equal(matchesPlan(plan,plan.stamp.source,plan.sample,3,1e6),true)
  assert.equal(await warningDigest(plan.plan_sha256,plan.warnings_zh),plan.warning_sha256)
  assert.notEqual(await warningDigest(plan.plan_sha256,[...plan.warnings_zh,'extra']),plan.warning_sha256)
  for(const patch of [{...blocked},{preview_token:''},{warning_sha256:null},{export_allowed:false},
    {estimated_bytes:536870913},{qc:{...plan.qc,state:'fail'}},{qc:{...plan.qc,state:undefined}},
    {qc:{...plan.qc,core:'random'}},{qc:{...plan.qc,wall:null}},{qc:{...plan.qc,wall:undefined}},
    {qc:{...plan.qc,failures:['wall']}},
    {qc:{...plan.qc,export_allowed:false}},{implicit:{...plan.implicit,eligible:false}},{ordered_names:phaseFiles(false)}]){
    const rejected={...plan,...patch}
    assert.equal(samePreview(rejected,plan.stamp.source,plan.sample,3,1e6),true)
    assert.equal(canPublish(rejected),false)
    assert.throws(()=>saveRequest(rejected,id,plan.warning_sha256))
  }
  assert.throws(()=>saveRequest(plan,id))
  assert.throws(()=>saveRequest(plan,id,'e'.repeat(64)))
  assert.throws(()=>saveRequest({...plan,warning_sha256:'e'.repeat(64)},id,plan.warning_sha256))
  assert.equal(Object.hasOwn(saveRequest(preview,id),'confirmed_warning_sha256'),false)
  const sent=[]
  await connect((method,args)=>{sent.push([method,args]);return {v:1,ok:true,data:null}})
  const request=saveRequest(plan,id,plan.warning_sha256)
  assert.equal(await api.save(31,request),null)
  assert.deepEqual(sent,[['ntop_save',{generation:31,request:{v:1,request_id:id,confirmed_warning_sha256:plan.warning_sha256,
    preview_token:plan.preview_token,plan_sha256:plan.plan_sha256}}]])
  const received={...receipt,include_implicit:true,plan_sha256:plan.plan_sha256,warning_sha256:plan.warning_sha256,
    warnings_zh:plan.warnings_zh,files:phaseFiles(true).map(name=>({...receipt.files[0],name}))}
  assert.ok(validReceipt(received,id,plan.plan_sha256,plan))
  for(const patch of [{include_implicit:false},{files:receipt.files},{warnings_zh:plan.warnings_zh.toReversed()},{warning_sha256:null}])
    assert.equal(validReceipt({...received,...patch},id,plan.plan_sha256,plan),false)
  const legacy={...receipt,format:null,include_implicit:null,files:packageNames.map(name=>({...receipt.files[0],name}))}
  assert.ok(validReceipt(legacy,id,preview.plan_sha256))
  assert.equal(validReceipt(legacy,id,preview.plan_sha256,preview),false)
  await connect(()=>({v:1,ok:false,error:{code:'publish_unknown',message_zh:'发布结果未知'}}))
  await assert.rejects(api.save(31,request),/先核验原请求.*切勿重复发布/)
})
