import {useEffect,useRef,useState} from 'react'
import {listen} from '@tauri-apps/api/event'
import {invoke} from '@tauri-apps/api/core'
import {call,changeThread,settings,threadList} from '../bridge'
import {type Service,healthy,selectedThread,threadAction,type Action,type Settings,type Thread} from './state'
import {project} from './protocol'
import type {Accepted,Answer,Card,Change,ContextStats,Document,MemoryView,Reference} from './protocol'

type Reconciled={hash:string;next_seq:number|null;attempts:{result:{found:boolean}}[]}
type Draft={text:string;references:Reference[];direct:boolean}
const empty:Draft={text:'',references:[],direct:false}
type Pending={text:string;delta:string;id:string}
export function useReport(generation:number|undefined,accept:(job:Accepted['job'])=>void){
  const [items,list]=useState<Thread[]>([])
  const [doc,open]=useState<Document>()
  const [selected,select]=useState<string>()
  const [data,update]=useState<Settings>()
  // Tokens stay in this connection. A different journal head invalidates them.
  const [cards,cache]=useState(()=>new Map<string,Card>())
  const card=doc?cards.get(doc.hash):undefined
  function offer(hash:string,value?:Card){
    cache(prev=>{
      const next=new Map(prev)
      next.delete(hash)
      if(value){
        if(next.size>=64)next.delete(next.keys().next().value!)
        next.set(hash,value)
      }
      return next
    })
  }
  const [stream,show]=useState<Pending>()
  const [compacting,setCompacting]=useState(false)
  const [busy,lock]=useState(false),[error,fail]=useState('')
  const count=useRef(0),active=useRef(false),request=useRef('')
  const current=selectedThread(items,selected)
  const [drafts,setDrafts]=useState(()=>new Map<string,Draft>())
  const [owners,setOwners]=useState(()=>new Map<string,string>())
  const [contextStats,setContextStats]=useState<ContextStats>()
  const [memory,setMemory]=useState<MemoryView>()
  const [memoryWarning,setMemoryWarning]=useState('')
  const slot=selected??''
  const draft=drafts.get(slot)??empty
  function compose(patch:Partial<Draft>){
    setDrafts(all=>{
      const next=new Map(all)
      const value={...(all.get(slot)??empty),...patch}
      if(value.text||value.references.length||value.direct)next.set(slot,value)
      else next.delete(slot)
      return next
    })
  }
  function discard(key:string,expected?:Draft){
    setDrafts(all=>{
      if(expected&&all.get(key)!==expected)return all
      const next=new Map(all)
      next.delete(key)
      return next
    })
  }
  function begin(){
    active.current=true;lock(true);fail('');return ++count.current
  }
  function finish(n:number){
    if(n===count.current){active.current=false;lock(false);setCompacting(false);request.current='';show(undefined)}
  }
  async function loadStats(target:Document,svc?:Service){
    return invoke<ContextStats>('report_context_stats',{
      id:target.id,hash:target.hash,
      providerId:svc?.provider_id??null,model:svc?.model??null
    })
  }
  async function refresh(n:number,id?:string,reconcile=false,overrideService?:Service){
    let page=await threadList()
    const row=selectedThread(page.items,id)
    let next:Document|undefined
    if(row&&healthy(row)){
      let hash=row.hash
      if(reconcile&&row.status==='active'){
        let afterSeq:number|null=null
        do{
          const check:Reconciled=await call('report_reconcile',{id,hash,afterSeq})
          if(n!==count.current)return
          hash=check.hash;afterSeq=check.next_seq
          if(check.attempts.some(a=>!a.result.found))fail('有一项审批未查到运行回执。请先核对运行历史，系统不会自动重算。')
        }while(afterSeq!==null)
        if(hash!==row.hash)page=await threadList()
      }
      next=await changeThread({kind:'open',id,hash}) as Document
    }
    if(n!==count.current)return
    if(next){
      const jobs=project(next.events).flatMap(b=>b.kind==='binding'?[b.binding.job_id]:[])
      if(jobs.length)setOwners(all=>new Map([...all,...jobs.map(job=>[job,next!.id] as const)]))
      try{
        const svc=overrideService??data?.services.find(p=>p.service.provider_id===data.active)?.service
        const stats=await loadStats(next,svc)
        if(n===count.current){
          setContextStats(stats)
          setMemoryWarning(stats.memory_warning??'')
        }
      }catch{if(n===count.current)setContextStats(undefined)}
    }else setContextStats(undefined)
    if(n!==count.current)return
    list(page.items);select(row?.id);open(next)
  }
  async function act(kind:Action|'list'|'create'|'home',item?:Thread){
    if(!generation||active.current)return
    const n=begin()
    try{
      let id=kind==='home'?undefined:item?.id??selected
      if(kind==='create')id=(await changeThread({kind}))?.id
      if(item&&(kind==='visibility'||kind==='clear')){
        await changeThread(threadAction(kind,item))
        offer(item.hash)
        if(kind==='clear')discard(item.id)
        if(kind==='clear'||!item.hidden)id=id===selected?undefined:selected
      }
      await refresh(n,id,true)
    }catch(e){if(n===count.current)fail(String(e))}
    finally{finish(n)}
  }
  useEffect(()=>{
    if(generation){
      void settings().then(update).catch(e=>fail(String(e)))
      void invoke<MemoryView>('report_memory_read').then(v=>{
        setMemory(v)
        if(v.enabled&&v.warning)setMemoryWarning(v.warning)
      }).catch(()=>{})
      void act('list')
    }
    return ()=>{
      ++count.current;active.current=false
      if(request.current)void invoke('report_abort',{requestId:request.current})
      request.current='';cache(new Map());lock(false);show(undefined);open(undefined);setContextStats(undefined);setMemory(undefined);setMemoryWarning('')
    }
  },[generation])

  async function perform(action:(id:string,hash:string)=>Promise<Answer>,pending?:Pending){
    if(!generation||active.current)return
    const n=begin()
    let id=doc?.id
    if(pending){show(pending);request.current=pending.id}
    if(doc)offer(doc.hash)
    try{
      const row=doc??await changeThread({kind:'create'})
      if(!row||count.current!==n)return
      id=row.id
      const reply=await action(id,row.hash)
      if(n!==count.current)return
      if(pending)discard(slot,draft)
      if('job' in reply){
        setOwners(all=>new Map(all).set(reply.job.id,row.id))
        accept(reply.job)
      }
      if('memory_warning' in reply&&reply.memory_warning)setMemoryWarning(reply.memory_warning)
      await refresh(n,id)
      if(n===count.current&&'token' in reply)offer(reply.hash,reply)
    }catch(e){
      if(n!==count.current)return
      fail(String(e))
      if(id)try{
        await refresh(n,id,true)
        if(!pending&&card&&n===count.current)offer(card.hash,{...card,token:''})
      }catch{/* Preserve the request error on disconnect. */}
    }finally{finish(n)}
  }
  function compare(references:Reference[]){
    if(card||references.length<2||references.length>4)return
    return perform(async(id,hash)=>{
      await call('report_pick',{id,hash,references})
      return call('report_compare',{id,hash,references})
    })
  }
  async function publish(ticket:string){
    if(!doc||card||active.current||!generation)throw Error('报告已变更，请重新生成')
    const n=begin()
    try{
      await call('report_publish_figure',{ticket})
      if(count.current===n)await refresh(n,doc.id)
    }finally{finish(n)}
  }
  function seal(reference:Reference){
    if(!doc||card||active.current)return
    return perform((id,hash)=>call('report_seal',{id,hash,reference}))
  }
  function send(text:string,references:Reference[],direct:boolean){
    const request_id=crypto.randomUUID()
    return perform(async(id,hash)=>{
      const off=await listen<{request_id:string;text:string}>('report-delta',({payload})=>{
        if(payload.request_id===request_id&&request.current===request_id)
          show(prev=>prev&&prev.id===request_id?{...prev,delta:prev.delta+payload.text}:prev)
      })
      try{
        if(request.current!==request_id)throw Error('生成已停止')
        return await call('report_send',{message:{id,hash,text,references,direct,request_id,provider_id:data?.active}})
      }finally{off()}
    },{text,delta:'',id:request_id})
  }
  async function choose(service:Service){
    if(active.current)return
    const n=begin()
    try{
      const next=await settings({kind:'save',service,delete_key:false})
      if(n===count.current){
        update(next)
        if(doc){
          try{setContextStats(await loadStats(doc,service))}
          catch{setContextStats(undefined)}
        }
      }
    }catch(e){if(n===count.current)fail(String(e))}finally{finish(n)}
  }
  function stop(){
    const requestId=request.current
    request.current=''
    if(requestId)void invoke('report_abort',{requestId}).catch(e=>fail(String(e)))
  }
  function approve(){
    if(!card?.token||card.hash!==doc?.hash)return
    void perform((id,hash)=>call('report_approve',{id,hash,proposalHash:card.proposal.proposal_hash,token:card.token}))
  }
  async function edit(changes:Change[]){
    if(!card||!doc||card.hash!==doc.hash||active.current||!generation)return '请重新核对当前提案。'
    const n=begin()
    offer(card.hash,{...card,token:''})
    try{
      const reply=await call<Card>('report_edit',{id:doc.id,hash:doc.hash,proposalHash:card.proposal.proposal_hash,changes})
      await refresh(n,doc.id)
      if(n===count.current)offer(reply.hash,reply)
    }catch(e){return String(e)}
    finally{finish(n)}
  }
  function compact(useLlm=false){
    if(!doc||card||active.current||!generation)return
    const request_id=crypto.randomUUID()
    request.current=request_id
    setCompacting(true)
    return perform(async(id,hash)=>call('report_compact',{
      id,hash,requestId:request_id,
      providerId:useLlm?data?.active??null:null,
      useLlm
    }))
  }
  async function syncMemory(view:MemoryView){
    setMemory(view)
    setMemoryWarning(view.enabled&&view.warning?view.warning:'')
    if(doc){
      try{
        const svc=data?.services.find(p=>p.service.provider_id===data.active)?.service
        const stats=await loadStats(doc,svc)
        setContextStats(stats)
        setMemoryWarning(stats.memory_warning??'')
      }catch{}
    }
  }
  return {draft,compose,homeDraft:drafts.has(''),owners,items,doc,current,data,update,card,stream,compacting,busy,error,contextStats,memory,memoryWarning,clearMemoryWarning:()=>setMemoryWarning(''),syncMemory,act,send,compact,compare,seal,publish,approve,edit,stop,choose}
}
export type Flow=ReturnType<typeof useReport>
