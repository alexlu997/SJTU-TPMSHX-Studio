import {useEffect,useLayoutEffect,useRef,useState} from 'react'
import type {Session,Template} from '../data'
import {TopBar} from '../TopBar'
import {Drawer} from '../Drawer'
import type {HistoryState} from '../workbench/useHistory'
import {ThreadList} from './ThreadList'
import {Welcome} from './Welcome'
import {Result,type RunProps} from './Result'
import {Settings} from './Settings'
import {Composer} from './Composer'
import {Proposal} from './Proposal'
import {currentCard,project} from './protocol'
import {call} from '../bridge'
import type {FactSet,FactRef} from './protocol'
import {Compare} from './Compare'
import {FactLink,type Inspect} from './FactLink'
import type {Flow} from './useReport'

type Props=Omit<RunProps,'entries'>&{
  inspect?:Inspect;issue?:string;clearIssue:()=>void;session?:Session;offline:string;reconnect:()=>void;flow:Flow;rail:HistoryState;locked:boolean
  narrow:boolean;workbench:()=>void;activity?:'running'|'paused';openCase?:(template?:Template)=>void
}
export function Shell({inspect,issue,clearIssue,session,offline,reconnect,flow,rail,workbench,activity,narrow,openCase,locked,job,view,control}:Props){
  const {items,current,doc,data,update,error,busy,act,stream}=flow
  const [drawer,showRail]=useState(false),[modal,show]=useState(false)
  const log=useRef<HTMLDivElement>(null)
  useEffect(()=>{showRail(false)},[narrow])
  const blocks=project(doc?.events??[])
  const sets=blocks.flatMap(b=>b.kind==='evidence'?[b.set]:[])
  const [checked,mark]=useState<Record<string,boolean>>({})
  const [retry,recheck]=useState(0)
  const [focus,locate]=useState<FactRef>()
  useEffect(()=>{
    if(!doc||busy||!session)return
    let alive=true
    mark({})
    async function verify(set:FactSet){
      if(!alive||set.origin==='binding')return
      let ok=false
      try{
        const result=await call<FactSet>('report_verify',{id:doc!.id,hash:doc!.hash,seq:set.seq})
        ok=result.id===set.id
      }catch{/* Keep the snapshot visible without activating its links. */}
      if(alive)mark(old=>({...old,[set.id]:ok}))
    }
    void (async()=>{for(const set of sets)await verify(set)})()
    return ()=>{alive=false}
  },[doc?.hash,busy,session,retry])
  const settings=()=>show(true)
  const home=!blocks.length&&!stream
  useLayoutEffect(()=>{
    const el=log.current
    if(!el)return
    let follow=true
    let last=el.scrollTop
    const scroll=()=>{
      const top=el.scrollTop
      if(el.scrollHeight-el.clientHeight-top<32)follow=true
      else if(top<last)follow=false
      last=top
    }
    const settle=()=>{
      if(!follow)return
      el.scrollTop=el.scrollHeight
      last=el.scrollTop
    }
    settle()
    el.addEventListener('scroll',scroll)
    const watcher=new ResizeObserver(settle)
    watcher.observe(el)
    watcher.observe(el.firstElementChild!)
    return ()=>{watcher.disconnect();el.removeEventListener('scroll',scroll)}
  },[doc?.id,home])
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
  const sidebar=<ThreadList status={status} homeDraft={!!current&&flow.homeDraft} items={items} busy={busy||!session} id={current?.id} act={(kind,row)=>{
    if(kind==='create'||kind==='open'||kind==='home')showRail(false)
    void act(kind,row)
  }} close={narrow?()=>showRail(false):undefined}/>
  const composer=<Composer key={current?.id} flow={flow} history={rail.list} home={home} locked={locked} offline={!session}
    more={()=>rail.refresh(rail.list.visibility,true)} settings={settings}/>
  return <div className="report-shell" data-report aria-busy={busy||!data}>
    <TopBar mode="report" change={workbench} activity={activity}
      rail={narrow?{count:items.filter(t=>!t.hidden).length,open:()=>showRail(true)}:undefined}>
      {narrow&&<strong className="rp-title">{current?.status==='active'?current.title:current?'未命名报告':'我的报告'}</strong>}
    </TopBar>
    {!narrow?sidebar:drawer&&<Drawer side="left" label="我的报告" close={()=>showRail(false)}>{sidebar}</Drawer>}
    <div className={home?'rp-body':'rp-body rp-reading'}>
      {issue&&<div className="rp-alert" role="alert">{issue}<button onClick={clearIssue}>关闭提示</button></div>}
      {(offline||error)&&<div className="rp-alert" role="alert">{offline||error}
        {offline?<button onClick={reconnect}>重新连接</button>:<button onClick={()=>act('list')}>刷新报告</button>}</div>}
      {home?<Welcome current={current} settings={settings} cases={session?.cases??[]}
        openCase={session?openCase:undefined} busy={busy||!session} create={()=>act('create')}>{composer}</Welcome>:<>
        <div ref={log} className="rp-log"><div key={doc?.id} role="log">
          {blocks.map((block,i)=>{
            const key=block.seq
            if(block.kind==='evidence'){
              const set=block.set
              return set.origin==='binding'?null:<Compare key={set.id} set={set} narrow={narrow} checked={checked[set.id]}
                focus={focus?.fact_set_id===set.id?focus:undefined} inspect={inspect} retry={()=>recheck(n=>n+1)}
                compare={busy||locked||flow.card?undefined:flow.compare}/>
            }
            if(block.kind==='binding')return <Result key={doc?.id+':'+key}
              proof={sets.find(s=>s.origin==='binding'&&s.runs[0].job_id===block.binding.job_id)?.runs[0]}
              seal={!busy&&!locked&&!flow.card&&(!current?.health||current.health==='ok')?flow.seal:undefined} binding={block.binding} entries={rail.list.items} job={job} view={view} control={control}/>
            if(block.kind==='proposal')return <Proposal key={key} flow={flow} locked={locked} data={block.data}
              active={!!currentCard(flow.card,doc,block)} last={i===blocks.length-1&&!stream}/>
            return <div key={key} data-speech={block.kind}>{block.kind==='assistant'&&<small>AI 文本 · 未核验</small>}{block.segments?.map((part,j)=>{
              if('text' in part)return part.text
              const link=part.reference
              const set=sets.find(s=>s.seq===link.seq&&s.seq<key&&checked[s.id]&&!blocks.some(b=>b.kind==='user'&&b.seq>s.seq&&b.seq<key))
              return <FactLink key={j} link={link} set={set} locate={v=>locate({...v})} inspect={inspect}/>
            })??block.text}</div>
          })}
          {stream&&<><div data-speech="user">{stream.text}</div><div data-speech="assistant" data-stream><small>AI 文本 · 未核验</small>{stream.delta||'正在生成…'}</div></>}
        </div></div>
        {composer}
      </>}
    </div>
    {modal&&data&&<Settings data={data} update={update} close={()=>show(false)}/>}
  </div>
}
