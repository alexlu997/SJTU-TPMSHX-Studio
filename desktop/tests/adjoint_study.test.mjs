import assert from 'node:assert/strict'
import {test} from 'node:test'
import {createHash,randomUUID} from 'node:crypto'
import {createElement} from 'react'
import {renderToStaticMarkup} from 'react-dom/server'
import {fixtures} from './fixtures/study_v1/mock.mjs'
import {load,connect} from './fixtures/study_v1/server.mjs'

const [P,S,API,F,L,UI,Opt,PV,N,B,W]=await Promise.all([
  'projection.ts','state.ts','api.ts','designFields.ts','StudyLattice.tsx','AdjointStudy.tsx',
  'Optimization.tsx','Paraview.tsx','NtopDialog.tsx','NtopBuild.tsx','StudyWorkspace.tsx'
].map(path=>load('study/'+path)))
const render=(component,props)=>renderToStaticMarkup(createElement(component,props))
const ok=data=>({v:1,ok:true,data})
const sha=c=>c.repeat(64)
const generation=31
const defaults={grid:[12,8,8],inlet_mode:'mass',field_spec:{n_ctrl_x:4,n_ctrl_y:4,n_ctrl_z:4,
  symmetric_y:false,spline_order:1,L_bounds:[7.02,7.6],t_bounds:[.405,.499]},
  smoothness:{kind:'spline_gradient_v1',max_grad_L:.035,max_grad_t:.005},
  adjoint:{initial_mm:[7.251,.48],min_wall_mm:.405,filter_radius_m:[.008,.006],smooth_weight:.002,penalty:2,
    pressure_factor:[1,1],steps:3,max_evaluations:32,branch_policy:'reject',qc:'on_demand'}}
const caps={enabled:true,phase_v2:true,trace:true,readonly_design:true,research_handoff:true,
  topologies:['Gyroid','Diamond'],fluids:['air','water','sco2','co2'],inlet_modes:['mass','velocity'],
  default_settings:defaults,limits:{control_axis:32,decision_dim:1024,adjoint_max_cells:3456,
    adjoint_max_flow_dof_per_side:14000,adjoint_max_total_dof:38000,adjoint_max_steps:20,adjoint_max_evaluations:128}}
function baseline([Nx,Ny,Nz]=defaults.grid){
  const {base}=fixtures()
  const {solver,geometry,fluid_A,fluid_B}=base.config
  Object.assign(solver,{Nx,Ny,Nz})
  Object.assign(geometry,{tpms:'Gyroid',delta_levelset:0})
  Object.assign(fluid_A,{type:'air',mass_flow_kg_s:.004})
  Object.assign(fluid_B,{type:'water',mass_flow_kg_s:.06})
  return base
}
const task=(fields={},base=baseline(),ability=caps)=>P.adjointTask({...P.adjointInput(defaults),...fields},base,ability)
const future=()=>new Date(Date.now()+60_000).toISOString()
const ref=fixtures().ref,attempt_id=ref.attempt_id
const job={request_id:randomUUID(),job_id:randomUUID()}
function row(seq){
  return {source:'geometry_surrogate_v1',seq,step:seq-1,evaluation:seq*2-1,backtracks:seq-1,
    control_sha256:sha(String(seq%10)),sampled_sha256:sha('a'),Q_adv_A_W:95+seq,Q_adv_B_W:-95-seq,
    T_out_A_K:326,T_out_B_K:320,dP_A_Pa:3600,dP_B_Pa:310,pressure_residuals:[-.02,.03],
    max_grad_L:.02,max_grad_t:.002,node_distance_mm:[.125,.02],df_side:'right',df_crossings:1,snap_changes:2,
    df_patches:[{L_mm:[7,8],t_mm:[.4,.5],cells:768}],elapsed_ms:1234,replay_defect:1e-10,
    iterations_by_rhs:{Q_adv_A:6,dP_A:5,dP_B:7},linear_residual:1e-12,merit:-1,heat_objective:-1,
    penalties:{smooth:0,pressure:0},active_fingerprint:'4',branch_fingerprint:'5',
    metrics:{Q_adv_A:95+seq,Q_adv_B:-95-seq,dP_A:3600,dP_B:310,T_out_A:326,T_out_B:320},feasible:false}
}
const page=(seq,watermark=4,has_more=false)=>({attempt_id,rows:seq.map(row),watermark,last_committed_seq:watermark,has_more})
const ticket=(index=1)=>({pick:{key:{ref,index,row_sha256:sha(index?'b':'a')},condition_id:'base',variant:'field',grid:'coarse'},
  study_token:sha('c'),config_sha256:sha('d'),result_id:randomUUID(),expires_utc:future(),
  read_capabilities:{export_field_block:true,export_field_group:true,export_study_mesh:true,cached_quality:true}})
