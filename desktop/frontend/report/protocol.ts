import type {StudyReference,Ref,Task,Base,FieldSpec,Grid,Range,Smoothness} from '../study/types'
import type {Evidence,Physics} from '../calibration'
import type {Case,Job,Metric} from '../data'
import type {Entry} from '../workbench/historyState'
import type {Thread} from './state'

export type Reference=Pick<Entry,'number'|'job_id'|'row_version'>&{expected_result_id?:string;expected_sha256?:string}
export const reference=({number,job_id,row_version}:Entry):Reference=>({number,job_id,row_version})
export type Binding={job_id:string;request_id:string;number:number}
export type ProposalData={
  preset:string;proposal_hash:string
  snapshot:{config:Case;resolved?:Case;grid?:{cell_count:number;actual_shape:number[]}
    report?:{calibration_evidence?:Evidence;warnings:{message:string}[]};parent?:Reference}
  sources:Record<string,{origin:string;quote?:string}>
}
export type MemoryView={
  enabled:boolean;content:string;bytes:number;max_bytes:number;digest:string
  health:'ok'|'invalid';warning:string|null;template:string
}
export type SweepChangeView={field:string;field_label:string;quote:string}
export type SweepPointView={
  calibration_evidence?:Evidence;index:number;label:string;proposal_hash:string;actual_shape:number[];cell_count:number;warning_count:number;warnings:string[]
}
export type SweepProposed={
  format:'Sweep/v1';phase:'proposed';sweep_id:string;sweep_hash:string
  base_kind:'preset'|'run';base_label:string;base_preset:string|null;base_run:Reference|null;base_changes?:SweepChangeView[];auto_grid:boolean
  parameter:string;parameter_label:string;mode:'values'|'linspace';points:SweepPointView[];total_cells:number
}
export type SweepApproved={
  format:'Sweep/v1';phase:'approved';sweep_id:string;sweep_hash:string
  selected_indices:number[];failure_policy:'stop_on_error'|'continue_on_error';point_requests:string[]
}
export type InletPreview=Pick<Case,'fluid_A'|'fluid_B'>&{index:number}
export type SweepCard={sweep:SweepProposed;inlets?:InletPreview[];sweep_token:string;hash:string;memory_warning?:string}
export type PointRuntime={
  index:number;label:string;request_id:string;state:string;job_id:string|null;number:number|null;error:string|null
}
export type SweepRuntimeSnapshot={
  seq:number;sweep_id:string;thread_id:string;generation:number;state:'running'|'stopping'|'completed'|'stopped'|'failed'
  current_pos:number;total:number;active_job_id:string|null;failure_policy:string;points:PointRuntime[];message:string|null
}
export type Card={proposal:ProposalData;token:string;hash:string;memory_warning?:string}
export type Accepted={job:Job&{number:number};request_id:string;hash:string;proposal_hash:string}
type AdjointTask={kind:'adjoint';base:Base;topology:Case['geometry']['tpms'];field_spec:FieldSpec&{n_ctrl_z:number};smoothness:Smoothness
  adjoint:{initial_mm:Range;min_wall_mm:number;filter_radius_m:Range;smooth_weight:number;penalty:number;pressure_factor:Range
    steps:number;max_evaluations:number;branch_policy:'reject'|'one_sided';qc:'on_demand'|'after_solve'}}
type AdjointMetric='Q_adv_A'|'Q_adv_B'|'dP_A'|'dP_B'|'T_out_A'|'T_out_B'
type Role='baseline'|'candidate'
export type AdjointEvidence={
  format:'optimization_adjoint_v1';role:Role;source:'official';source_step:number;task_sha256:string
  control_shape:Grid;control_sha256:string;sampled_sha256:string;control_ranges_mm:[Range,Range];sampled_ranges_mm:[Range,Range]
  official:Record<Role,{row_sha256:string;result_id:string;metrics:Record<AdjointMetric,number>;inlet_mass_kg_s:Record<'A'|'B',number>}>
  states:{recompute:'passed';comparison:'improved'|'no_gain'|'constraint_failed';physical:'passed'|'failed'|'unverified'
    design:'eligible'|'rejected'|'unverified';qc:'not_run'|'pass'|'warn'|'fail'|'unresolved';handoff:'disabled'|'ready'|'research_only'}
  comparison:{difference:Record<AdjointMetric,number>;relative:Record<AdjointMetric,number|null>
    inlet_mass_change_kg_s:Record<'A'|'B',number>;margin_Pa:Record<'dP_A'|'dP_B',number>}
  design_reasons:string[];calibration_warnings:string[];qc_warnings:string[];qc_failures:string[];qc_unresolved:string[]
  trace:{source:'geometry_surrogate_v1';accepted_steps:number;evaluations:number;max_replay_defect:number;max_linear_residual:number}
}
export type StudyColumn={reference:StudyReference;condition:string;dimension:2|3;topology:string;actual_shape:number[]|null;policy:string
  eligibility:string;converged:boolean|null;calibration_evidence:{status:string}|null;metrics:Record<string,Metric>;reasons:string[]}&(
  {kind:'quick'|'parametric'|'continuous';adjoint?:never}|{kind:'adjoint';adjoint:AdjointEvidence})
