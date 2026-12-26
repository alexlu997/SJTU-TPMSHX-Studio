import {useEffect, useLayoutEffect, useReducer, useRef} from 'react'
import {message, readView, save, study, StudyError} from './api'
import {sameKey, samePick, sameRef, validReceipt, type Layer} from './projection'
import type {Action, Caps, Detail, JobKey, Key, Kind, Load, Page, Pick, Preview, Receipt, Result, Snap, Task, Tiny, View} from './types'

export type Tab='quick'|'optimization'
export const tabFor=(t:Tiny):Tab=>t.family==='quick'?'quick':'optimization'
export const sameJob=(a:JobKey,b:JobKey)=>a.request_id===b.request_id&&a.job_id===b.job_id
export const newer=(job:JobKey,old:Snap|undefined,next:Snap)=>sameJob(job,next.job)&&
  Number.isSafeInteger(next.seq)&&next.seq>=0&&(!old||sameJob(job,old.job)&&!old.settled&&next.seq>old.seq)
type Reading={view?:View;selected?:Key;detail?:Detail;layer?:Layer;loadingRows?:boolean}
type Model={
  generation:number;tab:Tab;caps?:Caps;list:Page<Tiny>;snap?:Snap;pending?:Kind;control?:Action
  quick:Reading;optimization:Reading;error:string;opening:boolean;listing:boolean;live:boolean;recovered?:Receipt
}
type Event = {type:'reset';generation:number}|{type:'patch';generation:number;value:Partial<Model>}|
  {type:'frame';generation:number;job:JobKey;value:Snap}|
  {type:'view';generation:number;tab:Tab;view:View;loadingRows:boolean;continuation:boolean}
export const initial:Model={generation:0,tab:'quick',list:{items:[],next_cursor:null},quick:{},optimization:{},error:'',opening:false,listing:false,live:false}
export function reducer(state:Model,e:Event):Model{
  if(e.type==='reset')return {...initial,tab:state.tab,generation:e.generation}
  if(e.generation!==state.generation)return state
  if(e.type==='patch')return {...state,...e.value}
  if(e.type==='view'){
    const prev=state[e.tab]
    const keepSelection=e.continuation&&!!prev.view&&sameRef(prev.view.projection_ref,e.view.projection_ref)
    const nextReading:Reading=keepSelection
      ? {...prev,view:e.view,loadingRows:e.loadingRows}
      : {view:e.view,loadingRows:e.loadingRows}
    return {...state,tab:e.tab,[e.tab]:nextReading,opening:false,error:'',live:false,recovered:undefined}
  }
  if(!newer(e.job,state.snap,e.value))return state
  return {...state,snap:e.value,pending:undefined,control:e.value.settled?undefined:state.control}
}
export type LoadGuard={workspace?:string;generation?:number;revision:number;editing:boolean;ticket:number;active:boolean}
export function checkLoad(before:LoadGuard,after:LoadGuard,pick:Pick,loaded?:Load) {
  if(!before.workspace||!before.generation||before.editing||after.editing||!after.active||!before.active||
    before.generation!==after.generation||before.workspace!==after.workspace||before.ticket!==after.ticket||
    before.revision!==after.revision||loaded&&(loaded.base_revision!==before.revision||!samePick(pick,loaded.source.pick)))
    throw Error('工作台、会话或候选已改变。已保留草稿，请重新选择构型。')
}
const ephemeral=(kind:Kind)=>['seed','load','preview','export'].includes(kind)
const EPHEMERAL_POLL_MS=[40,80,150,300] as const

export function pollDelayMs(kind:Kind,visible:boolean,attempt:number){
  if(ephemeral(kind))return EPHEMERAL_POLL_MS[Math.min(Math.max(0,attempt),EPHEMERAL_POLL_MS.length-1)]
  return visible?350:1000
}

export type CapsContext={gen:number;visible:boolean;externalBusy:boolean}
export function decideCapsRefresh(prev:CapsContext,next:CapsContext,owner?:Caps['owner']){
  if(!next.gen)return {refresh:false,recover:false}
  if(next.gen!==prev.gen)return {refresh:true,recover:true}
  if(next.visible&&!prev.visible)return {refresh:true,recover:true}
  if(next.visible&&prev.externalBusy&&!next.externalBusy&&owner&&owner!=='idle')
    return {refresh:true,recover:false}
  return {refresh:false,recover:false}
}

