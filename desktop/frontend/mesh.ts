import {call as invoke,connection} from './bridge'
import {useEffectEvent, useLayoutEffect, useState} from 'react'
import type {Field, Case} from './data'
import type {Preview} from './Plan'
import {meshFailure} from './meshPolicy'
import {clearDirectProjectionCache,fieldCodes,type ProjectionMessage,type ProjectionRequest,type ProjectionResult} from './recolor'

export const phaseCodes=['A','B','S'] as const
export const levels=['low','medium','high'] as const
export const MESH_CACHE_LIMIT=96*1024*1024
type Descriptor={
  format:string;resource_id:string|null;source:'config'|'result';job_id?:string;result_id?:string
  phase:string;detail:string;topology:string;field?:string;phase_rule:string;domain_m:number[]
  vertex_count:number;triangle_count:number;byte_length:number
}
export type SurfaceData={descriptor:Descriptor;positions:Float32Array;normals:Float32Array;indices:Uint32Array;scalars?:Float32Array}
export type Source={grid:Preview;input:Case;f?:never;field?:never}|{grid:Preview;f:Field;field:number;input?:never}
type State={key:string;owner?:Field;mesh?:SurfaceData;error?:string}
type Cached={mesh:SurfaceData;lastHash:string;geometryHash:string}
export const testing='__TM1_SELF_CHECK__' in window
export const transfers={described:0,opened:0,consumed:0,discarded:0,pending:0,errors:0,
  lastHash:'',geometryHash:'',descriptor:null as Descriptor|null,
  displayField:'',displayHash:'',displayOrigin:0,recolorCount:0,geometryRebuilds:0,shellBuilds:0}

// Generation- and source-isolated module cache survives <Activity> hides without leaking across cases.
const meshStore={
  generation:-1,
  owner:undefined as Field|Case|undefined,
  entries:new Map<string,Cached>(),
}
export function clearMeshCache(onlyOwner?:Field|Case){
  if(onlyOwner!==undefined&&meshStore.owner!==onlyOwner)return
  meshStore.entries.clear()
  meshStore.owner=undefined
  meshStore.generation=-1
  clearDirectProjectionCache()
}
export function cachedMeshPositions(owner?:Field|Case){
  if(meshStore.generation!==connection()||(owner!==undefined&&meshStore.owner!==owner))return [] as Float32Array[]
  return Array.from(meshStore.entries.values(),item=>item.mesh.positions)
}
function alignStore(generation:number,owner:Field|Case|undefined){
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
  const {f,input,field,grid}=source
  const owner=f??input
  const phase=phaseCodes[phaseIndex],detail=levels[detailIndex]
  const request=f?{source:'result',job_id:f.job_id,result_id:f.result_id}:{source:'config',config:input}
  const key=enabled?JSON.stringify({generation:connection(),request:input?.geometry??request,phase,detail,policy:grid.mesh_risk?.[detail]}):''
  const currentField=useEffectEvent(()=>f?fieldCodes[field]:undefined)
  const [state,set]=useState<State>({key:''})
  const [retry,again]=useState(0)
  // Ephemeral views (such as report figure staging/inspection) release their cached meshes on unmount.
  useLayoutEffect(()=>()=>{if(!persistent)clearMeshCache(owner)},[persistent,owner])
  useLayoutEffect(()=>{
    const generation=connection()
    let active=true
    if(!enabled){
      clearMeshCache(owner)
      set({key:'',owner:f})
      return
    }
    alignStore(generation,owner)
    function show(entry:Cached){
      // Hashes identify the displayed wire block. Counters count only RPCs.
      if(testing){
        transfers.lastHash=entry.lastHash
        transfers.geometryHash=entry.geometryHash
        transfers.descriptor=entry.mesh.descriptor
      }
      set({key,owner:f,mesh:entry.mesh})
    }
    const hit=meshStore.entries.get(key)
    if(hit){show(hit);return}
    set({key,owner:f})
    if(!key)return
    const error=meshFailure(key)
    if(error){set({key,owner:f,error});return}
    async function load(){
      if(!active)return
      transfers.pending++
      try{
        // Only the first field travels with a new result geometry.
        const initial=currentField()
        transfers.described++
        const d=await invoke<Descriptor>('describe_mesh',{request:f?{...request,field:initial}:request,phase,detail},generation)
        const match=d.format==='tm1.surface-mesh/0'&&d.source===request.source&&d.phase===phase&&d.detail===detail&&
          d.topology===(f?.topology??input?.geometry.tpms)&&d.domain_m.every((v,i)=>Math.abs(v-grid.domain_m[i])<=1e-12)&&
          (!f||(d.result_id===f.result_id&&d.job_id===f.job_id&&d.field===initial))
        let bytes=new ArrayBuffer(0)
        if(d.resource_id!==null){
          transfers.opened++
          if(testing&&hold){const wait=hold;hold=undefined;await wait()}
          const discard=!active||!match
          bytes=await invoke<ArrayBuffer>('mesh_bytes',{id:d.resource_id,discard},generation)
          if(discard)transfers.discarded++;else transfers.consumed++
        }
        if(!active)return
        if(!match||!(bytes instanceof ArrayBuffer)||bytes.byteLength!==d.byte_length)throw Error('晶格网格与当前算例或结果不匹配')
        const v=d.vertex_count,t=d.triangle_count
        const lastHash=testing?await digest(bytes):''
        const geometryHash=testing&&f?await digest(new Uint8Array(bytes,0,24*v+12*t)):lastHash
        if(!active)return
        const mesh={descriptor:d,positions:new Float32Array(bytes,0,3*v),normals:new Float32Array(bytes,12*v,3*v),
          indices:new Uint32Array(bytes,24*v,3*t),scalars:f?new Float32Array(bytes,24*v+12*t,v):undefined}
        const entry={mesh,lastHash,geometryHash}
        alignStore(generation,owner)
        // A rejected detail must not evict the last usable level.
        for(const [name,item] of meshStore.entries){
          if(!f||item.mesh.descriptor.detail!==detail)meshStore.entries.delete(name)
        }
        if(f){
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
        set({key,owner:f,error:String(e)})
      }}
      finally{transfers.pending--}
    }
    if(request.source==='result'){
      flight=flight.then(load)
      return ()=>{active=false}
    }
    const timer=setTimeout(()=>{flight=flight.then(load)},180)
    return ()=>{active=false;clearTimeout(timer)}
  },[key,f,owner,enabled,retry])
  const result:State=state.key===key&&state.owner===f?state:{key}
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
