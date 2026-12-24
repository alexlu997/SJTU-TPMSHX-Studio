import type {Case,Job,Metric} from '../data'
import type {Entry} from '../workbench/historyState'
import type {Thread} from './state'

export type Reference=Pick<Entry,'number'|'job_id'|'row_version'>
export const reference=({number,job_id,row_version}:Entry):Reference=>({number,job_id,row_version})
export type Binding={job_id:string;request_id:string;number:number}
export type ProposalData={
  preset:string;proposal_hash:string
  snapshot:{config:Case;resolved?:Case;grid?:{cell_count:number;actual_shape:number[]}
    report?:{warnings:{message:string}[]};parent?:Reference}
  sources:Record<string,{origin:string;quote?:string}>
}
export type Card={proposal:ProposalData;token:string;hash:string}
export type Accepted={job:Job&{number:number};request_id:string;hash:string;proposal_hash:string}
export type Answer=Card|Accepted|{text:string;hash:string}
export type Facts=Reference&{
  format:'RunFacts/v1';result_id:string;result_sha256:string;state:'completed'
  metrics:Record<string,Metric>;eligibility:'eligible'|'rejected'|'unverified'
  converged:boolean|null;physics_ok:boolean|null;applicability_ok:boolean|null
  diagnostics:string[];actual_shape:number[];dimension:2|3
}
export type Change={field:string;quote:string}
export type Event={seq:number;kind:string;payload?:string}
export type Document=Thread&{events:Event[]}
export type Block={seq:number}&(
  {kind:'user'|'assistant'|'error'|'cancelled';text:string}
  |{kind:'binding';binding:Binding}
  |{kind:'proposal';data:ProposalData}
)
export function project(events:Event[]):Block[]{
  const blocks:Block[]=[]
  for(const {seq,kind,payload} of events){
    if(!payload)continue
    const data=JSON.parse(payload)
    if(kind==='user'||kind==='assistant')blocks.push({seq,kind,text:String(data.text)})
    if(kind==='error'||kind==='cancelled')blocks.push({seq,kind,text:String(data.message)})
    if(kind==='proposal'){
      if(blocks.at(-1)?.kind==='proposal')blocks.pop()
      blocks.push({seq,kind,data})
    }
    if(kind==='binding')blocks.push({seq,kind,binding:data})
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
