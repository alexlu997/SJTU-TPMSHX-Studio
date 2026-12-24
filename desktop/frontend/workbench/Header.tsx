import {FileText,Box, Check, ChevronDown, FileInput, Save, FolderOpen, History, PanelRight, Pause, Play, Square} from 'lucide-react'
import sjtuLogo from '../assets/sjtu-emblem.svg'
import {counts, fluids, type Job, type Session, type Case, type Source, type Template} from '../data'
import type {Selection} from './history'

type Props = {
  reports:()=>void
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

export function Header({reports,session, source, config, dirty, file, project, setProject, reset, record, selection, job, busy, ready,
  message, history, panel, setPanel, run, detach, control, files}: Props) {
  const paused = job?.state === 'paused'
  const running = busy && job && ['submitted','running'].includes(job.state)
  const f = selection?.field
  const dimension=config?.solver.Nz===1?'2D':'3D'
  const changed=config&&source?.kind==='template'&&(source.baseline.solver.Nz>1)!==(config.solver.Nz>1)
  const progress = running && job.state === 'running' ? job.progress : null
  const issue = f?.requirements.applicability === false ? '适用范围未通过' :
    f?.status === 'rejected' ? '设计资格未通过' : f?.status !== 'eligible' ? '设计资格未核实' :
    selection?.run.job.warnings.length ? '计算有警告' : null
  return <header>
    {history && <button className="history-trigger" aria-label={`算例和运行历史，${history.count} 条`} aria-haspopup="dialog" onClick={history.open}>
      <History/><small>{history.count}</small></button>}
    <img className="brand" src={sjtuLogo} alt="SJTU"/><h1>{selection ? `计算结果 #${selection.run.number}` : record?'运行记录 #'+record.number:'算例设置'}</h1><i/>
    {selection ? <strong className="case-name" title={selection.run.label}>{selection.run.label} · {selection.run.topology} · {fluids(selection.run.config)}</strong> :
      record ? <strong className="case-name" title={record.label}>{record.label}</strong> :
      <div className="project" onClick={e => e.stopPropagation()}>
        <button disabled={!session || busy || paused} onClick={() => setProject(!project)} aria-expanded={project}>
          <FolderOpen/><strong title={source?.label}>{changed?'自定义 '+dimension:source?.label}</strong>{dirty && <b aria-label="未保存">*</b>}
          {config && <span>{source?.kind!=='template' && dimension+' · '}{fluids(config)}</span>}<ChevronDown/>
        </button>
        {project && session && <div className="menu"><small>本地预设 · 切换将重置输入</small>
          {session.cases.map(t => <button key={t.id} data-template-id={t.id} onClick={() => reset(t)}>
            <Box/><span>{t.label}</span><span>{counts(t.config.solver).join(' × ')}</span>{source?.kind==='template'&&t.id===source.id&&<Check/>}
          </button>)}
          <button data-action="import" onClick={()=>file(false)}><FileInput/><span>导入 JSON…</span></button>
          <button data-action="export" disabled={!ready} onClick={()=>file(true)}><Save/><span>另存 JSON…</span></button>
        </div>}
      </div>}
    <div className="grow"/>
    <button className="to-report" data-mode="report" onClick={reports} title="切换到报告模式"><FileText/>报告模式</button>
    <div role="status" className="status">
      {selection && f ? <button aria-label="查看结果核查" aria-haspopup={history ? 'dialog' : undefined} onClick={() => {
        setPanel('检查器')
        requestAnimationFrame(() => document.querySelector<HTMLElement>('.verdict')?.focus())
      }}>
        {paused && <span className="caution">当前任务已暂停</span>}
        <span className={f.converged ? 'ok' : 'caution'}>{f.converged ? '已收敛' : '未收敛'}</span>
        <span className={issue ? 'caution' : 'ok'}>{issue ?? '通过计算门槛'}</span>
      </button> : <span className={busy ? 'active' : ready && session && !paused && message === '就绪' ? 'ok' : 'caution'}>
        {message}
        {progress != null && <><progress aria-label="计算进度" max={100} value={progress}/><b>{progress}%</b></>}
      </span>}
    </div>
    {selection ? <button className="primary" disabled={busy} onClick={() => files(selection.run.job.id)}><FolderOpen/>结果目录</button> :
      running ? <>
        <button onClick={() => control('pause')}><Pause/>暂停</button>
        <button className="primary" onClick={() => control('cancel')}><Square/>取消</button>
      </> : record ? null : <>
        {paused&&<button disabled={busy} onClick={detach} title="保留暂停点，解除草稿锁定">返回草稿</button>}
        <button className="primary" disabled={!ready || busy} onClick={run}><Play/>{paused ? '恢复计算' : '开始计算'}</button></>}
    <i/><button aria-haspopup={history ? 'dialog' : undefined} aria-pressed={!!panel} onClick={() => setPanel(panel ? '' : '检查器')}><PanelRight/>检查器</button>
  </header>
}
