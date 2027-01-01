import type {Case,Metric,Source,Topology,HistoryOrigin,Migration} from '../data'

export type Visibility = 'visible' | 'hidden'
export type Entry = {
  physics_label?:string;read_only?:boolean;calibration_summary?:import('../calibration').Overall|null;legacy_co2?:import('../calibration').LegacyCO2
  number:number; root_job_id:string; job_id:string; row_version:number; hidden:boolean; state:string
  check_status?:string
  label:string; dimension:2|3; topology:Topology; actual_shape:number[]; same_build:boolean
  fluid_A:Case['fluid_A']['type']; fluid_B:Case['fluid_B']['type']
  inlet_summary?:Record<'A'|'B',{T_in_K:number;u_mps:number;control:'velocity'|'mass';mass_flow_kg_s:number|null}>|null
  Q:Metric|{value:null;unit:null;status:null}; nu_only_applicability:boolean; converged:boolean|null
  eligibility:{physical:string|null;applicability:string|null;design:string|null}
}
export type Page = {items:Entry[];total:number;index_revision:number;next_cursor:string|null}
export type Listing = Page & {visibility:Visibility;other:number}
export const empty:Listing = {visibility:'visible',items:[],total:0,index_revision:0,next_cursor:null,other:0}

export function appendPage(list:Listing, page:Page, cursor:string) {
  if(list.index_revision!==page.index_revision || list.next_cursor!==cursor) return
  const rows = new Map(list.items.map(row=>[row.root_job_id,row]))
  for(const row of page.items) {
    const old=rows.get(row.root_job_id)
    if(!old || row.row_version>=old.row_version) rows.set(row.root_job_id,row)
  }
  return {...list,...page,items:[...rows.values()].sort((a,b)=>b.number-a.number)}
}

export function upsertEntry(list:Listing, row:Entry):Listing {
  if((list.visibility==='hidden')!==row.hidden) return list
  const existing = list.items.find(item=>item.root_job_id===row.root_job_id)
  if(existing && row.row_version<existing.row_version) return list
  const items = existing
    ? list.items.map(item=>item.root_job_id===row.root_job_id ? row : item)
    : [row,...list.items].sort((a,b)=>b.number-a.number)
  return {...list,items,total:existing ? list.total : list.total+1}
}

export function sameEntry(a:Entry, b?:Entry) {
  return a.job_id===b?.job_id && a.root_job_id===b.root_job_id && a.row_version===b.row_version
}
export function historySource(origin:HistoryOrigin,config:Case,updates:Migration): Source {
  return {...origin,baseline:structuredClone(config),migration:updates.migration,changes:updates.changes}
}
export function submissionSource(source:Source,c:Case) {
  const {kind,label}=source
  if(kind==='study')return {kind,label,pick:source.pick,config_sha256:source.config_sha256}
  if(kind==='history')return {kind,label,number:source.number,job_id:source.job_id,config_sha256:source.config_sha256}
  if(kind==='file')return {kind,label,file_sha256:source.file_sha256}
  const changed=(source.baseline.solver.Nz>1)!==(c.solver.Nz>1)
  return {kind,id:source.id,label:changed?label+' → '+(c.solver.Nz>1?'3D':'2D'):label}
}
