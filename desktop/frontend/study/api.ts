import {call} from '../bridge'
import {checkAdjoint, researchDigest, samePick, isId, ntopPhases, phases, sameKey, sameRef, sampleCount, sha, validTarget} from './projection'
import type {Code, NtopBuild, NtopCheck, NtopConfigure, NtopProfile, NtopRecover, NtopRecoverView, ProbeMetric, StagingHint, VolumeCondition} from './types'
import type {Certification, Err, JobKey, Key, Pick, Ref, Reply, Request, Responses, ResearchSave, Row, Save, Snap, Task, Template, Tiny, View} from './types'

export const ntopErrors:Record<Code,string>={
  nonsmooth:'伴随求导遇到非光滑分支。',adjoint_unsupported:'当前计算服务不支持此伴随研究操作。',research_ack_required:'请单独确认研究级实验交接限制。',
  handoff_disabled:'当前方案不满足交接条件，请检查官方复算、设计资格和几何检查。',
  invalid:'请核对建模选项。',unsupported:'当前计算服务不支持此操作。',missing_dependency:'缺少所需组件，请检查安装。',
  busy:'已有任务进行中，请稍后再试。',closing:'工作台正在关闭。',stale_generation:'会话已更换，请重新核对任务。',
  stale_revision:'研究版本已更新，请重新选择。',stale_source:'来源或预览已失效，请重新预览。',request_conflict:'请求编号已被占用，请核对原任务。',
  action_unsupported:'当前阶段不支持此操作，请核对状态。',not_found:'未找到原任务，请核对研究记录。',not_ready:'任务尚未就绪。',
  build_changed:'建模环境或检查票据已变化，请重新检查。',capacity:'已超出资源上限，请检查采样和文件大小。',
  evidence_invalid:'原始证据不完整，请核对来源。',point_limit:'采样点数超过上限。',depth_required:'请填写建模拉伸深度。',
  path_denied:'请选择可用的本地普通目录，避开安装目录、工作区和链接。',destination_exists:'目标目录已存在，未覆盖。',
  disk_full:'磁盘空间不足，请检查保存位置。',io:'无法读写或核对文件。',internal:'计算服务异常，请核对任务状态。',
  engine_untrusted:'无法验证程序或版本，请选择受信的 ntopcl.exe。',engine_unavailable:'未找到可用引擎，请检查本机 nTop 安装。',
  template_missing:'未找到所需模板，请核对模板目录。',template_mismatch:'模板与批准版本不符，请更换模板后重新检查。',
  schema_mismatch:'模板输入输出定义不匹配，请检查模板及引擎版本。',credential_required:'请在原生窗口重新输入工位访问令牌。',
  untrusted_transport:'连接方式未获信任，请核对工位地址与传输设置。',remote_unreachable:'无法连接工位，请检查原工位连接并核对已有作业。',
  submit_unknown:'工位可能已受理，请核对原请求，切勿重复提交。',cancel_unknown:'尚未确认工位已停止，请核对原作业。',
  cancelled:'任务已取消，未发布文件。',save_cancelled:'工位已完成，本机已取消保存。可继续下载。',
  download_pending:'工位已完成，待继续下载保存。',build_timeout:'建模超时，请核对执行端状态。',output_invalid:'引擎输出无效，未发布文件。',
  volume_failed:'体积或闭合误差未通过审计，未发布文件。',probe_failed:'探针审计未通过，未发布文件。',
  publish_unknown:'保存结果未知，请复核原交付，切勿再次生成。',delivery_unverified:'当前副本未通过核验，请检查原保存位置并复核。'
}
export const recoverable=(code:Code)=>['submit_unknown','cancel_unknown','download_pending','save_cancelled','publish_unknown','delivery_unverified'].includes(code)
export class StudyError extends Error {
  constructor(readonly issue:Err,readonly requestId?:string,readonly accepted=false){
    super((issue.code==='nonsmooth'?'nonsmooth · ':issue.field?issue.field+' · ':'')+issue.message_zh+(issue.code==='publish_unknown'?
      ` 请先核验原请求${requestId?' '+requestId:''}和目标文件夹，切勿重复发布。`:''))
  }
}
export const message = (e:unknown) => e instanceof Error?e.message:String(e)
const metrics:Record<ProbeMetric,string>={
  xyz:'坐标偏差 / mm',phase:'相位偏差 / rad',gradient:'梯度相对误差',surface:'表面误差与壁厚之比',
  foot_points:'足点一致性',diagnostics:'投影诊断',schema:'探针表格式'
}
const conditions:Record<VolumeCondition,string>={
  count:'体积个数不符',shape:'体积输出格式不符',outer_box:'外包盒相对误差',closure:'体积闭合相对误差',
  ordering:'体积大小关系不符（芯体不得超过芯体盒，成品不得小于芯体）',non_positive:'体积必须大于零'
}
function checkDetails({code,details:d}:Err){
  if(d===undefined)return
  requireValue(d&&typeof d==='object'&&!Array.isArray(d),'审计诊断')
  let keys:string
  if('metric' in d){
    requireValue(code==='probe_failed'&&typeof d.metric==='string'&&Object.hasOwn(metrics,d.metric)&&
      (d.row_index===undefined?d.metric==='schema':count(d.row_index,0)),'探针诊断')
    keys=d.row_index===undefined?'metric':'metric row_index'
  }else{
    requireValue(code==='volume_failed'&&typeof d.condition==='string'&&Object.hasOwn(conditions,d.condition),'体积诊断')
    if(d.condition==='count'){
      exact(d,'condition actual_count expected_count')
      requireValue((d.expected_count===3||d.expected_count===5)&&count(d.actual_count!,0),'体积个数')
      return
    }
    keys='condition'
  }
  if('observed' in d||'limit' in d){
    requireValue(Number.isFinite(d.observed)&&Number.isFinite(d.limit),'审计数值')
    keys+=' observed limit'
  }
  exact(d,keys)
}
function diagnostic(issue:Err){
  const d=issue.details
  if(!d)return ''
  try{checkDetails(issue)}catch{return ''}
  const label='metric' in d?(d.row_index==null?'':'数据第 '+d.row_index+' 行（0 起）· ')+metrics[d.metric]:conditions[d.condition]
  if('condition' in d&&d.condition==='count')return ' '+label+'，应有 '+d.expected_count+' 个，实有 '+d.actual_count+' 个。'
  const comparison='metric' in d&&d.metric==='phase'?'须小于':'限值'
  return ' '+label+(d.observed==null?'。':'，实测 '+Number(d.observed.toPrecision(8))+'，'+comparison+' '+d.limit+'。')
}
const staging=(s:unknown)=>s==='none'||s==='unverified'||typeof s==='string'&&s.startsWith('.tm1-')&&isId(s.slice(5))
export function stagingMessage(s?:StagingHint){
  if(!s||!staging(s))return ''
  if(s==='unverified')return ' 无法核实暂存目录的身份，请勿处理同名目录。'
  if(s==='none')return ' 未发现本次暂存目录。'
  return ' 已核实上次保存位置留有暂存目录 '+s+'。如需继续保存，请先完成保存。核对本次目录并确认无用后，可将其移入回收站。'
}
export function ntopMessage(error:unknown){
  if(error instanceof StudyError&&Object.hasOwn(ntopErrors,error.issue.code))
    return ntopErrors[error.issue.code]+'（'+error.issue.code+'）'+diagnostic(error.issue)+stagingMessage(error.issue.staging)
  return '未取得有效的建模答复，请核对原任务状态。'
}
function requireValue(valid:unknown,field:string):asserts valid {
  if(!valid)throw Error(field+'无效，请检查输入或刷新记录。')
}
function exact(value:object,fields:string) {
  const keys=fields.split(' ')
  requireValue(value&&Object.keys(value).length===keys.length&&keys.every(k=>Object.hasOwn(value,k)),'请求字段')
}
function count(value:number,min=1,max=Number.MAX_SAFE_INTEGER){
  return Number.isSafeInteger(value)&&value>=min&&value<=max
}
const positive=(value:unknown)=>typeof value==='number'&&Number.isFinite(value)&&value>0
const topology=(value:unknown)=>value==='Gyroid'||value==='Diamond'
function template(value:Template) {
  if(value.kind!=='partial_template'){
    exact(value,'kind')
    requireValue(['full_open','shanghai_staggered'].includes(value.kind),'端口模板')
    return
  }
  exact(value,'kind side_A side_B')
  for(const side of [value.side_A,value.side_B]){
    const second=['in','out'].flatMap(k=>k+'_z_ctr_frac' in side?[k+'_z_ctr_frac',k+'_z_w_frac']:[])
    exact(side,['dir','in_ctr_frac','in_w_frac','out_ctr_frac','out_w_frac',...second].join(' '))
    requireValue(count(side.dir,0,5)&&Object.entries(side).every(([k,v])=>k==='dir'||(k.endsWith('w_frac')?positive(v):Number.isFinite(v))),'端口参数')
  }
}
function textKey(s:string){
  return typeof s==='string'&&s!==''&&s.trim()===s&&[...s].length<=64&&!/[\p{Cc}/\\]/u.test(s)&&
    !Object.hasOwn(Object.prototype,s)&&s!=='prototype'
}
function ref(r:Ref){
  exact(r,'study_id attempt_id revision evidence_sha256')
  requireValue(isId(r.study_id)&&isId(r.attempt_id)&&count(r.revision)&&sha(r.evidence_sha256),'研究版本')
}
function key(k:Key){
  exact(k,'ref index row_sha256')
  ref(k.ref)
  requireValue(count(k.index,0)&&sha(k.row_sha256),'候选行')
}
function pick(p:Pick){
  exact(p,'key condition_id grid variant')
  key(p.key)
  requireValue(textKey(p.condition_id)&&(p.grid==='screening'?p.variant==='screening':
    (p.grid==='coarse'||p.grid==='fine')&&(['field','verified','rounded'].includes(p.variant)||p.grid==='coarse'&&p.variant==='raw')),'工况或网格')
}
function job(j:JobKey){
  exact(j,'request_id job_id')
  requireValue(isId(j.request_id)&&isId(j.job_id),'任务身份')
}
function validGrid(g:number[]){
  return g.length===3&&g.every(v=>count(v,2))&&g.reduce((p,n)=>p*n,1)<=10_000_000
}
const optionalKeys=(v:object,keys:string)=>keys.split(' ').filter(k=>Object.hasOwn(v,k)).map(k=>' '+k).join('')
function validateTask(t:Task) {
  if('base' in t){
    exact(t.base,'revision config')
    requireValue(count(t.base.revision,0,0xffffffff)&&!!t.base.config?.solver,'基准版本')
  }
  if('key' in t)key(t.key)
  if(t.kind==='fine'||t.kind==='quick_verify'){
    for(const grid of [t.fine_grid,t.kind==='quick_verify'?t.coarse_grid:null])
      requireValue(grid===null||validGrid(grid),'三维网格')
  }
  switch(t.kind){
    case 'seed':return exact(t,'kind base')
    case 'resume':exact(t,'kind ref');return ref(t.ref)
    case 'load':exact(t,'kind pick base');return pick(t.pick)
    case 'fine':
      exact(t,'kind key recommendation_revision fine_grid')
      return requireValue(t.recommendation_revision===null?!!t.fine_grid:count(t.recommendation_revision,0),'推荐版本或精网格')
    case 'quick_verify':return exact(t,'kind key coarse_grid fine_grid')
    case 'preview':{
      exact(t,'kind source sample')
      const s=t.source
      if(s.kind==='run'){
        exact(s,'kind job_id row_version result_id')
        requireValue(isId(s.job_id)&&count(s.row_version)&&typeof s.result_id==='string'&&s.result_id.length>0&&[...s.result_id].length<=240,'归档结果')
      }else{
        exact(s,'kind pick')
        requireValue(s.kind==='candidate','构型来源')
        pick(s.pick)
      }
      exact(t.sample,'route counts sampling'+optionalKeys(t.sample,'extrusion_depth_mm min_wall_mm implicit_counts'))
      const s2=t.sample
      requireValue(s2.route==='phase_v2'&&s2.sampling==='boundaries'&&
        (!('extrusion_depth_mm' in s2)||positive(s2.extrusion_depth_mm))&&(!('min_wall_mm' in s2)||positive(s2.min_wall_mm)),'采样参数')
      sampleCount(s2.counts,s2.sampling,3,1_000_000)
      if('implicit_counts' in s2)sampleCount(s2.implicit_counts!,s2.sampling,3,1_000_000)
      return
    }
    case 'quick':{
      exact(t,'kind cases arrangement rho_s_kg_m3 k_s_W_mK prop_model height_m max_span_m max_length_m port_template based_on_sha256 mode refine desktop_hx_v1 parameter_version resources_sha256 '+
        (t.mode==='full_3d'?'evaluation template_config envelopes_m'+optionalKeys(t,'coarse_grid fine_grid'):t.mode==='fixed'?'cell':'nodes'))
      requireValue(t.desktop_hx_v1===true&&sha(t.resources_sha256)&&!!t.parameter_version,'实验标定版本')
      requireValue(t.based_on_sha256===null||sha(t.based_on_sha256),'基准摘要')
      template(t.port_template)
      requireValue(['cross','counter'].includes(t.arrangement)&&['const','mean'].includes(t.prop_model)&&
        positive(t.rho_s_kg_m3)&&positive(t.k_s_W_mK)&&[t.height_m,t.max_span_m,t.max_length_m].every(v=>v===null||positive(v)),'材料或外域参数')
      requireValue(count(t.cases.length,1,4)&&new Set(t.cases.map(c=>c.case)).size===t.cases.length,'工况编号')
      for(const c of t.cases){
        exact(c,'case hot_fluid T_in_hot_K P_in_hot_Pa mdot_hot_kg_s cold_fluid T_in_cold_K P_in_cold_Pa mdot_cold_kg_s Q_W dT_hot_K dP_hot_limit_frac dP_cold_limit_frac')
        requireValue([c.hot_fluid,c.cold_fluid].every(f=>['air','water','co2','sco2'].includes(f))&&
          c.T_in_hot_K>c.T_in_cold_K&&Math.max(c.dP_hot_limit_frac,c.dP_cold_limit_frac)<=1&&count(c.case,0)&&(c.Q_W===null)!==(c.dT_hot_K===null)&&Object.entries(c).every(([k,v])=>
          k==='case'||k.endsWith('_fluid')||v===null&&(k==='Q_W'||k==='dT_hot_K')||typeof v==='number'&&v>0),'工况 '+c.case+' 的目标或输入')
      }
      if(t.mode==='full_3d'){
        requireValue(t.evaluation==='full_3d'&&t.refine===false&&t.template_config.flags.desktop_hx_v1===true&&
          t.template_config.solver.Nz>1&&count(t.envelopes_m.length,1,1024)&&t.envelopes_m.every(d=>d.length===3&&d.every(positive))&&
          new Set(t.envelopes_m.map(d=>d.join())).size===t.envelopes_m.length&&
          (!('coarse_grid' in t)||validGrid(t.coarse_grid!))&&(!('fine_grid' in t)||validGrid(t.fine_grid!)),'三维模板、包络或网格')
      }else if(t.mode==='fixed'){
        requireValue(t.refine===false&&topology(t.cell.topology)&&positive(t.cell.L_cell_mm)&&positive(t.cell.t_wall_mm),'固定胞元')
        exact(t.cell,'topology L_cell_mm t_wall_mm')
      }else{
        exact(t.nodes,'topologies L_cell_mm t_wall_mm')
        requireValue(t.mode==='auto'&&typeof t.refine==='boolean'&&count(t.nodes.topologies.length*t.nodes.L_cell_mm.length*t.nodes.t_wall_mm.length,1,1024)&&
          t.nodes.topologies.every(topology)&&t.nodes.L_cell_mm.every(positive)&&t.nodes.t_wall_mm.every(positive),'枚举组合')
      }
      return
    }
    case 'adjoint':
      exact(t,'kind base topology field_spec smoothness adjoint')
      exact(t.field_spec,'n_ctrl_x n_ctrl_y n_ctrl_z symmetric_y spline_order L_bounds t_bounds')
      exact(t.smoothness,'kind'+optionalKeys(t.smoothness,'max_grad_L max_grad_t'))
      exact(t.adjoint,'initial_mm min_wall_mm filter_radius_m smooth_weight penalty pressure_factor steps max_evaluations branch_policy qc')
      return checkAdjoint(t)
    case 'continuous':
    case 'parametric':{
      const {n_init,n_iter,q_batch,seed,method}=t.search
      exact(t,'kind base topology conditions search '+(t.kind==='parametric'?'parametric_space parametric_requirements':'field_spec objective_mode mass_requirements'+optionalKeys(t,'smoothness')))
      exact(t.search,'method n_init n_iter q_batch seed')
      requireValue(count(n_init)&&count(n_iter,0)&&count(q_batch)&&count(seed,0,2147483647)&&count(n_init+n_iter*q_batch,1,1024),'搜索预算或种子')
      const goal=t.kind==='continuous'?t.objective_mode:t.parametric_requirements.objective_mode
      requireValue(topology(t.topology)&&['pareto_q_dp','min_mass','min_volume'].includes(goal),'研究拓扑或目标')
      requireValue(method==='sobol'||method===(goal==='pareto_q_dp'?'qlognehvi':'qlognei'),'优化方法')
      requireValue(t.conditions===null||count(t.conditions.length,1,4),'工况数')
      for(const c of t.conditions??[]){
        exact(c,'condition_id T_in_A_K P_in_A_Pa mass_flow_A_kg_s T_in_B_K P_in_B_Pa mass_flow_B_kg_s')
        requireValue(textKey(c.condition_id)&&Object.entries(c).every(([k,v])=>k==='condition_id'||positive(v)),'工况输入')
      }
      const ids=t.conditions?.map(c=>c.condition_id)??['current']
      requireValue(new Set(ids).size===ids.length,'工况名称')
      const req=t.kind==='parametric'?t.parametric_requirements:t.mass_requirements
      if(req){
        requireValue(positive(req.solid_density_kg_m3)&&Object.keys(req.conditions).length===ids.length&&
          ids.every(k=>Object.hasOwn(req.conditions,k)),'逐工况限制')
        const optional=['Q_min_W','T_out_A_min_K','T_out_A_max_K','T_out_B_min_K','T_out_B_max_K',
          'P_out_A_min_Pa','P_out_A_max_Pa','P_out_B_min_Pa','P_out_B_max_Pa']
        for(const entry of Object.values(req.conditions)){
          const keys=t.kind==='parametric'?optional.filter(k=>Object.hasOwn(entry,k)):['Q_min_W']
          exact(entry,['dP_A_max_Pa','dP_B_max_Pa',...keys].join(' '))
          requireValue(Object.values(entry).every(positive)&&(goal==='pareto_q_dp'||positive(entry.Q_min_W)),'工况限值')
        }
      }
      if(t.kind==='parametric'){
        const space=t.parametric_space
        const requirements=t.parametric_requirements
        const optional=['M_max_kg','V_max_m3','Q_ref_W'] as const
        const fields=optional.filter(k=>Object.hasOwn(requirements,k))
        exact(requirements,['objective_mode','heat_aggregation','solid_density_kg_m3','material_label','conditions',...fields].join(' '))
        const heat=Object.values(requirements.conditions).filter(c=>c.Q_min_W!=null).length
        requireValue((!heat||heat===ids.length)&&(!requirements.Q_ref_W||!heat)&&fields.every(k=>positive(requirements[k]))&&
          textKey(requirements.material_label)&&['worst_ratio','mean_ratio'].includes(requirements.heat_aggregation),'材料或目标限制')
        exact(space,'variables bounds port_template arrangement min_cells_per_axis min_port_width_m')
        template(space.port_template)
        requireValue(count(space.min_cells_per_axis)&&positive(space.min_port_width_m)&&['cross','counter'].includes(space.arrangement),'参数化空间')
        requireValue(count(space.variables.length,2,8)&&space.bounds.length===new Set(space.variables).size&&space.variables.length===space.bounds.length&&
          space.variables.every(k=>['L_dom_m','H_dom_m','Lz_m','L_cell_mm','t_wall_mm','w_frac','in_ctr_frac','out_ctr_frac'].includes(k))&&
          space.bounds.every(pair=>pair.length===2&&pair.every(Number.isFinite)&&pair[0]<pair[1]),'变量范围')
      }else{
        requireValue(goal==='pareto_q_dp'?t.mass_requirements===null:goal==='min_mass'&&!!t.mass_requirements,'连续场目标')
        if(t.mass_requirements)exact(t.mass_requirements,'solid_density_kg_m3 conditions')
        if('smoothness' in t){
          const x=t.smoothness
          requireValue(x?.kind==='spline_gradient_v1'&&Object.keys(x).length>1,'空间平滑梯度约束')
          exact(x,'kind'+optionalKeys(x,'max_grad_L max_grad_t'))
          requireValue(Object.entries(x).every(([k,v])=>k==='kind'||positive(v)),'梯度上限')
        }
        const field=t.field_spec,volume='n_ctrl_z' in field
        requireValue(!volume||t.base.config.solver.Nz>1,'控制维度')
        exact(field,'n_ctrl_x n_ctrl_y symmetric_y spline_order L_bounds t_bounds'+(volume?' n_ctrl_z':''))
        requireValue([field.n_ctrl_x,field.n_ctrl_y,...(volume?[field.n_ctrl_z!]:[])].every(v=>count(v,1,32))&&
          count(field.spline_order,1,3)&&typeof field.symmetric_y==='boolean'&&
          [field.L_bounds,field.t_bounds].every(pair=>pair.length===2&&pair.every(positive)&&pair[0]<=pair[1])&&
          (field.L_bounds[0]<field.L_bounds[1]||field.t_bounds[0]<field.t_bounds[1]),'连续场控制点或范围')
      }
      return
    }
    default:throw Error('不支持此研究任务。')
  }
}
function validate(request:Request){
  if('request_id' in request)requireValue(isId(request.request_id),'请求编号')
  if('cursor' in request)requireValue((request.cursor===null||sha(request.cursor))&&count(request.limit,1,request.op==='list'?50:100),'分页参数')
  switch(request.op){
    case 'caps':return exact(request,'op')
    case 'list':return exact(request,'op limit cursor')
    case 'open':
      exact(request,'op study_id revision attempt_id limit cursor')
      return requireValue(isId(request.study_id)&&count(request.revision)&&(request.attempt_id===null||isId(request.attempt_id)),'研究身份')
    case 'open_design':
      exact(request,'op pick')
      pick(request.pick)
      return requireValue(request.pick.grid!=='screening','只读预览来源')
    case 'trace':
      exact(request,'op after_seq limit '+(request.job?'job':'ref'))
      requireValue(count(request.after_seq,0)&&count(request.limit,1,64),'接受步分页')
      return request.job?job(request.job):ref(request.ref)
    case 'detail':exact(request,'op key');return key(request.key)
    case 'lookup':return exact(request,'op request_id')
    case 'status':exact(request,'op job');return job(request.job)
    case 'control':
      exact(request,'op job action')
      requireValue(['pause','cancel'].includes(request.action),'控制操作')
      return job(request.job)
    case 'submit':exact(request,'op request_id task');return validateTask(request.task)
    default:throw Error('不支持此研究操作。')
  }
}
function finite(value:unknown,path:string){
  if(value&&typeof value==='object'){
    for(const [k,v] of Object.entries(value))finite(v,path+'.'+k)
  }else requireValue(value===null||typeof value==='boolean'||typeof value==='string'||Number.isFinite(value),path)
}
const bytes=(value:unknown)=>new TextEncoder().encode(JSON.stringify(value)).length
async function send<T>(name:'study'|'ntop_save'|'ntop_reveal'|'ntop_configure'|'ntop_check'|'ntop_build'|'ntop_recover',intent:object,generation:number) {
  const request={v:1,...intent}
  finite(request,'请求')
  requireValue(bytes(request)<=256*1024,'请求长度')
  const reply=await call<Reply<T>>(name,{request},generation)
  requireValue(reply?.v===1&&typeof reply.ok==='boolean'&&bytes(reply)<=2*1024*1024,'研究协议或答复长度')
  finite(reply,'答复')
  if(!reply.ok)throw new StudyError(reply.error)
  return reply.data
}
function officialRow(row:Row,cert?:Certification){
  requireValue(row.source==='official'&&count(row.key.index,0,1)&&row.role===['baseline','candidate'][row.key.index]&&
    count(row.source_step!,0,20)&&sha(row.config_sha256)&&sha(row.control_sha256)&&sha(row.sampled_sha256)&&
    isId(row.result_id)&&cert?.evidence_sha256[row.role!]===row.key.row_sha256,'官方复算来源')
}
export async function study<R extends Request>(generation:number,request:R):Promise<Responses[R['op']]> {
  validate(request)
  const value=await send<Responses[R['op']]>('study',request,generation)
  if(request.op==='caps'){
    requireValue(value&&'contract' in value&&value.contract==='tm1.desktop-study/1','研究协议')
    const caps=value.ntop_build_v1
    if(caps)requireValue(Array.isArray(caps.modes)&&Array.isArray(caps.stages)&&sha(caps.policy_sha256)&&
      count(caps.check_ttl_s)&&Array.isArray(caps.pending_request_ids)&&caps.pending_request_ids.length<=100&&
      caps.pending_request_ids.every(isId),'建模能力')
  }
  if(request.op==='open_design'){
    requireValue(value&&'study_token' in value,'只读票据')
    exact(value,'study_token pick config_sha256 result_id expires_utc read_capabilities')
    pick(value.pick)
    const reads=value.read_capabilities
    exact(reads,'export_field_block export_field_group cached_quality export_study_mesh')
    requireValue(sha(value.study_token)&&sha(value.config_sha256)&&isId(value.result_id)&&samePick(value.pick,request.pick)&&
      typeof value.expires_utc==='string'&&Date.parse(value.expires_utc)>Date.now()&&
      Object.values(reads).every(b=>typeof b==='boolean'),'只读票据身份或有效期')
  }
  if(request.op==='trace'){
    requireValue(value&&'watermark' in value&&isId(value.attempt_id)&&(!request.ref||value.attempt_id===request.ref.attempt_id)&&
      count(value.watermark,request.after_seq,21)&&value.last_committed_seq===value.watermark&&
      typeof value.has_more==='boolean'&&Array.isArray(value.rows)&&value.rows.length<=request.limit,'接受步水位')
    exact(value,'attempt_id watermark last_committed_seq rows has_more')
    for(const row of value.rows){
      exact(row,'seq step evaluation source elapsed_ms control_sha256 sampled_sha256 Q_adv_A_W Q_adv_B_W dP_A_Pa dP_B_Pa '+
        'T_out_A_K T_out_B_K metrics merit heat_objective feasible pressure_residuals penalties max_grad_L max_grad_t '+
        'df_side df_patches node_distance_mm df_crossings snap_changes backtracks replay_defect linear_residual iterations_by_rhs '+
        'active_fingerprint branch_fingerprint')
      requireValue(count(row.seq,1,value.watermark)&&row.step===row.seq-1&&row.source==='geometry_surrogate_v1'&&
        count(row.evaluation,1,128)&&sha(row.control_sha256)&&sha(row.sampled_sha256)&&
        typeof row.active_fingerprint==='string'&&row.active_fingerprint.length>0&&
        typeof row.branch_fingerprint==='string'&&row.branch_fingerprint.length>0&&
        Array.isArray(row.pressure_residuals)&&row.pressure_residuals.length===2&&row.pressure_residuals.every(Number.isFinite)&&
        [row.Q_adv_A_W,row.Q_adv_B_W,row.dP_A_Pa,row.dP_B_Pa,row.T_out_A_K,row.T_out_B_K,row.max_grad_L,row.max_grad_t,
          row.replay_defect,row.linear_residual,row.merit,row.penalties?.smooth,row.penalties?.pressure].every(Number.isFinite)&&
        Array.isArray(row.node_distance_mm)&&row.node_distance_mm.length===2&&row.node_distance_mm.every(Number.isFinite)&&
        (row.df_side==='right'||row.df_side===null&&row.df_crossings===0&&row.snap_changes===0)&&
        Number.isFinite(row.heat_objective)&&[row.df_crossings,row.snap_changes,row.backtracks].every(n=>count(n,0))&&
        row.penalties&&row.metrics&&row.iterations_by_rhs&&
        row.metrics.Q_adv_A===row.Q_adv_A_W&&row.metrics.Q_adv_B===row.Q_adv_B_W&&
        row.metrics.dP_A===row.dP_A_Pa&&row.metrics.dP_B===row.dP_B_Pa&&
        row.metrics.T_out_A===row.T_out_A_K&&row.metrics.T_out_B===row.T_out_B_K&&
        Object.values(row.iterations_by_rhs).every(n=>count(n,0))&&
        Array.isArray(row.df_patches)&&row.df_patches.every(p=>count(p.cells)&&[p.L_mm,p.t_mm].every(pair=>
          Array.isArray(pair)&&pair.length===2&&pair.every(Number.isFinite))),'代理接受行')
      exact(row.penalties,'smooth pressure')
      exact(row.metrics,'Q_adv_A Q_adv_B dP_A dP_B T_out_A T_out_B')
      exact(row.iterations_by_rhs,'Q_adv_A dP_A dP_B')
      for(const p of row.df_patches)exact(p,'L_mm t_mm cells')
    }
  }
  if(value&&'job' in value){
    job(value.job)
    requireValue(count(value.seq,0)&&typeof value.settled==='boolean'&&
      (!('request_id' in request)||value.job.request_id===request.request_id)&&
      (!('job' in request)||!!request.job&&value.job.request_id===request.job.request_id&&value.job.job_id===request.job.job_id)&&
      (request.op!=='submit'||value.kind===request.task.kind),'研究作业身份')
    const p=value.progress
    if(p&&'last_committed_seq' in p)requireValue((value.kind==='adjoint'||value.kind==='resume')&&
      p.attempt_id===value.attempt_id&&p.job?.job_id===value.job.job_id&&p.job.request_id===value.job.request_id&&
      count(p.last_committed_seq,0,21)&&count(p.accepted_steps,0,20)&&count(p.evaluations,0,128),'伴随作业进度')
    if(value.kind==='ntop_check'||value.kind==='ntop_build')ntopSnap(value,value.kind)
  }
  if(request.op==='detail'){
    requireValue(value&&'row' in value&&sameKey(value.row.key,request.key)&&
      value.choices.every(c=>sameKey(c.pick.key,request.key)),'候选证据')
    if(value.certification||value.row.source==='official'){
      officialRow(value.row,value.certification)
      if(value.quality)requireValue(value.row.role==='candidate'&&value.quality.row_sha256===value.row.key.row_sha256&&
        sha(value.quality.qc_sha256)&&sha(value.quality.phase_plan_sha256),'封存几何检查')
      const p=value.choices[0]?.pick
      requireValue(value.choices.length===1&&p.condition_id==='base'&&p.variant==='field'&&p.grid==='coarse'&&
        value.metrics.length===1&&value.metrics[0].result_id===value.row.result_id,'官方构型与结果')
    }
  }
  return value
}
export async function save(generation:number,request:Save|ResearchSave) {
  const research='research_handoff' in request
  exact(request,'request_id plan_sha256 preview_token'+optionalKeys(request,'confirmed_warning_sha256')+
    (research?' route research_handoff research_acknowledgment_sha256':''))
  if(research)requireValue(request.route==='phase_v2'&&request.research_handoff===true&&
    request.research_acknowledgment_sha256!==request.confirmed_warning_sha256&&
    request.research_acknowledgment_sha256===await researchDigest(request.plan_sha256),'研究级实验交接确认')
  if('confirmed_warning_sha256' in request)requireValue(sha(request.confirmed_warning_sha256!),'警告确认')
  requireValue(isId(request.request_id)&&sha(request.preview_token)&&sha(request.plan_sha256),'预览凭据')
  const result=await send<Snap|null>('ntop_save',request,generation)
  if(result){
    job(result.job)
    requireValue(result.job.request_id===request.request_id&&result.kind==='export'&&count(result.seq,0),'导出作业身份')
  }
  return result
}
export async function reveal(generation:number,reveal_token:string) {
  requireValue(sha(reveal_token),'显示凭据')
  const r=await send<{shown:true}>('ntop_reveal',{reveal_token},generation)
  requireValue(r.shown===true,'显示结果')
}