function target(t){
  const {pick,result_id,config_sha256}=t
  const {index}=pick.key
  return S.viewerTarget({row:{key:pick.key,role:index?'candidate':'baseline',source:'official',topology:'Gyroid',
    label_zh:index?'候选':'基线',result_id,config_sha256,source_step:index*3,sampled_sha256:sha('a'),control_sha256:row(index*3+1).control_sha256},
    choices:[{pick,read:{enabled:true}}],metrics:[{...pick,result_id,shape:[12,8,8],metrics:[
      {key:'Q_adv_A_W',unit:'W',value:100+index},{key:'dP_A_Pa',unit:'Pa',value:1500+index},
      {key:'dP_B_Pa',unit:'Pa',value:330+index}]}],inlet_mass_kg_s:{A:.004,B:.06+index*.001}},pick)
}
const live=()=>true

test('adjoint projects only the frozen branch, 128 decisions, three steps and two inlet modes',()=>{
  const base=baseline(),a=task({},base)
  assert.deepEqual(a,{kind:'adjoint',base,topology:'Gyroid',field_spec:defaults.field_spec,smoothness:defaults.smoothness,adjoint:defaults.adjoint})
  assert.equal(2*a.field_spec.n_ctrl_x*a.field_spec.n_ctrl_y*a.field_spec.n_ctrl_z,128)
  const before=structuredClone(base)
  for(const type of caps.fluids){
    const next=structuredClone(base)
    Object.assign(next.config.fluid_B,{type,u_mps:1.5,mass_flow_kg_s:null})
    const b=task({qc:'after_solve',branch_policy:'one_sided',max_grad_t:''},next)
    assert.equal(b.base.config.fluid_B.type,type)
    assert.equal(b.base.config.fluid_B.u_mps,1.5)
    assert.deepEqual(b.smoothness,{kind:'spline_gradient_v1',max_grad_L:.035})
  }
  assert.deepEqual(base,before)
  assert.throws(()=>task({},base,{...caps,enabled:false,reason_zh:'插件未启用'}),/插件未启用/)
  assert.throws(()=>task({qc:'after_solve'},base,{...caps,phase_v2:false}))
  assert.throws(()=>task({},base,{...caps,fluids:['air']}))
})

test('adjoint caps 3456 cells, per-axis counts, 1024 decisions, 20 steps and evaluation budget',()=>{
  const edge=baseline([24,12,12])
  const fields={n_ctrl_x:'8',n_ctrl_y:'8',n_ctrl_z:'8',steps:'20',max_evaluations:'128'}
  assert.equal(task(fields,edge).adjoint.steps,20)
  assert.throws(()=>task(fields,baseline([25,12,12])),/单元/)
  assert.throws(()=>task({...fields,n_ctrl_x:'9'},edge),/维/)
  assert.throws(()=>task({n_ctrl_x:'13'}),/网格轴/)
  assert.throws(()=>task({},baseline([12,8,1])))
  assert.throws(()=>task({},edge,{...caps,limits:{...caps.limits,adjoint_max_cells:768}}))
  for(const bad of [{steps:'0'},{steps:'21'},{steps:'1.5'},{max_evaluations:'3'},{max_evaluations:'129'},
    {n_ctrl_x:'1'},{pressure_A:'.99'},{pressure_B:'0.8'},{initial_L:'7.02'},{min_wall_mm:'.48'},
    {initial_t:'.499'},{L_min:'3.99'},{t_max:'.61'},{radius_L:'0'},{penalty:'0'},{smooth_weight:'-1'},
    {max_grad_L:'',max_grad_t:''},{max_grad_L:'NaN'},{branch_policy:'auto'},{qc:'ignore'},
    {method:'bo'},{goal:'pareto_q_dp'},{conditions:'[]'},{search:'{}'},{symmetric_y:'1'}])
    assert.throws(()=>task(bad,edge),undefined,JSON.stringify(bad))
})

test('adjoint is independent of BO and discloses a disabled capability without showing search inputs',()=>{
  const fx=fixtures(),study={state:{generation}}
  fx.caps.features.bo={enabled:false,reason_zh:'未安装 PyTorch'}
  const picker=adjoint=>render(Opt.Optimization,{study,caps:{...fx.caps,adjoint}})
  assert.match(picker(caps),/<option value="adjoint">伴随优化（Adjoint）/)
  const disabled=picker({...caps,enabled:false,reason_zh:'求解器不支持此功能'})
  assert.match(disabled,/disabled=""[^>]*value="adjoint"|value="adjoint"[^>]*disabled=""/)
  assert.match(disabled,/求解器不支持此功能/)
  const form=render(UI.AdjointForm,{study,caps})
  assert.match(form,/12 × 8 × 8/)
  assert.match(form,/代理迭代优化 \+ 两次官方全求解复算/)
  assert.match(form,/128 \/ 1,024 维/)
  assert.match(form,/32 次/)
  assert.match(form,/严格拒绝时.*不取单侧导数，不跨 DF 分片/)
  const explicit=render(UI.AdjointForm,{study,caps:{...caps,default_settings:{...defaults,
    adjoint:{...defaults.adjoint,branch_policy:'one_sided'}}}})
  assert.match(explicit,/DF 右单侧导数，允许跨片并重置曲率/)
  assert.doesNotMatch(form,/Sobol|Pareto|qLog|PyTorch|n_init|q_batch/)
})

