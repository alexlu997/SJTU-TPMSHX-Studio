import {useEffect,useLayoutEffect,useRef,useState} from 'react'
import {createPortal,flushSync} from 'react-dom'
import {ArrowLeft} from 'lucide-react'
import {Fields} from '../Fields'
import {TopBar} from '../TopBar'
import {useFieldGroups} from '../fieldGroups'
import {connection,prepareFigure} from '../bridge'
import {type Capture,png} from '../capture'
import {snapshot,sameView,type ViewSpec,type View,type FigureRecord} from '../viewSpec'
import {openEvidence,type Selection} from '../workbench/history'
import {RunInspector} from '../workbench/RunInspector'
import {workbenchKeys} from '../hotkeys'
import {type Probe} from '../data'
import type {FactSet} from './protocol'
import {Lease} from './figureCache'

const lease=new Lease()
export type Request={key:number;set:FactSet;column:number;view:View;inspect?:FigureRecord}
type Props={job:Request;hash:string;seq:number;publish:(ticket:string)=>Promise<void>;done:(error?:string)=>void
  onEnter:()=>void;visible:boolean;change:(next:import('../data').AppMode)=>void}

export function ViewportHost(props:Props){
  const {job,hash,done,visible}=props
  const [selection,select]=useState<Selection>()
  const [spec,setSpec]=useState<ViewSpec>()
  const [updating,setUpdating]=useState(false)
  const [probe,pick]=useState<Probe|null>(null)
  const groups=useFieldGroups(selection?.field)
  const capture=useRef<Capture['current']>(null)
  const handle=useRef<ReturnType<Lease['acquire']>|null>(null)
  const initial=useRef(props)
  const generation=useRef(connection()).current
  const current=()=>!!handle.current?.live()&&connection()===generation
  const {set,column,view,inspect}=job
  const run=set.runs[column]
  const leave=useRef<HTMLButtonElement>(null)
  useLayoutEffect(()=>{
    const ticket=lease.acquire('figure-'+job.key)
    handle.current=ticket
    void openEvidence(hash,set,column,()=>ticket.live()&&current()).then(result=>{
      if(ticket.live()&&current())select(result)
    }).catch(e=>{if(ticket.live())done(String(e))})
    return ()=>{ticket.release();handle.current=null}
  },[])
  useLayoutEffect(()=>{
    if(!groups||!selection||spec)return
    if(groups.warning){done(groups.warning);return}
    if(groups.quantity!==view.quantity){
      if(groups.wanted!==view.quantity)groups.choose(view.quantity)
      return
    }
    let live=true
    groups.set({phase:view.phase,sel:view.phase,independent:true})
    void snapshot(selection.field,groups.scalar,view).then(v=>{
      if(!live||!current())return
      if(inspect&&!sameView(v,inspect.view)){done('场数据、切片或量程已变更，请重新生成');return}
      setSpec(v)
    }).catch(e=>{if(live)done(String(e))})
    return ()=>{live=false}
  },[groups,groups?.quantity,groups?.warning,spec])
  useEffect(()=>{
    if(!spec||visible)return
    let frame=0,live=true
    const valid=()=>live&&current()
    async function render(){
      if(!valid())return
      if(!capture.current){frame=requestAnimationFrame(render);return}
      if(inspect){props.onEnter();return}
      try{
        const canvas=capture.current()
        const blob=await png(canvas,run.number,initial.current.seq+1)
        if(!valid())return
        const ticket=await prepareFigure({id:set.thread_id,hash,seq:set.seq,column,view:spec},blob,valid)
        if(!valid())return
        await props.publish(ticket)
        if(valid())done()
      }catch(e){if(valid())done(String(e))}
    }
    frame=requestAnimationFrame(render)
    return ()=>{live=false;cancelAnimationFrame(frame)}
  },[spec,visible])
  useEffect(()=>{
    if(visible){
      leave.current?.focus()
      const keys=workbenchKeys(false,()=>{},()=>{})
      const handleKey=(e:KeyboardEvent)=>{
        if(e.key==='Escape'&&!document.querySelector('.palette [role=dialog]'))done()
        else keys(e)
      }
      window.addEventListener('keydown',handleKey)
      return ()=>window.removeEventListener('keydown',handleKey)
    }
    const timeout=setTimeout(()=>done('场图读取超时，请重试'),60000)
    return ()=>clearTimeout(timeout)
  },[visible])
  if(!spec||!selection||!groups)return null
  const owner=inspect?'inspection':'report'
  return createPortal(<div className={'app figure-host'+(visible?' inspecting':' staging')} inert={!visible} data-lease={owner}
    data-run-number={run.number} data-axes={spec.axes} data-z={spec.z_m}>
    {visible&&<TopBar mode="inspection" change={next=>{
      flushSync(()=>done())
      if(next!=='report')props.change(next)
    }}>
      <h2>#{run.number} · 场图巡检</h2><span className="grow"/>
      <button ref={leave} onClick={()=>done()}><ArrowLeft size={16}/>返回报告</button>
    </TopBar>}
    <main><article>
      <Fields onUpdating={setUpdating} f={selection.field} initial={spec} groups={groups} capture={capture} probe={probe} onPick={pick}
        onIssue={message=>{if(current()&&!visible)done(message)}}/>
    </article>
    {visible&&<aside><div className="scroll"><RunInspector updating={updating} groups={groups} selection={selection} probe={probe} onClear={()=>pick(null)}/></div></aside>}
    </main>
  </div>,document.body)
}