export function createCapsCoalescer<T>(){
  let flight:{generation:number;recover:boolean;query:number;promise:Promise<T>}|undefined
  let serial=0
  return {
    run(generation:number,recover:boolean,force:boolean,exec:(query:number,shouldRecover:()=>boolean)=>Promise<T>):Promise<T>{
      if(!force&&flight&&flight.generation===generation){
        if(recover)flight.recover=true
        return flight.promise
      }
      const query=++serial
      const entry={generation,recover,query,promise:null as unknown as Promise<T>}
      flight=entry
      const promise=exec(query,()=>entry.recover).finally(()=>{
        if(flight===entry)flight=undefined
      })
      entry.promise=promise
      return promise
    },
    current(){return serial},
    reset(){serial++;flight=undefined},
  }
}

type Flight={generation:number;request:string;job?:JobKey;snap?:Snap;kind?:Kind;ticket:number;plan?:string}
type Session={workspace_id:string;generation:number}
export function useStudy(session:Session|undefined,visible:boolean,externalBusy:boolean) {
  const gen=session?.generation??0
  const [state,dispatch]=useReducer(reducer,initial)
  const current=useRef(0),ticket=useRef(0),openId=useRef(0),listing=useRef(0),visited=useRef(false)
  const capsCoalescer=useRef(createCapsCoalescer<void>())
  const prevCapsContext=useRef<CapsContext>({gen:0,visible:false,externalBusy:false})
  const ownerRef=useRef<Caps['owner']|undefined>(undefined)
  ownerRef.current=state.caps?.owner
  const inStudy=useRef(visible),flight=useRef<Flight|undefined>(undefined)
  const controlling=useRef(false)
  const storage='tm1.study.request.'+session?.workspace_id
  const alive=()=>gen!==0&&current.current===gen
  const patch=(value:Partial<Model>)=>dispatch({type:'patch',generation:gen,value})
  const fail=(error:unknown)=>patch({error:message(error)})
  function switchTab(tab:Tab){
    if(tab===state.tab)return
    ticket.current++
    openId.current++
    patch({tab,opening:false,live:false,error:'',recovered:undefined})
  }
  async function open(item:Tiny,attempt:string|null=null,restoring=false,refresh=true):Promise<boolean>{
    ticket.current++
    const query=++openId.current
    const live=()=>alive()&&openId.current===query
    const tab=tabFor(item)
    let showedPartial=false
    patch({opening:true})
    try{
      const view=await readView(gen,item,attempt,live,(partialView,loadingMore)=>{
        if(!live())return
        const continuation=showedPartial
        showedPartial=true
        dispatch({type:'view',generation:gen,tab,view:partialView,loadingRows:loadingMore,continuation})
      })
      if(!view||!live())return false
      if(view.item.integrity==='invalid')throw Error('此记录的证据损坏，已隔离。')
      dispatch({type:'view',generation:gen,tab,view,loadingRows:false,continuation:showedPartial})
      return true
    }catch(e){
      if(!live())return false
      if(refresh&&e instanceof StudyError&&e.issue.code==='stale_revision'&&e.issue.current_revision)
        return open({...item,revision:e.issue.current_revision},attempt,restoring,false)
      patch(showedPartial?{[tab]:{},opening:false}:{opening:false})
      if(!restoring)fail(e)
      return false
    }
  }
  async function history(restore=false,more=false) {
    if(!alive())return
    const serial=++listing.current
    let target=ticket.current
    const live=()=>alive()&&serial===listing.current
    patch({listing:true})
    try{
      let cursor=more?state.list.next_cursor:null
      const items=more?[...state.list.items]:[]
      do{
        const page:Page<Tiny>=await study(gen,{op:'list',limit:20,cursor})
        if(!live())return
        items.push(...page.items)
        patch({list:{items:[...items],next_cursor:page.next_cursor}})
        if(!restore||ticket.current!==target)return
        for(const item of page.items){
          if(item.integrity==='invalid')continue
          if(!live()||ticket.current!==target)return
          target++
          if(await open(item,null,true))return
        }
        cursor=page.next_cursor
      }while(cursor)
      if(items.length)fail('没有可读的研究，请在研究记录中核对状态。')
    }catch(e){if(live())fail(e)}
    finally{if(live())patch({listing:false})}
  }
  async function select(key?:Key,layer?:Layer){
    const {tab}=state,reading=state[tab],view=reading.view
    const query=++ticket.current
    const openScope=openId.current
    patch({[tab]:{...reading,view,selected:key,layer,detail:undefined},opening:false,error:'',live:false})
    if(!key||!view)return
    try{
      const detail=await study(gen,{op:'detail',key})
      if(alive()&&query===ticket.current&&openScope===openId.current&&sameKey(key,detail.row.key))
        patch({[tab]:{...reading,view,selected:key,layer,detail}})
    }catch(e){if(alive()&&query===ticket.current&&openScope===openId.current){patch({[tab]:{...reading,view,selected:undefined,detail:undefined}});fail(e)}}
  }
  function accept(f:Flight,next:Snap){
    if(f!==flight.current||!alive()||f.generation!==gen)return
    if(next.job.request_id!==f.request||f.kind&&next.kind!==f.kind||f.job&&!sameJob(f.job,next.job))
      throw Error('任务身份已改变，请重新核对研究记录。')
    f.job=next.job
    if(!newer(f.job,f.snap,next))return
    f.snap=next
    dispatch({generation:gen,type:'frame',job:f.job,value:next})
  }
  function release(f:Flight){
    if(f!==flight.current||!alive())return
    flight.current=undefined
    controlling.current=false
    sessionStorage.removeItem(storage)
    patch({pending:undefined,control:undefined,live:false})
    void refreshCaps(false,true)
  }
  async function follow(f:Flight,first:Snap):Promise<Result|null>{
    accept(f,first)
    let attempt=0
    while(alive()&&flight.current===f&&!f.snap?.settled){
      const delay=pollDelayMs(first.kind,inStudy.current,attempt++)
      await new Promise(resolve=>setTimeout(resolve,delay))
      if(!alive()||flight.current!==f||f.snap?.settled)break
      try{
        const frame=await study(gen,{op:'status',job:first.job})
        accept(f,frame)
      }catch(e){
        if(!alive())break
        fail(e)
        await new Promise(resolve=>setTimeout(resolve,1000))
      }
    }
    if(!alive()||flight.current!==f||!f.snap?.settled)throw Error('会话已改变，请重新核对任务。')
    const {result,error,state:phase,attempt_id,kind}=f.snap
    release(f)
    if(result?.type==='record'){
      void history()
      if(f.ticket===ticket.current)void open(result.item,attempt_id)
    }
    if(error)throw new StudyError(error)
    if(ephemeral(kind)&&(phase!=='completed'||result?.type!==kind))throw Error('未取得有效结果，请重新核对任务。')
    if(result?.type==='export'&&!validReceipt(result.value,f.request,f.plan??result.value.plan_sha256))
      throw Error('导出回执不完整，请核对发布状态。')
    return result
  }
  function refreshCaps(recover=true,force=false):Promise<void>{
    if(!alive())return Promise.resolve()
    return capsCoalescer.current.run(gen,recover,force,async(query,shouldRecover)=>{
      try{
        const caps=await study(gen,{op:'caps'})
        if(!alive()||capsCoalescer.current.current()!==query)return
        ownerRef.current=caps.owner
        patch({caps})
        if(!shouldRecover()||flight.current)return
        const request=sessionStorage.getItem(storage)
        const previous=request?await study(gen,{op:'lookup',request_id:request}):null
        if(!alive()||capsCoalescer.current.current()!==query||flight.current)return
        if(request&&!previous)sessionStorage.removeItem(storage)
        const frame=previous&&!previous.settled?previous:caps.active?await study(gen,{op:'status',job:caps.active}):previous
        if(!alive()||capsCoalescer.current.current()!==query||flight.current||!frame)return
        const f:Flight={generation:gen,job:frame.job,request:frame.job.request_id,ticket:ticket.current}
        flight.current=f
        patch({snap:undefined})
        const result=await follow(f,frame)
        if(result?.type==='export')patch({recovered:result.value})
      }catch(e){if(alive()&&capsCoalescer.current.current()===query)fail(e)}
    })
  }
  async function run(task:Task|{kind:'export';preview:Preview}){
    if(!alive()||flight.current||externalBusy)throw Error('当前任务尚未结束，请稍后重试。')
    const request=crypto.randomUUID()
    const f:Flight={generation:gen,kind:task.kind,request,ticket:ticket.current,plan:task.kind==='export'?task.preview.plan_sha256:undefined}
    const record=!ephemeral(task.kind)
    if(record)f.ticket=++ticket.current
    flight.current=f
    sessionStorage.setItem(storage,request)
    patch({snap:undefined,pending:task.kind,error:'',live:record,opening:false,recovered:undefined})
    let first:Snap|null
    try{
      first=task.kind==='export'?
        await save(gen,{request_id:request,preview_token:task.preview.preview_token,plan_sha256:task.preview.plan_sha256}):
        await study(gen,{op:'submit',request_id:request,task})
    }catch(e){
      if(!alive())throw e
      if(e instanceof StudyError){release(f);throw e}
      // Resolve an ambiguous transport failure with the same request ID.
      try{first=await study(gen,{op:'lookup',request_id:request})}
      catch(lookupError){
        if(alive()){flight.current=undefined;patch({pending:undefined,live:false});void refreshCaps(true,true)}
        throw lookupError
      }
      if(!first){release(f);throw e}
    }
    if(!first){release(f);return null}
    return follow(f,first)
  }
  async function submit(task:Task){
    try{await run(task)}catch(e){if(alive())fail(e)}
  }
  async function control(action:Action){
    const f=flight.current
    if(!f?.job||!f.snap?.actions.includes(action)||controlling.current||f.snap.settled)return
    controlling.current=true
    patch({control:action,error:''})
    try{accept(f,await study(gen,{op:'control',job:f.job,action}))}
    catch(e){if(flight.current===f)fail(e)}
    finally{if(flight.current===f){controlling.current=false;patch({control:undefined})}}
  }
  function returnToTask(){
    const s=state.snap
    if(s?.settled&&s.result?.type==='record'){void open(s.result.item,s.attempt_id);return}
    const family=s?.kind??state.pending
    const tab=family==='quick'||family==='quick_verify'?'quick':family&&!ephemeral(family)?'optimization':state.tab
    if(flight.current)flight.current.ticket=++ticket.current
    openId.current++
    patch({tab,opening:false,live:true})
  }
  useLayoutEffect(()=>{
    current.current=gen
    flight.current=undefined
    controlling.current=visited.current=false
    ownerRef.current=undefined
    capsCoalescer.current.reset()
    prevCapsContext.current={gen:0,visible:false,externalBusy:false}
    dispatch({type:'reset',generation:gen})
    return ()=>{current.current=0;ticket.current++;openId.current++;capsCoalescer.current.reset()}
  },[gen])
  useLayoutEffect(()=>{inStudy.current=visible},[visible])
  useEffect(()=>{
    const prev=prevCapsContext.current
    const next={gen,visible,externalBusy}
    prevCapsContext.current=next
    if(!gen)return
    const decision=decideCapsRefresh(prev,next,ownerRef.current)
    if(decision.refresh)void refreshCaps(decision.recover,false)
    if(visible&&!visited.current){
      visited.current=true
      void history(true)
    }
  },[gen,visible,externalBusy])
  const busy=!!state.pending||!!state.snap&&!state.snap.settled
  const owner=state.caps?.owner
  const blocked=busy||!gen||externalBusy||!state.caps||owner!=='idle'
  return {state,patch,fail,select,switchTab,open,history,control,run,submit,visible,busy,blocked,
    reading:state[state.tab],returnToTask,refreshCaps:()=>refreshCaps(true,true),selectionTicket:()=>ticket.current}
}
export type Study=ReturnType<typeof useStudy>