type Sealed={id:string;seq:number;origin:string;thread_id:string}
export type StudySet=Sealed&{format:'StudyFactSet/v1';columns:StudyColumn[];comparison:null|{grouped_only:boolean;changed_factors:string[]
  baseline:number|null;design_eligible:boolean;rows:{column:number;delta:Record<string,number|null>;pec:Record<'A'|'B',Metric>|null}[]}}
export type QcSet=Sealed&{format:'QcFactSet/v1';reference:StudyReference;qc_sha256:string;state:string;coverage:string;wall:{certified:boolean|null}
  metrics:Record<string,Metric>;failures:string[];unresolved:string[];export_allowed:boolean}
export type EvidenceSet=FactSet|StudySet|QcSet
export type StudyProposal={format:'StudyProposal/v1';study_proposal_hash:string;source_refs:(StudyReference|Ref)[]
  grounding:{quote:string}[];task_sha256:string;warnings:string[]}&(
  {kind:'quick'|'parametric'|'continuous'|'quick_verify'|'fine'|'preview';task:Task;cost:{threads:number;evaluations:number|null}}|
  {kind:'adjoint';task:AdjointTask;cost:{threads:number;evaluations:number;steps:number;grid:Grid;control_dim:number
    solves_bound:number;official_recomputes:2;qc:AdjointTask['adjoint']['qc']}})
export type StudyCard={format:'StudyCard/v1';hash:string;token:string;study_proposal:StudyProposal
  provider_id?:string;model?:string;expires_utc_ms?:number}
