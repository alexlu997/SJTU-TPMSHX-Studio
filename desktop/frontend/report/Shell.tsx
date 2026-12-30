import {Fragment,memo,useSyncExternalStore,type RefObject,useEffect,useLayoutEffect,useMemo,useRef,useState} from 'react'
import type {Session,Template} from '../data'
import {JobStatus,StopCalculation} from '../StopCalculation'
import {TopBar} from '../TopBar'
import {Drawer} from '../Drawer'
import type {HistoryState} from '../workbench/useHistory'
import {ThreadList} from './ThreadList'
import {Welcome} from './Welcome'
import {Result,type RunProps} from './Result'
import {Export} from './Export'
import type {SettingsTab} from './Settings'
import type {Preferences} from './SweepCharts'
import {Sweep} from './Sweep'
import {Composer} from './Composer'
import {Proposal} from './Proposal'
import {StudyApproval,StudyEvidence,type Handoff} from './Study'
import {checkView,currentCard,evidenceIndex,evidenceKey,project,sweepChecks,sweepKey,verificationQueue,verifiedPoints,
  type Document,type InspectSweep,type SweepReading,type SweepView} from './protocol'
import {call} from '../bridge'
import type {Block,FactSet,FactRef,EvidenceSet} from './protocol'
import {Compare} from './Compare'
import {ToolTrace} from './ToolTrace'
import {CopyAnswer,FactLink,type Inspect} from './FactLink'
import {FigureChannel} from './Figure'
import {figures} from './figureCache'
import {ViewportHost,type Request} from './ViewportHost'
import type {FigureRecord} from '../viewSpec'
import type {Flow} from './useReport'

const noChecks:Record<string,boolean>={}
const noSets:FactSet[]=[]
const Speech=memo(function Speech({block}:{block:Extract<Block,{text:string}>}){
  return <div data-speech={block.kind}>
    {block.kind==='assistant'&&<small>AI 文本 · 未核验</small>}
    {block.segments?.map(part=>'text' in part?part.text:'')??block.text}
    {block.kind==='assistant'&&<CopyAnswer block={block} sets={noSets} checked={noChecks}/>}
  </div>
})

const Reply=memo(function Reply({reply}:{reply:NonNullable<Flow['stream']>['reply']}){
  const text=useSyncExternalStore(reply.subscribe,reply.get)
  return <div data-speech="assistant" data-stream><small>AI 文本 · 未核验</small>{text||'正在生成并核对回复…'}</div>
})

