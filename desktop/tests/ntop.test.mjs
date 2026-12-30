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
  for(const label of ['全域体素检查','实测最小法向厚度','旧版统一下界','最小对壁间隙','可达半径下界','雅可比','孤岛','对侧暴露','加密复核',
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

const P=await load('study/projection.ts')
const {qc,check,checking,build,caps}=fixtures()
const capability=caps.ntop_build_v1
test('notebook admission is stricter than saving the original package',()=>{
  assert.ok(P.canBuild(preview))
  const screened={...preview,stamp:{...preview.stamp,source:{kind:'candidate',pick:{...pick,grid:'screening',variant:'screening'}}}}
  assert.equal(P.canBuild(screened),false)
  for(const altered of [{...preview,sample:{...preview.sample,route:'legacy'}},...[
    {coverage:'screening'},{wall:{...qc.wall,certified:1}},{wall:{...qc.wall,certified:false}},
    {continuous_topology:{certified:false}},{continuous_topology:null}].map(change=>({...preview,qc:{...qc,...change}}))]){
    assert.ok(P.canPublish(altered))
    assert.equal(P.canBuild(altered),false)
  }
  for(const key of ['unresolved','failures'])assert.equal(P.canBuild({...preview,qc:{...qc,[key]:['blocked']}}),false)
  assert.ok(P.canBuild({...preview,qc}))
  assert.equal(P.canBuild({...preview,expires_utc:new Date(0).toISOString()}),false)
  assert.equal(P.supportsBuild(undefined),false)
  assert.equal(P.supportsBuild({...capability,stages:[]}),false)
  assert.equal(P.supportsBuild({...capability,modes:['remote']}),true)
})

test('check binds policy, target and preview and rejects additional fields and expired tickets',()=>{
  const valid=(changes={},request=checking,plan=preview)=>P.validCheckResult({...check,...changes},request,plan,capability)
  assert.equal(valid(),true)
  for(const changes of [{extra:1},{check_id:1},{mode:'local'},{stage:'phase_ntop'},{topology:'Diamond'},
    {target:{stage:'shell_ntop',t_shell_mm:2}},{target:{...check.target,extra:true}},{template_verified:1},
    {template:'../local.ntop'},{schema_verified:false},{policy_sha256:'1'.repeat(64)},{transfer_sha256:null},
    {plan_K:Infinity},{template_K:12},{execution_sha256:'X'.repeat(64)},{expires_utc:new Date(0).toISOString()},
    {expires_utc:new Date(Date.now()+400000).toISOString()}])assert.equal(valid(changes),false,JSON.stringify(changes))
  assert.equal(valid({},{...checking,plan_sha256:'0'.repeat(64)}),false)
  assert.equal(valid({},checking,{...preview,expires_utc:new Date(Date.now()+60000).toISOString()}),false)
  const local={...check,mode:'local'}
  delete local.transfer_sha256
  assert.ok(P.validCheckResult(local,{...checking,mode:'local'},preview,capability))
})

test('closed 3/5 volume receipts bind the original request and use strict phase and inclusive gradient limits',()=>{
  const valid=(change={},id=build.request_id,plan=preview.plan_sha256)=>P.validBuildReceipt({...build,...change},id,plan,P.buildEvidence(check,preview))
  assert.ok(valid())
  const prior={...P.buildEvidence(check,preview),delivery:build}
  for(const key of ['tree_sha256','receipt_sha256','provenance_sha256']){
    assert.equal(P.validBuildReceipt({...build,[key]:'0'.repeat(64)},build.request_id,undefined,prior),false)
  }
  for(const count of [8,15,16]){
    const probes={...build.probes,count,max_phase_rad:.00999,max_grad_rel:.01,max_surface_frac:.02,max_xyz_mm:.0001,
      max_error_rows:{xyz:0,gradient:0,phase:count-1,surface:1}}
    assert.ok(valid({probes,closure_rel:.005}))
    for(const bad of [{count:0},{count:true},{diagnostics:0},{passed:false},{foot_points:null},{max_phase_rad:.01},
      {max_xyz_mm:NaN},{max_xyz_mm:.000101},{max_grad_rel:.01001},{max_surface_frac:.020001},{max_phase_rad:-1},
      {max_error_rows:{...probes.max_error_rows,phase:count}},{max_error_rows:{...probes.max_error_rows,x:0}},{extra:1}]){
      assert.equal(valid({probes:{...probes,...bad}}),false)
    }
  }
  for(const bad of [{request_id:job.request_id},{volumes_mm3:[1,2,3]},{volumes_mm3:[1,2,3,4,NaN]},{volumes_mm3:[1,2,3,4,0]},
    {volumes_mm3:[1,2,3,4,-1]},{volumes_mm3:[1,2,3,4,5,6]},{closure_rel:.0050001},{closure_rel:Infinity},{mode:'local'},
    {execution_sha256:preview.plan_sha256},{reveal_token:'path'},{folder_label:'folder'},{warnings_zh:['changed']},{model_bytes:true},
    {t_shell_mm:.2},{bundle_count:15},{receipt_sha256:null},{extra:1}]){
    assert.equal(valid(bad),false,JSON.stringify(bad))
  }
  const bare={...build,stage:'phase_ntop',volumes_mm3:[20,30,50]}
  assert.equal(P.validBuildReceipt(bare,bare.request_id),false)
  delete bare.t_shell_mm
  assert.equal(P.validBuildReceipt(bare,bare.request_id),true)
  assert.equal(P.validBuildReceipt(bare,bare.request_id,'0'.repeat(64)),false)
  assert.equal(P.validBuildReceipt({...bare,volumes_mm3:build.volumes_mm3},bare.request_id),false)
})

test('privileged commands keep configuration native, omit unused fields and accept only the bound job',async()=>{
  const calls=[]
  const profile={profile_id:checking.profile_id,mode:'remote',configured:true,credential_present:true,label:'远程工位（HTTPS）',revision:3}
  const job={job_id:check.check_id,request_id:checking.request_id}
  const frame={...snap,actions:['cancel'],job,kind:'ntop_check',progress:{phase:'checking'}}
  const buildRequest={...checking,request_id:build.request_id,check_id:check.check_id,execution_sha256:check.execution_sha256,
    confirmed_transfer_sha256:check.transfer_sha256}
  const accepted={...frame,kind:'ntop_build',job:{...job,request_id:build.request_id},original_request_id:build.request_id}
  const recover={request_id:build.request_id,action:'inspect'}
  const view={request_id:build.request_id,job:accepted.job,mode:'remote',profile_id:checking.profile_id,code:'submit_unknown',pending:true,state:'failed'}
  const data=[profile,null,frame,null,accepted,view,null,{...accepted,job},{...accepted,original_request_id:job.request_id}]
  await connect((cmd,args)=>{calls.push([cmd,args]);return {ok:true,v:1,data:data.shift()}})
  const config={mode:'remote',action:'inspect'}
  assert.deepEqual(await api.ntopConfigure(31,config),profile)
  assert.equal(await api.ntopConfigure(31,{...config,action:'credential',profile_id:profile.profile_id}),null)
  assert.equal((await api.ntopCheck(31,checking)).kind,'ntop_check')
  assert.equal(await api.ntopBuild(31,{...buildRequest,request_id:crypto.randomUUID()}),null)
  assert.deepEqual(await api.ntopBuild(31,buildRequest),accepted)
  assert.deepEqual(await api.ntopRecover(31,recover),view)
  assert.equal(await api.ntopRecover(31,{...recover,action:'fetch'}),null)
  assert.deepEqual((await api.ntopRecover(31,{...recover,action:'cancel'})).job,job)
  await assert.rejects(api.ntopRecover(31,{...recover,action:'reconcile'}))
  assert.deepEqual(calls.map(([cmd])=>cmd),['ntop_configure','ntop_configure','ntop_check','ntop_build','ntop_build','ntop_recover','ntop_recover','ntop_recover','ntop_recover'])
  assert.deepEqual(calls[0][1],{generation:31,request:{v:1,...config}})
  assert.deepEqual(calls[4][1],{generation:31,request:{v:1,...buildRequest}})
  for(const key of ['path','command','origin','token','exe','url','templates_dir'])await assert.rejects(api.ntopConfigure(31,{...config,[key]:'forbidden'}))
  for(const op of ['ntop_check','ntop_build','ntop_recover','ntop_bind','ntop_publish_ack']){
    await assert.rejects(api.study(31,{op}))
    await assert.rejects(api.study(31,{op:'submit',request_id:job.request_id,task:{kind:op}}))
  }
  await assert.rejects(api.ntopConfigure(31,{...config,action:'choose_exe'}))
  await assert.rejects(api.ntopConfigure(31,{...config,profile_id:null}))
  for(const v of [0,.2,-2,NaN,Infinity,'1.5',null])await assert.rejects(api.ntopCheck(31,{...checking,target:{stage:'shell_ntop',t_shell_mm:v}}))
  await assert.rejects(api.ntopBuild(31,{...buildRequest,mode:'local'}))
  await assert.rejects(api.ntopBuild(31,{...buildRequest,confirmed_transfer_sha256:null}))
  await assert.rejects(api.ntopRecover(31,{...recover,recovery_id:job.request_id}))
  assert.equal(calls.length,9)
})

test('new geometry evidence distinguishes rejoining, clipped solids and unresolved coverage',async()=>{
  const {GeometryQuality}=await load('study/GeometryQuality.tsx')
  const {createElement}=await import('react')
  const {renderToStaticMarkup}=await import('react-dom/server')
  const render=qc=>renderToStaticMarkup(createElement(GeometryQuality,{plan:{...preview,qc}}))
  const html=render(qc)
  for(const term of ['法向分离已证明','局部切球证明','最差切球余量下界 0.024','工艺门槛','主相重连','独立裁切','2 → 4 → 8',
    '整盒全域连续拓扑','物理面正面积见证','3,700','S 相 2','选择性封堵'])assert.ok(html.includes(term),term)
  assert.match(html,/class="st-ok">法向分离已证明/)
  assert.match(render({...qc,continuous_topology:{...qc.continuous_topology,certified:false,reason:'cover_depth'}}),/细分深度已达上限/)
  assert.doesNotMatch(render(preview.qc),/整盒全域连续拓扑/)
  for(const missing of [0,1,null]){
    const graph=qc.continuous_topology
    const content=render({...qc,continuous_topology:{...graph,certified:missing===null,
      openings:graph.openings.filter(o=>o.port_index!==missing).reverse()}})
    let at=-1
    preview.ports.forEach((p,i)=>{
      const title='开口 '+(i+1)+' · '+p.side+' '+(p.role==='inlet'?'入口':'出口')+' · '+
        p.face[0]+(p.face.endsWith('max')?' 最大面':' 最小面')+' · '
      const pos=content.indexOf(title+(i===missing?'缺少连续开口见证':'分量 '+(i+5)))
      assert.ok(pos>at,title)
      assert.ok(content.indexOf(title+'本侧')>pos)
      at=pos
    })
    assert.equal(content.split('缺少连续开口见证').length,missing===null?1:2)
  }
})
