import {useEffect, useLayoutEffect, useReducer, useRef} from 'react'
import {message, readView, save, study, StudyError} from './api'
import {sameKey, samePick, sameRef, saveRequest, validReceipt, type Layer} from './projection'
import type {Action, Caps, Detail, JobKey, Key, Kind, Load, Page, Pick, Preview, Receipt, Ref, Result, Snap, Task, Tiny, View} from './types'

export type Tab='quick'|'optimization'
export const tabFor=(t:Tiny):Tab=>t.family==='quick'?'quick':'optimization'
export const sameJob=(a:JobKey,b:JobKey)=>a.request_id===b.request_id&&a.job_id===b.job_id
export const newer=(job:JobKey,old:Snap|undefined,next:Snap)=>sameJob(job,next.job)&&
  Number.isSafeInteger(next.seq)&&next.seq>=0&&(!old||sameJob(job,old.job)&&!old.settled&&next.seq>old.seq)
type Reading={view?:View;openSeq?:number;selected?:Key;detail?:Detail;layer?:Layer;loadingRows?:boolean}
type Model={
  generation:number;tab:Tab;caps?:Caps;list:Page<Tiny>;snap?:Snap;pending?:Kind;control?:Action
  quick:Reading;optimization:Reading;error:string;opening:boolean;listing:boolean;live:boolean;recovered?:Receipt
}
type Event = {type:'reset';generation:number}|{type:'patch';generation:number;value:Partial<Model>}|
  {type:'frame';generation:number;job:JobKey;value:Snap}|
  {type:'start_open';generation:number;tab:Tab}|
  {type:'view';generation:number;tab:Tab;openSeq:number;view:View;loadingRows:boolean;continuation:boolean}|
  {type:'clear_view';generation:number;tab:Tab;openSeq?:number;error?:string}|
  {type:'select';generation:number;tab:Tab;openSeq?:number;ref?:Ref;key?:Key;layer?:Layer}|
  {type:'detail';generation:number;tab:Tab;openSeq:number;key:Key;detail:Detail}|
  {type:'detail_error';generation:number;tab:Tab;openSeq:number;key:Key;error:string}|
  {type:'switch_tab';generation:number;tab:Tab}|
  {type:'return_to_task';generation:number;tab:Tab}
export const initial:Model={generation:0,tab:'quick',list:{items:[],next_cursor:null},quick:{},optimization:{},error:'',opening:false,listing:false,live:false}
export function reducer(state:Model,e:Event):Model{
  if(e.type==='reset')return {...initial,tab:state.tab,generation:e.generation}
  if(e.generation!==state.generation)return state
  if(e.type==='patch')return {...state,...e.value}
  if(e.type==='start_open'){
    const other:Tab=e.tab==='quick'?'optimization':'quick'
    return {
      ...state,opening:true,
      ...(state[e.tab].loadingRows?{[e.tab]:{}}:{}),
      ...(state[other].loadingRows?{[other]:{}}:{}),
    }
  }
  if(e.type==='view'){
    const prev=state[e.tab]
    const other:Tab=e.tab==='quick'?'optimization':'quick'
    if(e.continuation){
      if(prev.openSeq!==e.openSeq||!prev.view||!sameRef(prev.view.projection_ref,e.view.projection_ref))return state
      return {...state,tab:e.tab,[e.tab]:{...prev,view:e.view,loadingRows:e.loadingRows},opening:false,live:false,recovered:undefined}
    }
    return {
      ...state,tab:e.tab,
      [e.tab]:{view:e.view,openSeq:e.openSeq,loadingRows:e.loadingRows},
      ...(state[other].loadingRows?{[other]:{}}:{}),
      opening:false,error:'',live:false,recovered:undefined,
    }
  }
  if(e.type==='clear_view'){
    const prev=state[e.tab]
    const shouldClear=e.openSeq==null||prev.openSeq===e.openSeq||!!prev.loadingRows
    const next:Model={...state,opening:false,...(shouldClear?{[e.tab]:{}}:{})}
    if(e.error!==undefined)next.error=e.error
    return next
  }
  if(e.type==='select'){
    const prev=state[e.tab]
    if(!e.key){
      return {...state,[e.tab]:{...prev,selected:undefined,layer:undefined,detail:undefined},error:'',live:false}
    }
    if(state.opening||!prev.view||prev.openSeq!==e.openSeq||!e.ref||
      !sameRef(prev.view.projection_ref,e.ref)||!sameRef(e.key.ref,prev.view.projection_ref))return state
    return {...state,[e.tab]:{...prev,selected:e.key,layer:e.layer,detail:undefined},opening:false,error:'',live:false}
  }
  if(e.type==='detail'){
    const prev=state[e.tab]
    if(!prev.view||prev.openSeq!==e.openSeq||!prev.selected||!sameKey(prev.selected,e.key)||
      !sameRef(prev.view.projection_ref,e.key.ref)||!sameKey(e.key,e.detail.row.key))return state
    return {...state,[e.tab]:{...prev,detail:e.detail}}
  }
  if(e.type==='detail_error'){
    const prev=state[e.tab]
    if(!prev.view||prev.openSeq!==e.openSeq||!prev.selected||!sameKey(prev.selected,e.key))return state
    return {...state,[e.tab]:{...prev,selected:undefined,detail:undefined},error:e.error}
  }
  if(e.type==='switch_tab'){
    const prev=state[state.tab]
    return {...state,tab:e.tab,...(prev.loadingRows?{[state.tab]:{}}:{}),opening:false,live:false,error:'',recovered:undefined}
  }
  if(e.type==='return_to_task'){
    const prev=state[state.tab]
    return {...state,tab:e.tab,...(prev.loadingRows?{[state.tab]:{}}:{}),opening:false,live:true}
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
export function decideCapsRefresh(prev:CapsContext,next:CapsContext,owner?:Caps['owner'],capsPending=false){
  if(!next.gen)return {refresh:false,recover:false,force:false}
  if(next.gen!==prev.gen)return {refresh:true,recover:true,force:false}
  if(next.visible&&!prev.visible)return {refresh:true,recover:true,force:false}
  if(prev.externalBusy&&!next.externalBusy&&(capsPending||(owner!==undefined&&owner!=='idle')))
    return {refresh:true,recover:false,force:capsPending}
  return {refresh:false,recover:false,force:false}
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
      const inheritRecover=recover||(!!flight&&flight.generation===generation&&flight.recover)
      const query=++serial
      const entry={generation,recover:inheritRecover,query,promise:null as unknown as Promise<T>}
      flight=entry
      const promise=exec(query,()=>entry.recover).finally(()=>{
        if(flight===entry)flight=undefined
      })
      entry.promise=promise
      return promise
    },
    pending(generation:number){return !!flight&&flight.generation===generation},
    current(){return serial},
    reset(){serial++;flight=undefined},
  }
}