export async function ntopConfigure(generation:number,r:NtopConfigure){
  exact(r,'mode action'+optionalKeys(r,'profile_id'))
  requireValue((r.mode==='remote'||r.mode==='local')&&(!('profile_id' in r)||isId(r.profile_id))&&
    (['inspect','forget'].includes(r.action)||(r.mode==='remote'?['set_endpoint','credential']:['choose_exe','choose_templates']).includes(r.action)),'原生配置')
  const p=await send<NtopProfile|null>('ntop_configure',r,generation)
  if(p===null)return null
  exact(p,'mode profile_id label configured credential_present revision')
  requireValue(p.mode===r.mode&&isId(p.profile_id)&&(!r.profile_id||r.action==='forget'||r.profile_id===p.profile_id)&&
    textKey(p.label)&&typeof p.configured==='boolean'&&typeof p.credential_present==='boolean'&&count(p.revision,0),'执行端配置')
  return p
}
function ntopSnap(s:Snap,kind:'ntop_build'|'ntop_check',original?:string){
  job(s.job)
  if(s.error){
    checkDetails(s.error)
    if(s.error.staging!==undefined)requireValue(staging(s.error.staging),'暂存标识')
    if(s.error.recovery_code!==undefined)requireValue(recoverable(s.error.recovery_code)||
      ['remote_unreachable','credential_required'].includes(s.error.recovery_code),'恢复状态')
  }
  requireValue(s.kind===kind&&count(s.seq,0)&&typeof s.settled==='boolean'&&Object.hasOwn(phases,s.state)&&
    (kind==='ntop_check'?s.original_request_id===undefined:isId(s.original_request_id)&&(!original||s.original_request_id===original))&&
    Array.isArray(s.actions)&&s.actions.every(a=>a==='cancel')&&(!s.progress||!s.progress.phase||Object.hasOwn(ntopPhases,s.progress.phase)),'建模任务')
}
function ntopRequest(r:NtopCheck|NtopBuild,extra=''){
  exact(r,'request_id preview_token plan_sha256 mode profile_id target'+extra)
  requireValue(isId(r.request_id)&&isId(r.profile_id)&&sha(r.preview_token)&&sha(r.plan_sha256)&&
    (r.mode==='local'||r.mode==='remote')&&validTarget(r.target),'建模请求')
}
export async function ntopCheck(generation:number,r:NtopCheck){
  ntopRequest(r)
  const s=await send<Snap>('ntop_check',r,generation)
  ntopSnap(s,'ntop_check')
  requireValue(s.job.request_id===r.request_id,'检查请求')
  return s
}
export async function ntopBuild(generation:number,r:NtopBuild){
  ntopRequest(r,' check_id execution_sha256'+optionalKeys(r,'confirmed_warning_sha256')+(r.mode==='remote'?' confirmed_transfer_sha256':''))
  requireValue(isId(r.check_id)&&sha(r.execution_sha256)&&
    (!('confirmed_warning_sha256' in r)||sha(r.confirmed_warning_sha256!))&&
    (r.mode==='local'||sha(r.confirmed_transfer_sha256!)),'建模确认')
  const s=await send<Snap|null>('ntop_build',r,generation)
  if(s===null)return null
  ntopSnap(s,'ntop_build',r.request_id)
  requireValue(s.job.request_id===r.request_id,'建模作业')
  return s
}
export function ntopRecover(generation:number,r:NtopRecover&{action:'inspect'}):Promise<NtopRecoverView>
export function ntopRecover(generation:number,r:NtopRecover&{action:'fetch'|'cancel'|'reconcile'}):Promise<Snap|null>
export async function ntopRecover(generation:number,r:NtopRecover){
  exact(r,'request_id action')
  requireValue(isId(r.request_id)&&['inspect','cancel','fetch','reconcile'].includes(r.action),'恢复请求')
  if(r.action==='inspect'){
    const info=await send<NtopRecoverView>('ntop_recover',r,generation)
    exact(info,'request_id profile_id mode pending state code job'+optionalKeys(info,'staging'))
    if(info.staging!==undefined)requireValue(staging(info.staging),'暂存标识')
    job(info.job)
    requireValue(info.request_id===r.request_id&&isId(info.profile_id)&&(info.mode==='local'||info.mode==='remote')&&
      typeof info.pending==='boolean'&&Object.hasOwn(phases,info.state)&&(info.code===null||Object.hasOwn(ntopErrors,info.code)),'恢复任务身份')
    return info
  }
  const s=await send<Snap|null>('ntop_recover',r,generation)
  if(r.action==='fetch'&&s===null)return null
  requireValue(s,'恢复结果')
  ntopSnap(s,'ntop_build',r.request_id)
  requireValue(r.action==='reconcile'||s.job.request_id!==r.request_id,'恢复作业')
  return s
}

