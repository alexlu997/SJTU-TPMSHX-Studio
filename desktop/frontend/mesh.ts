import {call as invoke,connection} from './bridge'
import {useEffectEvent, useLayoutEffect, useState} from 'react'
import type {Field, Case} from './data'
import type {SurfaceGrid} from './Plan'
import type {Load,Pick} from './study/types'
import {samePick} from './study/projection'
import {meshFailure} from './meshPolicy'
import {clearDirectProjectionCache,fieldCodes,type ProjectionMessage,type ProjectionRequest,type ProjectionResult} from './recolor'

export const phaseCodes=['A','B','S'] as const
export const levels=['low','medium','high'] as const
export const MESH_CACHE_LIMIT=96*1024*1024
type Descriptor={
  format:string;resource_id:string|null;source:'config'|'result'|'study';job_id?:string|null;result_id?:string|null
  pick?:Pick;config_sha256?:string;study_result_id?:string|null;geometry_only?:boolean;unit?:string|null
  phase_plan_sha256?:string;source_mode?:string;wall_rule?:string;warnings_zh?:string[]
  phase:string;detail:string;topology:string;field?:string|null;phase_rule:string;domain_m:number[]
  vertex_count:number;triangle_count:number;byte_length:number
}
export type SurfaceData={descriptor:Descriptor;positions:Float32Array;normals:Float32Array;indices:Uint32Array;scalars?:Float32Array}
export type Locked=Load & {mode:'locked'}
type Owner=Field|Case|Locked
export type Source={grid:SurfaceGrid} & (
  {input:Case;f?:never;field?:never;study?:never}|{f:Field;field:number;input?:never;study?:never}|
  ({study:Locked;generation:number;input?:never;phasePlan?:string} & ({f:Field;field:number}|{f?:never;field?:never})))
export function meshRequest({f,input,study}:Source){
  if(study)return {source:'study',study_token:study.study_token,pick:study.source.pick,config_sha256:study.source.config_sha256}
  return f?{source:'result',job_id:f.job_id,result_id:f.result_id}:{source:'config',config:input}
}
export function matchesMesh(d:Descriptor,source:Source,phase:string,detail:string,initial?:string){
  const {grid,f,input,study}=source
  if(d.phase!==phase||d.detail!==detail||d.topology!==(f?.topology??input?.geometry.tpms??study?.topology)||
     d.domain_m?.length!==3||!d.domain_m.every((v,i)=>Math.abs(v-grid.domain_m[i])<=1e-12)||
     d.byte_length!==(f&&!study?28:24)*d.vertex_count+12*d.triangle_count)return false
  if(study)return d.format==='tm1.surface-mesh/1'&&d.source==='study'&&d.geometry_only===true&&
    d.job_id===null&&d.result_id===null&&d.field===null&&d.unit===null&&d.study_result_id===study.result_id&&
    (!source.phasePlan||source.phasePlan===d.phase_plan_sha256)&&d.wall_rule==='normal_offset_v2'&&/^[a-f0-9]{64}$/.test(d.phase_plan_sha256??'')&&
    d.config_sha256===study.source.config_sha256&&!!d.pick?.key?.ref&&samePick(d.pick,study.source.pick)
  return d.format==='tm1.surface-mesh/0'&&(f?d.source==='result'&&d.result_id===f.result_id&&
    d.job_id===f.job_id&&d.field===initial:d.source==='config')
}
type State={key:string;owner?:Owner;mesh?:SurfaceData;error?:string}
type Cached={mesh:SurfaceData;lastHash:string;geometryHash:string}
export const testing='__TM1_SELF_CHECK__' in window
export const transfers={described:0,opened:0,consumed:0,discarded:0,pending:0,errors:0,
  lastHash:'',geometryHash:'',descriptor:null as Descriptor|null,
  displayField:'',displayHash:'',displayOrigin:0,recolorCount:0,geometryRebuilds:0,shellBuilds:0}

