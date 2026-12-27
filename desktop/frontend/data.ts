import type { Preview } from './Plan'
import {fieldCodes} from './recolor'
import type { Scalars } from './scalars'
import {extent,type Limits} from './colormaps'
export type AppMode = 'report'|'workbench'|'study'
export type Topology = 'Gyroid'|'Diamond'
export const fluidNames = {air:'空气', water:'水', sco2:'sCO₂', co2:'CO₂'}
type Inlet = { type:keyof typeof fluidNames; T_in_K:number; u_mps:number; P_in_Pa:number; mass_flow_kg_s:number|null }
type Port = {dir:number; uniform_inlet_2d:boolean} & Record<string,number|boolean|null>
export type Case = {
  geometry: {tpms:Topology; L_cell_mm:number; t_wall_mm:number; k_s_W_mK:number; L_dom_m:number; H_dom_m:number; Lz_m:number|null; delta_levelset:number}
  fluid_A: Inlet; fluid_B: Inlet; bc_A:Port; bc_B:Port
  solver:{Nx:number;Ny:number;Nz:number} & Record<string,number|string|boolean|null>
  flags:{desktop_hx_v1?:boolean;temp_unit:string;variable_rho_cp:boolean}; extrap:{allow:boolean}; envelope_mode:string
  zones:Record<string,unknown>; df_mode:string; sco2_nu:Record<string,unknown>
}
export type Template = {id:string;label:string;config:Case}
export type Migration={migration?:string|null;changes?:{field:string;before:unknown;after:unknown}[]}
export type HistoryOrigin={kind:'history';number:number;label:string;job_id:string;config_sha256:string}
export type Source = (HistoryOrigin & Migration & {baseline:Case}) | ({kind:'file';label:string;file_sha256:string;baseline:Case}&Migration) | {kind:'template';id:string;label:string;baseline:Case}
  | (import('./study/types').Origin & {baseline:Case})
