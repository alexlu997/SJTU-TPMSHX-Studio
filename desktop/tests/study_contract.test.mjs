import {test} from 'node:test'
import assert from 'node:assert/strict'
import {connect, load} from './fixtures/study_v1/server.mjs'
import {fixtures} from './fixtures/study_v1/mock.mjs'

const api=await load('study/api.ts')
const ok=data=>({v:1,ok:true,data})
const {q,f,p,stale,snap,detail,base,pick,view,rows,job,param,load:loaded}=fixtures()
const intent=({request:{v,...r}})=>r

test('section 4.4 exact Tauri envelopes, generation, and structured error',async()=>{
  const sent=[]
  await connect((name,frame)=>{
    sent.push([name,frame])
    return sent.length===4?stale:ok({...snap,job:{...job,request_id:frame.request.request_id},kind:frame.request.task.kind})
  })
  for(const example of [q,f,p])await api.study(31,intent(example))
  assert.deepEqual(sent,[q,f,p].map(e=>['study',{...e,generation:31}]))
  await assert.rejects(api.study(31,intent(f)),e=>e instanceof api.StudyError&&e.issue.code==='stale_revision'&&
    e.issue.current_revision===5&&e.message.includes(stale.error.message_zh))
})
test('strict request boundary rejects extra fields, non-finite numbers, bools, bad ids and oversized input before IPC',async()=>{
  let calls=0
  await connect(()=>{calls++})
  for(const patch of [
    {v:2},{request_id:'invalid'},{args_file:'x'},{task:{kind:'export'}},
    {task:{...f.request.task,key:{...pick.key,index:true}}},
    {task:{...f.request.task,key:{...pick.key,ref:{...pick.key.ref,revision:-1}}}},
    {task:{...p.request.task,source:{...p.request.task.source,result_id:'测'.repeat(90000)}}},
    ...[NaN,Infinity,-Infinity].map(n=>({task:{kind:'seed',base:{...base,config:{...base.config,extra:n}}}}))
  ])await assert.rejects(api.study(31,{...intent(f),...patch}))
  for(const request of [{op:'list',cursor:'bad',limit:50},{op:'list',cursor:null,limit:51},
    {op:'open',cursor:null,limit:101,revision:1,attempt_id:null,study_id:view.item.study_id}])
    await assert.rejects(api.study(31,request))
  assert.equal(calls,0)
})
test('reject stale generation, reply version, and candidate evidence mismatch',async()=>{
  await connect(()=>({v:2,ok:true,data:view}))
  await assert.rejects(api.study(31,{op:'caps'}),/协议/)
  await connect(()=>ok({...detail,row:rows[1]}))
  await assert.rejects(api.study(31,{op:'detail',key:pick.key}),/候选/)
  await assert.rejects(api.study(30,{op:'caps'}),/会话/)
})
test('one evidence key drives detail, original load, and preview without a directory or physical payload',async()=>{
  const requests=[]
  await connect((name,{request})=>{requests.push(request);return ok(request.op==='detail'?detail:
    {...snap,kind:request.task.kind,job:{...job,request_id:request.request_id},result:{type:'load',value:loaded}})})
  const selected=(await api.study(31,{op:'detail',key:pick.key})).choices[0].pick
  await api.study(31,{...intent(f),task:{kind:'load',pick:selected,base}})
  await api.study(31,{...intent(p),task:{...p.request.task,source:{kind:'candidate',pick:selected}}})
  assert.deepEqual(requests[1].task,{kind:'load',pick,base})
  assert.deepEqual(requests[2].task.source,{kind:'candidate',pick})
})
test('read consistent pages under the exact attempt and reject a mixed revision',async()=>{
  const cursor='d'.repeat(64),calls=[]
  await connect((name,{request:r})=>{
    calls.push(r)
    return ok({...view,rows:{items:r.cursor?rows.slice(2):rows.slice(0,2),next_cursor:r.cursor?null:cursor}})
  })
  const joined=await api.readView(31,view.item,null,()=>true)
  assert.deepEqual(joined.rows,view.rows)
  assert.deepEqual(calls.map(c=>[c.attempt_id,c.cursor]),[[null,null],[view.attempt_id,cursor]])
  await connect(()=>ok({...view,ref:{...view.ref,revision:5}}))
  await assert.rejects(api.readView(31,view.item,null,()=>true),/证据/)
  assert.equal(await api.readView(31,view.item,null,()=>false),undefined)
})
test('submitted, running, pause, lookup, then explicit resume from the paused head',async()=>{
  const states=['submitted','running','paused','paused','completed'],requests=[]
  await connect((name,{request:r})=>{
    const state=states[requests.length],settled=['paused','completed'].includes(state)
    requests.push(r)
    return ok({...snap,kind:r.task?.kind??snap.kind,job:{...job,request_id:r.request_id??job.request_id},state,settled,actions:settled?[]:snap.actions,seq:requests.length})
  })
  await api.study(31,{op:'submit',task:param,request_id:job.request_id})
  await api.study(31,{op:'status',job})
  await api.study(31,{op:'control',job,action:'pause'})
  await api.study(31,{op:'lookup',request_id:job.request_id})
  const final=await api.study(31,{op:'submit',task:{kind:'resume',ref:view.ref},request_id:p.request.request_id})
  assert.equal(final.state,'completed')
  assert.deepEqual(requests.at(-1).task,{kind:'resume',ref:view.ref})
  await assert.rejects(api.study(31,{op:'submit',request_id:job.request_id,task:{kind:'resume',ref:view.ref,search:param.search}}))
})
test('scope input guards also reject nested fields and mismatched option types',async()=>{
  let calls=0
  await connect(()=>{calls++})
  for(const task of [
    {...q.request.task,port_template:{kind:'full_open',dir:1}},
    {...q.request.task,nodes:{...q.request.task.nodes,L_cell_mm:[true]}},
    {...param,parametric_space:{...param.parametric_space,workers:8}},
    {...param,parametric_requirements:{...param.parametric_requirements,conditions:{other:{dP_A_max_Pa:2,dP_B_max_Pa:3}}}},
    {...param,search:{...param.search,n_iter:false}},
    {...param,conditions:[{condition_id:'constructor'}]}
  ])await assert.rejects(api.study(31,{op:'submit',request_id:job.request_id,task}))
  assert.equal(calls,0)
})