// Generation- and source-isolated module cache survives <Activity> hides without leaking across cases.
const meshStore={
  generation:-1,
  owner:undefined as Owner|undefined,
  entries:new Map<string,Cached>(),
}
export function clearMeshCache(onlyOwner?:Owner){
  if(onlyOwner!==undefined&&meshStore.owner!==onlyOwner)return
  meshStore.entries.clear()
  meshStore.owner=undefined
  meshStore.generation=-1
  clearDirectProjectionCache()
}
export function cachedMeshPositions(owner?:Owner){
  if(meshStore.generation!==connection()||(owner!==undefined&&meshStore.owner!==owner))return [] as Float32Array[]
  return Array.from(meshStore.entries.values(),item=>item.mesh.positions)
}
function alignStore(generation:number,owner:Owner|undefined){
  if(meshStore.generation===generation&&meshStore.owner===owner)return
  meshStore.entries.clear()
  meshStore.generation=generation
  meshStore.owner=owner
  clearDirectProjectionCache()
}
// Hold one real reply in the hidden test to force a deterministic stale generation.
let hold:(()=>Promise<void>)|undefined
export function holdNextDescriptor(){
  let unblock!:()=>void,received!:()=>void
  const ready=new Promise<void>(resolve=>{received=resolve})
  const latch=new Promise<void>(resolve=>{unblock=resolve})
  hold=()=>{received();return latch}
  return {ready,unblock}
}
export async function digest(data:ArrayBuffer|Uint8Array<ArrayBuffer>){
  const bytes=new Uint8Array(await crypto.subtle.digest('SHA-256',data))
  return Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('')
}

// Serialize both mounted views. Pending generations only run if still current.
let flight=Promise.resolve()
export function useMesh(source:Source,phaseIndex:number,detailIndex:number,enabled:boolean,persistent=true){
  const {f,input,field,grid,study}=source
  const owner=study??f??input
  const phase=phaseCodes[phaseIndex],detail=levels[detailIndex]
  const request=meshRequest(source)
  const key=enabled?JSON.stringify({generation:study?source.generation:connection(),request:input?[input.geometry,input.zones]:request,
    phase,detail,phasePlan:study?source.phasePlan:undefined,policy:grid.mesh_risk?.[detail]}):''
  const currentField=useEffectEvent(()=>!study&&f?fieldCodes[field]:undefined)
  const [state,set]=useState<State>({key:''})
  const [retry,again]=useState(0)
  // Ephemeral views (such as report figure staging/inspection) release their cached meshes on unmount.
  useLayoutEffect(()=>()=>{if(!persistent)clearMeshCache(owner)},[persistent,owner])
  useLayoutEffect(()=>{
    const generation=connection()
    let active=true
    if(!enabled){
      clearMeshCache(owner)
      set({key:'',owner})
      return
    }
    if(study&&source.generation!==generation){set({key,error:'研究构型已失效，请重新载入'});return}
    alignStore(generation,owner)
    function show(entry:Cached){
      // Hashes identify the displayed wire block. Counters count only RPCs.
      if(testing){
        transfers.lastHash=entry.lastHash
        transfers.geometryHash=entry.geometryHash
        transfers.descriptor=entry.mesh.descriptor
      }
      set({key,owner,mesh:entry.mesh})
    }
    const hit=meshStore.entries.get(key)
    if(hit){show(hit);return}
    set({key,owner})
    if(!key)return
    const error=meshFailure(key)
    if(error){set({key,owner,error});return}
    async function load(){
      if(!active)return
      transfers.pending++
      try{
        const result=!!f&&!study
        // Only the first field travels with a new result geometry.
        const initial=currentField()
        transfers.described++
        const d=await invoke<Descriptor>('describe_mesh',{viewId:study?'study':persistent?'workbench':'report',request:result?{...request,field:initial}:request,phase,detail},generation)
        const match=matchesMesh(d,source,phase,detail,initial)
        let bytes=new ArrayBuffer(0)
        if(d.resource_id!==null){
          transfers.opened++
          if(testing&&hold){const wait=hold;hold=undefined;await wait()}
          const discard=!active||!match||generation!==connection()
          bytes=await invoke<ArrayBuffer>('mesh_bytes',{id:d.resource_id,discard},generation)
          if(discard)transfers.discarded++;else transfers.consumed++
        }
        if(!active)return
        if(!match||!(bytes instanceof ArrayBuffer)||bytes.byteLength!==d.byte_length)throw Error('晶格网格与当前算例或结果不匹配')
        const v=d.vertex_count,t=d.triangle_count
        const lastHash=testing?await digest(bytes):''
        const geometryHash=testing&&result?await digest(new Uint8Array(bytes,0,24*v+12*t)):lastHash
        if(!active)return
        const mesh={descriptor:d,positions:new Float32Array(bytes,0,3*v),normals:new Float32Array(bytes,12*v,3*v),
          indices:new Uint32Array(bytes,24*v,3*t),scalars:result?new Float32Array(bytes,24*v+12*t,v):undefined}
        const entry={mesh,lastHash,geometryHash}
        alignStore(generation,owner)
        // A rejected detail must not evict the last usable level.
        for(const [name,item] of meshStore.entries){
          if(input||item.mesh.descriptor.detail!==detail)meshStore.entries.delete(name)
        }
        if(!input){
          let total=d.byte_length
          for(const item of meshStore.entries.values())total+=item.mesh.descriptor.byte_length
          for(const [name,item] of meshStore.entries){
            if(total<=MESH_CACHE_LIMIT)break
            total-=item.mesh.descriptor.byte_length
            meshStore.entries.delete(name)
          }
        }
        if(d.byte_length<=MESH_CACHE_LIMIT)meshStore.entries.set(key,entry)
        show(entry)
      }catch(e){transfers.errors++;if(active){
        meshFailure(key,String(e))
        set({key,owner,error:String(e)})
      }}
      finally{transfers.pending--}
    }
    if(request.source!=='config'){
      flight=flight.then(load)
      return ()=>{active=false}
    }
    const timer=setTimeout(()=>{flight=flight.then(load)},180)
    return ()=>{active=false;clearTimeout(timer)}
  },[key,owner,enabled,retry])
  const result:State=state.key===key&&state.owner===owner?state:{key}
  return {...result,retry:()=>{meshFailure(key,null);again(n=>n+1)}}
}

