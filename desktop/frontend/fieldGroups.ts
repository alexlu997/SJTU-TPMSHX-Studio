import {useLayoutEffect,useMemo,useReducer} from 'react'
import {call,connection} from './bridge'
import {digest,testing} from './mesh'
import type {Field} from './data'
import {codes,scalarPair,unpackGroup,type Descriptor,type Group,type Quantity} from './scalars'

export const groupTransfers={described:0,consumed:0,discarded:0,errors:0,lastHash:'',coldMs:{} as Record<string,number>}
let flight=Promise.resolve()
let gate:Promise<void>|undefined
export function holdGroup(latch:Promise<void>){gate=latch}
// There is only one group handle per Worker, even across view replacement.
export function createGroups(f:Field,refresh:()=>void){
  const generation=connection()
  const cache={temperature:f,pressure:undefined as (ReturnType<typeof scalarPair>&{fields:string[]})|undefined,speed:undefined as (ReturnType<typeof scalarPair>&{fields:string[]})|undefined}
  const vectors=new Map<Group,Float64Array[]>()
  let vectorEpoch=0
  const views={temperature:{phase:2,sel:-1,independent:false},pressure:{phase:0,sel:-1,independent:true},speed:{phase:0,sel:-1,independent:true}}
  const state={live:true,cache,vectors,quantity:'temperature' as Quantity,wanted:'temperature' as Quantity,warning:'',
    get scalar(){return cache[state.quantity]!},get view(){return views[state.quantity]},
    set(patch:Partial<typeof views.temperature>){Object.assign(state.view,patch);refresh()},
    releaseVectors(){vectorEpoch++;vectors.clear()},
    choose(q:Quantity,followFluid=false){
      state.wanted=q;state.warning=''
      // Keep the current fluid on a channel. Preserve a previous solid temperature selection.
      if(followFluid&&state.view.phase<2&&views[q].phase<2){
        views[q].phase=state.view.phase
        if(views[q].sel!==-1)views[q].sel=state.view.phase
      }
      if(q!=='speed'&&f.shape.length===3)state.releaseVectors()
      if(cache[q])state.quantity=q
      else if(q!=='temperature')request(q,undefined,false)
      refresh()
    },
    all(){for(const q of ['pressure','speed'] as const)if(!cache[q])request(q,undefined,true)},
    vector(side:number,sample:(values:Float64Array[])=>void){
      request(side===1?'velocity_B':'velocity_A',sample,true)
    },
  }
  function request(group:Group,sample?:(values:Float64Array[])=>void,keepWhenSuperseded=true){
    const reqVectorEpoch=vectorEpoch
    flight=flight.then(async()=>{
      if(!state.live)return
      const pair=group==='pressure'||group==='speed'
      if(pair){
        if(cache[group])return
        if(!keepWhenSuperseded&&state.wanted!==group)return
      }else{
        const hit=vectors.get(group)
        if(hit){sample?.(hit);return}
        // Both sides have the same layout. Release a large volume before the next transfer.
        const other=vectors.get(group==='velocity_A'?'velocity_B':'velocity_A')
        if(f.shape.length===3&&other&&other[0].buffer.byteLength>16*1024*1024)vectors.clear()
      }
      const start=performance.now()
      const d=await call<Descriptor>('describe_group',{id:f.job_id,resultId:f.result_id,group},generation)
      groupTransfers.described++
      if(testing&&gate){const latch=gate;gate=undefined;await latch}
      const discard=!state.live||d.job_id!==f.job_id||d.result_id!==f.result_id||d.group!==group
      const raw=await call<ArrayBuffer>('field_group',{id:d.resource_id,discard},generation)
      if(discard){groupTransfers.discarded++;if(state.live)throw Error('物理场身份不匹配');return}
      groupTransfers.consumed++
      if(!state.live)return
      const block=unpackGroup(f,group,d,raw)
      groupTransfers.coldMs[group]=performance.now()-start
      if(testing)groupTransfers.lastHash=await digest(raw)
      if(!state.live)return
      if(pair){
        cache[group]={...scalarPair(block),fields:codes[group]}
        if(state.wanted===group)state.quantity=group
        refresh()
      }else{
        if(reqVectorEpoch===vectorEpoch)vectors.set(group,block.values)
        sample?.(block.values)
      }
    }).catch(e=>{
      if(!state.live)return
      groupTransfers.errors++
      if(group===state.wanted)state.wanted=state.quantity
      state.warning=`${group==='pressure'?'压力':group==='speed'?'速度大小':'速度分量'}暂不可用：${e}`;refresh()
    })
  }
  return state
}
export type Groups=ReturnType<typeof createGroups>
export function useFieldGroups(f?:Field,active=true){
  const [,refresh]=useReducer(v=>v+1,0)
  const groups=useMemo(()=>f&&createGroups(f,refresh),[f])
  useLayoutEffect(()=>{
    if(!groups)return
    groups.live=active
    if(!active){
      groups.wanted=groups.quantity
      groups.releaseVectors()
    }
    return ()=>{groups.live=false}
  },[groups,active])
  return groups
}
