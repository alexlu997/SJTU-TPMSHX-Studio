import {useEffect,useRef,useState} from 'react'
import {Settings2,Box, Check, ChevronDown, FileInput, Save, FolderOpen, PanelRight, Play} from 'lucide-react'
import {activeJob} from '../jobState'
import {JobStatus,StopCalculation} from '../StopCalculation'
import {fieldGate} from '../diagnostics'
import {TopBar} from '../TopBar'
import {counts, fluids, type Job, type Session, type Case, type Source, type Template} from '../data'
import type {Selection} from './history'

type Props = {
  change:(next:import('../data').AppMode)=>void
  settings:()=>void
  timing?:string
  undoSwitch?:()=>void
  session?: Session
  source?: Source
  config?: Case
  dirty: boolean
  file: (save:boolean) => void
  project: boolean
  setProject: (value: boolean) => void
  reset: (t: Template) => void
  record?: {number:number;label:string}
  selection?: Selection
  job?: Job
  busy: boolean
  ready: boolean
  message: string
  history?: {count: number; open: () => void}
  panel: string
  setPanel: (name: string) => void
  run: () => void
  detach: () => void
  control: (action: 'pause' | 'cancel') => void
  files: (jobId: string) => void
}

export function Header({settings,timing,change,undoSwitch,session, source, config, dirty, file, project, setProject, reset, record, selection, job, busy, ready,
  message, history, panel, setPanel, run, detach, control, files}: Props) {
  const paused = job?.state === 'paused'
  const running = busy && job && activeJob(job)
  const f = selection?.field
  const dimension=config?.solver.Nz===1?'2D':'3D'
  const changed=config&&source?.kind==='template'&&(source.baseline.solver.Nz>1)!==(config.solver.Nz>1)
  const progress = running && job.state === 'running' ? job.progress : null
  const gate = selection && fieldGate(selection.field, selection.run.job.warnings)
  const issue = gate?.applicability === false ? '适用范围未通过' :
    gate?.status === 'rejected' ? '设计资格未通过' : gate?.status !== 'eligible' ? '设计资格未核实' :
    gate?.lines.length ? '计算有警告' : null
  const studyEdited=source?.kind==='study'&&JSON.stringify(source.baseline)!==JSON.stringify(config)
  const [more,expand]=useState(false)
  const moreButton=useRef<HTMLButtonElement>(null)
  useEffect(()=>{
    if(!more)return
    const close=(e:Event)=>{
      if(e instanceof KeyboardEvent){
        if(e.key!=='Escape')return
        moreButton.current?.focus()
      }else if(e.target instanceof Element&&e.target.closest('.bar-more'))return
      expand(false)
    }
    window.addEventListener('keydown',close)
    window.addEventListener('pointerdown',close)
    return ()=>{window.removeEventListener('keydown',close);window.removeEventListener('pointerdown',close)}
  },[more])
  const undo=!selection&&!record&&undoSwitch&&<button data-undo-switch disabled={busy||paused} onClick={undoSwitch}>撤销切换</button>
  const extras=<>
    {selection&&<button className="result-folder" disabled={busy} onClick={() => files(selection.run.job.id)}><FolderOpen/>结果目录</button>}
    <button aria-label="设置" title="设置 · Ctrl+," aria-keyshortcuts="Control+," data-open-settings onClick={settings}><Settings2/>{history&&'设置'}</button>
  </>
  return <TopBar mode="workbench" change={change} rail={history}>
    <i/>
    {selection ? <strong className="case-name" title={selection.run.label}>{'#'+selection.run.number} {selection.run.label}<span> · {selection.run.topology} · {fluids(selection.run.config)}</span></strong> :
      record ? <strong className="case-name" title={record.label}>#{record.number} {record.label}</strong> :
      <div className="project" onClick={e => e.stopPropagation()}>
        <button disabled={!session || busy || paused} onClick={() => setProject(!project)} aria-expanded={project}>
          <FolderOpen/><strong title={source?.label}>{studyEdited?'基于研究修改':changed?'自定义 '+dimension:source?.label}</strong>{dirty && <b aria-label="未保存">*</b>}
          {config && <span>{source?.kind!=='template' && dimension+' · '}{fluids(config)}</span>}<ChevronDown/>
        </button>
        {project && session && <div className="menu"><small>本地预设 · 切换将重置输入</small>
          {session.cases.map(t => <button key={t.id} data-template-id={t.id} onClick={() => reset(t)}>
            <Box/><span>{t.label}</span><span>{counts(t.config.solver).join(' × ')}</span>{source?.kind==='template'&&t.id===source.id&&<Check/>}
          </button>)}
          <button data-action="import" onClick={()=>file(false)}><FileInput/><span>导入 JSON…</span></button>
          <button data-action="export" title="另存 JSON · Ctrl+S" aria-keyshortcuts="Control+S" disabled={!ready} onClick={()=>file(true)}><Save/><span>另存 JSON…</span></button>
        </div>}
      </div>}
    {!history&&undo}
    <div className="grow"/>
    {timing&&<small className="run-timing" data-run-time>{timing}</small>}
    <div role="status" className="status">
      {selection && f ? <button aria-label="查看结果核查" aria-haspopup={history ? 'dialog' : undefined} onClick={() => {
        setPanel('检查器')
        requestAnimationFrame(() => document.querySelector<HTMLElement>('.verdict')?.focus())
      }}>
        {paused && <span className="caution">当前任务已暂停</span>}
        <span className={f.converged ? 'ok' : 'caution'}>{f.converged ? '已收敛' : '未收敛'}</span>
        <span title={gate?.notice} className={issue ? 'caution' : 'ok'}>{issue ?? '通过计算门槛'}</span>
      </button> : <span className={busy ? 'active' : ready && session && !paused && message === '就绪' ? 'ok' : 'caution'}>
        {running?<JobStatus job={job}/>:paused?'已暂停 · 可恢复':message}
        {running&&<progress aria-label="计算进度" max={100} value={progress??undefined}/>}
        {progress!=null&&<b>{progress}%</b>}
      </span>}
    </div>
    {selection ? null :
      running ? <StopCalculation job={job} key={job.id} control={control}/> : record ? null : <>
        {paused&&<button disabled={busy} onClick={detach} title="保留暂停点，解除草稿锁定">返回草稿</button>}
        <button className="primary" disabled={(!paused&&!ready)||busy} title={paused?undefined:'开始计算 · Ctrl+Enter'} aria-keyshortcuts={paused?undefined:'Control+Enter'} onClick={run}><Play/>{paused ? '恢复计算' : '开始计算'}</button></>}
    {history?<div className="bar-more">
      <button ref={moreButton} aria-expanded={more} onClick={()=>expand(!more)}>更多<ChevronDown/></button>
      {more&&<div className="menu" onClick={()=>expand(false)}>{undo}{extras}</div>}
    </div>:extras}
    <i/><button aria-haspopup={history ? 'dialog' : undefined} aria-pressed={!!panel} onClick={() => setPanel(panel ? '' : '检查器')}><PanelRight/>检查器</button>
  </TopBar>
}
