import {Pause,Square} from 'lucide-react'
import type {Job} from '../data'
export function Progress({job,number,control}:{job:Job;number:number;control:(action:'pause'|'cancel')=>void}){
  return <section data-solving={job.id}>
    <div className="rp-heading"><h3>#{number} · {job.state==='submitted'?'正在启动':'正在计算'}</h3>
      <button data-pause onClick={()=>control('pause')}><Pause/>暂停</button>
      <button className="danger" onClick={()=>control('cancel')}><Square/>停止计算</button>
    </div>
    <div className="rp-progress"><progress max={100} value={job.progress??undefined}/>{job.progress!=null?job.progress+'%':'准备求解…'}</div>
  </section>
}