export type StudyApproval={proposal_seq:number;study_proposal_hash:string;task_sha256:string;request_id:string;automatic:false}
export type StudyBinding={format:'StudyBinding/v1';approval_seq:number;job_id:string;request_id:string;kind:string;study_id:string|null;attempt_id:string|null;task_sha256:string;study_proposal_hash:string}
export type StudyReceipt={hash:string;study_job:{job_id:string;request_id:string};state:string;settled:boolean}
export type StudySelection={selected_picks:StudyReference[];selected_studies:Ref[]}
export function sourceIdentity(r:StudyReference){
  const p=r.pick,k=p.key,a=k.ref
  return JSON.stringify([a.study_id,a.attempt_id,a.revision,a.evidence_sha256,k.index,k.row_sha256,p.condition_id,p.grid,p.variant,r.config_sha256,r.result_id,r.result_sha256,r.metrics_sha256])
}
export function pickLabel(r:StudyReference){
  const p=r.pick
  return '研究 '+p.key.ref.study_id.slice(0,8)+' · 版本 '+p.key.ref.revision+' · 行 '+p.key.index+' · 工况 '+(p.condition_id==='current'?'当前':p.condition_id)+' · '+
    ({screening:'筛选',coarse:'粗网格',fine:'精网格'})[p.grid]+' · '+({screening:'初筛',raw:'原始',rounded:'取整',field:'连续场',verified:'复核'})[p.variant]
}
export type Answer=StudyCard|StudyReceipt|Card|SweepCard|Accepted|{text:string;hash:string;memory_warning?:string}|{hash:string;compaction:CompactionData;stats:ContextStats}|{hash:string;runtime:SweepRuntimeSnapshot}
export type Facts=Reference&Physics&{
  format:'RunFacts/v1';result_id:string;result_sha256:string;state:'completed'
  metrics:Record<string,Metric>;ports?:Record<'A'|'B',{dir?:number}>;eligibility:'eligible'|'rejected'|'unverified'
  converged:boolean|null;physics_ok:boolean|null;applicability_ok:boolean|null
  nu_only_applicability:boolean;reasons:string[];diagnostics:string[];actual_shape:number[];dimension:2|3
}
type Inlet={type:Case['fluid_A']['type'];T_in_K:number;u_mps:number;P_in_Pa:number;control:'mass'|'velocity';mass_flow_kg_s:number|null}
export type EvidenceRun=Facts&{topology:string;inlets:Record<'A'|'B',Inlet>;ports?:Record<'A'|'B',{dir?:number}>;geometry?:{L_cell_mm?:number;t_wall_mm?:number;tpms?:string};metrics_sha256:string}
export function isCrossFlowDirs(dirA?:number,dirB?:number){
  return typeof dirA==='number'&&typeof dirB==='number'&&Number.isInteger(dirA)&&Number.isInteger(dirB)&&
    dirA>=0&&dirB>=0&&Math.floor(dirA/2)!==Math.floor(dirB/2)
}
export type FactRef={seq:number;fact_set_id:string;column:number;metric:string}
type Segment={text:string}|{reference:FactRef}
type Cell={delta:number|null;relative_pct:number|null;reason:string}
export type PecCell={value:number|null;unit:string;status:string;reason:string}
type Comparison={
  format:'Comparison/v1';baseline:number|null;grouped_only?:boolean
  groups?:{policy_id:string;resources_sha256:string|null;formula_version:string|null;columns:number[]}[]
  columns:{number:number;group?:number;physics_label?:string;changed_factors:string[];display_passed:boolean}[]
  rows:{metric:string;cells:Cell[]}[]
  engineering_rows?:{metric:string;cells:Cell[]}[]
  pec?:Record<'A'|'B',PecCell[]>
}
export type FactSet={id:string;seq:number;format:'FactSet/v1';origin:string;thread_id:string;runs:EvidenceRun[];comparison:Comparison|null}
export const sealed=(r:EvidenceRun):Reference=>({job_id:r.job_id,row_version:r.row_version,number:r.number,expected_result_id:r.result_id,expected_sha256:r.result_sha256})
const H30_FACT_KEYS=new Set([
  'LMTD','UA','U','effectiveness','NTU',
  'h_v_A','h_v_B','h_A_A','h_A_B',
  'Nu_A','Nu_B','Re_A','Re_B','f_D_A','f_D_B','f_F_A','f_F_B',
])
export function computePec(base:Record<string,Metric>|undefined,cand:Record<string,Metric>|undefined,side:'A'|'B',isBase:boolean):PecCell{
  const nuKey=side==='B'?'Nu_B':'Nu_A',fKey=side==='B'?'f_D_B':'f_D_A'
  const bad=(reason:string):PecCell=>({value:null,unit:'1',status:'unavailable',reason})
  const bNu=base?.[nuKey],bF=base?.[fKey],cNu=cand?.[nuKey],cF=cand?.[fKey]
  if(!bNu||!bF||!cNu||!cF||bNu.unit!=='1'||bF.unit!=='1'||cNu.unit!=='1'||cF.unit!=='1')return bad('缺少 H30 指标')
  if(bNu.status!=='available'||bF.status!=='available'||bNu.value===null||bF.value===null||!Number.isFinite(bNu.value)||!Number.isFinite(bF.value)||bNu.value<=0||bF.value<=0)
    return bad('基准缺少有效 Nu 或 f_D')
  if(isBase)return {value:1,unit:'1',status:'available',reason:'基准'}
  if(cNu.status!=='available'||cF.status!=='available'||cNu.value===null||cF.value===null||!Number.isFinite(cNu.value)||!Number.isFinite(cF.value)||cNu.value<=0||cF.value<=0)
    return bad('指标不可用')
  const val=(cNu.value/bNu.value)/Math.cbrt(cF.value/bF.value)
  return Number.isFinite(val)&&val>0?{value:val,unit:'1',status:'available',reason:''}:bad('PEC 溢出')
}
function officialRole(c:StudyColumn){
  if(c.kind!=='adjoint')return !c.adjoint
  const a=c.adjoint,p=c.reference.pick,role=p.key.index===0?'baseline':p.key.index===1?'candidate':undefined
  if(!role||a?.format!=='optimization_adjoint_v1'||a.source!=='official'||a.role!==role||a.states?.recompute!=='passed'||
    p.condition_id!=='base'||p.grid!=='coarse'||p.variant!=='field'||a.trace?.source!=='geometry_surrogate_v1'||
    a.source_step!==(role==='baseline'?0:a.trace.accepted_steps)||!c.reference.result_id)return false
  const item=a.official?.[role]
  return item?.result_id===c.reference.result_id&&item.row_sha256===p.key.row_sha256&&
    c.metrics.Q?.value===Math.abs(item.metrics.Q_adv_A)&&
    (['Q_adv_A','Q_adv_B','dP_A','dP_B','T_out_A','T_out_B'] as const).every(k=>
      Number.isFinite(item.metrics[k])&&item.metrics[k]===c.metrics[k]?.value)&&
    (['A','B'] as const).every(s=>item.inlet_mass_kg_s[s]===c.metrics['mass_flow_'+s]?.value)
}
export function resolveFact(set:EvidenceSet,ref:FactRef):Metric|undefined{
  if(!Number.isSafeInteger(ref.column)||ref.column<0||set.seq!==ref.seq||set.id!==ref.fact_set_id)return
  if(set.format==='StudyFactSet/v1'||set.format==='QcFactSet/v1'){
    const c=set.format==='StudyFactSet/v1'?set.columns[ref.column]:ref.column===0?set:undefined
    if(!c||!Object.hasOwn(c.metrics,ref.metric))return
    if('kind' in c&&!officialRole(c))return
    const m=c.metrics[ref.metric],k=ref.metric
    const qc:Record<string,string>={min_normal_mm:'mm',min_clearance_mm:'mm',clearance_lower_mm:'mm',min_required_mm:'mm',unresolved_boxes:'1'}
    const screen:Record<string,string>={screening_Q_W:'W',screening_Q_cold_W:'W',screening_T_out_hot_K:'K',screening_T_out_cold_K:'K',
      screening_dP_hot_frac:'1',screening_dP_cold_frac:'1',screening_dP_A_Pa:'Pa',screening_dP_B_Pa:'Pa'}
    const dim='dimension' in c?c.dimension:3
    const solved:Record<string,string>={Q:dim===2?'W/m':'W',dP_A:'Pa',dP_B:'Pa',T_out_A:'K',T_out_B:'K',energy_imbalance_rel:'1',
      LMTD:'K',UA:dim===2?'W/(m K)':'W/K',U:'W/(m2 K)',h_v_A:'W/(m3 K)',h_v_B:'W/(m3 K)',h_A_A:'W/(m2 K)',h_A_B:'W/(m2 K)'}
    if('kind' in c&&c.kind==='adjoint')Object.assign(solved,{Q_adv_A:'W',Q_adv_B:'W',mass_flow_A:'kg/s',mass_flow_B:'kg/s'})
    const expected=set.format==='QcFactSet/v1'?qc[k]:c.reference.pick.grid==='screening'?screen[k]:solved[k]??(H30_FACT_KEYS.has(k)?'1':undefined)
    if(expected&&m.unit===expected&&m.status==='available'&&Number.isFinite(m.value))return m
    return
  }
  const r=set.runs[ref.column]
  if(!r)return
  const key=ref.metric
  if(['Q','T_out_A','T_out_B','dP_A','dP_B','energy_imbalance_rel'].includes(key)||H30_FACT_KEYS.has(key)){
    const m=r.metrics[key]
    if(m?.status==='available'&&Number.isFinite(m.value))return m
  }
  const match=/^(u|T_in|P_in)_([AB])$/.exec(key)
  if(!match)return
  const inlet=r.inlets[match[2] as 'A'|'B']
  const [value,unit]=match[1]==='u'?[inlet.u_mps,'m/s']:match[1]==='T_in'?[inlet.T_in_K,'K']:[inlet.P_in_Pa,'Pa']
  if(Number.isFinite(value))return {value,unit,status:'available'}
}
export type Change={field:string;quote:string}
export type CompactionData={
  format:'Compaction/v1';first_kept_seq:number;evidence_seqs:number[];summary:string
  tokens_before:number;trigger:'auto'|'manual';mode:'llm_summary'|'deterministic_only'
}
export type ContextStats={
  estimated_tokens:number;prompt_tokens:number|null;cached_tokens:number|null
  threshold:number;sealed_runs:number;compacted_through_seq:number|null;can_compact:boolean;can_compact_local:boolean
  memory_enabled:boolean;memory_bytes:number;memory_warning:string|null
}
export type Event={thread_id?:string;schema_version?:number;seq:number;kind:string;payload?:string}
export type Document=Thread&{events:Event[]}
export type Block={seq:number}&(
  {kind:'user'|'assistant'|'error'|'cancelled';text:string;segments?:Segment[]}
  |{kind:'evidence';set:FactSet}
  |{kind:'study_evidence'|'qc_evidence';set:StudySet|QcSet}
  |{kind:'study_proposal';data:StudyProposal;approval?:StudyApproval&{seq:number};binding?:StudyBinding}
  |{kind:'binding';binding:Binding}
  |{kind:'proposal';data:ProposalData}
  |{kind:'sweep';data:SweepProposed;approved?:SweepApproved}
  |{kind:'compaction';data:CompactionData}
)
export function project(events:Event[]):Block[]{
  const blocks:Block[]=[]
  for(const {seq,kind,payload,schema_version,thread_id} of events){
    if(!payload)continue
    const data=JSON.parse(payload)
    if(kind==='user'||kind==='assistant')blocks.push({seq,kind,text:String(data.text),...(kind==='assistant'&&data.segments?{segments:data.segments}:{})})
    if(kind==='evidence')blocks.push({seq,kind,set:data})
    if(['study_evidence','qc_evidence','study_proposal','study_approved','study_binding','compaction_v2'].includes(kind)){
      if(schema_version!==5)throw Error('研究记录版本无效')
      if(kind==='study_evidence'||kind==='qc_evidence'){
        if(data.seq!==seq||data.thread_id!==thread_id||data.format!==(kind==='study_evidence'?'StudyFactSet/v1':'QcFactSet/v1'))throw Error('研究证据身份无效')
        if(kind==='study_evidence'){
          for(const c of data.columns as StudyColumn[]){
            if(!officialRole(c))throw Error('伴随研究正式角色或来源无效')
            if(c.kind!=='adjoint')continue
            const r=c.reference.pick.key.ref
            const bound=blocks.some(b=>b.kind==='study_proposal'&&b.data.kind==='adjoint'&&b.data.task_sha256===c.adjoint.task_sha256&&
              b.binding?.study_id===r.study_id&&b.binding.attempt_id===r.attempt_id)
            if(data.origin==='binding'&&!bound)throw Error('伴随研究证据与审批回执不符')
          }
        }
        blocks.push({seq,kind,set:data})
      }
      if(kind==='study_proposal'){
        if(data.thread_id!==thread_id||data.format!=='StudyProposal/v1'||data.user_seq>=seq||data.kind!==data.task.kind)throw Error('研究提案身份无效')
        if(data.kind==='adjoint'){
          const {task,cost}=data as Extract<StudyProposal,{kind:'adjoint'}>
          const spec=task.field_spec,grid=task.base.config.solver
          if(data.source_refs.length!==1||!data.source_refs[0].study_id||!data.source_refs[0].attempt_id||
            data.base_sha256!==data.task_sha256||data.grounding.length||cost.official_recomputes!==2||
            cost.steps!==task.adjoint.steps||cost.evaluations!==task.adjoint.max_evaluations||cost.qc!==task.adjoint.qc||
            cost.solves_bound!==4*cost.evaluations+2||cost.control_dim!==2*spec.n_ctrl_x*spec.n_ctrl_y*spec.n_ctrl_z||
            cost.grid.join()!==[grid.Nx,grid.Ny,grid.Nz].join())throw Error('伴随研究任务或预算不一致')
        }
        blocks.push({seq,kind,data})
      }
      if(kind==='study_approved'||kind==='study_binding'){
        const target=blocks.find((b):b is Extract<Block,{kind:'study_proposal'}>=>b.kind==='study_proposal'&&b.data.study_proposal_hash===data.study_proposal_hash)
        if(!target||target.data.task_sha256!==data.task_sha256)throw Error('研究审批身份无效')
        if(kind==='study_approved'){
          if(target.approval||target.seq+1!==seq||target.seq!==data.proposal_seq||data.automatic!==false)throw Error('研究审批顺序无效')
          target.approval={...data,seq}
        }else{
          if(!target.approval||target.binding||data.kind!==target.data.kind||data.format!=='StudyBinding/v1'||target.approval.seq>=seq||target.approval.seq!==data.approval_seq||target.approval.request_id!==data.request_id)throw Error('研究回执身份无效')
          if(data.kind==='adjoint'){
            const source=target.data.source_refs[0]
            if(!data.study_id||!data.attempt_id||'pick' in source||data.study_id===source.study_id)throw Error('伴随研究回执未指向新研究')
          }
          target.binding=data
        }
      }
      if(kind==='compaction_v2'){
        if(data.format!=='Compaction/v2'||'evidence_seqs' in data||data.first_kept_seq>seq)throw Error('研究压缩记录无效')
        let previous=0
        for(const ref of data.evidence_refs){
          const source=blocks.find(b=>b.seq===ref.seq)
          if(!source||!('set' in source)||source.kind!==ref.kind||source.set.id!==ref.id||ref.seq<=previous||ref.seq>=data.first_kept_seq)throw Error('研究压缩来源无效')
          previous=ref.seq
        }
        blocks.push({seq,kind:'compaction',data:{...data,evidence_seqs:data.evidence_refs.map((x:{seq:number})=>x.seq)}})
      }
    }
    if(kind==='error'||kind==='cancelled')blocks.push({seq,kind,text:String(data.message)})
    if(kind==='proposal'){
      if(blocks.at(-1)?.kind==='proposal')blocks.pop()
      blocks.push({seq,kind,data})
    }
    if(kind==='sweep'){
      if(data.phase==='proposed'){
        blocks.push({seq,kind,data})
      }else if(data.phase==='approved'){
        const target=[...blocks].reverse().find((b):b is Extract<Block,{kind:'sweep'}>=>b.kind==='sweep'&&b.data.sweep_id===data.sweep_id)
        if(target)target.approved=data
      }
    }
    if(kind==='binding')blocks.push({seq,kind,binding:data})
    if(kind==='compaction')blocks.push({seq,kind,data})
  }
  return blocks
}
export function checkFacts(ref:Reference,v:Facts){
  if(v.format!=='RunFacts/v1'||v.state!=='completed'||v.number!==ref.number||v.job_id!==ref.job_id||
      v.row_version!==ref.row_version||![2,3].includes(v.dimension)||
      Object.entries({T_out_A:'K',T_out_B:'K',dP_A:'Pa',dP_B:'Pa',energy_imbalance_rel:'1'}).some(([k,u])=>v.metrics[k]?.unit!==u)||
      v.metrics.Q?.unit!==(v.dimension===2?'W/m':'W'))throw Error('结果标识或单位已变化，请重新核对运行历史。')
  return v
}
export const verdict=(s:string)=>s==='eligible'?'通过计算门槛':s==='rejected'?'不可用于设计':'未核实'
export function canSend(e:{key:string;shiftKey:boolean;isComposing:boolean;keyCode:number}){
  return e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229
}
export function currentCard(card:Card|undefined,doc:Document|undefined,block:Block){
  return card&&card.hash===doc?.hash&&block.kind==='proposal'&&block.data.proposal_hash===card.proposal.proposal_hash&&
    doc.events.at(-1)?.seq===block.seq?card:undefined
}