test('nonsmooth terminal retains the physical reason and explicit policy hint',async()=>{
  const reason='焓重构阶段 B 侧在 enthalpy_minmod 遇到非光滑分支，活动裕量 0。请显式选择单侧分支策略。'
  const issue={code:'nonsmooth',message_zh:reason,field:null,retryable:false,current_revision:null,
    nonsmooth:{stage:'enthalpy',branch:'enthalpy_minmod',side:'B',active_margin:0,branch_policy:'reject'}}
  await connect(()=>ok({kind:'adjoint',job,seq:2,settled:true,state:'failed',error:issue}))
  const snap=await API.study(generation,{op:'status',job})
  assert.deepEqual(snap.error,issue)
  assert.equal(API.message(new API.StudyError(snap.error)),'nonsmooth · '+reason)
})

test('study API rejects stray branch fields before dispatching a valid adjoint task',async()=>{
  const a=task(),calls=[]
  await connect((name,{request})=>{calls.push([name,request]);return ok({kind:'adjoint',job,seq:1,settled:false})})
  const submit=task=>API.study(generation,{op:'submit',request_id:job.request_id,task})
  for(const bad of [{...a,conditions:null},{...a,search:{}},{...a,objective_mode:'min_mass'},
    {...a,adjoint:{...a.adjoint,x_decision:[1]}},{...a,field_spec:{...a.field_spec,symmetric_y:true}},
    {...a,smoothness:{...a.smoothness,mode:'rough'}},{...a,adjoint:{...a.adjoint,pressure_factor:[1,.9]}}])
    await assert.rejects(submit(bad))
  assert.equal(calls.length,0)
  await submit(a)
  assert.deepEqual(calls,[['study',{v:1,op:'submit',request_id:job.request_id,task:a}]])
})

test('accepted rows merge by attempt and contiguous seq despite repeats and reversed pages',()=>{
  const gap=S.mergeTrace(S.emptyTrace(attempt_id),page([4,1,3,3]))
  assert.equal(gap.through,1)
  const done=S.mergeTrace(gap,page([3,2,1],3))
  assert.equal(done.watermark,4)
  assert.equal(done.through,4)
  assert.deepEqual(done.rows.map(x=>x.seq),[1,2,3,4])
  assert.throws(()=>S.mergeTrace(done,{...page([1]),attempt_id:randomUUID()}))
  assert.throws(()=>S.mergeTrace(done,{...page([]),rows:[{...row(1),Q_adv_A_W:0}]}))
  assert.throws(()=>S.mergeTrace(done,page([5])))
  assert.throws(()=>S.mergeTrace(done,{...page([]),rows:[{...row(2),step:8}]}))
  assert.equal(S.emptyTrace(randomUUID()).rows.length,0)
})

test('heartbeat jump fills holes through a rising watermark and never admits a stale page',async()=>{
  const requests=[],seen=[]
  const pages=[page([3,1],4,true),page([2,3],5,true),page([5,4],5)]
  await S.readTracePages(S.emptyTrace(attempt_id),3,async after=>{requests.push(after);return pages.shift()},live,t=>seen.push(t.through))
  assert.deepEqual(requests,[0,1,3])
  assert.deepEqual(seen,[1,3,5])
  let active=true
  await S.readTracePages(S.emptyTrace(attempt_id),2,async()=>{active=false;return page([1,2],2)},()=>active,()=>assert.fail('late page'))
  await assert.rejects(S.readTracePages(S.emptyTrace(attempt_id),2,async()=>page([2],2),live,()=>{}),/断层/)
  assert.equal(S.pollDelayMs('adjoint',true,0),350)
})

test('study.trace accepts job or ref exclusively and keeps proxy rows out of official evidence',async()=>{
  let response=page([1,2],2)
  await connect(()=>ok(response))
  const trace=source=>API.study(generation,{op:'trace',after_seq:0,limit:16,...source})
  assert.equal((await trace({job})).rows.length,2)
  assert.equal((await trace({ref})).last_committed_seq,2)
  for(const bad of [{job,ref},{ref,limit:65},{ref,after_seq:-1},{job,x_decision:[]},{}])await assert.rejects(trace(bad))
  for(const bad of [{attempt_id:randomUUID()},{last_committed_seq:3},{rows:[{...row(1),df_side:'left'}]},
    {rows:[{...row(1),df_side:null}]},{rows:[{...row(1),result_id:randomUUID()}]},
    {rows:[{...row(1),x_decision:[1]}]},{rows:[{...row(1),source:'official'}]},
    {rows:[{...row(1),iterations_by_rhs:null}]},{rows:[{...row(1),iterations_by_rhs:{}}]},
    {rows:[{...row(1),metrics:{}}]},{rows:[{...row(1),metrics:{...row(1).metrics,Q_adv_A:0}}]},
    {rows:[{...row(1),branch_fingerprint:5}]}]){
    response={...page([1],1),...bad}
    await assert.rejects(trace({ref}))
  }
})