type Flight={generation:number;request:string;job?:JobKey;snap?:Snap;kind?:Kind;ticket:number;preview?:Preview}
type Session={workspace_id:string;generation:number}
export function useStudy(session:Session|undefined,visible:boolean,externalBusy:boolean) {
  const gen=session?.generation??0
  const [state,dispatch]=useReducer(reducer,initial)
  const current=useRef(0),ticket=useRef(0),openId=useRef(0),openingOpenId=useRef<number|null>(null),listing=useRef(0),visited=useRef(false)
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
    openingOpenId.current=null
    dispatch({type:'switch_tab',generation:gen,tab})
  }
  async function open(item:Tiny,attempt:string|null=null,restoring=false,refresh=true):Promise<boolean>{
    ticket.current++
    const query=++openId.current
    openingOpenId.current=query
    const live=()=>alive()&&openId.current===query
    const tab=tabFor(item)
    let showedPartial=false
    dispatch({type:'start_open',generation:gen,tab})
    try{
      const view=await readView(gen,item,attempt,live,(partialView,loadingMore)=>{
        if(!live())return
        if(openingOpenId.current===query)openingOpenId.current=null
        const continuation=showedPartial
        showedPartial=true
        dispatch({type:'view',generation:gen,tab,openSeq:query,view:partialView,loadingRows:loadingMore,continuation})
      })
      if(!view||!live())return false
      if(view.item.integrity==='invalid')throw Error('此记录的证据损坏，已隔离。')
      if(openingOpenId.current===query)openingOpenId.current=null
      dispatch({type:'view',generation:gen,tab,openSeq:query,view,loadingRows:false,continuation:showedPartial})
      return true
    }catch(e){
      if(!live())return false
      if(openingOpenId.current===query)openingOpenId.current=null
      ticket.current++
      if(refresh&&e instanceof StudyError&&e.issue.code==='stale_revision'&&e.issue.current_revision){
        if(showedPartial)dispatch({type:'clear_view',generation:gen,tab,openSeq:query})
        return open({...item,revision:e.issue.current_revision},attempt,restoring,false)
      }
      const isolate=showedPartial||(e instanceof StudyError&&e.issue.code==='evidence_invalid')||String(e).includes('证据损坏')
      if(isolate)dispatch({type:'clear_view',generation:gen,tab,openSeq:showedPartial?query:undefined,error:restoring?undefined:message(e)})
      else{
        patch({opening:false})
        if(!restoring)fail(e)
      }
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
    if(!key){
      ticket.current++
      dispatch({type:'select',generation:gen,tab})
      return
    }
    const openScope=reading.openSeq
    if(openingOpenId.current!==null||openScope==null||!view||!sameRef(view.projection_ref,key.ref))return
    const query=++ticket.current
    dispatch({type:'select',generation:gen,tab,openSeq:openScope,ref:view.projection_ref,key,layer})
    try{
      const detail=await study(gen,{op:'detail',key})
      if(alive()&&query===ticket.current&&sameKey(key,detail.row.key))
        dispatch({type:'detail',generation:gen,tab,openSeq:openScope,key,detail})
    }catch(e){
      if(alive()&&query===ticket.current){
        if((e instanceof StudyError&&e.issue.code==='evidence_invalid')||String(e).includes('证据损坏')){
          openId.current++
          dispatch({type:'clear_view',generation:gen,tab,openSeq:openScope,error:message(e)})
        }else{
          dispatch({type:'detail_error',generation:gen,tab,openSeq:openScope,key,error:message(e)})
        }
      }
    }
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
        if(e instanceof StudyError&&e.issue.code==='publish_unknown'){
          release(f)
          sessionStorage.setItem(storage,f.request)
          throw new StudyError(e.issue,f.request)
        }
        fail(e)
        await new Promise(resolve=>setTimeout(resolve,1000))
      }
    }
    if(!alive()||flight.current!==f||!f.snap?.settled)throw Error('会话已改变，请重新核对任务。')
    const {result,error,state:phase,attempt_id,kind}=f.snap
    release(f)
    if(error?.code==='publish_unknown'){
      sessionStorage.setItem(storage,f.request)
      throw new StudyError(error,f.request)
    }
    if(result?.type==='record'){
      void history()
      if(f.ticket===ticket.current)void open(result.item,attempt_id)
    }
    if(error)throw new StudyError(error)
    if(kind==='preview'&&f.snap.cancel_requested)throw Error('预览已取消。')
    if(ephemeral(kind)&&(phase!=='completed'||result?.type!==kind))throw Error('未取得有效结果，请重新核对任务。')
    if(result?.type==='export'&&!validReceipt(result.value,f.request,f.preview?.plan_sha256??result.value.plan_sha256,f.preview))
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
  async function run(task:Task|{kind:'export';preview:Preview;confirmed?:string}){
    if(!alive()||flight.current||externalBusy)throw Error('当前任务尚未结束，请稍后重试。')
    if(task.kind==='fine'||task.kind==='quick_verify'||task.kind==='resume'){
      const view=state[state.tab].view
      if(view?.read_only||view?.item.read_only||state[state.tab].detail?.read_only)throw Error('旧研究只读，不能跨口径续算或复核。')
    }
    const request=crypto.randomUUID()
    const publication=task.kind==='export'?saveRequest(task.preview,request,task.confirmed):undefined
    const f:Flight={generation:gen,kind:task.kind,request,ticket:ticket.current,preview:task.kind==='export'?task.preview:undefined}
    const record=!ephemeral(task.kind)
    if(record){
      f.ticket=++ticket.current
      openId.current++
      openingOpenId.current=null
    }
    flight.current=f
    sessionStorage.setItem(storage,request)
    patch({
      snap:undefined,pending:task.kind,error:'',live:record,opening:false,recovered:undefined,
      ...(record&&state.quick.loadingRows?{quick:{}}:{}) ,
      ...(record&&state.optimization.loadingRows?{optimization:{}}:{}) ,
    })
    let first:Snap|null
    try{
      first=task.kind==='export'?
        await save(gen,publication!):
        await study(gen,{op:'submit',request_id:request,task})
    }catch(e){
      if(!alive())throw e
      if(e instanceof StudyError){
        release(f)
        if(e.issue.code==='publish_unknown'){
          sessionStorage.setItem(storage,request)
          throw new StudyError(e.issue,request)
        }
        throw e
      }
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
    openingOpenId.current=null
    dispatch({type:'return_to_task',generation:gen,tab})
  }
  useLayoutEffect(()=>{
    current.current=gen
    flight.current=undefined
    controlling.current=visited.current=false
    ownerRef.current=undefined
    openingOpenId.current=null
    capsCoalescer.current.reset()
    prevCapsContext.current={gen:0,visible:false,externalBusy:false}
    dispatch({type:'reset',generation:gen})
    return ()=>{current.current=0;ticket.current++;openId.current++;openingOpenId.current=null;capsCoalescer.current.reset()}
  },[gen])
  useLayoutEffect(()=>{inStudy.current=visible},[visible])
  useEffect(()=>{
    const prev=prevCapsContext.current
    const next={gen,visible,externalBusy}
    prevCapsContext.current=next
    if(!gen)return
    const decision=decideCapsRefresh(prev,next,ownerRef.current,capsCoalescer.current.pending(gen))
    if(decision.refresh)void refreshCaps(decision.recover,decision.force)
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