export type Adjustment={raw:string;unit:string}
export function unitsFor(unit:string){
  return unit==='K'?['K','℃']:unit==='Pa'?['kPa','Pa','MPa']:[unit]
}
export function initialValue(si:number,unit:string,quote?:string):Adjustment{
  if(unit==='K'&&quote&&/(℃|°C)$/.test(quote))return {raw:quote.slice(0,quote.endsWith('℃')?-1:-2).trim(),unit:'℃'}
  const value=unit==='Pa'?si/1000:si
  const raw=unit==='Pa'&&Math.abs(value)>=.001?Number(value.toFixed(3)):Number(value.toPrecision(7))
  return {raw:String(raw),unit:unitsFor(unit)[0]}
}
export type Edit={original:Adjustment;value:Adjustment}
export function changed({original,value}:Edit){
  return original.unit!==value.unit||original.raw!==value.raw.trim()
}
export function editsToChanges(edits:Record<string,Edit>):Change[]{
  return Object.entries(edits).filter(([,edit])=>changed(edit))
    .map(([field,{value}])=>({field,quote:adjustment(value)}))
}
export function adjustment({raw,unit}:Adjustment):string{
  const match=/^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(\S*)$/.exec(raw.trim())
  if(!match)throw Error('请输入有效数值')
  const suffix=match[2]==='°C'?'℃':match[2]||unit
  const allowed=unit==='℃'?'K':['kPa','MPa'].includes(unit)?'Pa':unit
  if(!unitsFor(allowed).includes(suffix))throw Error('请核对单位')
  const value=Number(match[1])
  if(!Number.isFinite(value)||value<=(suffix==='℃'?-273.15:0))
    throw Error(suffix==='℃'?'温度须高于 −273.15 ℃':'数值须大于零')
  return match[1]+' '+suffix
}

