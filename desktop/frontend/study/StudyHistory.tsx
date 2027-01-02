import {useLayoutEffect, useRef, type ReactNode} from 'react'
import {X} from 'lucide-react'
import type {Study} from './state'
import {canResume, phases, tasks} from './projection'

export function Modal({label,children,close,variant='confirm',frozen=false}:{
  label:string;children:ReactNode;close:()=>void;variant?:string;frozen?:boolean
}){
  const ref=useRef<HTMLDialogElement>(null)
  useLayoutEffect(()=>{
    const previous=document.activeElement
    const dialog=ref.current!
    dialog.showModal()
    return ()=>{
      dialog.close()
      if(previous instanceof HTMLElement)previous.focus({preventScroll:true})
    }
  },[])
  return <dialog className={'st-modal st-'+variant} aria-label={label} ref={ref}
    onCancel={e=>{e.preventDefault();e.stopPropagation();if(!frozen)close()}}>
    <div className="st-modal-head"><h2>{label}</h2><button disabled={frozen} onClick={close} aria-label={'关闭'+label}><X/></button></div>
    {children}
  </dialog>
}

export function StudyHistory({study,close}:{study:Study;close:()=>void}){
  const {list,opening,listing,error}=study.state
  const v=study.reading.view
  return <Modal variant="drawer" label="研究记录" close={close}>
    <div className="st-scroll">
      <div className="st-line"><h3>按最近活动排序</h3>
        <button disabled={listing} onClick={()=>void study.history()}>刷新记录</button>
      </div>
      {study.busy&&<p>计算仍在运行。可打开历史构型只读预览，返回任务后继续查看进度。</p>}
      {error&&<p role="alert">{error}</p>}
      {!list.items.length&&<p>{listing?'正在读取…':'还没有研究记录。'}</p>}
      {list.items.map((item,i)=><div className="st-record" key={item.study_id}>
        <button disabled={item.integrity!=='valid'||opening} aria-pressed={v?.item.study_id===item.study_id}
          onClick={()=>void study.open(item).then(ok=>{if(ok&&study.busy)close()})}>
          <b>{i===0?'最近 · ':''}{typeof item.label_zh==='string'?item.label_zh:'损坏的研究记录'}</b>
          <span>{Object.hasOwn(tasks,item.family)?tasks[item.family]:'未知研究'} · 版本 {item.revision} · {Object.hasOwn(phases,item.state)?phases[item.state]:'状态异常'}</span>
          <small>{new Date(item.updated_utc).toLocaleString('zh-CN')} · {{invalid:'证据损坏，已隔离',unchecked:'待核验',valid:'已核验'}[item.integrity]}</small>
          <small>{item.physics_label}{item.read_only&&' · 只读'}</small>
          {typeof item.diagnostic_zh==='string'&&<small>{item.diagnostic_zh}</small>}
        </button>
        {v?.item.study_id===item.study_id&&<>
          <p>尝试记录</p>
          {v.attempts.map(a=><button key={a.attempt_id} disabled={opening} aria-pressed={a.attempt_id===v.attempt_id}
            title={a.attempt_id} onClick={()=>void study.open(item,a.attempt_id).then(ok=>{if(ok)close()})}>
            {tasks[a.kind]} · {a.attempt_id.slice(0,8)} · {phases[a.state]}
            {a.kind==='resume'&&' · 从检查点恢复'}
            {a.attempt_id===item.head?.attempt_id?' · 当前有效版本':''}
          </button>)}
          {canResume(v)&&<button className="primary" disabled={study.blocked||item.family==='adjoint'&&!study.state.caps?.adjoint?.enabled}
            onClick={()=>{close();void study.submit({kind:'resume',ref:v.ref!})}}>继续优化</button>}
        </>}
      </div>)}
      {list.next_cursor&&<button disabled={listing} onClick={()=>void study.history(false,true)}>读取更多</button>}
    </div>
  </Modal>
}
