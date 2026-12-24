import {useEffect, useLayoutEffect, useRef, useState, type ReactNode} from 'react'
import {flushSync} from 'react-dom'
import {createRoot} from 'react-dom/client'
import {CircleAlert, PanelRight, X} from 'lucide-react'
import {benchmark, call, open} from './bridge'
import {fluidNames, pressure, type Case, type Template, type Field, type Job, type Probe, type Session} from './data'
import {Fields} from './Fields'
import {gridErrorMessage, Plan} from './Plan'
import {Header} from './workbench/Header'
import {HistoryRail} from './workbench/HistoryRail'
import {SetupInspector} from './workbench/SetupInspector'
import {RunInspector} from './workbench/RunInspector'
import {CaseEditor} from './workbench/CaseEditor'
import {useEditor} from './workbench/useEditor'
import {useDraft} from './workbench/useDraft'
import {loadRun, type Run, type Selection} from './workbench/history'
import './theme.css'

function Metrics({metrics,config}: Pick<Field,'metrics'>&{config:Case}) {
  const {Q} = metrics
  return <>
    <div><small>换热量 Q</small><strong title={String(Q.value)}>{Q.value?.toLocaleString('en-US', {minimumFractionDigits: 1, maximumFractionDigits: 1}) ?? '—'}</strong> {Q.unit}</div>
    {['A','B'].map(side => {
      const t = metrics['T_out_'+side].value, pa = metrics['dP_'+side].value
      return <div key={side}><small>流体 {side} · {fluidNames[side==='A'?config.fluid_A.type:config.fluid_B.type]}</small>
        <span>出口 <strong>{t?.toFixed(1) ?? '—'}</strong> K</span>
        <span title={pa == null ? undefined : `${pa} Pa`}>压降 <strong>{pressure(pa)}</strong></span>
      </div>
    })}
  </>
}

const smallScreen = matchMedia('(width < 1120px)')
function Drawer({side, close, children}: {side: string; close: () => void; children: ReactNode}) {
  const dialog = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const el = dialog.current!
    el.showModal()
    el.querySelector<HTMLElement>('.verdict, .setup, [data-back]')?.focus()
    return () => el.close()
  }, [])
  return <dialog ref={dialog} className={'drawer '+side} aria-label={side === 'left' ? '算例与运行历史' : '检查器'}
    onCancel={e => {e.preventDefault(); close()}} onClick={e => {if (e.target === e.currentTarget) close()}}>
    {children}
  </dialog>
}

import {useFieldGroups} from './fieldGroups'