// Serialize projections and keep only the latest waiting selection.
export function projectionQueue(f:Field){
  const generation=connection()
  const worker=new Worker(new URL('./recolor.worker.ts',import.meta.url),{type:'module'})
  type Job={positions:Float32Array;values:Float64Array;origin:number;commit:(r:ProjectionResult)=>void;live:boolean}
  const ids=new WeakMap<object,number>()
  let serial=0,running:Job|undefined,waiting:Job|undefined
  let cachedMeshes:number[]=[],cachedFields:number[]=[],reusableOut:Float32Array<ArrayBuffer>|undefined
  function id(obj:object){
    if(!ids.has(obj))ids.set(obj,++serial)
    return ids.get(obj)!
  }
  function pump(){
    if(running||!waiting?.live||connection()!==generation)return
    running=waiting;waiting=undefined
    const {positions,values,origin}=running,mesh=id(positions),field=id(values)
    const request:ProjectionRequest={mesh,field,origin}
    const transfer:ArrayBuffer[]=[]
    // Never detach the shared wire block or the original float64 field.
    if(!cachedMeshes.includes(mesh)){
      const copy=positions.slice()
      request.positions=copy;request.edges=f.axes.map(a=>a.slice())
      transfer.push(copy.buffer)
    }
    if(!cachedFields.includes(field)){
      const copy=values.slice()
      request.values=copy;transfer.push(copy.buffer)
    }
    if(reusableOut){
      if(reusableOut.length===positions.length/3){
        request.out=reusableOut;transfer.push(reusableOut.buffer)
      }
      // Drop mismatched output buffers immediately so downgraded views do not retain high-detail allocations.
      reusableOut=undefined
    }
    worker.postMessage(request,transfer)
  }
  worker.onmessage=({data}:MessageEvent<ProjectionResult>)=>{
    const job=running
    cachedMeshes=data.meshes;cachedFields=data.fields;reusableOut=data.out
    running=undefined
    if(job?.live&&connection()===generation)job.commit(data)
    pump()
  }
  return {
    project(positions:Float32Array,values:Float64Array,origin:number,commit:Job['commit']){
      const job={positions,values,origin,commit,live:true}
      waiting=job;pump()
      return ()=>{job.live=false}
    },
    retain(alivePositions:Iterable<Float32Array>){
      if(connection()!==generation)return
      const keep=new Set<number>()
      for(const pos of alivePositions){
        const known=ids.get(pos)
        if(known!==undefined)keep.add(known)
      }
      if(running){
        const activeId=ids.get(running.positions)
        if(activeId!==undefined)keep.add(activeId)
      }
      if(waiting?.live){
        const queuedId=ids.get(waiting.positions)
        if(queuedId!==undefined)keep.add(queuedId)
      }
      if(!cachedMeshes.some(meshId=>!keep.has(meshId)))return
      cachedMeshes=cachedMeshes.filter(meshId=>keep.has(meshId))
      const msg:ProjectionMessage={retain:[...keep]}
      worker.postMessage(msg)
    },
    onError(fail:()=>void){worker.onerror=worker.onmessageerror=fail},
    dispose(){worker.terminate();waiting=running=reusableOut=undefined;cachedMeshes=[];cachedFields=[]},
  }
}
