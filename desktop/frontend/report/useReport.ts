import {replyBuffer} from './reply'
import {useEffect,useRef,useState} from 'react'
import {listen} from '@tauri-apps/api/event'
import {invoke} from '@tauri-apps/api/core'
import {call,changeThread,settings,threadList} from '../bridge'
import {applyOptimisticService,type Service,healthy,selectedThread,threadAction,type Action,type Settings,type Thread} from './state'
import {addStep,watchSteps,type Trace} from './ToolTrace'
import type {Pick as StudyPick,StudyReference} from '../study/types'
import {currentCard,project,sweepKey,sourceIdentity,type SweepView,type StudyCard,type StudySelection} from './protocol'
import type {Accepted,Answer,Card,Change,ContextStats,Document,MemoryView,Reference,SweepCard,SweepRuntimeSnapshot} from './protocol'

type Reconciled={studies?:{approval_seq:number;state:string;settled:boolean}[];hash:string;next_seq:number|null;attempts:{result:{found:boolean}}[]}
type Draft=StudySelection&{text:string;references:Reference[];direct:boolean}
const empty:Draft={selected_studies:[],selected_picks:[],text:'',references:[],direct:false}
type Pending={text:string;reply:ReturnType<typeof replyBuffer>;id:string;analysis?:boolean}
class DeferredApproval extends Error {}

