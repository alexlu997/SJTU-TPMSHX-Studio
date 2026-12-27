import {invoke} from '@tauri-apps/api/core'
import type {Entry} from './workbench/historyState'
import type {Preview} from './Plan'
import type {Case,Session,Job} from './data'

import type {Settings,Thread} from './report/state'
export const benchmark='__TM1_BENCH__' in window
export const settings=(action:object={kind:'read'},key?:string)=>invoke<Settings>('report_settings',{action,key})
export const threadList=()=>call<{items:Thread[];rebuilt:boolean}>('report_threads',{action:{kind:'list'}})
export const changeThread=(action:object)=>call<Thread|null>('report_threads',{action})
export const fieldTimings:Record<string,number>={}
export const benchRun:{
  completed?:{generation:number;job:Job;t_req:number;t4:number}
  loaded?:{job_id:string;result_id:string;attempt_no?:number;shape:number[];converged:boolean;topology:string}
}={}
let surface:Promise<typeof import('./Surface')>|undefined
export let preparedSurface:typeof import('./Surface').default|undefined
export function loadSurface(){
  return surface??=import('./Surface').then(module=>{
    preparedSurface=module.default
    return module
  })
}
export function warmSurface(){
  void loadSurface().catch(()=>{surface=undefined})
}
let generation=0
function offline(id:number,message:string){
  if(generation!==id)return
  generation=0;window.dispatchEvent(new CustomEvent('tm1-offline',{detail:message}))
}
window.addEventListener('tm1-exited',e=>offline((e as CustomEvent<number>).detail,'计算服务已退出，请重新连接。'))
export async function open(){
  const session=await invoke<Session>('connect')
  if (session.workspace_id!==(window as Window & {__TM1_WORKSPACE__?:string}).__TM1_WORKSPACE__) throw Error('工作区标识不匹配')
  if(session.hello.desktop_physics!=='hx-v1'||!session.hello.phase_v2||!session.hello.resources_sha256)
    throw Error('计算服务缺少桌面实验标定或相位建模能力，请检查版本。')
  document.documentElement.dataset.workspaceId=session.workspace_id
  document.documentElement.dataset.workspaceMode=session.workspace_mode
  generation=session.generation
  return session
}
export const connection=()=>generation
export async function prepareFigure(meta:object,blob:Blob,live:()=>boolean){
  const id=generation
  const bytes=await blob.arrayBuffer()
  if(!id||generation!==id||!live())throw Error('已停止生成')
  return invoke<string>('report_prepare_figure',bytes,{headers:{
    'x-tm1-figure':JSON.stringify({...meta,generation:id})
  }})
}
export async function call<T>(method:string,args:Record<string,unknown>={},id=generation):Promise<T>{
  if(!id)throw Error('计算服务未连接')
  try{
    const timing=benchmark&&(method==='simulate'||method==='job'&&args.action==='status')
    const t_req=timing?performance.now():0
    const value=await invoke<T>(method,{...args,generation:id})
    if(generation!==id)throw Error('会话已失效')
    if(timing&&(value as Job).state==='completed')benchRun.completed={generation:id,job:value as Job,t_req,t4:performance.now()}
    return value
  }catch(error){
    if(String(error).startsWith('计算服务已断开'))offline(id,String(error))
    throw error
  }
}


export async function saveImage(ref:object,blob:Blob){
  const id=generation
  const bytes=await blob.arrayBuffer()
  if(!id||generation!==id)throw Error('会话已失效')
  return invoke<{label:string}|null>('export_png',bytes,{headers:{
    'x-tm1-generation':String(id),'x-tm1-run':JSON.stringify(ref)
  }})
}

export async function historyFind(jobId:string){
  const row=await call<Entry|null>('history_find',{jobId})
  return row?.job_id===jobId?row:null
}
export async function historyBatch(jobIds:string[]){
  const generation=connection(),ids=[...new Set(jobIds)],rows:Entry[]=[]
  for(let i=0;i<ids.length;i+=64){
    const batch=ids.slice(i,i+64)
    const value=await call<Record<string,Entry>>('history_batch',{jobIds:batch},generation)
    for(const id of batch)if(value[id]?.job_id===id)rows.push(value[id])
  }
  return rows
}

export type Validated = {
  flows?:Flows
  grid: Preview
  config: Case
  resolved: Case
  revision: number
  report: {calibration_evidence?:import('./calibration').Evidence|null;errors?:{message:string}[];warnings:{message:string}[]}
}
export function preview(revision:number, config:Case, autoGrid:boolean,temporary=false) {
  if(config.solver.Nz>1&&!surface)warmSurface()
  return call<Validated>('preview',{revision,config,autoGrid,temporary})
}


export type Flows={revision:number;u_A_mps:number;u_B_mps:number;mass_flow_A_kg_s?:number;mass_flow_B_kg_s?:number}
export function resolveFlow(revision:number,config:Case,includeMassFlows:boolean) {
  if(includeMassFlows&&!config.geometry.Lz_m)throw Error('请先填写物理深度')
  return call<Flows>('resolve_flow',{revision,config,includeMassFlows})
}