test('running write, independent history and editor survive stale viewer generations and picks',()=>{
  const t=ticket(),targets=[target(t)],editorBinding={source:{pick:t.pick}}
  let state={...S.initial,generation,live:true,editorBinding}
  const event=(type,fields)=>({type,generation,...fields})
  const frame=seq=>event('frame',{job,value:{job,seq,kind:'adjoint',settled:false}})
  state=S.reducer(state,frame(1))
  state=S.reducer(state,event('view',{tab:'optimization',view:{projection_ref:ref},openSeq:10,loadingRows:false}))
  assert.equal(state.live,false)
  assert.equal(state.historySelection.ref,ref)
  state=S.reducer(state,event('viewer',{targets,viewerEpoch:2}))
  const tickets=(ticket,viewerEpoch=2)=>event('tickets',{viewerEpoch,tickets:[ticket]})
  for(const stale of [tickets(t,1),{...tickets(t),generation:32},tickets({...t,result_id:randomUUID()}),
    tickets({...t,config_sha256:sha('e')}),tickets({...t,pick:ticket(0).pick}),event('viewer_error',{error:'旧错误',viewerEpoch:1})])
    assert.equal(S.reducer(state,stale),state)
  state=S.reducer(state,tickets(t))
  const reading=state.historySelection
  state=S.reducer(state,frame(2))
  assert.equal(state.liveJob,job)
  assert.equal(state.snap.seq,2)
  assert.equal(state.historySelection,reading)
  assert.equal(state.viewerSelection.tickets[0],t)
  assert.equal(state.editorBinding,editorBinding)
  state=S.reducer(state,event('return_to_task',{tab:'optimization'}))
  assert.equal(state.viewerSelection,undefined)
  assert.equal(state.live,true)
  assert.equal(S.reducer(state,tickets(t)),state)
})

test('open_design is read-only, checks identity and abandons an obsolete pair before opening its second half',async()=>{
  const a=ticket(0),b=ticket(),targets=[target(a),target(b)],requests=[]
  let result=a
  await connect((method,{request})=>{
    assert.equal(method,'study')
    assert.equal(request.op,'open_design')
    requests.push(request.pick)
    return ok(result)
  })
  assert.deepEqual(await S.readTickets(generation,[targets[0]],live),[a])
  for(result of [{...a,expires_utc:'2000-01-01'},{...a,read_capabilities:{...a.read_capabilities,load:true}},
    {...a,pick:b.pick},{...a,result_id:b.result_id},{...a,config_sha256:sha('a')}])
    await assert.rejects(S.readTickets(generation,[targets[0]],live))
  const pending=Promise.withResolvers()
  let active=true,calls=0
  await connect(()=>{calls++;return pending.promise})
  const late=S.readTickets(generation,targets,()=>active)
  active=false
  pending.resolve(ok(a))
  assert.equal(await late,undefined)
  assert.equal(calls,1)
  assert.equal(requests.length,6)
  assert.throws(()=>S.viewerTarget(targets[0].detail,b.pick))
})

test('field descriptors from stale epochs and unrelated results are discarded once without any draw',async()=>{
  const t=ticket(),viewer={tickets:[t],targets:[target(t)]},view={input:task()}
  for(const change of ['epoch','pick','result','descriptor','config']){
    let active=true
    const consumed=[]
    await connect((name,args)=>{
      if(name==='describe_study_field'){
        assert.equal(args.request.expected_result_id,t.result_id)
        if(change==='epoch')active=false
        return {available:true,source:'study',pick:change==='pick'?ticket(0).pick:t.pick,
          config_sha256:change==='config'?sha('0'):t.config_sha256,result_id:change==='result'?randomUUID():t.result_id,
          producer_job_id:job.job_id,result_sha256:sha('2'),metrics_sha256:sha('3'),
          descriptor:{resource_id:'block',job_id:job.job_id,result_id:change==='descriptor'?randomUUID():t.result_id}}
      }
      assert.equal(name,'fields')
      consumed.push([args.id,args.discard])
      return new ArrayBuffer()
    })
    await assert.rejects(L.readFrames(generation,viewer,view,()=>active),/已失效/)
    assert.deepEqual(consumed,[['block',true]])
  }
})

