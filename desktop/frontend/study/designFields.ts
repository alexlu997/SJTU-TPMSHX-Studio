import {call} from '../bridge'
import {unpack,type Field,type Report} from '../data'
import type {Locked} from '../mesh'
import type {SurfaceGrid} from '../Plan'
import {codes,scalarPair,unpackGroup,type Descriptor,type Quantity} from '../scalars'
import {samePick} from './projection'
import type {CachedQuality} from './qualityMarks'
import type {Pick} from './types'

export function designIdentity(load:Locked){
  return {study_token:load.study_token,pick:load.source.pick,config_sha256:load.source.config_sha256,expected_result_id:load.result_id}
}
type Identity={source:'study';pick:Pick;config_sha256:string;result_id:string|null}
function matches(load:Locked,reply:Identity){
  return reply.source==='study'&&reply.config_sha256===load.source.config_sha256&&reply.result_id===load.result_id&&
    samePick(reply.pick,load.source.pick)
}
const stale='研究构型已失效，请重新载入'
export async function cachedQuality(load:Locked,generation:number){
  const request={v:1,op:'cached_quality',...designIdentity(load)}
  const reply=await call<Identity&{quality:CachedQuality|null}>('study_cached_quality',{request},generation)
  const q=reply.quality
  if(!matches(load,reply)||q&&(q.config_sha256!==load.source.config_sha256||
    q.result_sha256!==(load.thermal?.result_sha256??null)||q.metrics_sha256!==(load.thermal?.metrics_sha256??null)||
    !/^[0-9a-f]{64}$/.test(q.source_sha256)||!/^[0-9a-f]{64}$/.test(q.qc_sha256)||
    !load.domain_mm.every((v,i)=>q.domain_mm[i]===v)||q.depth_source!=='archive'))throw Error(stale)
  return q
}
type Block=Identity&({available:false;reason:'screening';descriptor:null}|{
  available:true;descriptor:Report['descriptor']|Descriptor;producer_job_id:string;result_sha256:string;metrics_sha256:string
})
export async function studyScalars(load:Locked,generation:number,grid:SurfaceGrid,quantity:Quantity,f:Field|undefined,live:()=>boolean){
  const group=quantity!=='temperature'
  const request={v:1,...designIdentity(load),...group?{op:'export_field_group',group:quantity}:{op:'export_field_block'}}
  const b=await call<Block>(group?'describe_study_group':'describe_study_field',{request,viewId:'study'},generation)
  if(!b.available)throw Error('筛选结果没有三维求解场')
  const d=b.descriptor,t=load.thermal
  const discard=!live()||!matches(load,b)||!t||t.result_sha256!==b.result_sha256||t.metrics_sha256!==b.metrics_sha256||
    d.result_id!==load.result_id||d.job_id!==b.producer_job_id
  const raw=await call<ArrayBuffer>(group?'field_group':'fields',{id:d.resource_id,discard},generation)
  if(discard||!live()||!t)throw Error(stale)
  if(group){
    if(!f||!('group' in d))throw Error(stale)
    return {...scalarPair(unpackGroup(f,quantity,d,raw)),fields:codes[quantity]}
  }
  const shape=load.shape
  const field=unpack(raw,{descriptor:d,inletsK:t.inletsK,converged:t.converged,metrics:{},requirements:{},
    nuOnlyApplicability:false,status:'unverified'},load.topology,{
    ...grid,format:d.format,dimension:3,requested_shape:shape,actual_shape:shape,cell_count:shape[0]*shape[1]*shape[2],
    grid_kind:null,axes:null,warnings:[],errors:[],ports:grid.ports.map(p=>({...p,discrete_coverage:{axes:{}}}))
  })
  field.generation=generation
  return field
}
