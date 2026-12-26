import {useEffect,useRef,useState} from 'react'
import {Pause,Square} from 'lucide-react'

import type {Job} from './data'
import {progressText} from './jobState'

export function JobStatus({job}:{job:Job}){
  const [now,tick]=useState(()=>performance.now())
  useEffect(()=>{
    const timer=setInterval(()=>tick(performance.now()),500)
    return ()=>clearInterval(timer)
  },[])
  const label=progressText(job,Math.max(now,job.contact??0))
  const r=job.runtime
  return <output aria-live="off" className="job-status" title={label+(r?' · 线程上限 '+r.cpu_limit+(r.effective_threads?' · 实际 '+r.effective_threads:''):'')}>
    {label}
  </output>
}

export function StopCalculation({job,control}:{job:Job;control:(action:'pause'|'cancel')=>void}){
  const [confirm,ask]=useState(false)
  const trigger=useRef<HTMLButtonElement>(null)
  function keep(){
    ask(false)
    requestAnimationFrame(()=>trigger.current?.focus())
  }
  useEffect(()=>{
    if(!confirm)return
    function escape(e:KeyboardEvent){
      if(e.key!=='Escape')return
      e.preventDefault()
      e.stopPropagation()
      keep()
    }
    window.addEventListener('keydown',escape,true)
    return ()=>window.removeEventListener('keydown',escape,true)
  },[confirm])
  const disabled=!!job.sending||!!job.runtime?.cancel_requested
  return confirm?<div role="group" aria-label="确认停止计算" className="stop-confirm">
    停止不保留进度？
    <button autoFocus data-keep onClick={keep}>继续运行</button>
    <button className="stop-action" data-confirm-stop disabled={disabled} onClick={()=>{ask(false);control('cancel')}}>确认停止</button>
  </div>:<>
    <button data-pause disabled={disabled||job.runtime?.pause_requested} onClick={()=>control('pause')}><Pause/>暂停</button>
    <button className="stop-action" data-stop disabled={disabled} ref={trigger} onClick={()=>ask(true)}><Square/>停止计算</button>
  </>
}