test('shared grid requires the same physical edges and a signed candidate minus baseline field',()=>{
  const a={shape:[2,1,1],axes:[[0,.3,1],[0,1],[0,1]],topology:'Gyroid',values:[Float64Array.of(330,320)]}
  const b={...a,values:[Float64Array.of(331,315)]}
  assert.deepEqual([...F.fieldDifference(a,b,0)],[1,-5])
  for(const invalid of [{shape:[1,2,1]},{topology:'Diamond'},{axes:[[0,.4,1],[0,1],[0,1]]}])
    assert.throws(()=>F.fieldDifference(a,{...b,...invalid},0),/不一致/)
  assert.throws(()=>F.fieldDifference(a,b,2))
})

test('control slices require the exact archived control lattice and never synthesize missing coordinates',()=>{
  const config={...defaults.field_spec,n_ctrl_x:2,n_ctrl_y:2,n_ctrl_z:2,
    x_decision:[...Array.from({length:8},(_,i)=>7+i*.01),...Array.from({length:8},(_,i)=>.41+i*.001)]}
  const binding={mode:'editable',domain_mm:[54,26,24],config:{zones:{enabled:true,axis:'continuous',config}}}
  const [l,t]=L.controlVolumes(binding)
  assert.deepEqual(Array.from(l.values),config.x_decision.slice(0,8))
  assert.deepEqual(Array.from(t.values),config.x_decision.slice(8))
  assert.deepEqual(Array.from(l.axes[0]),[0,27,54])
  assert.equal(L.controlVolumes({...binding,mode:'locked'}),undefined)
  assert.match(render(L.ControlSlices,{binding:{mode:'locked'}}),/VTR/)
  config.x_decision.pop()
  assert.equal(L.controlVolumes(binding),undefined)
})