test('read-only attempts pin the projection across pages, including empty and failed attempts',async()=>{
  const P=await load('study/projection.ts')
  const projection={...view.ref,evidence_sha256:'e'.repeat(64)}
  const item={...view.item,family:'quick',mode:null,state:'cancelled',head:null}
  const partial={...view,item,points:[],projection_ref:projection,ref:null,partial:true,attempt_state:'cancelled'}
  const items=Array.from({length:52},(_,index)=>({...rows[0],key:{...pick.key,index,ref:projection}}))
  const page=(list,next=null)=>ok({...partial,rows:{items:list,next_cursor:next}})
  await connect((_,{request:r})=>r.cursor?page(items.slice(50)):page(items.slice(0,50),'c'.repeat(64)))
  const joined=await api.readView(31,item,null,()=>true)
  assert.equal(joined.rows.items.length,52)
  assert.ok(!P.canResume(joined)&&!P.canUse(joined))
  await connect(()=>page([]))
  assert.deepEqual((await api.readView(31,item,null,()=>true)).rows.items,[])
  partial.item={...item,head:{...view.ref,attempt_id:job.job_id}}
  partial.attempt_state='failed'
  assert.equal((await api.readView(31,partial.item,view.attempt_id,()=>true)).ref,null)
  await connect((_,{request:r})=>r.cursor?ok({...page([]).data,projection_ref:view.ref}):page(items.slice(0,50),'c'.repeat(64)))
  await assert.rejects(api.readView(31,item,null,()=>true),/分页/)
  await connect(()=>page(items))
  await assert.rejects(api.readView(31,{...item,revision:3},null,()=>true),/证据/)
  await connect(()=>page([rows[0]]))
  await assert.rejects(api.readView(31,item,null,()=>true),/证据/)
})

