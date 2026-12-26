import {call} from './bridge'
import type {Job} from './data'

export type Choice={mode:'auto'}|{mode:'manual';threads:number}
export type ComputeView={
  revision:number;choice:Choice;max_threads:number;auto_threads:number;cpu_limit:number;policy_version:1
}
type Request={action:'read'}|{action:'save';expected_revision:number;choice:Choice}
const MAX_THREADS=16
export const overCapacity=(v:ComputeView)=>v.choice.mode==='manual'&&v.choice.threads>v.max_threads
export async function compute(request:Request={action:'read'}){
  const v=await call<ComputeView>('compute_settings',{request})
  const allowed=(n:number)=>positive(n)&&n<=v.max_threads
  const bounded=(n:number)=>positive(n)&&n<=MAX_THREADS
  if(v.policy_version!==1||!Number.isSafeInteger(v.revision)||v.revision<0||
    !bounded(v.max_threads)||!allowed(v.auto_threads)||
    !(v.choice.mode==='auto'?v.auto_threads===v.cpu_limit:
      v.choice.mode==='manual'&&bounded(v.choice.threads)&&v.choice.threads===v.cpu_limit))
    throw Error('计算线程设置与本机可用资源不符，请重新读取。')
  return v
}
type Estimate={effective_threads:number;max_threads:number;mode:'auto'|'manual'}
export async function previewThreads(cellCount:number,dimension:number){
  const result=await call<Estimate>('compute_settings',{request:{action:'preview',cell_count:cellCount,dimension}})
  if(!positive(result.effective_threads)||!positive(result.max_threads)||result.effective_threads>result.max_threads||
      !['auto','manual'].includes(result.mode))throw Error('无法核对预计线程数。')
  return result
}
const stages={preparing:'预检',solving:'求解中',writing:'写入结果',completed:'已完成',paused:'已暂停',cancelled:'已取消',failed:'未完成'}
type Runtime={
  job_id:string;attempt_no:number;result_id?:string;mode:'manual'|'auto';cpu_limit:number;effective_threads?:number
  stage:keyof typeof stages;solve_ms?:number;postprocess_ms?:number;ready_age_ms?:number
}
type FirstFrame={
  generation:number;job_id:string;result_id:string;view_epoch:number;field:'Ts';mode:0
  submitted_ms:number;raf_ms:number;visible:boolean
}
const positive=(n:number)=>Number.isSafeInteger(n)&&n>0
const duration=(n?:number):n is number=>n!==undefined&&Number.isFinite(n)&&n>=0
export function runtime(job?:Job){
  const r=(job as (Job&{runtime?:Runtime})|undefined)?.runtime
  if(r&&job&&r.job_id===job.id&&positive(r.attempt_no)&&positive(r.cpu_limit)&&Object.hasOwn(stages,r.stage))return r
}
export function runningLabel(job:Job){
  const r=runtime(job)
  return r?stages[r.stage]+' · 线程上限 '+r.cpu_limit:job.state==='submitted'?'正在启动':'正在计算'
}
export function solveLabel(job?:Job,resultId?:string){
  const r=runtime(job)
  if(job?.state==='completed'&&r?.stage==='completed'&&(!resultId||resultId===r.result_id)&&duration(r.solve_ms))
    return '求解 '+(r.solve_ms/1000).toFixed(1)+' s'
}
export type Completion={generation:number;runtime:Runtime;start:number;request:number;received:number}
export function measureFrame(done:Completion,event:FirstFrame,now:number){
  const r=done.runtime
  if(!event||event.generation!==done.generation||event.job_id!==r.job_id||!r.result_id||event.result_id!==r.result_id||
    r.stage!=='completed'||!duration(r.ready_age_ms)||!duration(event.view_epoch)||!Number.isSafeInteger(event.view_epoch)||
    event.field!=='Ts'||event.mode!==0||event.visible!==true||!duration(event.submitted_ms)||!duration(event.raf_ms)||
    !(done.start<=done.request&&done.request<=done.received&&done.received<=event.submitted_ms&&
      event.submitted_ms<=event.raf_ms&&event.raf_ms<=now))return
  const upper=r.ready_age_ms+event.raf_ms-done.request
  return {upper,lower:event.raf_ms-done.received,afterSolve:duration(r.postprocess_ms)?upper+r.postprocess_ms:undefined,
    complete:done.received-done.start,frame:event.raf_ms-done.start,epoch:event.view_epoch}
}
