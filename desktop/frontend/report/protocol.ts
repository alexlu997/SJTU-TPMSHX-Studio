import type {Case,Job,Metric} from '../data'
import type {Entry} from '../workbench/historyState'
import type {Thread} from './state'

export type Reference=Pick<Entry,'number'|'job_id'|'row_version'>&{expected_result_id?:string;expected_sha256?:string}
export const reference=({number,job_id,row_version}:Entry):Reference=>({number,job_id,row_version})
export type Binding={job_id:string;request_id:string;number:number}
export type ProposalData={
  preset:string;proposal_hash:string
  snapshot:{config:Case;resolved?:Case;grid?:{cell_count:number;actual_shape:number[]}
    report?:{warnings:{message:string}[]};parent?:Reference}
  sources:Record<string,{origin:string;quote?:string}>
}
export type MemoryView={
  enabled:boolean;content:string;bytes:number;max_bytes:number;digest:string
  health:'ok'|'invalid';warning:string|null;template:string
}
export type SweepChangeView={field:string;field_label:string;quote:string}
export type SweepPointView={
  index:number;label:string;proposal_hash:string;actual_shape:number[];cell_count:number;warning_count:number;warnings:string[]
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
export type SweepCard={sweep:SweepProposed;sweep_token:string;hash:string;memory_warning?:string}
export type PointRuntime={
  index:number;label:string;request_id:string;state:string;job_id:string|null;number:number|null;error:string|null
}
export type SweepRuntimeSnapshot={
  seq:number;sweep_id:string;thread_id:string;generation:number;state:'running'|'stopping'|'completed'|'stopped'|'failed'
  current_pos:number;total:number;active_job_id:string|null;failure_policy:string;points:PointRuntime[];message:string|null
}
export type Card={proposal:ProposalData;token:string;hash:string;memory_warning?:string}
export type Accepted={job:Job&{number:number};request_id:string;hash:string;proposal_hash:string}
export type Answer=Card|SweepCard|Accepted|{text:string;hash:string;memory_warning?:string}|{hash:string;compaction:CompactionData;stats:ContextStats}|{hash:string;runtime:SweepRuntimeSnapshot}
export type Facts=Reference&{
  format:'RunFacts/v1';result_id:string;result_sha256:string;state:'completed'
  metrics:Record<string,Metric>;eligibility:'eligible'|'rejected'|'unverified'
  converged:boolean|null;physics_ok:boolean|null;applicability_ok:boolean|null
  nu_only_applicability:boolean;reasons:string[];diagnostics:string[];actual_shape:number[];dimension:2|3
}
type Inlet={type:Case['fluid_A']['type'];T_in_K:number;u_mps:number;P_in_Pa:number;control:'mass'|'velocity';mass_flow_kg_s:number|null}
export type EvidenceRun=Facts&{topology:string;inlets:Record<'A'|'B',Inlet>;metrics_sha256:string}
export type FactRef={seq:number;fact_set_id:string;column:number;metric:string}
type Segment={text:string}|{reference:FactRef}
type Cell={delta:number|null;relative_pct:number|null;reason:string}
type Comparison={format:'Comparison/v1';baseline:number;columns:{number:number;changed_factors:string[];display_passed:boolean}[];rows:{metric:string;cells:Cell[]}[]}
export type FactSet={id:string;seq:number;format:'FactSet/v1';origin:string;thread_id:string;runs:EvidenceRun[];comparison:Comparison|null}
export const sealed=(r:EvidenceRun):Reference=>({job_id:r.job_id,row_version:r.row_version,number:r.number,expected_result_id:r.result_id,expected_sha256:r.result_sha256})
export function resolveFact(set:FactSet,ref:FactRef):Metric|undefined{
  if(!Number.isSafeInteger(ref.column)||ref.column<0||set.seq!==ref.seq||set.id!==ref.fact_set_id)return
  const r=set.runs[ref.column]
  if(!r)return
  const key=ref.metric
  if(['Q','T_out_A','T_out_B','dP_A','dP_B','energy_imbalance_rel'].includes(key)){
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
export type Event={seq:number;kind:string;payload?:string}
export type Document=Thread&{events:Event[]}
export type Block={seq:number}&(
  {kind:'user'|'assistant'|'error'|'cancelled';text:string;segments?:Segment[]}
  |{kind:'evidence';set:FactSet}
  |{kind:'binding';binding:Binding}
  |{kind:'proposal';data:ProposalData}
  |{kind:'sweep';data:SweepProposed;approved?:SweepApproved}
  |{kind:'compaction';data:CompactionData}
)
export function project(events:Event[]):Block[]{
  const blocks:Block[]=[]
  for(const {seq,kind,payload} of events){
    if(!payload)continue
    const data=JSON.parse(payload)
    if(kind==='user'||kind==='assistant')blocks.push({seq,kind,text:String(data.text),...(kind==='assistant'&&data.segments?{segments:data.segments}:{})})
    if(kind==='evidence')blocks.push({seq,kind,set:data})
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
