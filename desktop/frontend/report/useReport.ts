import {useEffect,useRef,useState} from 'react'
import {listen} from '@tauri-apps/api/event'
import {invoke} from '@tauri-apps/api/core'
import {call,changeThread,settings,threadList} from '../bridge'
import {type Service,healthy,selectedThread,threadAction,type Action,type Settings,type Thread} from './state'
import type {Accepted,Answer,Card,Change,Document,Reference} from './protocol'

type Reconciled={hash:string;next_seq:number|null;attempts:{result:{found:boolean}}[]}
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
  const [busy,lock]=useState(false),[error,fail]=useState('')
  const count=useRef(0),active=useRef(false),request=useRef('')
  const current=selectedThread(items,selected)
  function begin(){
    active.current=true;lock(true);fail('');return ++count.current
  }
  function finish(n:number){
    if(n===count.current){active.current=false;lock(false);request.current='';show(undefined)}
  }
  async function refresh(n:number,id?:string,reconcile=false){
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
    list(page.items);select(row?.id);open(next)
  }
  async function act(kind:Action|'list'|'create',item?:Thread){
    if(!generation||active.current)return
    const n=begin()
    try{
      let id=item?.id??selected
      if(kind==='create')id=(await changeThread({kind}))?.id
      if(item&&(kind==='visibility'||kind==='clear')){
        await changeThread(threadAction(kind,item))
        offer(item.hash)
        if(kind==='clear'||!item.hidden)id=id===selected?undefined:selected
      }
      await refresh(n,id,true)
    }catch(e){if(n===count.current)fail(String(e))}
    finally{finish(n)}
  }
  useEffect(()=>{
    if(generation){
      void settings().then(update).catch(e=>fail(String(e)))
      void act('list')
    }
    return ()=>{
      ++count.current;active.current=false
      if(request.current)void invoke('report_abort',{requestId:request.current})
      request.current='';cache(new Map());lock(false);show(undefined);open(undefined)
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
      if('job' in reply)accept(reply.job)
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
      if(n===count.current)update(next)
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
  function edit(changes:Change[]){
    if(!card||card.hash!==doc?.hash)return
    void perform((id,hash)=>call('report_edit',{id,hash,proposalHash:card.proposal.proposal_hash,changes}))
  }
  return {items,doc,current,data,update,card,stream,busy,error,act,send,approve,edit,stop,choose}
}
export type Flow=ReturnType<typeof useReport>