function App() {
  const [session, setSession] = useState<Session>()
  const [offline, setOffline] = useState('')
  const [panel, setPanel] = useState('检查器')
  const [narrow, setNarrow] = useState(smallScreen.matches)
  const [drawer, setDrawer] = useState<'left' | 'right' | null>(null)
  useEffect(() => {
    function resize() {setDrawer(null); setNarrow(smallScreen.matches)}
    smallScreen.addEventListener('change', resize)
    return () => smallScreen.removeEventListener('change', resize)
  }, [])
  const close = () => setDrawer(null)
  const [project, setProject] = useState(false)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState('正在连接计算服务…')
  const [err, setErr] = useState('')
  const [job, setJob] = useState<Job>()
  const [runs, setRuns] = useState<Run[]>([])
  const [selection, setSelection] = useState<Selection>()
  const [probe, setProbe] = useState<Probe | null>(null)
  const groups = useFieldGroups(selection?.field)
  const epoch = useRef(0), connecting = useRef(false)
  const draft = useDraft(session, () => {setErr(''); setMsg('参数已更改')})
  const {source, form, c, snapshot} = draft
  const [pending,setPending]=useState<{label:string;config:Case}>()
  const [choosing,setChoosing]=useState(false)
  const editor=useEditor(draft,session)
  const editing=!!editor.trial&&!!session
  const shown=editing?editor.trial!.edit.config:c
  const displayDraft=editing?editor.display:draft.display
  const grid = editing?editor.current?.snapshot.grid:snapshot?.grid
  const ready = !editing && !!grid?.axes && !grid.errors.length
  const gridError = draft.gridError || grid?.errors.map(gridErrorMessage).join(' ') ||
    (grid && !grid.axes ? '网格无效，请检查参数。' : '')
  const alert = offline || err || (!editing && !selection && gridError)
  const paused = job?.state === 'paused'
  const occupied=busy || choosing || !!pending
  const locked = occupied || paused

  useLayoutEffect(()=>{
    if(editing){setPanel('检查器');setDrawer(narrow?'right':null)}
  },[editing,narrow])
  function guard(action:()=>void) {
    setProject(false)
    editor.back(action)
  }

  function setup() {
    close()
    setSelection(undefined)
    setProbe(null)
    setPanel('检查器')
    setProject(false)
    setMsg(paused ? '已暂停' : '就绪')
  }
  function switchPreset(t:Template) {
    draft.template(t)
    setErr('')
    setup()
  }
  function resetCurrent() {
    draft.replace(source!)
    setErr('')
    setMsg('就绪')
  }
  function adopt(file:{label:string;config:Case}) {
    draft.replace({kind:'file',label:file.label,baseline:file.config})
    setPending(undefined)
    setErr('')
    setup()
  }
  async function file(save:boolean) {
    if(locked||save&&!snapshot)return
    const current=epoch.current
    flushSync(()=>{setProject(false);setChoosing(true);setErr('')})
    try {
      if(save&&snapshot) {
        const {config,revision}=snapshot
        const result=await call<{label:string;revision:number}|null>('export_case',{config,revision})
        if(result&&current===epoch.current&&result.revision===revision){
          draft.markSaved(revision)
          setMsg('已另存 JSON')
        }
      } else {
        const candidate=await call<{label:string;config:Case}|null>('import_case')
        if(candidate&&current===epoch.current){
          if(draft.dirty)setPending(candidate)
          else adopt(candidate)
        }
      }
    } catch(e){if(current===epoch.current)setErr(String(e))}
    finally{if(current===epoch.current)setChoosing(false)}
  }
  async function connect() {
    if (connecting.current) return
    connecting.current = true
    setMsg('正在连接计算服务…')
    setErr('')
    try {
      const s = await open()
      setSession(s)
      setOffline('')
      draft.reconnect(s)
      setMsg(form.tpms ? '已重新连接，保留当前输入' : '就绪')
    } catch (e) {
      setMsg('未连接')
      setOffline(String(e))
    } finally {connecting.current = false}
  }
  useEffect(() => {
    const lost = (e: Event) => {
      epoch.current++
      draft.invalidate()
      setPending(undefined)
      setChoosing(false)
      setup()
      setRuns([])
      setJob(undefined)
      setSession(undefined)
      setBusy(false)
      setMsg('未连接')
      setOffline((e as CustomEvent<string>).detail + ' 本次会话历史已清空，输入已保留。')
    }
    const escape = (e: KeyboardEvent) => {if (e.key === 'Escape') setProject(false)}
    window.addEventListener('tm1-offline', lost)
    window.addEventListener('keydown', escape)
    void connect()
    if (benchmark) void import('./benchmark').then(m => m.run(async () => {
      const replay = await call<Pick<Run, 'job' | 'topology' | 'grid' | 'config'>>('bench_replay')
      const result = await loadRun({...replay, resolved:replay.config, number: 1, label: '基准回放'})
      setRuns([result.run])
      setSelection(result)
      return result.field
    }))
    return () => {
      window.removeEventListener('keydown', escape)
      window.removeEventListener('tm1-offline', lost)
    }
  }, [])

  async function display(run: Run, current: number) {
    setMsg(`正在读取结果 #${run.number}…`)
    const result = await loadRun(run)
    if (current !== epoch.current) return
    if (!run.summary) setRuns(list => list.map(r => r === run ? result.run : r))
    setSelection(result)
    setPanel('检查器')
    setMsg('计算完成')
  }
  async function execute(previous?: Run) {
    if (occupied || editing || (!previous && !ready)) return
    close()
    const current = epoch.current
    setBusy(true)
    setErr('')
    setup()
    try {
      if (previous) return await display(previous, current)
      setMsg(paused ? '正在恢复…' : '正在预检…')
      if (!paused) setJob(undefined)
      let s = paused ? await call<Job>('job', {action: 'resume'}) :
        await call<Job>('simulate', {config:snapshot!.config,revision:snapshot!.revision,
          source:source!.kind==='template'?{kind:'template',id:source!.id,label:source!.label}:{kind:'file',label:source!.label}})
      while (['submitted','running'].includes(s.state)) {
        setJob(s)
        setMsg(s.state === 'submitted' ? '正在启动…' : '计算中')
        await new Promise(resolve => setTimeout(resolve, 180))
        if (current !== epoch.current) return
        s = await call<Job>('job', {action: 'status'})
      }
      setJob(s)
      if (s.state === 'completed') {
        const changedDimension=(source!.baseline.solver.Nz>1)!==(snapshot!.config.solver.Nz>1)
        const label=changedDimension?source!.label+' → '+(snapshot!.config.solver.Nz>1?'3D':'2D'):source!.label
        const run = {number: runs.length + 1, label, job:s, topology:snapshot!.config.geometry.tpms, grid:grid!,
          config:snapshot!.config, resolved:snapshot!.resolved, templateId:source?.kind==='template'?source.id:undefined}
        // Keep the completed job selectable even if its first read fails.
        setRuns(list => [run, ...list])
        await display(run, current)
      } else if (s.state === 'paused') {
        setMsg('已暂停')
        if (s.resumeFailed) setErr('恢复未完成，已保留原检查点。请核查后重试。')
      } else if (s.state === 'cancelled') setMsg('已取消')
      else throw Error(s.error||'计算未完成，请检查输入与求解记录。')
    } catch (e) {
      if (current === epoch.current) {
        setErr(String(e))
        setMsg(paused ? '已暂停，请核查' : '请核查')
      }
    } finally {
      if (current === epoch.current) setBusy(false)
    }
  }
  const report = (e: unknown) => setErr(String(e))
  const history = <HistoryRail version={session?.hello.package_version} runs={runs} selected={selection?.run}
    editing={editing} busy={occupied||editing} setup={setup} select={execute} close={narrow ? close : undefined}/>
  const inspector = <aside>{editing?<CaseEditor ui={editor}/>:<>
    <div className="tools"><PanelRight/><strong>检查器</strong><div className="grow"/>
      <button aria-label="收起面板" onClick={narrow ? close : () => setPanel('')}><X/></button>
    </div>
    <div className="scroll">{selection ? <RunInspector selection={selection} groups={groups!} probe={probe} onClear={() => setProbe(null)}/> : session && c &&
      <SetupInspector edit={snapshot?editor.open:undefined} c={c} manual={draft.manual} file={source?.kind==='file'} recommend={draft.recommend} form={form} locked={locked}
        paused={paused} warnings={snapshot?.report.warnings??[]} reset={resetCurrent} change={draft.change}/>}
    </div>
  </>}</aside>
  return <div className="app" onClick={() => setProject(false)}>
    <Header session={session} source={source} config={shown} dirty={draft.dirty||editor.dirty} file={save=>guard(()=>file(save))} project={project} setProject={setProject} reset={t=>guard(()=>switchPreset(t))}
      selection={selection} job={job} busy={occupied||editor.saving} ready={ready} message={editing?'预览未应用':msg}
      history={narrow ? {count:runs.length, open:() => setDrawer('left')} : undefined}
      panel={narrow ? (drawer === 'right' ? '检查器' : '') : panel} setPanel={narrow ? () => setDrawer('right') : name=>guard(()=>setPanel(name))}
      run={() => execute()} control={action => call('job', {action}).catch(report)}
      files={jobId => call('show_files', {jobId}).catch(report)}/>
    <main>
      {!narrow && history}
      <article>
        {pending && <div className="replace-case" role="alert">
          <span title={pending.label}>当前改动尚未保存。用「{pending.label}」替换？</span>
          <button onClick={()=>setPending(undefined)}>取消</button>
          <button className="primary" onClick={()=>adopt(pending)}>替换草稿</button>
        </div>}
        {!pending && alert && <div className="error" role="alert"><CircleAlert/><span>{alert}</span>
          {!session ? <button onClick={connect}>{form.tpms ? '重新连接' : '重试'}</button> :
            err && <button aria-label="关闭提示" onClick={() => setErr('')}><X/></button>}
        </div>}
        {selection ? <Fields key={selection.run.job.id} f={selection.field} groups={groups!} probe={probe} onPick={setProbe}/> :
          c ? <Plan p={displayDraft?.grid} input={displayDraft?.config} locked={busy||paused} invalid={editing?!!editor.problem:!!gridError}/> : <div className="grow"/>}
        <footer className={selection ? 'metrics' : ''}>{selection ? <Metrics metrics={selection.field.metrics} config={selection.run.config}/> : shown && <>
          <div><small>求解网格</small><strong>{grid?.actual_shape?.join(' × ') ?? '—'}</strong></div>
          <div><small>入口 A · {fluidNames[shown.fluid_A.type]}</small><strong>{editing?+shown.fluid_A.T_in_K.toFixed(2):form.ta ? +Number(form.ta).toFixed(2) : '—'}</strong> K</div>
          <div><small>入口 B · {fluidNames[shown.fluid_B.type]}</small><strong>{editing?+shown.fluid_B.T_in_K.toFixed(2):form.tb ? +Number(form.tb).toFixed(2) : '—'}</strong> K</div>
        </>}</footer>
      </article>
      {!narrow && panel && inspector}
      {narrow && drawer && <Drawer key={drawer} side={drawer} close={()=>guard(close)}>{drawer === 'left' ? history : inspector}</Drawer>}
    </main>
  </div>
}
createRoot(document.getElementById('root')!).render(<App/>)
if ('__TM1_SELF_CHECK__' in window) void import('./verify').then(m => m.verify())