type Props=Omit<RunProps,'entries'>&{
  handoff?:Handoff;active:boolean;sweepTarget?:{thread:string;sweep:string};arrived:()=>void
  inspectSweep?:InspectSweep;openSettings:(tab:SettingsTab)=>void;inspect?:Inspect;issue?:string;clearIssue:()=>void;session?:Session;offline:string;reconnect:()=>void;flow:Flow;rail:HistoryState;locked:boolean
  narrow:boolean;change:(next:import('../data').AppMode)=>void;activity?:'running'|'paused'|'reading';openCase?:(template?:Template)=>void
}
export function Shell({handoff,active,sweepTarget,arrived,inspectSweep,openSettings,inspect,issue,clearIssue,session,offline,reconnect,flow,rail,change,activity,narrow,openCase,locked,job,view,control}:Props){
  const {items,current,doc,data,error,busy,act,stream}=flow
  const [drawer,showRail]=useState(false),[compactMenu,showCompactMenu]=useState(false)
  const log=useRef<HTMLDivElement>(null)
  const compactWrap=useRef<HTMLDivElement>(null)
  useEffect(()=>{showRail(false)},[narrow])
  useEffect(()=>{showCompactMenu(false)},[doc?.id,busy])
  useEffect(()=>{
    if(!compactMenu)return
    const onPointerDown=(e:PointerEvent)=>{
      if(!compactWrap.current?.contains(e.target as Node))showCompactMenu(false)
    }
    const onKeyDown=(e:KeyboardEvent)=>{
      if(e.key==='Escape'){
        e.preventDefault()
        showCompactMenu(false)
        compactWrap.current?.querySelector<HTMLButtonElement>('[data-compact]')?.focus()
      }
    }
    window.addEventListener('pointerdown',onPointerDown)
    window.addEventListener('keydown',onKeyDown)
    return ()=>{window.removeEventListener('pointerdown',onPointerDown);window.removeEventListener('keydown',onKeyDown)}
  },[compactMenu])
  const positions=useRef(new Map<string,{top:number;follow:boolean}>())
  const [detached,detach]=useState(false)
  const blocks=useMemo(()=>project(doc?.events??[]),[doc])
  const records=useMemo(()=>(doc?.events??[]).flatMap(e=>e.kind==='figure'&&e.payload?
    [{...JSON.parse(e.payload),seq:e.seq} as FigureRecord]:[]),[doc])
  const [queue,enqueue]=useState<Request[]>([])
  const [warning,warn]=useState('')
  const [inspecting,enter]=useState(false)
  const following=useRef(true)
  const serial=useRef(0)
  const bookmark=useRef<{id:string;seq:number;y:number;top:number;follow:boolean}|undefined>(undefined)
  const head=queue[0]
  const task=active&&head?.set.thread_id===doc?.id&&session?head:undefined
  function cancel(k:number){
    enqueue(q=>q.filter(j=>j.key!==k))
  }
  function request(j:Omit<Request,'key'>){
    const el=log.current
    if(!el||!doc||busy)return
    warn('');clearIssue()
    const job={...j,key:++serial.current}
    if(j.inspect){
      const button=el.querySelector<HTMLElement>('[data-picture="'+j.inspect.seq+'"]')!
      bookmark.current={id:doc.id,seq:j.inspect.seq,y:button.getBoundingClientRect().top,top:el.scrollTop,follow:following.current}
      following.current=false
      enqueue([job])
    }else enqueue(q=>[...q,job])
  }
  function done(message?:string){
    if(!task)return
    if(message)warn(message)
    if(task.inspect)enter(false)
    cancel(task.key)
  }
  useLayoutEffect(()=>{
    const saved=bookmark.current,el=log.current
    if(!saved||task?.inspect)return
    bookmark.current=undefined
    if(!el||doc?.id!==saved.id)return
    const button=el.querySelector<HTMLElement>('[data-picture="'+saved.seq+'"]')
    el.scrollTop=button?el.scrollTop+button.getBoundingClientRect().top-saved.y:saved.top
    button?.focus({preventScroll:true})
    following.current=saved.follow
    if(saved.follow)el.scrollTop=el.scrollHeight
  },[task?.key,doc?.id])
  useLayoutEffect(()=>{enqueue([]);enter(false);warn('')},[doc?.id,session?.generation])
  const channel=useMemo(()=>({records,queue,request,cancel,hash:doc?.hash??'',enabled:!!session&&!busy&&!flow.card&&!flow.sweepCard&&!flow.studyCard&&!flow.sweepBusy&&!locked&&!head?.inspect,inspect:!!session&&!busy&&!locked}),
    [records,queue,doc,session,busy,flow.card,flow.sweepCard,flow.studyCard,flow.sweepBusy,locked])
  const preferences=useMemo<Preferences>(()=>new Map(),[doc?.id,session?.generation])
  const index=useMemo(()=>evidenceIndex(blocks),[blocks])
  const sweepOnCurrent=flow.sweepBusy&&flow.sweepRuntime?.thread_id===doc?.id
  const activeProfile=data?.services.find(p=>p.service.provider_id===data.active)
  const canChat=data?.tool_capability?.allowed!==false&&!!session&&!!activeProfile?.mask&&!!activeProfile.service.model&&!sweepOnCurrent
  const [focus,locate]=useState<FactRef>()
  const activeSweepId=sweepOnCurrent?flow.sweepRuntime?.sweep_id:undefined
  const {checked,readings,retry}=useVerified(log,doc,session?.generation,index,activeSweepId)
  function invalidate(message?:string){
    if(message)warn(message)
    retry()
  }
  const review:InspectSweep|undefined=inspectSweep?async(view,index)=>{
    try{await inspectSweep(view,index)}catch(e){invalidate(String(e))}
  }:undefined
  const trace=flow.trace
  const strip=trace&&trace.steps.length>0&&<ToolTrace key={trace.id} trace={trace} live={stream?.id===trace.id} toggle={flow.toggleTrace}/>
  const after=trace&&!stream&&trace.thread===doc?.id?
    blocks.find(b=>b.seq>trace.after&&b.kind!=='user'&&b.kind!=='compaction')?.seq:undefined
  const settings=(tab:SettingsTab='models')=>{showRail(false);openSettings(tab)}
  const memoryActive=!!(flow.contextStats
    ?flow.contextStats.memory_enabled&&flow.contextStats.memory_bytes>0&&!flow.contextStats.memory_warning
    :flow.memory?.enabled&&flow.memory.health==='ok'&&flow.memory.content.trim().length>0)
  const home=!blocks.length&&!stream&&!strip
  useLayoutEffect(()=>{
    if(session?.workspace_mode!=='test')return
    const el=log.current
    if(el)Object.defineProperty(el,'decodeStatus',{configurable:true,get:()=>({
      bytes:figures.bytes,slots:figures.size,peakBytes:figures.peakBytes,peakSlots:figures.peakSlots})})
  },[session?.workspace_mode,home])
  useLayoutEffect(()=>{
    const el=log.current
    if(!el)return
    const id=doc?.id??'',saved=positions.current.get(id)
    following.current=saved?.follow??true
    if(saved&&!saved.follow)el.scrollTop=saved.top
    detach(!following.current)
    let last=el.scrollTop
    const scroll=()=>{
      const top=el.scrollTop
      if(el.scrollHeight-el.clientHeight-top<32)following.current=true
      else if(top<last)following.current=false
      detach(!following.current)
      last=top
    }
    const settle=()=>{
      if(!following.current||bookmark.current)return
      el.scrollTop=el.scrollHeight
      last=el.scrollTop
    }
    settle()
    el.addEventListener('scroll',scroll)
    const watcher=new ResizeObserver(settle)
    watcher.observe(el)
    watcher.observe(el.firstElementChild!)
    return ()=>{
      positions.current.set(id,{top:last,follow:following.current})
      watcher.disconnect();el.removeEventListener('scroll',scroll)
    }
  },[doc?.id,home])
  useLayoutEffect(()=>{
    if(!active||!sweepTarget||doc?.id!==sweepTarget.thread||!log.current)return
    const el=Array.from(log.current.querySelectorAll<HTMLElement>('[data-sweep]')).find(n=>n.dataset.sweep===sweepTarget.sweep)
    if(!el)return
    following.current=false;detach(true)
    el.focus({preventScroll:true});el.scrollIntoView({block:'center'})
    arrived()
  },[active,doc,sweepTarget])
  const status=new Map<string,string>()
  for(const row of rail.list.items){
    const owner=flow.owners.get(row.job_id)
    if(owner&&row.state==='paused')status.set(owner,'已暂停')
  }
  const owner=job&&flow.owners.get(job.id)
  if(owner&&job){
    if(job.state==='paused')status.set(owner,'已暂停')
    if(['submitted','running'].includes(job.state))status.set(owner,'计算中')
  }
  for(const id of flow.streamingIds)status.set(id,'正在生成')
  const sidebar=<ThreadList browse={!!session&&!!doc&&!!stream&&flow.streamingIds.includes(doc.id)} status={status} homeDraft={!!current&&flow.homeDraft} items={items} busy={busy||!session} id={current?.id}
    memoryActive={memoryActive} openSettings={active?()=>settings('models'):undefined}
    act={(kind,row)=>{
    if(kind==='create'||kind==='open'||kind==='home')showRail(false)
    enqueue([]);void act(kind,row)
  }} close={narrow?()=>showRail(false):undefined}/>
  const composer=<Composer key={current?.id} flow={flow} history={rail.list} home={home} locked={locked} offline={!session}
    more={()=>rail.refresh(rail.list.visibility,true)} settings={()=>settings('models')}/>
  return <FigureChannel.Provider value={channel}>
    {task&&doc&&<ViewportHost key={task.key} job={task} visible={inspecting} onEnter={()=>enter(true)}
      publish={flow.publish} seq={doc.seq} hash={doc.hash} done={done} change={change}/>}
    <div className="report-shell" data-report aria-busy={busy||!data} inert={inspecting}>
    {active&&!inspecting&&<TopBar mode="report" change={change} activity={activity}
      rail={narrow?{count:items.filter(t=>!t.hidden).length,open:()=>showRail(true)}:undefined}>
      {narrow&&<strong className="rp-title">{current?.status==='active'?current.title:current?'未命名报告':'我的报告'}</strong>}
      {job&&activity==='running'?<div className="job-bar"><JobStatus job={job}/><StopCalculation job={job} key={job.id} control={control}/></div>:
        <small role="status">{offline?'已离线':!session?'正在连接…':activity==='paused'?'已暂停 · 可恢复':activity==='reading'||busy&&!stream?'正在读取…':''}</small>}
      {activity!=='running'&&current&&!home&&flow.contextStats&&<div className="rp-context-bar" data-context-stats>
        <span>上下文 {flow.contextStats.prompt_tokens!=null?`${(flow.contextStats.prompt_tokens/1000).toFixed(1)}k`:`~${(flow.contextStats.estimated_tokens/1000).toFixed(1)}k`} / {(flow.contextStats.threshold/1000).toFixed(0)}k
          {flow.contextStats.prompt_tokens&&flow.contextStats.cached_tokens!=null?<span className="rp-context-extra"> · 缓存 {Math.round(flow.contextStats.cached_tokens/flow.contextStats.prompt_tokens*100)}%</span>:null}
          {flow.contextStats.sealed_runs>0?<span className="rp-context-extra"> · 台账 {flow.contextStats.sealed_runs} 条</span>:null}</span>
        {flow.compacting?<button className="rp-compact danger" data-compact-stop onClick={flow.stop}>停止整理</button>:
          <div className="rp-compact-wrap" ref={compactWrap}>
            <button className="rp-compact" data-compact aria-expanded={compactMenu}
              disabled={busy||sweepOnCurrent||!session||!doc||!!head||!!flow.card||!!flow.sweepCard||!!flow.studyCard||locked||!!current.hidden||!!current.health&&current.health!=='ok'||(!flow.contextStats.can_compact_local&&!flow.contextStats.can_compact)}
              title="选择本地零联网归档或显式联网生成摘要" onClick={()=>showCompactMenu(v=>!v)}>整理上下文</button>
            {compactMenu&&(()=>{
              const activeProfile=data?.services.find(p=>p.service.provider_id===data.active)
              const activeService=activeProfile?.service
              const llmReady=!!activeProfile?.mask&&!!activeService?.model
              return <div className="rp-compact-menu" role="group" aria-label="整理上下文选项">
                <button type="button" data-compact-local disabled={!flow.contextStats.can_compact_local}
                  onClick={()=>{showCompactMenu(false);void flow.compact(false)}}>
                  <strong>仅本地整理（零联网）</strong>
                  <small>仅归档已封存工况台账，不向外部模型发送任何数据</small>
                </button>
                <button type="button" data-compact-llm disabled={!llmReady||!flow.contextStats.can_compact}
                  onClick={()=>{showCompactMenu(false);void flow.compact(true)}}>
                  <strong>联网生成摘要</strong>
                  <small>{llmReady&&activeService?`将发送本线程台账与待归档文本至 ${activeService.display_name} · ${activeService.model}（产生一次输入费用）`:'需先配置模型与密钥'}</small>
                </button>
              </div>
            })()}
          </div>}
      </div>}
      {current&&<Export preferences={preferences} doc={doc} disabled={busy||!session||!doc||home||sweepOnCurrent||!!head||!!current.hidden||!!current.health&&current.health!=='ok'}
        reason={current.health&&current.health!=='ok'?'报告日志异常，无法导出':home?'报告暂无内容':undefined}/>}
    </TopBar>}
    {!narrow?sidebar:drawer&&<Drawer side="left" label="我的报告" close={()=>showRail(false)}>{sidebar}</Drawer>}
    <div className={home?'rp-body':'rp-body rp-reading'}>
      {job?.controlError&&<div className="rp-alert" role="alert">{job.controlError}</div>}
      {warning&&<div className="rp-alert" role="alert">{warning}<button onClick={()=>warn('')}>关闭提示</button></div>}
      {flow.memoryWarning&&<div className="rp-alert" role="alert">{flow.memoryWarning}
        <button onClick={()=>settings('memory')}>检查偏好</button>
        <button onClick={flow.clearMemoryWarning}>关闭提示</button></div>}
      {issue&&<div className="rp-alert" role="alert">{issue}<button onClick={clearIssue}>关闭提示</button></div>}
      {(offline||error)&&<div className="rp-alert" role="alert">{offline||error}
        {offline?<button onClick={reconnect}>重新连接</button>:<button onClick={()=>act('list')}>刷新报告</button>}</div>}
      {home?<Welcome connection={offline?'已离线 · 可保留输入并重新连接':!session?'正在连接计算服务…':!data?'正在读取本机设置…':undefined} current={current} settings={()=>settings('models')} cases={session?.cases??[]}
        openCase={session?openCase:undefined} busy={busy||!session} create={()=>act('create')}>{composer}</Welcome>:<>
        <div ref={log} className="rp-log" data-long={blocks.length>30}><div key={doc?.id} role="log">
          {blocks.map((block,i)=>{
            const item=renderBlock(block,i)
            return after===block.seq?<Fragment key={block.seq}>{strip}{item}</Fragment>:item
          })}
          {!after&&!stream&&strip}
          {stream&&<><div data-speech="user">{stream.text}</div>{strip}<Reply reply={stream.reply}/></>}
        </div></div>
        {detached&&<button className="follow-reply" onClick={()=>{
          following.current=true;detach(false)
          if(log.current)log.current.scrollTop=log.current.scrollHeight
        }}>回到底部</button>}
        {composer}
      </>}
    </div>
  </div></FigureChannel.Provider>

  function renderBlock(block:typeof blocks[number],i:number):React.ReactNode{
    const key=block.seq
    if(block.kind==='study_proposal')return <StudyApproval key={key} block={block} flow={flow} locked={locked}/>
    if('set' in block&&block.kind!=='evidence')return <StudyEvidence key={key} set={block.set} checked={checked[evidenceKey(block.set)]}
      focus={focus?.fact_set_id===block.set.id?focus:undefined} retry={retry} handoff={handoff}/>
    if(block.kind==='evidence'){
      const set=block.set
      return set.origin==='binding'?null:<Compare key={evidenceKey(set)} set={set} narrow={narrow} checked={checked[evidenceKey(set)]}
        focus={focus?.fact_set_id===set.id?focus:undefined} inspect={inspect} retry={retry}
        compare={busy||locked||flow.card||flow.sweepCard?undefined:flow.compare}/>
    }
    if(block.kind==='binding'){
      if(index.requests.has(block.binding.request_id)||index.jobs.has(block.binding.job_id))return null
      const bindingSet=index.bindingByJob.get(block.binding.job_id)
      return <Result key={doc?.id+':'+key+':'+(bindingSet?.id??'')}
        evidence={bindingSet} checked={bindingSet&&checked[evidenceKey(bindingSet)]} recheck={retry}
        proof={bindingSet?.runs[0]}
        focus={bindingSet&&focus?.fact_set_id===bindingSet.id?focus:undefined}
        seal={!busy&&!sweepOnCurrent&&!locked&&!flow.card&&!flow.sweepCard&&!flow.studyCard&&(!current?.health||current.health==='ok')?flow.seal:undefined} binding={block.binding} entries={rail.list.items} job={job} view={view} control={control}/>
    }
    if(block.kind==='sweep'){
      const activeSweepCard=flow.sweepCard&&doc&&flow.sweepCard.hash===doc.hash&&flow.sweepCard.sweep.sweep_id===block.data.sweep_id?flow.sweepCard:undefined
      return <Sweep preferences={preferences} key={key} proposed={block.data} approved={block.approved} card={activeSweepCard}
        runtime={flow.sweepRuntime} reading={readings[block.data.sweep_id]} inspect={review}
        sources={index.setsBySweep.get(block.data.sweep_id)??noSets} focus={focus}
        retry={invalidate} flow={flow} locked={locked} canChat={canChat}/>
    }
    if(block.kind==='compaction'){
      const c=block.data
      return <details key={key} className="rp-compaction" data-compaction={key}>
        <summary>已整理上下文 · 归档截至记录 #{c.first_kept_seq-1} · 已关联 {c.evidence_seqs.length} 条封存事实（{c.trigger==='auto'?'自动':'手动'}{c.mode==='deterministic_only'?' · 确定性台账':''}）</summary>
        {c.summary?<div className="rp-compaction-body">{c.summary}</div>:<p>已按确定性工况台账归档早期记录，数值严格源自已封存 FactSet/v1。</p>}
      </details>
    }
    if(block.kind==='proposal')return <Proposal key={key} flow={flow} locked={locked} data={block.data}
      active={!!currentCard(flow.card,doc,block)} last={i===blocks.length-1&&!stream}/>
    const sources=block.segments?.flatMap(p=>'reference' in p?[p.reference.seq]:[]).join(' ')
    if(!sources)return <Speech key={key} block={block}/>
    return <div key={key} data-speech={block.kind} data-sources={sources}>{block.kind==='assistant'&&<small>AI 文本 · 未核验</small>}{block.segments?.map((part,j)=>{
      if('text' in part)return part.text
      const link=part.reference
      const candidate=index.bySeq.get(link.seq)
      const set=candidate&&candidate.seq<key&&checked[evidenceKey(candidate)]?candidate:undefined
      const sweep=set&&index.owner.get(set.seq)
      const projection=sweep&&readings[sweep]?.view
      const point=projection&&verifiedPoints(projection).find(p=>p.sample.source.seq===link.seq)
      const open=sweep?projection&&point&&review?()=>review(projection,point.index):undefined:inspect
      return <FactLink key={j} link={link} set={set} locate={v=>locate({...v})} inspect={open}/>
    })??block.text}{block.kind==='assistant'&&
      <CopyAnswer block={block} sets={index.all} checked={checked}/>}</div>
  }
}