export function fluids(c:Case){return fluidNames[c.fluid_A.type]+'–'+fluidNames[c.fluid_B.type]}
export function counts({Nx,Ny,Nz}:Case['solver']){return Nz>1?[Nx,Ny,Nz]:[Nx,Ny]}
export type Session = { workspace_mode:'test'|'user'; workspace_id:string; generation:number; cases:Template[]; hello:{desktop_physics:string;phase_v2:boolean;resources_sha256:string; protocol:string; package_version:string; native_libraries:{name:string}[] } }
export type JobRuntime = {
  job_id:string; attempt_no:number; result_id?:string
  outer_iteration?:number; outer_max?:number; pause_requested?:boolean; cancel_requested?:boolean
  seq?:number; worker_updated_ms?:number
  mode:'auto'|'manual'; cpu_limit:number; effective_threads?:number
  stage:'preparing'|'solving'|'writing'|'completed'|'paused'|'cancelled'|'failed'
  solve_ms?:number; postprocess_ms?:number; ready_age_ms?:number
}
export type Job = { calibration_evidence?:import('./calibration').Evidence|null; started?:number; changed?:number; contact?:number; sending?:'pause'|'cancel'; controlError?:string; id:string; state:string; resumeFailed?:boolean; recovery?:{reason:'cancelled'|'interrupted'|'failed';parent:Job}; warnings:{message:string}[]; progress:number|null; error?:string; runtime?:JobRuntime }
export type FirstFrame = {
  generation:number; job_id:string; result_id:string; view_epoch:number; field:'Ts'; mode:0
  submitted_ms:number; raf_ms:number; visible:boolean
}
export type Metric = {value:number|null;unit:string;status:string}
export type Field = {
  generation?:number; attempt_no?:number
  job_id:string; result_id:string; topology:Topology; grid:Preview; shape:number[]; limits:Limits; ranges:Limits[]; converged:boolean; nuOnlyApplicability:boolean;
  inletsK:[number,number]; metrics:Record<string,Metric>; engineeringMetrics?:Record<string,Metric>; requirements:Record<string,boolean>; status:string;
  axes:Float64Array[]; values:Float64Array[]
}
export type Probe = [number,number,number] & {phase?:number;geometryEpoch?:number;resultId?:string;cursor?:[number,number];world?:[number,number,number];smooth?:boolean;vertex?:{field:string;value:number;indices:number[];weights:number[]}}
export type Report = Pick<Field,'inletsK'|'metrics'|'engineeringMetrics'|'requirements'|'status'|'converged'|'nuOnlyApplicability'> & {descriptor:{cell_shape:number[];job_id:string;result_id:string;resource_id:string;byte_length:number;format:string}}
export const phases = ['流体 A','流体 B','固体']
export function unpack(raw:ArrayBuffer,report:Report,topology:Topology,grid:Preview): Field {
  const {descriptor:d,...meta}=report, shape=d.cell_shape
  if(!(raw instanceof ArrayBuffer)||d.format!=='tm1.field-block/0'||raw.byteLength!==d.byte_length)throw Error('场数据传输错误')
  if (![2,3].includes(shape.length)||shape.some(d=>!Number.isSafeInteger(d)||d<1)) throw Error('网格结构无效')
  let offset=0
  function take(size:number) {
    const result=new Float64Array(raw,offset,size)
    offset+=size*8
    return result
  }
  const axes=shape.map(d=>take(d+1))
  const cells=shape.reduce((a,b)=>a*b,1)
  const values=phases.map(()=>take(cells))
  if(offset!==raw.byteLength)throw Error('场数据长度不一致')
  const ranges=values.map(extent)
  const limits:Limits=[Math.min(...ranges.map(r=>r[0])),Math.max(...ranges.map(r=>r[1]))]
  if(grid.dimension!==shape.length||shape.some((n,i)=>grid.actual_shape?.[i]!==n||Math.abs(span(axes[i])-grid.domain_m[i])>1e-12))throw Error('运行快照与结果网格不一致')
  return {...meta,topology,grid,job_id:d.job_id,result_id:d.result_id,shape,axes,values,limits,ranges}
}
export function idx(f:Field,[i,j,k]:Probe){return (i*f.shape[1]+j)*(f.shape[2]??1)+k}
export function reading(f:Field,p:Probe,phase=p.phase!,scalar:Scalars=f){
  if(p.resultId!==undefined&&p.resultId!==f.result_id)return
  if(p.vertex){
    const expected=scalar===f?fieldCodes[phase]:scalar.fields?.[phase]
    if(p.phase!==undefined&&p.phase!==phase)return
    if(p.vertex.field===undefined?scalar!==f:p.vertex.field!==expected)return
    return p.vertex.value
  }
  return p.smooth?interpolated(f,phase,p,scalar):scalar.values[phase][idx(f,p)]
}
export function pressure(pa:number|null){
  if(pa==null)return '—'
  const kpa=pa/1000
  return (Math.abs(kpa)<0.001?+kpa.toPrecision(3):+kpa.toFixed(3))+' kPa'
}
export function heat(w:number|null){
  return w==null?'—':w.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})
}
export function scalePoint(t:number,[lo,hi]:Limits){
  const outside=t>hi?'超上限':t<lo?'低于下限':''
  const y=outside?(t>hi?0:100):lo===hi?50:100*(hi-t)/(hi-lo)
  return {y,outside}
}
export function center(a:Float64Array,i:number){return 500*(a[i]+a[i+1])}
export function cell(a:Float64Array,x:number){
  let lo=0,hi=a.length-1
  while(hi-lo>1){const mid=(hi+lo)>>>1; if(a[mid]<=x)lo=mid;else hi=mid}
  return lo
}
export function span(a:Float64Array){return a[a.length-1]-a[0]}
// Clamp to the nearest cell center outside the interpolation interval.
export function weights(a:Float64Array,x:number){
  const mid=(i:number)=>(a[i]+a[i+1])/2
  let lo=0,hi=a.length-2
  if(x<=mid(lo))return {lo,hi:lo,t:0}
  if(x>=mid(hi))return {lo:hi,hi,t:0}
  while(hi-lo>1){const i=(lo+hi)>>>1;if(mid(i)<=x)lo=i;else hi=i}
  return {lo,hi,t:(x-mid(lo))/(mid(hi)-mid(lo))}
}
type Pair=ReturnType<typeof weights>
export function bilinear(f:Field,p:number,k:number,x:Pair,y:Pair,scalar:Scalars=f){
  const a=scalar.values[p], nz=f.shape[2]??1,ny=f.shape[1]
  const val=(i:number,j:number)=>a[(i*ny+j)*nz+k]
  const row=(j:number)=>val(x.lo,j)*(1-x.t)+val(x.hi,j)*x.t
  return row(y.lo)*(1-y.t)+row(y.hi)*y.t
}
export function interpolated(f:Field,p:number,probe:Probe,scalar:Scalars=f){
  const [x,y]=probe.cursor!
  return bilinear(f,p,probe[2],weights(f.axes[0],x),weights(f.axes[1],y),scalar)
}
