import type {Job} from './data'

export type Control='pause'|'cancel'
export const activeJob=(job?:Job)=>job?.state==='submitted'||job?.state==='running'

// One receiver owns one attempt. A command can observe completion before a poll.
export function jobReceiver(generation:number,initial:Job,start:number,publish:(job:Job)=>void,parent?:Job){
  let current:Job|undefined
  let lastRequest=-1
  let finish!:(value:{job:Job;request:number;received:number;restored?:Job})=>void
  const done=new Promise<Parameters<typeof finish>[0]>(resolve=>{finish=resolve})
  function accept(id:number,next:Job,request:number,received:number){
    const r=next.runtime,prev=current?.runtime
    if(id!==generation||next.id!==initial.id||r&&r.job_id!==initial.id||current&&!activeJob(current))return false
    if(prev&&(!r||r.attempt_no!==prev.attempt_no))return false
    if(prev?.seq!==undefined&&(r?.seq===undefined||r.seq<prev.seq))return false
    const restored=next.recovery?.parent
    const failed=['failed','cancelled','interrupted'].includes(next.state)
    if(parent&&failed&&!restored)return false
    if(next.recovery&&(!parent||parent.state!=='paused'||!restored||restored.state!=='paused'||
      restored.id!==parent.id||restored.id===initial.id||restored.recovery||
      restored.runtime&&restored.runtime.job_id!==parent.id||restored.runtime?.attempt_no!==parent.runtime?.attempt_no||
      !next.resumeFailed||next.recovery.reason!==next.state||!failed))return false
    const same=r?.seq===prev?.seq
    if(current&&activeJob(next)&&same&&(request<lastRequest||current.state==='running'&&next.state==='submitted'||
      prev?.pause_requested&&!r?.pause_requested||prev?.cancel_requested&&!r?.cancel_requested))return false
    const changed=!current||current.progress!==next.progress||current.state!==next.state||
      prev?.stage!==r?.stage||prev?.outer_iteration!==r?.outer_iteration||
      prev?.pause_requested!==r?.pause_requested||prev?.cancel_requested!==r?.cancel_requested
    const age=r?.worker_updated_ms
    const updated=age!==undefined&&Number.isFinite(age)&&age>=0?received-age:changed?received:current?.changed
    lastRequest=request
    current={...next,started:start,contact:received,changed:updated,
      sending:activeJob(next)?current?.sending:undefined,controlError:activeJob(next)?current?.controlError:undefined}
    publish(restored??current)
    if(!activeJob(current))finish({job:current,request,received,restored})
    return true
  }
  function sending(action?:Control,error?:string){
    if(!current||!activeJob(current))return false
    if(action&&(current.sending||current.runtime?.cancel_requested||action==='pause'&&current.runtime?.pause_requested))return false
    current={...current,sending:action,controlError:error}
    publish(current)
    return true
  }
  return {accept,sending,done,active:()=>activeJob(current)}
}

export function progressText(job:Job,now:number){
  const r=job.runtime
  if(job.state==='paused')return '已暂停 · 可恢复'
  const stage=job.sending?'正在发送'+(job.sending==='pause'?'暂停':'停止')+'请求':
    r?.cancel_requested?'已请求停止 · 等待安全点':r?.pause_requested?'已请求暂停 · 等待安全点':
    r?.stage==='writing'?'正在写入结果':r?.stage==='solving'?
      '求解中'+(r.outer_iteration&&r.outer_max?' · 外循环 '+r.outer_iteration+'/'+r.outer_max:''):
      r?.stage==='preparing'?'正在预检':job.state==='submitted'?'正在启动':'正在计算'
  const seconds=(time=now)=>Math.max(0,Math.floor((now-time)/1000))
  const wait=seconds(job.changed),silent=seconds(job.contact)
  return stage+' · 已运行 '+seconds(job.started)+' s'+(wait>=2?
    ' · 已等待 '+wait+' s · '+(silent>=2?'上次通信 '+silent+' s 前':'连接正常'):'')
}
