import {JobStatus,StopCalculation} from '../StopCalculation'
import type {Job} from '../data'
export function Progress({job,number,control}:{job:Job;number:number;control:(action:'pause'|'cancel')=>void}){
  return <section data-solving={job.id}>
    <div className="rp-heading"><h3>#{number} · <JobStatus job={job}/></h3>
      <StopCalculation job={job} key={job.id} control={control}/>
    </div>
    <div className="rp-progress">{job.progress==null?
      <div role="progressbar" aria-label="准备求解" className="preparing"/>:
      <progress aria-label="计算进度" max={100} value={job.progress}/>}{job.progress!=null?job.progress+'%':'等待进度…'}</div>
  </section>
}