export async function readView(
  generation:number,item:Tiny,attempt_id:string|null,live:()=>boolean,
  onProgress?:(view:View,loadingMore:boolean)=>void
){
  let view:View|undefined
  const seen=new Set<string>(),indices=new Set<number>()
  let cursor:string|null=null
  do{
    const page:View=await study(generation,{op:'open',study_id:item.study_id,revision:item.revision,attempt_id,limit:50,cursor})
    if(!live())return
    const projection=page.projection_ref
    ref(projection)
    requireValue(page.item.study_id===item.study_id&&page.item.revision===item.revision&&page.item.family===item.family&&
      (!attempt_id||attempt_id===page.attempt_id)&&projection.study_id===item.study_id&&
      projection.attempt_id===page.attempt_id&&projection.revision===item.revision&&
      (page.ref?sameRef(page.ref,projection):page.partial&&!page.can_resume&&page.attempt_state!=='completed')&&
      page.points.every(dot=>sameRef(dot.key.ref,projection)&&dot.layers&&
        (['raw','rounded','fine'] as const).every(layer=>!dot[layer]||dot.layers[layer])),'研究证据')
    if(page.item.family==='adjoint'){
      requireValue(!page.search&&!page.points.length&&(!page.input||page.input.kind==='adjoint')&&
        (!page.format||page.format==='optimization_adjoint_v1')&&(!page.ref||page.certification&&
          count(page.last_committed_seq!,0,21)&&sha(page.trace_sha256)),'伴随研究记录')
    }
    for(const row of page.rows.items){
      if(page.item.family==='adjoint')officialRow(row,page.certification)
      key(row.key)
      requireValue(!indices.has(row.key.index)&&sameRef(row.key.ref,projection),'研究证据')
      indices.add(row.key.index)
    }
    if(!view){
      view=page;attempt_id=view.attempt_id
      if(view.item.integrity==='invalid')return view
    }else{
      requireValue(sameRef(view.projection_ref,projection)&&!!view.ref===!!page.ref&&
        view.attempt_state===page.attempt_state&&view.partial===page.partial&&
        page.item.integrity===view.item.integrity&&page.item.integrity==='valid','研究分页版本')
      view.rows.items.push(...page.rows.items)
    }
    cursor=page.rows.next_cursor
    if(cursor){
      requireValue(!seen.has(cursor)&&page.rows.items.length,'研究游标')
      seen.add(cursor)
      if(onProgress&&view.item.integrity!=='invalid'){
        onProgress({...view,rows:{items:view.rows.items.slice(),next_cursor:cursor}},true)
      }
    }
  }while(cursor)
  view.rows.next_cursor=null
  return view
}
