import {benchmark, benchRun, call, connection, fieldTimings, warmSurface} from '../bridge'
import {unpack, type HistoryOrigin,type Migration,type Case, type Field, type Job, type Report, type Topology} from '../data'
import type {Preview} from '../Plan'
import type {FactSet} from '../report/protocol'
import {sameEntry,type Entry} from './historyState'

// Only the selected result holds a complete preview.
export type Run = Readonly<{
  number: number
  label: string
  config: Case
  resolved: Case
  entry?: Entry
  resultId?:string
  job: Job
  topology: Topology
  grid: Preview
}>
export type Selection = {run: Run; field: Field}

export function qualification(status: string) {
  return status === 'eligible' ? '通过计算门槛' : status === 'rejected' ? '未通过' : '未核实'
}

export type Original={job_id:string;number:number;config:Case;resolved:Case;config_sha256:string;physics_label:string;read_only:boolean}
export type Candidate=Migration&{source:HistoryOrigin;job_id:string;number:number;config:Case;gridChanged:boolean;flowChanged:boolean}
export function reference({job_id:jobId,row_version:rowVersion}:Entry){return {jobId,rowVersion}}
export async function parameters(row:Entry){
  const p=await call<Original>('history_parameters',reference(row))
  if(p.job_id!==row.job_id||p.number!==row.number)throw Error('历史条目已变更')
  return p
}
export async function copyHistory(row:Entry){
  const p=await call<Candidate>('history_copy',reference(row))
  if(p.job_id!==row.job_id||p.number!==row.number||p.source.job_id!==row.job_id||p.source.number!==row.number||
    p.source.kind!=='history'||!p.source.config_sha256)throw Error('历史来源已变更，请重新选择')
  return p
}
export async function archive(row:Entry):Promise<Run>{
  const opened=await call<Opened>('history_open',reference(row))
  return fromOpened(row,opened)
}
export type Opened=Pick<Run,'config'|'grid'|'resolved'>&{calibration_evidence:Job['calibration_evidence'];item:Entry;job_id:string;result_id:string;warnings:Job['warnings']}
export function fromOpened(row:Entry,opened:Opened):Run{
  if(!sameEntry(row,opened.item)||opened.job_id!==row.job_id)throw Error('历史条目已变更')
  return {entry:opened.item,resultId:opened.result_id,number:row.number,label:row.label,topology:row.topology,grid:opened.grid,
    config:opened.config,resolved:opened.resolved,
    job:{id:row.job_id,state:row.state,progress:null,warnings:opened.warnings,calibration_evidence:opened.calibration_evidence}}
}

export async function loadRun(run: Run,live=()=>true): Promise<Selection> {
  const generation=connection()
  const {job: {id}, topology, grid} = run
  if(grid.dimension===3)warmSurface()
  if (benchmark) {
    for(const key of Object.keys(fieldTimings))delete fieldTimings[key]
    fieldTimings.start = performance.now()
  }
  if(!live())throw Error('结果已失效')
  const report = await call<Report>('describe', {id},generation)
  const d = report.descriptor
  if (benchmark) fieldTimings.described = performance.now()
  const runtime=run.job.runtime
  if (!live()||d.job_id !== id || run.resultId&&run.resultId!==d.result_id ||
      runtime&&(runtime.job_id!==id||runtime.result_id&&runtime.result_id!==d.result_id)) {
    await call('fields', {id: d.resource_id, discard: true},generation)
    throw Error('结果已失效')
  }
  const raw = await call<ArrayBuffer>('fields', {id: d.resource_id, discard: false},generation)
  if(!live())throw Error("结果已失效")
  if (benchmark) {
    fieldTimings.received = performance.now()
    fieldTimings.bytes = raw.byteLength
  }
  const field = unpack(raw, report, topology, grid)
  field.generation=generation
  if(runtime)field.attempt_no=runtime.attempt_no
  if (benchmark) {
    const {job_id,result_id,attempt_no,shape,converged}=field
    benchRun.loaded={job_id,result_id,attempt_no,shape,converged,topology}
    fieldTimings.unpacked = performance.now()
  }
  if ('__TM1_SELF_CHECK__' in window) {
    const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', raw))
    const sha256 = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
    Object.assign(window, {tm1Field: field, tm1Check: {...report, sha256,calibration_evidence:run.job.calibration_evidence}})
  }
  return {field,run}
}

export async function openEvidence(hash:string,set:FactSet,column:number,live:()=>boolean){
  const run=set.runs[column]
  const opened=await call<Opened>('report_verify',{id:set.thread_id,hash,seq:set.seq,column})
  if(!live()||opened.result_id!==run.result_id||opened.job_id!==run.job_id||opened.item.number!==run.number||
    opened.item.row_version!==run.row_version)throw Error('封存记录已改变')
  const result=await loadRun(fromOpened(opened.item,opened),live)
  const f=result.field
  if(!live()||f.axes.length!==run.dimension||f.axes.some((axis,i)=>{
    const edges=f.grid.axes?.['xyz'[i]]?.edges
    return !edges||edges.length!==axis.length||axis.length!==run.actual_shape[i]+1||
      axis.some((u,j)=>!Number.isFinite(u)||!Number.isFinite(edges[j])||Math.abs(u-edges[j])>1e-12)
  }))throw Error('实际网格与封存记录不一致')
  return result
}