export function useReport(generation:number|undefined,accept:(job:Accepted['job'])=>void,studyStarted?:()=>Promise<void>){
  const [items,list]=useState<Thread[]>([])
  const [doc,open]=useState<Document>()
  const [selected,select]=useState<string>()
  const [data,setData]=useState<Settings>()
  const confirmedSettings=useRef<Settings|undefined>(undefined)
  const generationRef=useRef(generation)
  generationRef.current=generation
  const docRef=useRef<Document|undefined>(undefined)
  docRef.current=doc
  const selectedRef=useRef<string|undefined>(undefined)
  selectedRef.current=selected
  const activeProviderRef=useRef<string|undefined>(undefined)
  const chooseSeq=useRef(0)
  const choiceState=useRef<{seq:number;status:'ok'|'pending'|'failed'}>({seq:0,status:'ok'})
  const chooseFlight=useRef<Promise<boolean>>(Promise.resolve(true))
  const chooseInFlight=useRef<Promise<boolean>|null>(null)
  const flushingChoice=useRef(false)
  const effortHandleRef=useRef<{flush:()=>Promise<boolean>|undefined;pending:()=>boolean}|undefined>(undefined)
  const [choiceError,setChoiceError]=useState('')
  function update(next?:Settings,confirm=false){
    confirmedSettings.current=next
    if(confirm||!next){
      choiceState.current={seq:++chooseSeq.current,status:'ok'}
      setChoiceError('')
    }
    activeProviderRef.current=next?.active
    serviceRef.current=next?.services.find(p=>p.service.provider_id===next.active)?.service
    setData(next)
  }
  function confirmChoice(){
    if(choiceState.current.status==='failed'){
      choiceState.current={seq:chooseSeq.current,status:'ok'}
      setChoiceError('')
    }
  }
  function registerEffortFlush(handle?:{flush:()=>Promise<boolean>|undefined;pending:()=>boolean}){
    effortHandleRef.current=handle
  }
  function hasPendingChoice(){
    return !!effortHandleRef.current?.pending()||!!chooseInFlight.current
  }
  async function flushModelChoices():Promise<boolean>{
    const gen=generationRef.current
    while(true){
      flushingChoice.current=true
      let flushed:Promise<boolean>|undefined
      try{flushed=effortHandleRef.current?.flush()}
      finally{flushingChoice.current=false}
      if(flushed){
        await flushed
        if(gen!==generationRef.current)return false
        continue
      }
      const inflight=chooseInFlight.current
      if(inflight){
        await inflight
        if(gen!==generationRef.current)return false
        continue
      }
      break
    }
    return choiceState.current.status==='ok'
  }
  // Tokens stay in this connection. A different journal head invalidates them.
  const [cards,cache]=useState(()=>new Map<string,Card>())
  const [studyCards,cacheStudy]=useState(()=>new Map<string,StudyCard&StudySelection>())
  const [studyStatus,statusStudy]=useState<Record<string,string>>({})
  const [sweepCards,cacheSweep]=useState(()=>new Map<string,SweepCard>())
  const [sweepRuntime,setSweepRuntime]=useState<SweepRuntimeSnapshot>()
  const [trace,setTrace]=useState<Trace>()
  const revision=useRef('')
  const [sweepTick,setSweepTick]=useState(0)
  const pendingSweepRefresh=useRef<string|undefined>(undefined)
  const sweepRefreshing=useRef(false)
  const docIdRef=useRef<string|undefined>(undefined)
  const targetDocIdRef=useRef<string|undefined>(undefined)
  const serviceRef=useRef<Service|undefined>(undefined)
  const sweepSeqRef=useRef<{generation:number;seq:number}|undefined>(undefined)
  function applySweep(next:SweepRuntimeSnapshot|null|undefined):boolean{
    if(!next||!generation||next.generation!==generation)return false
    const prev=sweepSeqRef.current
    if(prev&&prev.generation===next.generation&&next.seq<=prev.seq)return false
    sweepSeqRef.current={generation:next.generation,seq:next.seq}
    setSweepRuntime(next)
    return true
  }
  const studyCard=doc?studyCards.get(doc.hash):undefined
  const card=doc?cards.get(doc.hash):undefined
  const cardRef=useRef(card)
  cardRef.current=card
  const sweepCard=doc?sweepCards.get(doc.hash):undefined
  const anySweepBusy=!!sweepRuntime&&['running','stopping'].includes(sweepRuntime.state)
  const sweepBusy=sweepRuntime?.thread_id===selected&&anySweepBusy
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
  function offerSweep(hash:string,value?:SweepCard){
    cacheSweep(prev=>{
      const next=new Map(prev)
      next.delete(hash)
      if(value){
        if(next.size>=32)next.delete(next.keys().next().value!)
        next.set(hash,value)
      }
      return next
    })
  }
  const [stream,show]=useState<Pending>()
  // Background turns keep the original document until their own result arrives.
  const [turns]=useState(()=>new Map<string,{pending:Pending;doc:Document;n:number;cancelled?:boolean}>())
  const [staleThreads]=useState(()=>new Set<string>())
  const [,turnChanged]=useState(0)
  const [compacting,setCompacting]=useState(false)
  const [busy,lock]=useState(false),[error,fail]=useState('')
  const count=useRef(0),active=useRef(false),request=useRef('')
  const current=selectedThread(items,selected)
  const [drafts]=useState(()=>new Map<string,Draft>())
  const [,draftChanged]=useState(0)
  const [owners,setOwners]=useState(()=>new Map<string,string>())
  const [contextStats,setContextStats]=useState<ContextStats>()
  const [memory,setMemory]=useState<MemoryView>()
  const [memoryWarning,setMemoryWarning]=useState('')
  const slot=selected??''
  const draft=drafts.get(slot)??empty
  function dismissStudy(){
    if(!studyCard||!doc)return
    cacheStudy(prev=>{const map=new Map(prev);map.delete(doc.hash);return map})
    void call('report_study_discard',{id:doc.id,token:studyCard.token}).catch(e=>fail(String(e)))
  }
  function compose(patch:Partial<Draft>){
    dismissStudy()
    const value={...(drafts.get(slot)??empty),...patch}
    if(value.text||value.references.length||value.direct||value.selected_picks.length||value.selected_studies.length)drafts.set(slot,value)
    else drafts.delete(slot)
    return value
  }
  async function promote(pick:StudyPick){
    if(!generation||active.current)throw Error('当前报告尚未就绪，请稍后重试。')
    const r=await call<StudyReference>('report_study_resolve',{pick},generation)
    if(generationRef.current!==generation||selectedRef.current!==selected||active.current)throw Error('报告已切换，请重新选择候选。')
    const old=(drafts.get(slot)??empty).selected_picks
    if(old.some(x=>sourceIdentity(x)===sourceIdentity(r)))return
    if(old.length>=4)throw Error('一次最多引用四个研究候选。')
    compose({selected_picks:[...old,r],direct:false})
    draftChanged(v=>v+1)
  }
  function discard(key:string,expected?:Draft){
    if(expected&&drafts.get(key)!==expected)return
    drafts.delete(key)
    draftChanged(v=>v+1)
  }
  async function runSweepRefresh(threadId:string){
    if(active.current||sweepRefreshing.current){
      pendingSweepRefresh.current=threadId
      return
    }
    sweepRefreshing.current=true
    try{
      while(true){
        const n=++count.current
        try{await refresh(n,threadId,false)}catch{if(n===count.current)fail('点位已运行，报告尚未刷新，请重试核验。')}
        if(n!==count.current){
          if(targetDocIdRef.current===threadId){
            if(!active.current)continue
            pendingSweepRefresh.current=threadId
          }
          break
        }
        const next=pendingSweepRefresh.current
        pendingSweepRefresh.current=undefined
        if(!next||active.current||next!==targetDocIdRef.current)break
        threadId=next
      }
    }finally{
      sweepRefreshing.current=false
      const tail=pendingSweepRefresh.current
      if(tail&&!active.current&&targetDocIdRef.current===tail){
        pendingSweepRefresh.current=undefined
        void runSweepRefresh(tail)
      }
    }
  }
  function begin(clearError=true){
    active.current=true;lock(true);if(clearError)fail('');return ++count.current
  }
  function finish(n:number){
    if(n===count.current){
      active.current=false;lock(false);setCompacting(false);request.current='';show(undefined)
      const deferredId=pendingSweepRefresh.current
      if(deferredId&&targetDocIdRef.current===deferredId){
        pendingSweepRefresh.current=undefined
        void runSweepRefresh(deferredId)
      }else if(deferredId&&targetDocIdRef.current!==deferredId){
        pendingSweepRefresh.current=undefined
      }
    }
  }
  async function loadStats(target:Document,svc?:Service){
    return invoke<ContextStats>('report_context_stats',{
      id:target.id,hash:target.hash,
      providerId:svc?.provider_id??null,model:svc?.model??null
    })
  }
  async function refresh(n:number,id?:string,reconcile=false,overrideService?:Service,known?:Thread){
    targetDocIdRef.current=id
    let page=known?{items,rebuilt:false}:await threadList()
    if(n!==count.current)return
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
          if(check.studies?.length){
            statusStudy(prev=>({...prev,...Object.fromEntries(check.studies!.map(s=>[id+'-'+s.approval_seq,s.state]))}))
            if(check.studies.some(s=>s.state==='unconfirmed'))fail('有研究审批未证实提交。请核对研究历史，系统不会自动重算。')
          }
          if(check.attempts.some(a=>!a.result.found))fail('有一项审批未查到运行回执。请先核对运行历史，系统不会自动重算。')
        }while(afterSeq!==null)
        if(n!==count.current)return
      }
      next=await changeThread(threadAction('open',{...row,hash})) as Document
      if(!next||next.id!==id||next.hash!==hash)throw Error('报告已变化，请刷新报告重新核验。')
      if(hash!==row.hash){
        const {events,...updated}=next
        page={...page,items:page.items.map(t=>t.id===id?updated:t)}
      }
    }
    if(n!==count.current)return
    if(next){
      const jobs=project(next.events).flatMap(b=>b.kind==='binding'?[b.binding.job_id]:[])
      if(jobs.length)setOwners(all=>new Map([...all,...jobs.map(job=>[job,next!.id] as const)]))
      const svc=overrideService??serviceRef.current??data?.services.find(p=>p.service.provider_id===data.active)?.service
      const stats=await loadStats(next,svc).catch(()=>undefined)
      if(n!==count.current)return
      setContextStats(stats)
      if(stats)setMemoryWarning(stats.memory_warning??'')
    }else setContextStats(undefined)
    if(n!==count.current)return
    docIdRef.current=next?.id
    targetDocIdRef.current=row?.id
    setTrace(prev=>prev?.thread===next?.id?prev:undefined)
    list(page.items);select(row?.id);open(next)
    return next
  }
  async function act(kind:Action|'list'|'create'|'home',item?:Thread){
    if(!generation)return
    if(active.current){
      if(kind!=='open'||!item||item.id===selected||!stream||!selected||!turns.has(selected))return
      request.current='';show(undefined);setTrace(undefined)
    }
    const flight=item?turns.get(item.id):undefined
    if(flight&&item){
      if(kind!=='open')return
      flight.n=begin()
      targetDocIdRef.current=docIdRef.current=item.id
      select(item.id);open(flight.doc);show(flight.pending);request.current=flight.cancelled?'':flight.pending.id
      setTrace(undefined);setContextStats(undefined)
      return
    }
    if(item&&(kind==='visibility'||kind==='clear')&&sweepCards.has(item.hash)){
      fail('请先打开这份报告，批准或放弃待批扫描。')
      return
    }
    const n=begin()
    try{
      let id=kind==='home'?undefined:item?.id??selected
      if(kind==='create'){
        targetDocIdRef.current=undefined
        pendingSweepRefresh.current=undefined
        id=(await changeThread({kind}))?.id
      }
      if(item&&(kind==='visibility'||kind==='clear')){
        await changeThread(threadAction(kind,item))
        offer(item.hash);offerSweep(item.hash);setTrace(undefined)
        cacheStudy(prev=>{const m=new Map(prev);m.delete(item.hash);return m})
        if(kind==='clear')discard(item.id)
        if(kind==='clear'||!item.hidden)id=id===selected?undefined:selected
      }
      targetDocIdRef.current=id
      if(pendingSweepRefresh.current&&pendingSweepRefresh.current!==id)pendingSweepRefresh.current=undefined
      await refresh(n,id,!sweepBusy&&!sweepCards.has(item?.hash??doc?.hash??''),undefined,kind==='open'&&item&&!staleThreads.has(item.id)?item:undefined)
      if(item)staleThreads.delete(item.id)
    }catch(e){if(n===count.current)fail(String(e))}
    finally{finish(n)}
  }
  docIdRef.current=doc?.id
  activeProviderRef.current=data?.active
  serviceRef.current=data?.services.find(p=>p.service.provider_id===data.active)?.service
  useEffect(()=>{
    if(!generation)return
    let alive=true
    let unlisten:(()=>void)|undefined
    void (async()=>{
      // Subscribe BEFORE fetching initial status so no terminal event is missed or overwritten.
      const off=await listen<SweepRuntimeSnapshot>('sweep-progress',({payload})=>{
        if(!alive||!applySweep(payload))return
        const done=!['running','stopping'].includes(payload.state)
        const sealed=payload.points.filter(p=>p.state==='completed').map(p=>p.index).join(',')
        const bound=payload.points.filter(p=>p.job_id).map(p=>p.index).join(',')
        const key=payload.sweep_id+':'+sealed+':'+bound+':'+(done?payload.state:'')
        if((done||sealed||bound)&&revision.current!==key){
          revision.current=key
          if(done||sealed)setSweepTick(t=>t+1)
          if(targetDocIdRef.current===payload.thread_id){
            void runSweepRefresh(payload.thread_id)
          }
        }
      })
      if(!alive){off();return}
      unlisten=off
      try{
        const s=await invoke<SweepRuntimeSnapshot|null>('report_sweep_status')
        if(alive&&s&&s.generation===generation)applySweep(s)
      }catch{}
    })()
    return ()=>{alive=false;unlisten?.()}
  },[generation])
  useEffect(()=>{
    let live=true
    if(generation){
      void settings().then(v=>{if(live)update(v,true)}).catch(e=>{if(live)fail(String(e))})
      void invoke<MemoryView>('report_memory_read').then(v=>{
        if(!live)return
        setMemory(v)
        if(v.enabled&&v.warning)setMemoryWarning(v.warning)
      }).catch(()=>{})
      void act('list')
    }
    return ()=>{
      live=false;update(undefined,true)
      chooseSeq.current++;choiceState.current={seq:chooseSeq.current,status:'ok'};chooseInFlight.current=null;effortHandleRef.current=undefined;flushingChoice.current=false;setChoiceError('')
      const abortThread=targetDocIdRef.current??docIdRef.current
      for(const [id,t] of turns)if(t.pending.id!==request.current)void invoke('report_abort',{requestId:t.pending.id,id,generation})
      turns.clear();staleThreads.clear()
      cacheStudy(new Map());statusStudy({})
      for(const [key,entry] of drafts)drafts.set(key,{...entry,selected_studies:[],selected_picks:[]})
      ++count.current;active.current=false;pendingSweepRefresh.current=undefined;sweepRefreshing.current=false;docIdRef.current=undefined;targetDocIdRef.current=undefined;sweepSeqRef.current=undefined
      if(request.current)void invoke('report_abort',{requestId:request.current,id:abortThread,generation})
      revision.current='';setTrace(undefined);request.current='';cache(new Map());cacheSweep(new Map());setSweepRuntime(undefined);setSweepTick(0);lock(false);show(undefined);open(undefined);setContextStats(undefined);setMemory(undefined);setMemoryWarning('')
    }
  },[generation])

  async function executeLocked(
    n:number,targetDoc:Document|undefined,targetSlot:string,submitted:Draft|undefined,
    action:(id:string,hash:string)=>Promise<Answer>,pending?:Pending
  ){
    let id=targetDoc?.id
    if(pending){setTrace(undefined);show(pending);request.current=pending.id}
    try{
      if(targetDoc)offer(targetDoc.hash)
      const row=targetDoc??await changeThread({kind:'create'})
      if(!row||count.current!==n)return
      id=row.id
      targetDocIdRef.current=id
      const snapshot:Document=targetDoc??{...row,events:[]}
      if(pending&&!targetDoc){
        // A first send creates its thread before the provider starts streaming.
        if(submitted&&drafts.get(targetSlot)===submitted){
          drafts.delete(targetSlot)
          drafts.set(row.id,submitted)
        }
        targetSlot=row.id
        list(items=>[row,...items.filter(t=>t.id!==row.id)])
        select(row.id);open(snapshot)
      }
      const flight=pending?{pending,doc:snapshot,n}:undefined
      if(flight){turns.set(id,flight);turnChanged(t=>t+1)}
      let reply:Answer
      try{
        reply=await action(id,row.hash)
      }finally{
        if(flight&&turns.get(id)===flight){
          n=flight.n
          turns.delete(id);staleThreads.add(id);turnChanged(t=>t+1)
        }
      }
      if(generationRef.current!==generation)return
      if(pending&&!pending.analysis)discard(targetSlot,submitted??empty)
      if('job' in reply){
        setOwners(all=>new Map(all).set(reply.job.id,row.id))
        accept(reply.job)
      }
      const settled='study_job' in reply?studyStarted?.():undefined
      if('runtime' in reply){offerSweep(row.hash);applySweep(reply.runtime)}
      if(n===count.current&&'memory_warning' in reply&&reply.memory_warning)setMemoryWarning(reply.memory_warning)
      if(n===count.current)await refresh(n,id,'study_job' in reply)
      if(generationRef.current!==generation)return
      if(settled)void settled.then(async()=>{
        if(generationRef.current!==generation||!id)return
        staleThreads.add(id)
        if(docIdRef.current===id&&!active.current){
          const turn=begin(false)
          try{await refresh(turn,id,true)}
          catch(e){if(turn===count.current)fail(String(e))}
          finally{finish(turn)}
        }
      }).catch(e=>{if(generationRef.current===generation)fail(String(e))})
      if('study_proposal' in reply){
        if(drafts.has(targetSlot)){
          void call('report_study_discard',{id,token:reply.token})
        }else cacheStudy(prev=>new Map(prev).set(reply.hash,{...reply,selected_picks:submitted?.selected_picks??[],selected_studies:submitted?.selected_studies??[]}))
      }else if('proposal' in reply)offer(reply.hash,reply)
      if('sweep_token' in reply)offerSweep(reply.hash,reply)
      return n===count.current
    }catch(e){
      if(n!==count.current||generationRef.current!==generation)return
      const deferred=e instanceof DeferredApproval
      fail(deferred?'工作区正在恢复记录，请稍后重新核验。':String(e))
      if(id)try{
        const fresh=await refresh(n,id,!sweepCard&&!deferred)
        if(!pending&&card&&n===count.current&&generationRef.current===generation&&fresh?.id===id){
          const last=project(fresh.events).at(-1)
          if(last&&currentCard(card,fresh,last)){
            offer(card.hash,deferred?card:{...card,token:''})
            if(deferred)fail('工作区正在恢复记录，审批尚未使用，请稍后重试。')
          }
        }
      }catch{/* Preserve the request error on disconnect. */}
    }finally{finish(n)}
  }
  async function perform(action:(id:string,hash:string)=>Promise<Answer>,pending?:Pending){
    if(!generation||active.current||sweepBusy)return
    const n=begin()
    return executeLocked(n,doc,slot,drafts.get(slot),action,pending)
  }
  function compare(references:Reference[]){
    if(card||sweepCard||studyCard||sweepBusy||references.length<2||references.length>4)return
    return perform(async(id,hash)=>{
      await call('report_pick',{id,hash,references})
      return call('report_compare',{id,hash,references})
    })
  }
  async function publish(ticket:string){
    if(!doc||card||sweepCard||studyCard||sweepBusy||active.current||!generation)throw Error('报告已变更，请重新生成')
    const n=begin()
    try{
      await call('report_publish_figure',{ticket,id:doc.id})
      if(count.current===n)await refresh(n,doc.id)
    }finally{finish(n)}
  }
  function seal(reference:Reference){
    if(!doc||card||sweepCard||studyCard||sweepBusy||active.current)return
    return perform((id,hash)=>call('report_seal',{id,hash,reference}))
  }
  function send(text:string,references:Reference[],direct:boolean){
    if(sweepCard||studyCard||sweepBusy)return
    return generate(text,references,direct)
  }
  function analyze(view:SweepView){
    const profile=data?.services.find(p=>p.service.provider_id===data.active)
    if(!profile?.mask||!profile.service.model||sweepCard||card||sweepBusy||view.generation!==generation||
      view.key.id!==doc?.id||view.key.hash!==doc.hash||view.key.through_seq!==doc.seq||
      view.points.filter(p=>p.status==='verified').length<2)return
    return generate('让 AI 分析本次扫描',[],false,view)
  }
  async function generate(text:string,references:Reference[],direct:boolean,view?:SweepView){
    if(!generation||active.current||sweepBusy)return
    if(!hasPendingChoice()&&choiceState.current.status==='failed')return
    const gen=generation,targetDoc=doc,targetSelected=selected,targetSlot=slot,submitted=drafts.get(targetSlot)
    const n=begin(false)
    let handoff=false
    try{
      const flushed=await flushModelChoices()
      if(!flushed||n!==count.current||gen!==generationRef.current||
        docRef.current?.id!==targetDoc?.id||docRef.current?.hash!==targetDoc?.hash||
        selectedRef.current!==targetSelected)return
      fail('')
      const request_id=crypto.randomUUID(),reply=replyBuffer()
      handoff=true
      return await executeLocked(n,targetDoc,targetSlot,submitted,async(id,hash)=>{
        setTrace({generation:gen,thread:id,id:request_id,after:targetDoc?.seq??0,seq:0,open:false,steps:[]})
        const steps=await watchSteps(event=>{
          if(request.current===request_id)setTrace(prev=>prev&&addStep(prev,event))
        })
        let off:(()=>void)|undefined
        try{
          off=await listen<{request_id:string;text:string}>('report-delta',({payload})=>{
            if(payload.request_id===request_id&&(request.current===request_id||turns.get(id)?.pending.id===request_id))
              reply.append(payload.text)
          })
          if(request.current!==request_id&&(turns.get(id)?.pending.id!==request_id||turns.get(id)?.cancelled))throw Error('生成已停止')
          const provider_id=activeProviderRef.current??data?.active
          if(view)return await call<Answer>('report_sweep_analyze',{request:{
            key:view.key,view_digest:view.view_digest,request_id,provider_id:provider_id!
          }})
          return await call('report_send',{message:{id,hash,text,references,direct,request_id,provider_id,
            selected_picks:submitted?.selected_picks??[],selected_studies:submitted?.selected_studies??[]}})
        }finally{steps();off?.();reply.flush()}
      },{text,reply,id:request_id,analysis:!!view})
    }finally{
      if(!handoff)finish(n)
    }
  }
  function choose(service:Service):Promise<boolean>{
    if((active.current&&!flushingChoice.current)||!generation)return Promise.resolve(false)
    setChoiceError('')
    const seq=++chooseSeq.current,gen=generation
    choiceState.current={seq,status:'pending'}
    serviceRef.current=service
    activeProviderRef.current=service.provider_id
    setData(prev=>applyOptimisticService(prev,service))
    const run=chooseFlight.current.catch(()=>false).then(async()=>{
      if(seq!==chooseSeq.current||gen!==generationRef.current)return false
      try{
        const next=await settings({kind:'save',service,delete_key:false})
        if(gen!==generationRef.current)return false
        confirmedSettings.current=next
        if(seq===chooseSeq.current){
          choiceState.current={seq,status:'ok'}
          setChoiceError('')
          activeProviderRef.current=next.active
          serviceRef.current=next.services.find(p=>p.service.provider_id===next.active)?.service
          setData(next)
          const currentDoc=docRef.current
          if(currentDoc){
            const hash=currentDoc.hash
            void loadStats(currentDoc,serviceRef.current).then(stats=>{
              if(gen===generationRef.current&&docRef.current?.hash===hash&&seq===chooseSeq.current)setContextStats(stats)
            }).catch(()=>{
              if(gen===generationRef.current&&docRef.current?.hash===hash&&seq===chooseSeq.current)setContextStats(undefined)
            })
          }
        }
        return seq===chooseSeq.current
      }catch(e){
        if(gen===generationRef.current&&seq===chooseSeq.current){
          choiceState.current={seq,status:'failed'}
          const rollback=confirmedSettings.current
          if(rollback){
            activeProviderRef.current=rollback.active
            serviceRef.current=rollback.services.find(p=>p.service.provider_id===rollback.active)?.service
            setData(rollback)
          }
          setChoiceError(String(e))
        }
        return false
      }finally{
        if(chooseInFlight.current===run)chooseInFlight.current=null
      }
    })
    chooseFlight.current=run
    chooseInFlight.current=run
    return run
  }
  function stop(){
    const requestId=request.current
    const flight=turns.get(targetDocIdRef.current??'')
    if(flight)flight.cancelled=true
    request.current=''
    if(requestId)void invoke('report_abort',{requestId,id:targetDocIdRef.current??doc?.id,generation}).catch(e=>fail(String(e)))
  }
  function approveStudy(){
    if(!doc||studyCard?.hash!==doc.hash||active.current||sweepBusy)return
    const {study_proposal,token,selected_studies,selected_picks}=studyCard
    void perform((id,hash)=>call('report_study_approve',{id,hash,token,studyProposalHash:study_proposal.study_proposal_hash,
      selectedStudies:selected_studies,selectedPicks:selected_picks}))
  }
  function approve(){
    if(active.current||sweepBusy||sweepCard||!card?.token||cardRef.current!==card||card.hash!==doc?.hash||
      !generation||generationRef.current!==generation)return
    cardRef.current=undefined
    const proposalHash=card.proposal.proposal_hash
    return perform(async(id,hash)=>{
      try{
        return await call<Accepted>('report_approve',{id,hash,proposalHash,token:card.token},generation)
      }catch(e){
        const error=e as Record<string,unknown>|null
        if(error?.code==='approval_unconsumed'&&error.generation===generation&&error.thread_id===id&&
          error.hash===hash&&error.proposal_hash===proposalHash)throw new DeferredApproval()
        throw Error('审批结果未确认，请核对运行历史。'+(typeof e==='string'?e:''))
      }
    })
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
    if(!doc||card||sweepCard||studyCard||sweepBusy||active.current||!generation)return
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
  function approveSweep(sweepId:string,sweepHash:string,token:string,selectedIndices:number[],failurePolicy:string){
    if(!doc||active.current||!generation||sweepBusy||card||!sweepCard||sweepCard.hash!==doc.hash||
      sweepCard.sweep_token!==token||sweepCard.sweep.sweep_id!==sweepId||sweepCard.sweep.sweep_hash!==sweepHash)return Promise.resolve()
    return perform((id,hash)=>call('report_sweep_approve',{
      id,hash,sweepId,sweepHash,token,selectedIndices,failurePolicy
    }))
  }
  async function stopSweep(sweepId:string){
    if(!generation||sweepRuntime?.generation!==generation||sweepRuntime.sweep_id!==sweepId||sweepRuntime.state!=='running')return
    try{await call('report_sweep_stop',{sweepId})}
    catch(e){fail(String(e))}
  }
  async function dismissSweep(){
    if(!doc||!sweepCard||active.current||sweepBusy||!generation)return
    const n=begin()
    try{
      await call('report_sweep_discard',{request:{key:sweepKey(doc,sweepCard.sweep)}})
      if(n===count.current)offerSweep(sweepCard.hash)
    }catch(e){if(n===count.current)fail(String(e))}
    finally{finish(n)}
  }
  const [toggleTrace]=useState(()=>()=>setTrace(prev=>prev&&{...prev,open:!prev.open}))
  return {anySweepBusy,streamingIds:Array.from(turns.keys()),promote,studyCard,studyStatus,approveStudy,dismissStudy,trace,toggleTrace,analyze,dismissSweep,draft,compose,homeDraft:drafts.has(''),owners,items,doc,current,data,update,card,sweepCard,sweepRuntime,sweepBusy,sweepTick,stream,compacting,busy,error:choiceError||error,contextStats,memory,memoryWarning,clearMemoryWarning:()=>setMemoryWarning(''),syncMemory,act,send,compact,compare,seal,publish,approve,approveSweep,stopSweep,edit,stop,choose,confirmChoice,registerEffortFlush}
}
export type Flow=ReturnType<typeof useReport>