type Checks={scope:object;checked:Record<string,boolean>;readings:Record<string,SweepReading>}
function useVerified(log:RefObject<HTMLDivElement|null>,doc:Document|undefined,generation:number|undefined,index:ReturnType<typeof evidenceIndex>,activeSweepId?:string){
  const [attempt,recheck]=useState(0)
  const threadScope=useMemo(()=>({generation,id:doc?.id}),[generation,doc?.id])
  const runScope=useMemo(()=>({threadScope,hash:doc?.hash,activeSweepId,attempt}),[threadScope,doc?.hash,activeSweepId,attempt])
  const [state,mark]=useState<Checks>()
  const serial=useRef(Promise.resolve())
  useEffect(()=>{
    const el=log.current
    if(!doc||!generation||!el)return
    let alive=true
    const {id,hash}=doc
    const {sets,all,bySeq,owner,sweeps}=index
    const byKey=new Map(all.map(s=>[evidenceKey(s),s]))
    const queueKey=(s:EvidenceSet)=>owner.get(s.seq)??evidenceKey(s)
    function publish(checked:Checks['checked'],readings:Checks['readings']={}){
      if(alive)mark(old=>old?.scope===threadScope?{scope:threadScope,checked:{...old.checked,...checked},readings:{...old.readings,...readings}}:
        {scope:threadScope,checked,readings})
    }
    async function verify(key:string){
      if(!alive)return
      const sweep=sweeps.get(key)
      if(sweep?.approved){
        const selector=sweepKey(doc!,sweep.data)
        const revoked=sweepChecks(key,sets,owner)
        try{
          const view=checkView(await call<SweepView>('report_sweep_data',{request:{key:selector}},generation),
            selector,generation!,sweep.data,sweep.approved,sets)
          publish(sweepChecks(key,sets,owner,view),{[key]:{view}})
        }catch(e){
          if(!(activeSweepId===key&&String(e).includes('已变化')))publish(revoked,{[key]:{error:String(e)}})
        }
        return
      }
      const set=byKey.get(key)
      if(!set)return
      try{
        const v=await call<EvidenceSet>('report_verify',{id,hash,seq:set.seq},generation)
        publish({[key]:v.format===set.format&&v.id===set.id&&v.seq===set.seq&&v.thread_id===id})
      }catch{publish({[key]:false})}
    }
    const queue=verificationQueue(key=>serial.current=serial.current.then(()=>verify(key)))
    function enqueue(node:HTMLElement){
      if(node.dataset.sweep&&sweeps.has(node.dataset.sweep))queue.add(node.dataset.sweep,true)
      for(const token of [node.dataset.evidence,node.dataset.sources].join(' ').split(/\s+/)){
        const source=bySeq.get(Number(token))
        if(source)queue.add(queueKey(source),true)
      }
    }
    if(activeSweepId){
      if(sweeps.has(activeSweepId))queue.add(activeSweepId,true)
      return ()=>{alive=false;queue.close()}
    }
    const observer=typeof IntersectionObserver==='undefined'?undefined:new IntersectionObserver(entries=>{
      for(const e of entries)if(e.isIntersecting)enqueue(e.target as HTMLElement)
    },{root:el,rootMargin:'240px'})
    function observe(){
      for(const node of el!.querySelectorAll<HTMLElement>('[data-sweep],[data-evidence],[data-sources]')){
        if(observer)observer.observe(node)
        else enqueue(node)
      }
    }
    observe()
    if(all.length<=20||!observer){
      for(const id of sweeps.keys())queue.add(id)
      for(const set of all)queue.add(queueKey(set))
    }
    const changes=new MutationObserver(records=>{
      for(const record of records){
        if(record.type==='attributes')enqueue(record.target as HTMLElement)
        for(const child of record.addedNodes)if(child instanceof HTMLElement){
          if(child.matches('[data-sweep],[data-evidence],[data-sources]'))observer?observer.observe(child):enqueue(child)
          if(child.querySelector('[data-sweep],[data-evidence],[data-sources]'))observe()
        }
      }
    })
    changes.observe(el,{subtree:true,childList:true,attributes:true,attributeFilter:['data-evidence','data-sources','data-sweep']})
    function wake(e:Event){
      const node=e.target instanceof Element&&e.target.closest<HTMLElement>('[data-sweep],[data-evidence],[data-sources]')
      if(node)enqueue(node)
      else {observer?.disconnect();observe()}
    }
    el.addEventListener('toggle',wake,true);el.addEventListener('focusin',wake)
    document.addEventListener('visibilitychange',wake)
    window.addEventListener('focus',wake)
    return ()=>{
      alive=false;queue.close();observer?.disconnect();changes.disconnect()
      el.removeEventListener('toggle',wake,true);el.removeEventListener('focusin',wake)
      document.removeEventListener('visibilitychange',wake)
      window.removeEventListener('focus',wake)
    }
  },[runScope])
  const active=state?.scope===threadScope?state:undefined
  return {checked:active?.checked??{},readings:active?.readings??{},retry:()=>{
    mark(old=>old&&({...old,checked:{},readings:Object.fromEntries(Object.entries(old.readings).map(([id,item])=>[id,{...item,checking:true}]))}))
    recheck(n=>n+1)
  }}
}