test('acceptance chart plots two series with a 1.0 limit and only a bounded DF summary',()=>{
  const rows=page([1,2,3,4]).rows
  assert.deepEqual(P.pressureRatios(rows[0]),[.98,1.03])
  const html=render(UI.AcceptedTrace,{rows,task:task(),reset:true,restarts:2})
  assert.equal(html.match(/<circle /g).length,12)
  for(const term of ['上限 1.0','代理几何 · 区间摘要','不含空间位置','回退次数','重启 2 次','线性残差','回放缺陷',sha('4')])
    assert.ok(html.includes(term),term)
  assert.doesNotMatch(html,/ParaView|VTR|nTop|官方热场|已认证/)
  const details=[target(ticket(0)).detail,target(ticket()).detail]
  const comparison=render(UI.OfficialComparison,{details,rows})
  assert.match(comparison,/基线 #0.*候选 #1/)
  assert.match(comparison,/来源步 3/)
  assert.match(comparison,/入口质量流量/)
  assert.doesNotMatch(comparison,/未匹配/)
  details[1].row.control_sha256=sha('9')
  assert.match(render(UI.OfficialComparison,{details,rows}),/未匹配/)
})

test('pause waits for a safe checkpoint but does not lock out cancel',()=>{
  const snap={state:'running',kind:'adjoint',actions:['pause','cancel'],pause_requested:true}
  const study={state:{snap,control:'pause'},beat:{accepted_steps:2,max_steps:3,evaluations:12,max_evaluations:32},
    busy:true,pendingBuilds:[]}
  const bar=render(W.StudyBar,{study})
  assert.match(bar,/等待安全检查点/)
  assert.match(bar,/已接受 2\/3 步 · 已评估 12\/32 次/)
  assert.match(bar,/<button class="stop-action">/)
  snap.cancel_requested=true
  assert.match(render(W.StudyBar,{study}),/正在停止/)
  assert.doesNotMatch(render(W.StudyBar,{study}),/等待安全检查点/)
})

function cert(handoff='research_only'){
  const eligible=handoff==='ready',design=eligible?'eligible':'rejected',qc=handoff==='disabled'?'not_run':'warn'
  return {states:{recompute:'passed',comparison:'improved',physical:'passed',design,qc,handoff},
    design:{status:design,eligible,reasons:eligible?[]:['calibration_transfer','speed_extrapolation']},
    calibration_verified:true,evidence_sha256:{baseline:sha('a'),candidate:sha('b')},
    handoff_if_qc_passes:eligible?'ready':'research_only',watermark:eligible?null:'research_unqualified'}
}
async function plan(handoff='research_only',warning=true){
  const p=fixtures().preview,certification=cert(handoff)
  const {design,states,watermark}=certification
  if(!warning)states.qc='pass'
  const plan_sha256=sha('c'),warnings_zh=warning?['核对开口','核对最小壁厚']:[]
  const warning_sha256=await P.warningDigest(plan_sha256,warnings_zh)
  const stamp={...p.stamp,source:{kind:'candidate',pick:ticket().pick},role:'candidate',integrity:'result_verified',converged:true}
  return {...p,route:'phase_v2',stamp,certification,states,design,watermark,plan_sha256,expires_utc:future(),
    qc:{...p.qc,state:states.qc},warnings_zh,warning_sha256,...(watermark?{
      disclaimer_zh:'仅限离线研究，禁止直接用于制造或远端建模。',
      research_acknowledgment_sha256:await P.researchDigest(plan_sha256)}:{})}
}

test('four gates distinguish ready, rejected, unchecked, unresolved and pending publication',()=>{
  for(const [key,label] of Object.entries({disabled:'已禁用',research_only:'仅限研究级实验交接',ready:'可正式交接',
    pending:'待核对',published:'已发布'})){
    const c=cert(key)
    const layers=P.qualificationLayers(c)
    assert.equal(layers.length,4)
    assert.equal(layers[3].value,label)
    assert.equal(P.diagnosticOnly(c),key!=='ready')
    const html=render(UI.QualificationBadges,{cert:c})
    assert.match(html,/官方复算.*物理与设计资格.*几何检查.*交接状态/)
    if(key==='ready')assert.doesNotMatch(html,/research_unqualified/)
    else assert.match(html,/calibration_transfer、speed_extrapolation/)
  }
  for(const [qc,label] of Object.entries({not_run:'未检查',pass:'通过',warn:'警告',fail:'失败',unresolved:'未决'})){
    const c=cert();c.states.qc=qc
    assert.equal(P.qualificationLayers(c)[2].value,label)
  }
})

test('research-only candidate needs separate warning and plan-bound research digests in ResearchSave',async()=>{
  const p=await plan(),id=randomUUID(),w=p.warning_sha256,ack=p.research_acknowledgment_sha256
  const digest=v=>createHash('sha256').update(JSON.stringify(v)).digest('hex')
  assert.equal(ack,digest(['research_unqualified','phase_v2',p.plan_sha256]))
  assert.equal(w,digest([p.plan_sha256,p.warnings_zh]))
  assert.notEqual(w,ack)
  assert.ok(P.canPublish(p))
  for(const args of [[],[w],[ack,w],[undefined,ack],[w,w],[w,await P.researchDigest(sha('a'))]])
    assert.throws(()=>P.saveRequest(p,id,...args))
  const request=P.saveRequest(p,id,w,ack)
  assert.deepEqual(request,{request_id:id,plan_sha256:p.plan_sha256,preview_token:p.preview_token,
    route:'phase_v2',research_handoff:true,research_acknowledgment_sha256:ack,confirmed_warning_sha256:w})
  const calls=[]
  await connect((method,{request})=>{calls.push([method,request]);return ok(null)})
  for(const bad of [{route:'legacy'},{research_handoff:false},{plan_sha256:sha('a')},{confirmed_warning_sha256:ack},
    {research_acknowledgment_sha256:w},{mode:'remote'},{confirmed_transfer_sha256:ack}])
    await assert.rejects(API.save(generation,{...request,...bad}))
  await API.save(generation,request)
  assert.deepEqual(calls,[['ntop_save',{v:1,...request}]])
  const safe=await plan('research_only',false)
  assert.throws(()=>P.saveRequest(safe,id))
  assert.equal(Object.hasOwn(P.saveRequest(safe,id,undefined,ack),'confirmed_warning_sha256'),false)
  const ordinary=await plan('ready')
  assert.throws(()=>P.saveRequest(ordinary,id,w,ack))
  assert.equal(Object.hasOwn(P.saveRequest(ordinary,id,w),'research_handoff'),false)
})

test('research may never mount workstation controls or bypass QC, role, evidence or watermark checks',async()=>{
  const p=await plan()
  const html=render(N.ResearchNotice,{plan:p})
  assert.match(html,/research_unqualified.*calibration_transfer.*speed_extrapolation/)
  assert.ok(html.includes(p.disclaimer_zh))
  assert.equal(P.canBuild(p),false)
  assert.doesNotMatch(render(B.NtopBuild,{plan:p}),/远程工位|检查环境|已认证|<button/)
  for(const invalid of [{stamp:{...p.stamp,role:'baseline'}},{watermark:null},{disclaimer_zh:''},{export_allowed:false},
    {design:{...p.design,reasons:[]}},{research_acknowledgment_sha256:p.warning_sha256},
    {states:{...p.states,handoff:'ready'}},{certification:{...p.certification,calibration_verified:false}},
    {certification:{...p.certification,evidence_sha256:{candidate:sha('a')}}},{qc:{...p.qc,state:'unresolved'}},
    {qc:{...p.qc,export_allowed:false}},{expires_utc:'2001-01-01'}])
    assert.equal(P.canPublish({...p,...invalid}),false)
  assert.equal(P.canPublish(await plan('disabled')),false)
})

test('diagnostic_only is visible in both VTR panel and receipt with no other official export formats',()=>{
  const props={source:{kind:'study',expected_result_id:randomUUID()},official:'candidate',is3D:true,diagnostic_only:true}
  const html=render(PV.Paraview,props)
  assert.ok(html.includes(PV.diagnosticLabel))
  assert.match(html,/\.vtr.*胞元长度.*壁厚/)
  assert.doesNotMatch(html,/\.vtu|\.vti/)
  const receipt={label:'field.vtr',bytes:512,diagnostic_only:true,limitation_zh:'禁止制造'}
  assert.match(PV.savedStatus(receipt),/仅限研究诊断导出（设计资格未通过）.*禁止制造/)
  assert.doesNotMatch(PV.savedStatus({...receipt,diagnostic_only:false}),/仅限研究诊断导出/)
  assert.ok(PV.savedStatus({...receipt,diagnostic_only:false},true).includes(PV.diagnosticLabel))
})

function archived(tickets){
  const {view}=fixtures()
  return {...view,item:{...view.item,study_id:ref.study_id,revision:ref.revision,family:'adjoint',mode:'adjoint_q_dp',head:ref},
    input:task(),ref,projection_ref:ref,attempt_id,attempt_state:'completed',format:'optimization_adjoint_v1',
    last_committed_seq:4,trace_sha256:sha('a'),certification:cert('disabled'),points:[],search:null,
    rows:{items:tickets.map(t=>target(t).detail.row),next_cursor:null}}
}

test('archived view accepts official roles only, tied to the evidence hash and source step',async()=>{
  const view=archived([ticket(0),ticket()])
  const open=()=>API.readView(generation,view.item,attempt_id,live)
  await connect(()=>ok(view))
  assert.equal((await open()).rows.items.length,2)
  const first=view.rows.items[0]
  for(const bad of [{source:'geometry_surrogate_v1'},{role:'candidate'},{source_step:21},
    {key:{...first.key,row_sha256:sha('f')}},{result_id:null},{control_sha256:'invalid'}]){
    view.rows.items[0]={...first,...bad}
    await assert.rejects(open())
  }
  view.rows.items[0]=first
  view.search={method:'sobol'}
  await assert.rejects(open())
})

test('diagnostic VTR considers both the role and the combined design verdict',()=>{
  const c=cert('ready')
  c.design_by_role={baseline:{eligible:false},candidate:{eligible:true}}
  assert.equal(P.diagnosticOnly(c,'baseline'),true)
  assert.equal(P.diagnosticOnly(c,'candidate'),false)
  c.design.eligible=false
  assert.equal(P.diagnosticOnly(c,'candidate'),true)
})

test('useStudy keeps a live writer and both traces while opening history and retiring late reader tickets',async t=>{
  const {createRoot}=await import('react-dom/client')
  const {act}=await import('react')
  const previous=Object.fromEntries(['document','sessionStorage','HTMLIFrameElement','IS_REACT_ACT_ENVIRONMENT'].map(k=>[k,globalThis[k]]))
  class Element extends EventTarget{
    nodeType=1
    tagName='DIV'
    dataset={}
    ownerDocument=globalThis.document
  }
  globalThis.IS_REACT_ACT_ENVIRONMENT=true
  globalThis.HTMLIFrameElement=Element
  globalThis.document=Object.assign(new EventTarget(),{nodeType:9,defaultView:globalThis,createElement:()=>new Element()})
  document.documentElement=new Element()
  const store=new Map()
  globalThis.sessionStorage={setItem:(k,v)=>store.set(k,v),getItem:k=>store.get(k),removeItem:k=>store.delete(k)}
  const root=createRoot(new Element())
  t.after(async()=>{
    await act(()=>root.unmount())
    for(const [k,v] of Object.entries(previous))if(v===undefined)delete globalThis[k];else globalThis[k]=v
  })
  let study,running,writer,finish
  const session={generation,workspace_id:'study-test'}
  function Harness(){study=S.useStudy(session,true,false);return null}
  const tickets=[ticket(0),ticket()],history=archived(tickets)
  const fx=fixtures(),activeId=randomUUID(),ops=[]
  const first=Promise.withResolvers(),pause=Promise.withResolvers()
  const calls=[]
  const status=(seq,watermark,settled=false)=>ok({job:writer,seq,kind:'adjoint',settled,attempt_id:activeId,
    state:settled?'cancelled':'running',actions:settled?[]:['pause','cancel'],pause_requested:false,cancel_requested:settled,
    progress:{job:writer,attempt_id:activeId,last_committed_seq:watermark,accepted_steps:watermark-1,evaluations:watermark,
      max_steps:3,max_evaluations:32},result:null,error:null,warnings_zh:[]})
  await connect((name,{request:r})=>{
    assert.equal(name,'study')
    ops.push(r.op)
    switch(r.op){
      case 'caps':return ok({...fx.caps,owner:'idle',active:null,adjoint:caps})
      case 'list':return ok({items:[],next_cursor:null})
      case 'submit':writer={...job,request_id:r.request_id};return status(1,1)
      case 'status':return status(2,4)
      case 'trace':
        calls.push([r.job?'live':'history',r.after_seq])
        if(r.ref)return ok(page([1,2,3,4]))
        assert.deepEqual(r.job,writer)
        return ok({...(!r.after_seq?page([1],1):r.after_seq===1?page([2,4],4):page([3,4],4)),attempt_id:activeId})
      case 'open':return ok(history)
      case 'open_design':return r.pick.key.index===0?first.promise:ok(tickets[1])
      case 'control':
        assert.deepEqual(r.job,writer)
        return r.action==='pause'?pause.promise:status(4,4,true)
      default:assert.fail(r.op)
    }
  })
  const realTimer=globalThis.setTimeout
  const timers=[]
  t.mock.method(globalThis,'setTimeout',(callback,ms,...args)=>{
    if(ms!==350)return realTimer(callback,ms,...args)
    timers.push(callback)
    return 0
  })
  await act(()=>root.render(createElement(Harness)))
  await act(async()=>{running=study.run(task())})
  assert.equal(study.liveTrace.rows.length,1)
  await act(async()=>{await study.open(history.item)})
  assert.equal(study.historyTrace.rows.length,4)
  await act(async()=>{finish=study.previewDesign([target(tickets[0])])})
  const oldEpoch=study.state.viewerSelection.viewerEpoch
  await act(async()=>{await study.previewDesign([target(tickets[1])])})
  assert.equal(study.viewerIsCurrent(oldEpoch),false)
  await act(async()=>{first.resolve(ok(tickets[0]));await finish})
  assert.equal(study.state.viewerSelection.tickets[0],tickets[1])
  assert.equal(study.state.editorBinding,undefined)
  assert.equal(study.state.liveJob,writer)
  await assert.rejects(study.run(task()),/尚未结束/)
  await act(async()=>{timers.shift()()})
  assert.deepEqual(calls,[['live',0],['history',0],['live',1],['live',2]])
  assert.equal(study.liveTrace.rows.length,4)
  assert.equal(study.state.historySelection.ref,ref)
  assert.equal(study.state.viewerSelection.tickets[0],tickets[1])
  let waiting
  await act(async()=>{waiting=study.control('pause')})
  await act(async()=>{await study.control('cancel')})
  await act(async()=>{pause.resolve(status(3,4));await waiting;timers.shift()();await running})
  assert.equal(study.state.snap.state,'cancelled')
  assert.equal(study.state.liveJob,undefined)
  assert.equal(study.state.historySelection.ref,ref)
  assert.equal(study.state.viewerSelection.tickets[0],tickets[1])
  assert.equal(ops.filter(op=>op==='submit').length,1)
  assert.equal(ops.filter(op=>op==='control').length,2)
})

test('twenty accepted updates plus the initial point survive a single skipped heartbeat',async()=>{
  const requested=[]
  let result
  await S.readTracePages(S.emptyTrace(attempt_id),21,async after=>{
    requested.push(after)
    return page(Array.from({length:Math.min(16,21-after)},(_,i)=>after+i+1),21,after+16<21)
  },live,t=>result=t)
  assert.deepEqual(requested,[0,16])
  assert.equal(result.through,21)
  assert.deepEqual(result.rows.map(r=>r.step),Array.from({length:21},(_,i)=>i))
})

test('official details reject a substituted result, another role and mismatched geometry evidence',async()=>{
  const t=ticket(),detail={...target(t).detail,certification:cert()}
  const quality={row_sha256:t.pick.key.row_sha256,qc_sha256:sha('e'),phase_plan_sha256:sha('d')}
  let data={...detail,quality}
  await connect(()=>ok(data))
  const read=()=>API.study(generation,{op:'detail',key:t.pick.key})
  assert.equal((await read()).quality,quality)
  for(const change of [{row:{...detail.row,role:'baseline'}},{quality:{...quality,row_sha256:sha('f')}},
    {metrics:[{...detail.metrics[0],result_id:randomUUID()}]},{choices:[{pick:{...t.pick,variant:'rounded'}}]}]){
    data={...detail,...change}
    await assert.rejects(read())
  }
})

test('research receipts retain the disclaimer and reject attempted promotion to formally eligible',async()=>{
  const p=await plan(),request_id=randomUUID()
  const files=p.ordered_names.map(name=>({name,bytes:42,sha256:sha('9')}))
  const receipt={...p,files,request_id,format:'tm1.ntop-reverse-mapping/2',include_implicit:false,
    provenance_sha256:sha('9'),folder_label:'研究包',states:{...p.states,handoff:'published'}}
  const valid=r=>P.validReceipt(r,request_id,p.plan_sha256,p)
  assert.ok(valid(receipt))
  for(const change of [{watermark:null},{disclaimer_zh:''},{states:{...receipt.states,design:'eligible'}},
    {design:{...p.design,eligible:true}},{plan_sha256:sha('f')}])assert.equal(valid({...receipt,...change}),false)
  const html=render(N.SavedPackage,{receipt,generation})
  assert.match(html,/research_unqualified.*calibration_transfer.*已发布 14/)
  assert.ok(html.includes(p.disclaimer_zh))
})