test('readView streams validated first-screen pages via onProgress without waiting for all pages',async()=>{
  const c1='1'.repeat(64),c2='2'.repeat(64)
  const pages=[
    {items:rows.slice(0,3),next_cursor:c1},
    {items:rows.slice(3,6),next_cursor:c2},
    {items:rows.slice(6),next_cursor:null},
  ]
  let idx=0
  const snapshots=[]
  await connect(()=>ok({...view,rows:pages[idx++]}))
  const final=await api.readView(31,view.item,null,()=>true,(partial,loadingMore)=>{
    snapshots.push({count:partial.rows.items.length,loadingMore,hasNext:!!partial.rows.next_cursor})
  })
  assert.deepEqual(snapshots,[
    {count:3,loadingMore:true,hasNext:true},
    {count:6,loadingMore:true,hasNext:true},
  ])
  assert.equal(final.rows.items.length,rows.length)
  assert.equal(final.rows.next_cursor,null)

  // Page 2 marked integrity='invalid' must be rejected and never merged.
  let p2Calls=0
  await connect(()=>ok({...view,
    item:{...view.item,integrity:p2Calls++===0?'valid':'invalid'},
    rows:p2Calls===1?{items:rows.slice(0,3),next_cursor:c1}:{items:rows.slice(3,6),next_cursor:null}}))
  await assert.rejects(api.readView(31,view.item,null,()=>true),/研究分页版本/)

  // Page 1 marked integrity='invalid' with a cursor stops immediately without emitting progress or fetching page 2.
  let p1Calls=0,progressCount=0
  await connect(()=>{p1Calls++;return ok({...view,item:{...view.item,integrity:'invalid'},rows:{items:rows.slice(0,3),next_cursor:c1}})})
  const invalidView=await api.readView(31,view.item,null,()=>true,()=>{progressCount++})
  assert.equal(invalidView.item.integrity,'invalid')
  assert.equal(p1Calls,1)
  assert.equal(progressCount,0)
})

test('shared study schema stays synchronized and validates the new optional fields at IPC',async()=>{
  const {readFile}=await import('node:fs/promises')
  const read=async path=>JSON.parse(await readFile(new URL(path,import.meta.url),'utf8'))
  const schema=await read('./fixtures/study_v1/contract.json')
  assert.deepEqual(schema,await read('../../src/tm1/applications/worker/study_v1.json'))
  assert.ok(schema.Smoothness&&schema.Save&&schema.Sample)
  const cont=await read('../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json')
  const sent=[]
  await connect((_,{request:r})=>{sent.push(r);return ok({...snap,kind:r.task.kind,job:{...job,request_id:r.request_id}})})
  await api.study(31,intent(cont))
  const off=structuredClone(cont)
  delete off.request.task.smoothness
  await api.study(31,intent(off))
  assert.equal('smoothness' in sent[1].task,false)
  for(const x of [null,{},{kind:'spline_gradient_v1'},{kind:'spline_gradient_v1',max_grad_L:-1},
    {kind:'spline_gradient_v1',max_grad_t:0},{kind:'spline_gradient_v1',max_grad_L:Infinity}]){
    const bad=structuredClone(cont)
    bad.request.task.smoothness=x
    await assert.rejects(api.study(31,intent(bad)))
  }
  for(const patch of [{route:'legacy'},{sampling:'cell_centres'},{min_wall_mm:0},{implicit_counts:[3,1,2]},{extrusion_depth_mm:null}]){
    const bad=structuredClone(p)
    Object.assign(bad.request.task.sample,patch)
    await assert.rejects(api.study(31,intent(bad)))
  }
  const full=structuredClone(q)
  delete full.request.task.nodes
  Object.assign(full.request.task,{mode:'full_3d',evaluation:'full_3d',template_config:base.config,
    envelopes_m:[[.06,.03,.03]],coarse_grid:[8,6,4],fine_grid:[12,9,6]})
  await api.study(31,intent(full))
  assert.equal(sent.length,3)
})

