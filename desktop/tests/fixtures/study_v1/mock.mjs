import original from '../../../fixtures/templates.json' with {type:'json'}
import examples from './examples.json' with {type:'json'}

export function fixtures(){
  const {q,f,p,stale,caps,policy,phase,blocked,prepared,solved,locked,mesh}=structuredClone(examples)
  const templates=structuredClone(original)
  for(const {config} of templates){
    Object.assign(config,structuredClone(policy))
    config.flags.desktop_hx_v1=true
  }
  const hello={desktop_physics:'hx-v1',phase_v2:true,resources_sha256:caps.defaults.resources_sha256}
  const physics={physics_label:'desktop_hx_v1 · 实验标定外推',read_only:false}
  const key=f.request.task.key,ref=key.ref
  const available={enabled:true,reason_zh:null}
  const field={n_ctrl_x:3,n_ctrl_y:2,symmetric_y:true,spline_order:1,L_bounds:[5,9],t_bounds:[0.3,0.6]}
  const search={method:'qlognehvi',n_init:4,n_iter:3,q_batch:2,seed:47}
  caps.features.bo=available
  Object.assign(caps.defaults,{nodes:q.request.task.nodes,k_s_W_mK:17,rho_s_kg_m3:7800,prop_model:'const',arrangement:'cross',
    min_cells_per_axis:2,min_port_width_m:0.002,solid_density_kg_m3:7800,material_label:'钢',field_2d:field,field_3d:{...field,n_ctrl_z:2},search})
  const config=templates.find(t=>t.id==='shanghai-3d').config
  const base={revision:3,config}
  const seed={base_revision:3,base_sha256:'d'.repeat(64),topology:'Gyroid',hot_fluid:'air',cold_fluid:'water',
    T_in_hot_K:420,P_in_hot_Pa:101325,mdot_hot_kg_s:0.02,T_in_cold_K:300,P_in_cold_Pa:200000,mdot_cold_kg_s:0.05,
    k_s_W_mK:17,arrangement:'cross',port_template:{kind:'full_open'},warnings_zh:[]}
  const axes=[{key:'R',label_zh:'最大归一化芯体压降',unit:'1',better:'min'},{key:'U',label_zh:'冷侧换热量',unit:'W',better:'max'}]
  const updated_utc='2026-12-26T12:00:00Z'
  const item={...physics,study_id:ref.study_id,family:'parametric',mode:'pareto_q_dp',revision:4,updated_utc,state:'completed',head:ref,
    last_attempt_id:ref.attempt_id,label_zh:'交叉流换热器 · 多工况参数化研究与精网格复核',integrity:'valid'}
  const rows=[7,2,3,4,5,6,0,1,8,9].map((i,j)=>({
    key:{...key,index:i},label_zh:i===7||i===2?'同名构型':'构型 '+i,status:i===9?'rejected':'completed',topology:'Gyroid',
    domain_mm:[182,42,42],L_mm:7,t_mm:0.4,volume_m3:i===9?null:3.4e-4,mass_kg:i===9?null:0.42,dp_hot_frac:0.02,dp_cold_frac:0.04,
    rank:{volume:j+1,mass:10-j,dp_hot:j+1,dp_cold:10-j,best:j===0,tags:j===0?['min-V','min-dP']:j===1?['min-wt']:[]},
    mark:{feasible:i!==9&&i!==6,coarse_front:j<4,formal_front:j<3,verified_front:j<2,recommended:j===0,
      formal_eligible:j<3,exploration_eligible:false,check:j===2?'flipped':j<2?'passed_formal':'not_run'},
    reason_zh:i===9?'预筛拒绝，工况二超过冷侧压降上限。':null
  }))
  const points=rows.map(({key,mark},i)=>({key,mark,
    layers:{raw:{...mark,front:mark.coarse_front},rounded:i<4?{...mark,front:false,formal_front:false}:null,
      fine:i<3?{...mark,front:mark.verified_front,formal_front:false}:null},
    raw:i===9?null:{x:[0.2,0.35,0.54,0.8,0.35,1.1,0.8,0.55,0.76][i],y:[302,410,470,530,410,362,481,372,318][i]},
    rounded:i<4?{x:0.2+0.15*i,y:300+30*i}:null,fine:i<3?{x:0.23+0.15*i,y:280+33*i}:null}))
  const param={kind:'parametric',base,conditions:null,search,topology:'Gyroid',
    parametric_space:{variables:['L_dom_m','H_dom_m'],bounds:[[0.1,0.2],[0.03,0.05]],port_template:{kind:'full_open'},arrangement:'cross',
      min_cells_per_axis:2,min_port_width_m:0.002},
    parametric_requirements:{objective_mode:'pareto_q_dp',heat_aggregation:'worst_ratio',solid_density_kg_m3:7800,
      material_label:'钢',conditions:{current:{dP_A_max_Pa:1000,dP_B_max_Pa:2000}}}}
  const view={...physics,item,attempt_id:ref.attempt_id,ref,projection_ref:ref,attempt_state:'completed',can_resume:false,partial:false,input:param,conditions:['current'],
    search,recommendation_revision:1,track:'formal',coverage:'partial',verified_scope:'checked_subset_only',
    counts:{total:10,usable:9,feasible:8,failed:1,front:4,checked:3},axes,points,front_order:[7,2,3,4],verified_order:[7,2],
    rows:{items:rows,next_cursor:null},attempts:[{attempt_id:ref.attempt_id,kind:'parametric',state:'completed',updated_utc}],warnings_zh:[]}
  const pick={key,condition_id:'current',grid:'coarse',variant:'raw'}
  const metric={key:'Q',label_zh:'冷侧换热量',value:302,unit:'W',limit:300,residual:-2,reason_zh:null}
  const length={key:'L_cell_mm',value:7.1,label_zh:'胞元长度',unit:'mm',limit:null,residual:null,reason_zh:null}
  const detail={...physics,row:rows[0],params:[length],rounded_params:[{...length,value:7}],
    metrics:[{calibration_evidence:solved,condition_id:'current',grid:'coarse',variant:'raw',shape:[20,10,4],case_id:'case-01',result_id:'result-01',eligible:true,metrics:[metric],reasons_zh:[]}],
    choices:[{pick,load:available,export:available}],verify:available,flip_reasons_zh:[],rounding_applied:true,low_re_share:[0.1,0.3],warnings_zh:[]}
  const job={request_id:f.request.request_id,job_id:'77777777-7777-4777-8777-777777777777'}
  const snap={job,kind:'parametric',study_id:item.study_id,attempt_id:view.attempt_id,revision:4,state:'submitted',settled:false,seq:1,last_seq:0,
    actions:['pause','cancel'],pause_requested:false,cancel_requested:false,cpu_limit:4,effective_threads:4,progress:null,warnings_zh:[],error:null,result:null}
  const progress={stage_zh:'正在运行工况',percent:30,n_evaluated:3,design_budget:10,n_usable:2,n_failed:1,n_pareto:2,elapsed_s:24,eta_s:null,
    report_rev:1,last_sample_age_ms:16,conditions_total:1,conditions_visible:[{condition_id:'current',status_zh:'进行中',stage_zh:'求解'}],
    axes,points:points.slice(0,3).map(p=>({index:p.key.index,xy:p.raw,feasible:p.mark.feasible,front:p.mark.coarse_front}))}
  const token='a'.repeat(64),plan_sha256='c'.repeat(64)
  const ports=['A','B'].flatMap(side=>['inlet','outlet'].map((role,i)=>({
    side,role,face:side==='A'?['x_min','x_max'][i]:['y_max','y_min'][i],flow:side==='A'?[1,0,0]:[0,-1,0],
    center_mm:side==='A'?[100*i,20,15]:[50,40*(1-i),15],
    ranges_mm:side==='A'?[[100*i,100*i],[0,40],[0,30]]:[[0,100],[40*(1-i),40*(1-i)],[0,30]],full_face:true
  })))
  const stamp={source:p.request.task.source,config_sha256:token,source_sha256:token,result_sha256:token,metrics_sha256:token,
    case_id:'case-01',result_id:'result-01',integrity:'result_verified',converged:true,check:'passed_formal',track:'formal',warnings_zh:[]}
  phase.expires_utc=locked.expires_utc=new Date(Date.now()+600000).toISOString()
  const ordered_names=phase.ordered_names.filter(n=>n!=='tpms_implicit.csv')
  const preview={...phase,export_allowed:true,implicit:{...phase.implicit,requested:false,eligible:false},
    warning_sha256:null,ordered_names,source_dimension:2,control_dimension:2,preview_token:token,plan_sha256,expires_utc:phase.expires_utc,stamp,dimension:2,sample:p.request.task.sample,
    topology:'Gyroid',domain_mm:[100,40,30],origin_mm:[0,0,0],ranges_mm:[[0,100],[0,40],[0,30]],depth_source:'user_extrusion',
    point_count:400,control_count:1,estimated_bytes:25438,envelope_volume_mm3:120000,L_range_mm:[7,7],t_range_mm:[0.4,0.4],
    port_count:4,ports,checks:{geometry:true,source:true,domain:true,coordinates:true,fields:true,ports:true},warnings_zh:[]}
  const files=ordered_names.map(name=>({name,bytes:16384,sha256:token}))
  const receipt={format:'tm1.ntop-reverse-mapping/2',include_implicit:false,warning_sha256:null,request_id:job.request_id,folder_label:'TM1-nTop-20261227-test',plan_sha256,provenance_sha256:token,files,reveal_token:token,warnings_zh:[]}
  const load={...locked,base_revision:base.revision,source:{kind:'study',label:'已核验构型',pick,config_sha256:token},shape:[20,10,4],
    domain_mm:preview.domain_mm,topology:'Gyroid',ports,L_range_mm:[7,7],t_range_mm:[0.4,0.4],warnings_zh:[],mode:'locked',study_token:token}
  const qc=structuredClone(preview.qc)
  qc.wall.reach_lower_mm=0.18
  qc.wall.tube={method:'local_h2',min_margin_lower_mm:0.024,global_reach_lower_mm:0.14,nonpositive_count:0}
  qc.continuous_topology={scope:'full_box_continuous_v1',certified:true,boxes_evaluated:5111,volume_boxes:4321,max_depth:8,
    openings:qc.ports.map(({side},port_index)=>({side,port_index,root:port_index+5,xyz_mm:[0,0,0],radius_lower_mm:0.02})),
    leaf_counts:{D_A:1000,D_B:1000,D_S:1300,A_S:200,B_S:200},unresolved_boxes:0,reason:null,failures:[],
    components_continuous:{A:1,B:1,S:2},regions:['A','B','S','S'].map(phase=>({phase,face:'x_max',face_mask:2,face_radius_lower_mm:0.003}))}
  const attempts=[2,4,8].flatMap(halo=>[2,4].map(scale=>({halo,scale,physical_mask:2,escape_mask:0})))
  qc.fragment_audit={halo_schedule:[2,4,8,12,16],failures:[],records:[
    {phase:'A',first:23,outcome:'rejoined_main',attempts,reason:'monotone_projection_chain'},
    {phase:'S',first:72,outcome:'clipped',attempts,reason:'closed_and_face_witnessed',face_witness:[{root:3,face:'x_max',radius_lower_mm:0.003}]}]}
  const build=structuredClone(examples.ntop_build_receipt.value)
  const {v:_,...request}=examples.ntop_check.request
  const checking={...request,preview_token:preview.preview_token,plan_sha256}
  const check={check_id:job.job_id,mode:'remote',stage:'shell_ntop',target:checking.target,topology:build.topology,
    plan_K:12,template_K:4,engine_version:build.engine_version,template:'tpms_shelled_gyroid_ntop.ntop',
    template_verified:true,schema_verified:true,template_sha256:build.template_sha256,schema_sha256:token,
    execution_sha256:build.execution_sha256,policy_sha256:caps.ntop_build_v1.policy_sha256,
    transfer_sha256:'f'.repeat(64),expires_utc:new Date(Date.now()+180000).toISOString()}
  build.plan_sha256=plan_sha256
  return {hello,prepared,solved,phase,blocked,locked,mesh,q,f,p,stale,ref,key,available,caps,base,seed,axes,item,rows,points,param,view,pick,detail,job,snap,progress,preview,receipt,load,templates,
    qc,build,check,checking}
}

