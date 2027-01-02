import {call} from '../bridge'
import {unpack,type Field,type Report} from '../data'
import type {Locked} from '../mesh'
import type {SurfaceGrid} from '../Plan'
import {codes,scalarPair,unpackGroup,type Descriptor,type Quantity} from '../scalars'
import {samePick,sha} from './projection'
import type {CachedQuality} from './qualityMarks'
import type {DesignTicket,Grid,Origin,Pick,Range,Vec,View} from './types'
import type {ViewerTarget} from './state'

export type Reader=DesignTicket&{
  source:Origin;converged:boolean;topology:Locked['topology'];shape:Grid;inletsK:Range;domain_mm?:Vec
}
export function ticketReader(ticket:DesignTicket,target:ViewerTarget,view:View):Reader{
  const {pick}=ticket,{row,metrics}=target.detail
  const evidence=metrics.find(e=>e.condition_id===pick.condition_id&&e.variant===pick.variant&&e.grid===pick.grid)
  if(!samePick(target.pick,pick)||ticket.result_id!==target.result_id||ticket.result_id!==evidence?.result_id||
    target.config_sha256&&ticket.config_sha256!==target.config_sha256||
    !evidence.shape||!view.input||!ticket.read_capabilities.export_field_block)throw Error(stale)
  const input=view.input
  let inletsK:Range
  if(input.kind==='quick'){
    const c=input.cases.find(c=>String(c.case)===pick.condition_id)
    if(!c)throw Error(stale)
    inletsK=[c.T_in_hot_K,c.T_in_cold_K]
  }else{
    const c=input.kind!=='adjoint'&&input.conditions?.find(x=>x.condition_id===pick.condition_id)
    inletsK=c?[c.T_in_A_K,c.T_in_B_K]:[input.base.config.fluid_A.T_in_K,input.base.config.fluid_B.T_in_K]
  }
  return {...ticket,converged:target.detail.qualification?.convergence?.passed===true,source:{kind:'study',pick,config_sha256:ticket.config_sha256,label:row.label_zh},
    topology:row.topology,shape:evidence.shape,inletsK,domain_mm:row.domain_mm??undefined}
}
type Archive={result_sha256:string;metrics_sha256:string}
export type ReadField=Field&{archive:Archive}
type Design=Locked|Reader

function identity(load:Design){
  return {study_token:load.study_token,pick:load.source.pick,config_sha256:load.source.config_sha256,expected_result_id:load.result_id}
}
export const designIdentity=(load:Locked)=>identity(load)
type Identity={source:'study';pick:Pick;config_sha256:string;result_id:string|null}
function matches(load:Design,reply:Identity){
  return reply.source==='study'&&!!reply.pick?.key&&reply.config_sha256===load.source.config_sha256&&reply.result_id===load.result_id&&
    samePick(reply.pick,load.source.pick)
}
const stale='研究构型已失效，请重新载入'
export async function cachedQuality(load:Locked|Reader,generation:number,archive?:Archive){
  const request={v:1,op:'cached_quality',...identity(load)}
  const t='read_capabilities' in load?archive:load.thermal
  const reply=await call<Identity&{quality:CachedQuality|null}>('study_cached_quality',{request},generation)
  const q=reply.quality
  if(!matches(load,reply)||q&&(q.config_sha256!==load.source.config_sha256||
    q.result_sha256!==(t?.result_sha256??null)||q.metrics_sha256!==(t?.metrics_sha256??null)||
    !/^[0-9a-f]{64}$/.test(q.source_sha256)||!/^[0-9a-f]{64}$/.test(q.qc_sha256)||
    !load.domain_mm?.every((v,i)=>q.domain_mm[i]===v)||q.depth_source!=='archive'))throw Error(stale)
  return q
}
type Block=Identity&({available:false;reason:'screening';descriptor:null}|{
  available:true;descriptor:Report['descriptor']|Descriptor;producer_job_id:string;result_sha256:string;metrics_sha256:string
})
export async function studyScalars(load:Design,generation:number,grid:SurfaceGrid,quantity:Quantity,
  f:Field|undefined,live:()=>boolean,viewId='study'){
  const group=quantity!=='temperature'
  const reader='read_capabilities' in load
  if(reader&&(Date.parse(load.expires_utc)<=Date.now()||!load.read_capabilities[group?'export_field_group':'export_field_block']))throw Error(stale)
  const request={v:1,...identity(load),...group?{op:'export_field_group',group:quantity}:{op:'export_field_block'}}
  const b=await call<Block>(group?'describe_study_group':'describe_study_field',{request,viewId},generation)
  if(!b.available)throw Error('筛选结果没有三维求解场')
  const d=b.descriptor
  const archive=reader?(f as ReadField|undefined)?.archive:load.thermal
  const discard=!live()||!matches(load,b)||!sha(b.result_sha256)||!sha(b.metrics_sha256)||
    (!reader||group)&&(!archive||archive.result_sha256!==b.result_sha256||archive.metrics_sha256!==b.metrics_sha256)||
    d.result_id!==load.result_id||d.job_id!==b.producer_job_id
  const raw=await call<ArrayBuffer>(group?'field_group':'fields',{id:d.resource_id,discard},generation)
  if(discard||!live())throw Error(stale)
  if(group){
    if(!f||!('group' in d))throw Error(stale)
    return {...scalarPair(unpackGroup(f,quantity,d,raw)),fields:codes[quantity]}
  }
  const shape=d.cell_shape,dimension=shape.length
  if((dimension!==2&&dimension!==3)||!shape.every((n,i)=>n===load.shape[i])||
    (dimension===2&&load.shape[2]!==1))throw Error(stale)
  let offset=0
  const domain_m=grid.domain_m.length?grid.domain_m:shape.map(n=>{
    const axis=new Float64Array(raw,offset,n+1)
    offset+=axis.byteLength
    return axis[n]-axis[0]
  })
  const field=unpack(raw,{descriptor:d,inletsK:reader?load.inletsK:load.thermal!.inletsK,
    converged:reader?load.converged:load.thermal!.converged,metrics:{},requirements:{},
    nuOnlyApplicability:false,status:'unverified'},load.topology,{
    ...grid,domain_m,format:d.format,dimension,requested_shape:shape,actual_shape:shape,cell_count:shape[0]*shape[1]*(shape[2]??1),
    grid_kind:null,axes:null,warnings:[],errors:[],ports:grid.ports.map(p=>({...p,discrete_coverage:{axes:{}}}))
  })
  field.generation=generation
  return Object.assign(field,{archive:{result_sha256:b.result_sha256,metrics_sha256:b.metrics_sha256}})
}

export function sameFieldGrid(a:Field,b:Field){
  return a.topology===b.topology&&a.shape.length===b.shape.length&&a.shape.every((n,i)=>n===b.shape[i]&&
    a.axes[i].length===b.axes[i].length&&a.axes[i].every((x,j)=>x===b.axes[i][j]))
}
export function fieldDifference(a:Field,b:Field,phase:number){
  if(!sameFieldGrid(a,b)||!a.values[phase]||!b.values[phase])throw Error('两端网格或物理场不一致，无法直接相减。')
  return b.values[phase].map((v,i)=>v-a.values[phase][i])
}
