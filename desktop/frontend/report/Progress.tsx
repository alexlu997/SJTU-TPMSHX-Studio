import {useState,useEffect} from 'react'
import {runningLabel} from '../computeClient'
import {StopCalculation} from '../StopCalculation'
import type {Job} from '../data'
export function Progress({job,number,control}:{job:Job;number:number;control:(action:'pause'|'cancel')=>void}){
  const [now,tick]=useState(()=>performance.now())
  useEffect(()=>{
    const handle=setInterval(()=>tick(performance.now()),1000)
    return ()=>clearInterval(handle)
  },[])
  return <section data-solving={job.id}>
    <div className="rp-heading"><h3>#{number} · {runningLabel(job)}</h3>
      <StopCalculation key={job.id} control={control}/>
    </div>
    <div className="rp-progress">已运行 {Math.max(0,Math.floor((now-(job.started??now))/1000))} 秒{job.progress==null?
      <div role="progressbar" aria-label="准备求解" className="preparing"/>:
      <progress aria-label="计算进度" max={100} value={job.progress}/>}{job.progress!=null?job.progress+'%':'等待进度…'}</div>
  </section>
}