// Inject this function into the browser with the frozen public fixtures.
export function notebookIpc(m,w,ok,statuses){
  const profiles={}
  const receipts=new Map(),issues=new Map(),queues=new Map()
  const uuid=()=>crypto.randomUUID()
  const pending=m.caps.ntop_build_v1
  const bad=code=>({code,message_zh:'不应展示底层文本',field:null,current_revision:null,retryable:false})
  const profile=mode=>profiles[mode]??=(mode==='local'?
    {mode,label:'本机 nTop',configured:true,credential_present:false,revision:0,profile_id:uuid()}:
    {mode,label:'远程工位（HTTPS）',configured:false,credential_present:false,revision:0,profile_id:uuid()})
  const frame=(kind,job,phase,extra={})=>({...m.snap,kind,job,study_id:null,attempt_id:null,revision:null,
    state:'running',actions:['cancel'],progress:{phase},...extra})
  const terminal=(s,result,code)=>({...s,state:code?'failed':'completed',result,settled:true,seq:12,actions:[],error:code?bad(code):null})
  function record(id,code,job,receipt){
    const info={request_id:id,job,mode:receipt.mode,profile_id:profile(receipt.mode).profile_id,
      code:code==='delivery_unverified'?null:code,state:code==='delivery_unverified'?'completed':'failed',pending:code!=='delivery_unverified'}
    receipts.set(id,receipt);issues.set(id,info)
    if(info.pending)pending.pending_request_ids.push(id)
    pending.pending=pending.pending_request_ids.length>0
  }
  function resolve(id){
    issues.delete(id)
    pending.pending_request_ids=pending.pending_request_ids.filter(x=>x!==id)
    pending.pending=pending.pending_request_ids.length>0
  }
  w.coldNotebook=code=>{
    const id=uuid()
    record(id,code,{job_id:uuid(),request_id:id},{...m.build,request_id:id})
    return id
  }
  function schedule(s,frames){
    statuses.set(s.job.job_id,s)
    queues.set(s.job.job_id,frames)
    return ok(s)
  }
  return (name,r)=>{
    if(name==='ntop_configure'){
      const p=profile(r.mode)
      if(w.cancelConfig&&r.action!=='inspect'){w.cancelConfig=false;return ok(null)}
      if(r.action==='forget'){delete profiles[r.mode];return ok(profile(r.mode))}
      if(r.action!=='inspect'){
        p.revision++
        p.configured=true
        p.credential_present=r.action==='credential'
      }
      return ok({...p})
    }
    if(name==='ntop_check'){
      const job={job_id:uuid(),request_id:r.request_id}
      const s=frame('ntop_check',job,'checking')
      const bare=r.target.stage==='phase_ntop'
      const check={...m.check,check_id:uuid(),mode:r.mode,stage:r.target.stage,target:r.target,
        template:bare?'tpms_phase_gyroid_ntop.ntop':m.check.template,
        expires_utc:new Date(Math.min(Date.parse(w.lastPlan.expires_utc),Date.now()+(w.checkTTL??180000))).toISOString()}
      if(r.mode==='local')delete check.transfer_sha256
      w.lastCheck=check
      const failure=w.checkFailure
      w.checkFailure=undefined
      return schedule(s,w.holdCheck?[]:[terminal(s,failure?null:{type:'ntop_check',value:check},failure)])
    }
    if(name==='ntop_build'){
      if(w.cancelFolder){w.cancelFolder=false;return ok(null)}
      const id=r.request_id,job={job_id:uuid(),request_id:id}
      const s=frame('ntop_build',job,'modeling',{original_request_id:id,seq:3})
      const bare=r.target.stage==='phase_ntop'
      const receipt={...m.build,...r.target,request_id:id,plan_sha256:r.plan_sha256,mode:r.mode,
        warnings_zh:w.lastPlan.warnings_zh,bundle_count:w.lastPlan.ordered_names.length,closure_rel:.00125,
        probes:{...m.build.probes,count:bare?16:15,diagnostics:bare,foot_points:false,max_phase_rad:.003},
        volumes_mm3:bare?[200,300,500]:[90,745.75,130,123,1000],reveal_token:'8'.repeat(64)}
      if(bare)delete receipt.t_shell_mm
      const code=w.buildFailure
      w.buildFailure=undefined
      if(code&&!['probe_failed','volume_failed'].includes(code))record(id,code,job,receipt)
      if(!code&&w.failReveal)record(id,'delivery_unverified',job,receipt)
      const frames=[{...s,seq:2,state:'completed',settled:true,result:null},
        {...s,state:'settling',seq:5,actions:[],progress:{phase:'auditing'}},
        {...s,state:'publishing',seq:6,actions:[],progress:{phase:'publishing'}},
        terminal(s,{type:'ntop_build',value:receipt})]
      const failure=code&&terminal(s,null,code)
      if(failure&&w.auditDetails){failure.error.details=w.auditDetails;w.auditDetails=undefined}
      if(code==='disk_full'){
        const staging='.tm1-'+uuid()
        Object.assign(failure.error,{staging,recovery_code:'download_pending'})
        Object.assign(issues.get(id),{staging,code:'download_pending'})
      }
      const result=schedule(s,w.holdBuild?[]:code?[failure]:frames)
      if(w.dropResponse){w.dropResponse=false;throw Error('模拟传输中断')}
      return result
    }
    if(name==='ntop_recover'){
      const id=r.request_id,info=issues.get(id)
      if(!info)return {ok:false,v:1,error:bad('not_found')}
      if(r.action==='inspect')return ok({...info})
      if(r.action==='fetch'&&w.cancelFolder){w.cancelFolder=false;return ok(null)}
      const job=r.action==='reconcile'?info.job:{request_id:uuid(),job_id:uuid()}
      const s=frame('ntop_build',job,'reconciling',{original_request_id:id})
      const receipt={...receipts.get(id),reveal_token:'9'.repeat(64)}
      if(w.wrongPlan){
        w.wrongPlan=false
        return ok(terminal(s,{type:'ntop_build',value:{...receipt,plan_sha256:'3'.repeat(64)}}))
      }
      if(w.wrongTree){
        w.wrongTree=false
        return ok(terminal(s,{type:'ntop_build',value:{...receipt,tree_sha256:'0'.repeat(64)}}))
      }
      resolve(id)
      if(r.action==='cancel')return ok({...s,actions:[],state:'cancelled',settled:true})
      const result=terminal(s,{type:'ntop_build',value:receipt})
      return r.action==='reconcile'?ok(result):schedule(s,[result])
    }
    if(name==='study'&&r.op==='lookup')return ok([...statuses.values()].find(s=>s.job.request_id===r.request_id)??null)
    if(name==='study'&&r.op==='status'&&queues.has(r.job.job_id)){
      const current=statuses.get(r.job.job_id)
      if(current.settled)return ok(current)
      const next=queues.get(r.job.job_id).shift()??current
      if(next.seq>current.seq)statuses.set(r.job.job_id,next)
      return ok(next)
    }
  }
}