test('audit failures carry closed scalar evidence and no publishable result',async()=>{
  const {default:schema}=await import('./fixtures/study_v1/contract.json',{with:{type:'json'}})
  const {default:examples}=await import('./fixtures/study_v1/examples.json',{with:{type:'json'}})
  const {createElement}=await import('react')
  const {renderToStaticMarkup}=await import('react-dom/server')
  const {BuildFailure}=await load('study/NtopBuild.tsx')
  let error
  await connect(()=>ok({...snap,kind:'ntop_build',state:'failed',settled:true,original_request_id:job.request_id,actions:[],result:null,error}))
  const read=()=>api.study(31,{op:'status',job})
  for(const failure of examples.ntop_failures){
    error={...failure,message_zh:'private'}
    const d=error.details
    assert.ok(d.metric?schema.NtopProbeMetric.split('|').includes(d.metric):schema.NtopVolumeCondition.split('|').includes(d.condition))
    const frame=await read()
    assert.equal(frame.result,null)
    const html=renderToStaticMarkup(createElement(BuildFailure,{error:new api.StudyError(frame.error)}))
    assert.ok(html.includes(d.metric?'第 '+d.row_index+' 行（0 起）':d.condition==='count'?'应有 3 个，实有 2 个':'体积闭合相对误差'))
    assert.doesNotMatch(html,/private|打开所在文件夹/)
    if(d.metric)assert.match(html,/相位偏差 .*实测 0.02，须小于 0.01/)
    for(const extra of [{path:'private'}, {observed:Infinity}, {row_index:-1}, {raw:'CSV'}, {metric:'unrecognized'}]){
      error={...failure,details:{...d,...extra}}
      await assert.rejects(read())
    }
  }
  assert.ok(schema.NtopError.split('|').includes('io'))
  for(const staging of ['.tm1-wrong','path/name','..','unverified/dir']){
    error={code:'io',staging}
    await assert.rejects(read())
  }
})

test('notebook IPC shapes, forbidden generic tasks and the ordered receipt vector',async()=>{
  const {readFile}=await import('node:fs/promises')
  const {createHash}=await import('node:crypto')
  const read=async path=>JSON.parse(await readFile(new URL(path,import.meta.url),'utf8'))
  const schema=await read('./fixtures/study_v1/contract.json')
  const examples=await read('./fixtures/study_v1/examples.json')
  const fixture=name=>read('../../tests/python/worker/fixtures/study_v1/'+name+'.json')
  for(const name of ['ntop_check','ntop_build','ntop_build_receipt','ntop_build_ack'])
    assert.deepEqual(examples[name],await fixture(name))
  for(const name of ['caps','caps_no_bo'])assert.deepEqual((await fixture(name)).data.ntop_build_v1,examples.caps.ntop_build_v1)
  let calls=0
  await connect(()=>{calls++})
  for(const [kind,spec] of [['ntop_check','NtopCheck'],['ntop_build','NtopBuild']]){
    const {v,request_id,...task}=examples[kind].request
    assert.equal(v,1)
    const fields={...schema[spec]}
    delete fields.v
    delete fields.request_id
    assert.deepEqual(schema.Task['@kind'][kind],fields)
    await assert.rejects(api.study(31,{op:'submit',request_id,task:{kind,...task}}))
  }
  for(const op of ['ntop_bind','ntop_publish_ack','ntop_recover'])await assert.rejects(api.study(31,{op}))
  assert.equal(calls,0)
  const {rows,content_sha256,receipt_bytes}=examples.ntop_tree_vector
  const hash=bytes=>createHash('sha256').update(bytes).digest('hex')
  const receipt=examples.ntop_build_receipt.value
  const ack=examples.ntop_build_ack.request
  assert.deepEqual(rows.slice(-6).map(r=>r[1]),['model.ntop','probe_values.csv','output.json','inputs.json','job_probes.csv','build_receipt.json'])
  assert.equal(hash(JSON.stringify(rows.slice(0,-1))),content_sha256)
  assert.equal(hash(receipt_bytes),receipt.receipt_sha256)
  assert.equal(hash(JSON.stringify(rows)),receipt.tree_sha256)
  assert.notEqual(hash(JSON.stringify(rows.toReversed())),receipt.tree_sha256)
  for(const k of ['tree_sha256','receipt_sha256','provenance_sha256','execution_sha256','plan_sha256'])
    assert.equal(receipt[k],ack[k])
  assert.equal(ack.job.request_id,receipt.request_id)
})