export type SweepKey={id:string;hash:string;through_seq:number;sweep_id:string;sweep_hash:string}
export const trendKeys=['Q','dP_A','dP_B','T_out_A','T_out_B'] as const
export type Trend=typeof trendKeys[number]
export type ChartChoice={kind:'trend';metric:Trend}|{kind:'tradeoff';pressure_side:'A'|'B'}
export type ChartSelection={sweep_id:string;sweep_hash:string;choice:ChartChoice;view_digest:string}
export type VerifiedSample=Required<Omit<Reference,'expected_result_id'>>&{
  calibration_evidence?:Evidence;result_id:string;source:{seq:number;fact_set_id:string;column:0}
  x:{kind:'numeric';value:number;unit:string}|{kind:'categorical';key:string}
  metrics:Record<Trend,Metric>
  engineering_metrics?:Record<string,Metric>
  qualification:Pick<Facts,'converged'|'physics_ok'|'applicability_ok'|'eligibility'|'nu_only_applicability'>
  changed_factors:string[]
}
export type SweepPoint={index:number;position:number;reason_code?:string}&(
  {status:'verified';sample:VerifiedSample}|
  {status:'pending'|'failed'|'paused'|'cancelled'|'unavailable'|'retryable';sample?:never})
type Tick={value:number;label:string}
export type Axis={label:string;unit:string;min:number;max:number}
export type Plot={choice:ChartChoice;available:boolean;reason_code?:string
  axes:{x:Axis;y:Axis};ticks:{x:Tick[];y:Tick[]};marks:{index:number;x:number;y:number;eligible:boolean}[]
  segments:[number,number][];nondominated_indices:number[];notes:string[]}
export type SweepView={grouped_only?:boolean;format:'SweepView/v1';generation:number;key:SweepKey;parameter:string;mode:string
  axis_kind:'numeric'|'categorical';points:SweepPoint[];plots:Plot[];view_digest:string}
export type SweepBlock=Extract<Block,{kind:'sweep'}>
export type SweepReading={checking?:boolean;view?:SweepView;error?:string}
export type InspectSweep=(view:SweepView,index:number)=>Promise<void>
export function sweepKey(doc:Document,plan:SweepProposed,through_seq=doc.seq):SweepKey{
  return {id:doc.id,hash:doc.hash,through_seq,sweep_id:plan.sweep_id,sweep_hash:plan.sweep_hash}
}
export function verifiedPoints(view:SweepView){
  return view.points.filter(p=>p.status==='verified')
}
export function qualified(s:VerifiedSample){
  const q=s.qualification
  return q.converged===true&&q.physics_ok===true&&q.applicability_ok===true&&q.eligibility==='eligible'&&q.nu_only_applicability===false
}
export function usable(name:Trend,m?:Metric){
  if(!m||m.status!=='available'||!Number.isFinite(m.value))return false
  return name==='Q'?['W','W/m'].includes(m.unit):m.unit===(name.startsWith('dP')?'Pa':'K')
}
function parseFluidLabel(label:string):string|undefined{
  const s=label.trim().toLowerCase().replaceAll('₂','2').replace(/\s+/g,'')
  if(['超临界二氧化碳','超临界co2','sco2'].includes(s))return 'sco2'
  if(['二氧化碳','co2'].includes(s))return 'co2'
  if(['空气','air'].includes(s))return 'air'
  if(['水','water'].includes(s))return 'water'
}
function expectedRunX(parameter:string,run:EvidenceRun):VerifiedSample['x']|undefined{
  const num=(value:number|null|undefined,unit:string)=>typeof value==='number'&&Number.isFinite(value)?({kind:'numeric',value,unit} as const):undefined
  const cat=(key:string|undefined)=>key?({kind:'categorical',key} as const):undefined
  const inlet=run.inlets[parameter.startsWith('a_')?'A':'B']
  switch(parameter){
    case 'cell':return num(run.geometry?.L_cell_mm,'mm')
    case 'wall':return num(run.geometry?.t_wall_mm,'mm')
    case 'topology':return cat(run.topology)
    case 'a_fluid':case 'b_fluid':return cat(inlet?.type)
    case 'a_temperature':case 'b_temperature':return num(inlet?.T_in_K,'K')
    case 'a_pressure':case 'b_pressure':return num(inlet?.P_in_Pa,'Pa')
    case 'a_mass':case 'b_mass':return inlet?.control==='mass'?num(inlet.mass_flow_kg_s,'kg/s'):undefined
    case 'a_velocity':case 'b_velocity':return inlet?.control==='velocity'?num(inlet.u_mps,'m/s'):undefined
  }
}
function plannedPointX(parameter:string,label?:string):VerifiedSample['x']|undefined{
  if(!label)return
  const q=label.trim()
  if(parameter==='topology'){
    const t=['Gyroid','Diamond'].find(v=>v.toLowerCase()===q.toLowerCase())
    return t?{kind:'categorical',key:t}:undefined
  }
  if(parameter==='a_fluid'||parameter==='b_fluid'){
    const f=parseFluidLabel(q)
    return f?{kind:'categorical',key:f}:undefined
  }
  const m=/^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(\S+)$/.exec(q)
  if(!m)return
  const n=Number(m[1]),u=m[2]
  if(!Number.isFinite(n))return
  const pair:[number,string]|undefined=
    (parameter==='a_temperature'||parameter==='b_temperature')&&(u==='℃'||u==='°C')?[n+273.15,'K']:
    (parameter==='a_temperature'||parameter==='b_temperature')&&u==='K'?[n,'K']:
    (parameter==='a_velocity'||parameter==='b_velocity')&&u==='m/s'?[n,'m/s']:
    (parameter==='a_mass'||parameter==='b_mass')&&u==='kg/s'?[n,'kg/s']:
    (parameter==='a_pressure'||parameter==='b_pressure')&&u==='Pa'?[n,'Pa']:
    (parameter==='a_pressure'||parameter==='b_pressure')&&u==='kPa'?[n*1e3,'Pa']:
    (parameter==='a_pressure'||parameter==='b_pressure')&&u==='MPa'?[n*1e6,'Pa']:
    (parameter==='cell'||parameter==='wall')&&u==='mm'?[n,'mm']:undefined
  if(!pair||!Number.isFinite(pair[0])||pair[0]<=0)return
  return {kind:'numeric',value:pair[0],unit:pair[1]}
}
function sameX(a:VerifiedSample['x'],b:VerifiedSample['x']|undefined){
  if(!b||a.kind!==b.kind)return false
  if(a.kind==='categorical'&&b.kind==='categorical')return a.key===b.key
  if(a.kind==='numeric'&&b.kind==='numeric')
    return a.unit===b.unit&&Math.abs(a.value-b.value)<=1e-9*Math.max(1,Math.abs(a.value),Math.abs(b.value))
  return false
}
export function sweepChecks(sweepId:string,sets:FactSet[],owner:Map<number,string>,view?:SweepView){
  const checks:Record<string,boolean>={}
  for(const set of sets)if(owner.get(set.seq)===sweepId)checks[evidenceKey(set)]=false
  if(!view)return checks
  for(const {sample} of verifiedPoints(view)){
    if(owner.get(sample.source.seq)!==sweepId)throw Error('证据冲突，请核对原件')
    checks[evidenceKey({seq:sample.source.seq,id:sample.source.fact_set_id})]=true
  }
  return checks
}
export function checkView(view:SweepView,key:SweepKey,generation:number,plan:SweepProposed,approved:SweepApproved,sets:FactSet[]){
  const conflict=():never=>{throw Error('证据冲突，请核对原件')}
  if(view.format!=='SweepView/v1'||view.generation!==generation||!view.view_digest||
    view.parameter!==plan.parameter||view.mode!==plan.mode||
    (Object.keys(key) as (keyof SweepKey)[]).some(k=>view.key[k]!==key[k])||
    view.points.length!==approved.selected_indices.length||view.plots.length!==(view.grouped_only?0:7)||
    plan.sweep_id!==key.sweep_id||plan.sweep_hash!==key.sweep_hash||
    approved.sweep_id!==key.sweep_id||approved.sweep_hash!==key.sweep_hash)conflict()
  const jobs=new Set<string>()
  const byKey=new Map(sets.map(v=>[evidenceKey(v),v]))
  const planByIndex=new Map(plan.points.map(pt=>[pt.index,pt]))
  for(const [i,p] of view.points.entries()){
    if(p.index!==approved.selected_indices[i]||p.position!==i)conflict()
    if(p.status!=='verified'){
      if(p.sample||!['pending','failed','paused','cancelled','unavailable','retryable'].includes(p.status))conflict()
      continue
    }
    const s=p.sample,ref=s.source
    const set=byKey.get(evidenceKey({seq:ref.seq,id:ref.fact_set_id}))
    const run=set?.runs[0]
    if(!set||!run||set.thread_id!==key.id||set.origin!=='binding'||set.runs.length!==1||ref.column!==0||
      ref.seq>key.through_seq||s.number!==run.number||s.job_id!==run.job_id||s.result_id!==run.result_id||
      s.row_version!==run.row_version||s.expected_sha256!==run.result_sha256||jobs.has(s.job_id))conflict()
    for(const k of ['converged','physics_ok','applicability_ok','eligibility','nu_only_applicability'] as const)
      if(s.qualification[k]!==run![k])conflict()
    if(s.calibration_evidence?.overall.evidence_sha256!==run!.calibration_evidence?.overall.evidence_sha256||
      s.calibration_evidence&&s.calibration_evidence.stage!=='solved')conflict()
    if(s.x.kind!==view.axis_kind||s.x.kind==='numeric'&&!Number.isFinite(s.x.value))conflict()
    const runX=expectedRunX(plan.parameter,run!)
    const planLabel=planByIndex.get(p.index)?.label
    const planX=plannedPointX(plan.parameter,planLabel)
    if(!sameX(s.x,runX)||!sameX(s.x,planX))conflict()
    for(const k of trendKeys){
      const m=s.metrics[k],original=run!.metrics[k]
      if(m.unit!==original.unit||m.status!==original.status||m.value!==null&&m.value!==original.value||
        m.status==='available'&&(!usable(k,m)||k==='Q'&&m.unit!==(run!.dimension===2?'W/m':'W')))conflict()
    }
    const expectedH30=Object.keys(run!.metrics).filter(k=>H30_FACT_KEYS.has(k))
    const em=s.engineering_metrics
    if(expectedH30.length>0){
      if(!em||typeof em!=='object')throw Error('证据冲突，请核对原件')
      const actualKeys=Object.keys(em)
      if(actualKeys.length!==expectedH30.length)conflict()
      for(const k of expectedH30){
        const m=em[k],original=run!.metrics[k]
        if(!m||m.unit!==original.unit||m.status!==original.status||
          (m.status==='available'?(m.value===null||!Number.isFinite(m.value)||m.value!==original.value):m.value!==null))conflict()
      }
    }else if(em&&Object.keys(em).length>0){
      conflict()
    }
    jobs.add(s.job_id)
  }
  const samples=verifiedPoints(view)
  const policies=new Set(samples.map(({sample:{calibration_evidence:e}})=>JSON.stringify([e?.policy_id,e?.formula_version,e?.resources_sha256])))
  if((policies.size>1)!==!!view.grouped_only)conflict()
  for(const [i,plot] of view.plots.entries()){
    const c=plot.choice
    if(i<5?c.kind!=='trend'||c.metric!==trendKeys[i]:c.kind!=='tradeoff'||c.pressure_side!==(i===5?'A':'B'))conflict()
    const y=c.kind==='trend'?c.metric:'Q',x=c.kind==='tradeoff'?`dP_${c.pressure_side}` as const:undefined
    for(const k of ['x','y'] as const){
      const {min,max}=plot.axes[k]
      const tolerance=Number.EPSILON*Math.max(Math.abs(min),Math.abs(max))*2
      if(!Number.isFinite(max-min)||max<=min||plot.ticks[k].some(t=>!Number.isFinite(t.value)||
        t.value<min-tolerance||t.value>max+tolerance))conflict()
    }
    const drawn=new Map<number,boolean>()
    for(const m of plot.marks){
      const p=samples.find(p=>p.index===m.index)
      if(!p||drawn.has(m.index))throw Error('证据冲突，请核对原件')
      const s=p.sample
      const value=x?s.metrics[x].value:s.x.kind==='numeric'?s.x.value:p.position
      if(!usable(y,s.metrics[y])||x&&!usable(x,s.metrics[x])||m.x!==value||m.y!==s.metrics[y].value||
        plot.axes.y.unit!==s.metrics[y].unit||plot.axes.x.unit!==(x?'Pa':s.x.kind==='numeric'?s.x.unit:'')||
        m.eligible!==qualified(s)||m.x<plot.axes.x.min||m.x>plot.axes.x.max||m.y<plot.axes.y.min||m.y>plot.axes.y.max)conflict()
      drawn.set(m.index,m.eligible)
    }
    if(plot.available!==(drawn.size>=2)||plot.segments.some(([a,b])=>x||view.axis_kind==='categorical'||a+1!==b||!drawn.get(a)||!drawn.get(b))||
      plot.nondominated_indices.some(index=>!x||!drawn.get(index)))conflict()
  }
  return view
}
export function evidenceKey(set:Pick<FactSet,'seq'|'id'>){
  return set.seq+':'+set.id
}
export function evidenceIndex(blocks:Block[]){
  const sets=blocks.flatMap(b=>b.kind==='evidence'?[b.set]:[])
  const sweeps=new Map<string,SweepBlock>(),requests=new Map<string,string>(),jobs=new Map<string,string>()
  for(const block of blocks)if(block.kind==='sweep'&&block.approved){
    sweeps.set(block.data.sweep_id,block)
    for(const request of block.approved.point_requests)requests.set(request,block.data.sweep_id)
  }
  for(const block of blocks)if(block.kind==='binding'){
    const id=requests.get(block.binding.request_id)
    if(id)jobs.set(block.binding.job_id,id)
  }
  const all=blocks.flatMap<EvidenceSet>(b=>'set' in b?[b.set]:[])
  const bySeq=new Map(all.map(s=>[s.seq,s])),owner=new Map<number,string>()
  const bindingByJob=new Map<string,FactSet>(),setsBySweep=new Map<string,FactSet[]>()
  for(const set of sets){
    if(set.origin==='binding'&&set.runs[0]){
      const jobId=set.runs[0].job_id
      if(!bindingByJob.has(jobId))bindingByJob.set(jobId,set)
      const id=jobs.get(jobId)
      if(id){
        owner.set(set.seq,id)
        let list=setsBySweep.get(id)
        if(!list){list=[];setsBySweep.set(id,list)}
        list.push(set)
      }
    }
  }
  return {sets,all,sweeps,requests,jobs,bySeq,owner,bindingByJob,setsBySweep}
}

// One consumer drains a scope. Visible sources move ahead of background checks.
export function verificationQueue(run:(key:string)=>Promise<void>){
  const waiting=new Set<string>(),visible=new Set<string>(),seen=new Set<string>()
  let running=false,closed=false
  async function drain(){
    running=true
    try{
      while(!closed&&(visible.size||waiting.size)){
        const key=(visible.size?visible:waiting).values().next().value!
        waiting.delete(key);visible.delete(key);seen.add(key)
        await run(key)
      }
    }finally{running=false}
  }
  return {
    add(key:string,priority=false){
      if(closed||seen.has(key))return
      if(priority)visible.add(key)
      else waiting.add(key)
      if(!running)void drain()
    },
    close(){closed=true;visible.clear();waiting.clear()}
  }
}
