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
import {historySource, sameEntry, submissionSource, type Entry} from './workbench/historyState'
import {useHistory} from './workbench/useHistory'
import {archive,loadRun,parameters,reference,type Run,type Selection} from './workbench/history'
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
    el.querySelector<HTMLElement>('.verdict, .history-detail, .setup, [data-back]')?.focus()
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
  const rail=useHistory(session?.generation)
  const [detail,setDetail]=useState<{row:Entry;error?:string}>()
  const read=useRef(0)
  const [selection, setSelection] = useState<Selection>()
  const [probe, setProbe] = useState<Probe | null>(null)
  const groups = useFieldGroups(selection?.field)
  const epoch = useRef(0), connecting = useRef(false)
  const draft = useDraft(session, () => {setErr(''); setMsg('参数已更改')})
  const {source, form, c, snapshot} = draft
  const [pending,setPending]=useState<{label:string;config:Case;row?:Entry;changed?:string}>()
  const [choosing,setChoosing]=useState(false)
  const editor=useEditor(draft,session)
  const editing=!!editor.trial&&!!session
  const shown=editing?editor.trial!.edit.config:c
  const displayDraft=editing?editor.display:draft.display
  const grid = editing?editor.current?.snapshot.grid:snapshot?.grid
  const ready = !editing && !!grid?.axes && !grid.errors.length
  const gridError = draft.gridError || grid?.errors.map(gridErrorMessage).join(' ') ||
    (grid && !grid.axes ? '网格无效，请检查参数。' : '')
  const alert = offline || err || (!editing && !selection && !detail && gridError)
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

  function setup(keepRail=false) {
    read.current++
    if(!keepRail||drawer!=='left')close()
    setDetail(undefined)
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
      setJob(undefined)
      setSession(undefined)
      setBusy(false)
      setMsg('未连接')
      setOffline((e as CustomEvent<string>).detail + ' 已保留输入，重连后可重新打开历史。')
    }
    const escape = (e: KeyboardEvent) => {if (e.key === 'Escape') setProject(false)}
    window.addEventListener('tm1-offline', lost)
    window.addEventListener('keydown', escape)
    void connect()
    if (benchmark) void import('./benchmark').then(m => m.run(async () => {
      const replay = await call<Pick<Run, 'job' | 'topology' | 'grid' | 'config'>>('bench_replay')
      const result = await loadRun({...replay, resolved:replay.config, number: 1, label: '基准回放'})
      setSelection(result)
      return result.field
    }))
    return () => {
      window.removeEventListener('keydown', escape)
      window.removeEventListener('tm1-offline', lost)
    }
  }, [])

  async function display(row:Entry, live?:Run) {
    const ticket=++read.current
    setMsg(`正在读取结果 #${row.number}…`)
    setErr('')
    setProbe(null)
    setDetail(undefined)
    setSelection(undefined)
    try {
      const run=live??await archive(row)
      if(ticket!==read.current)return
      const result=await loadRun(run)
      if(ticket!==read.current)return
      setSelection(result)
      setPanel('检查器')
      setMsg('计算完成')
    } catch(e) {
      if(ticket!==read.current)return
      setDetail({row,error:String(e)})
      setMsg('结果无法打开')
      setPanel('检查器')
      if(narrow)setDrawer('right')
    }
  }
  async function select(row:Entry) {
    if(occupied||editing)return
    setup()
    setErr('')
    if(row.state!=='completed'){
      if(row.job_id!==job?.id||!paused){
        setDetail({row})
        setMsg(row.state==='paused'?'已暂停':'暂无结果')
        if(narrow)setDrawer('right')
      }
      return
    }
    const current=epoch.current
    setBusy(true)
    try {await display(row)} finally {if(current===epoch.current)setBusy(false)}
  }
  async function execute() {
    if (occupied || editing || !ready || !snapshot || !source || !grid) return
    const current = epoch.current
    setBusy(true)
    setErr('')
    setup()
    try {
      setMsg(paused ? '正在恢复…' : '正在预检…')
      if (!paused) setJob(undefined)
      let s = paused ? await call<Job>('job', {action: 'resume'}) :
        await call<Job>('simulate', {config:snapshot.config,revision:snapshot.revision,
          source:submissionSource(source,snapshot.config)})
      while (['submitted','running'].includes(s.state)) {
        setJob(s)
        setMsg(s.state === 'submitted' ? '正在启动…' : '计算中')
        await new Promise(resolve => setTimeout(resolve, 180))
        if (current !== epoch.current) return
        s = await call<Job>('job', {action: 'status'})
      }
      if(current!==epoch.current)return
      setJob(s)
      const list=await rail.refresh()
      if(current!==epoch.current)return
      if (s.state === 'completed') {
        const entry=list?.items.find(row=>row.job_id===s.id)
        if(!entry)throw Error('已计算完成，请刷新运行历史核对记录')
        await display(entry,{entry,number:entry.number,label:entry.label,job:s,topology:entry.topology,grid,
          config:snapshot.config,resolved:snapshot.resolved})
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

  const selected=selection?.run.job.id??detail?.row.job_id
  async function toggle(row:Entry){
    if(occupied||editing||rail.loading)return
    const current=epoch.current
    setChoosing(true)
    setErr('')
    try {
      const {item}=await call<{item:Entry}>('history_set_hidden',{...reference(row),hidden:!row.hidden})
      if(current!==epoch.current)return
      if(selected===item.job_id)setup(true)
      rail.setUndo(rail.undo===row?undefined:item)
      await rail.refresh(rail.list.visibility)
      if(current===epoch.current)requestAnimationFrame(()=>document.querySelector<HTMLElement>('.history-filter')?.focus())
    } catch(e) {if(current===epoch.current)setErr(String(e))}
    finally {if(current===epoch.current)setChoosing(false)}
  }
  async function rebuild(){
    if(locked||editing)return
    const current=epoch.current
    setBusy(true)
    try{
      const report=await call<{entries:number;skipped:number}>('history_rebuild')
      if(current!==epoch.current)return
      setup()
      rail.setUndo(undefined)
      setMsg(`已重建 ${report.entries} 条记录，跳过 ${report.skipped} 条`)
      await rail.refresh()
    }catch(e){if(current===epoch.current)setErr(String(e))}
    finally{if(current===epoch.current)setBusy(false)}
  }
  function restoreLoadFocus(){
    if(narrow)setDrawer('right')
    requestAnimationFrame(()=>document.querySelector<HTMLElement>('[data-load-case]')?.focus())
  }
  async function loadParameters(row:Entry,confirm=false){
    if(choosing||busy||paused||editing)return
    const current=epoch.current, revision=draft.currentRevision()
    setChoosing(true)
    setErr('')
    try{
      const candidate=await parameters(row)
      if(current!==epoch.current||revision!==draft.currentRevision())return
      const changed=[candidate.gridChanged&&'实际网格',candidate.flowChanged&&'流量换算'].filter(Boolean).join('、')
      if(!confirm&&(draft.dirty||changed)){
        close()
        setPending({label:row.label,config:candidate.config,row,changed})
        requestAnimationFrame(()=>document.querySelector<HTMLElement>('.replace-case button')?.focus())
        return
      }
      if(confirm&&(!pending?.row||!sameEntry(row,pending.row)||pending.changed!==changed||
          JSON.stringify(candidate.config)!==JSON.stringify(pending.config)))throw Error('历史参数已改变，请重新选择')
      setPending(undefined)
      draft.replace(historySource(row,candidate.config))
      setup()
      if(narrow)setDrawer('right')
    }catch(e){
      if(current===epoch.current){
        setPending(undefined)
        setErr(String(e))
        restoreLoadFocus()
      }
    }finally{if(current===epoch.current)setChoosing(false)}
  }
  function cancelReplace(){
    if(choosing)return
    setPending(undefined)
    if(pending?.row)restoreLoadFocus()
  }
  const report=(e:unknown)=>setErr(String(e))
  const history=<HistoryRail version={session?.hello.package_version} state={rail} selected={selected}
    editing={editing} busy={occupied} paused={paused?job.id:undefined} setup={()=>{setup();setErr('')}}
    select={select} toggle={toggle} rebuild={rebuild} close={narrow?close:undefined}/>
  const target=selection?.run.entry??detail?.row
  const load=target&&!locked?()=>guard(()=>loadParameters(target)):undefined
  const inspector = <aside>{editing?<CaseEditor ui={editor}/>:<>
    <div className="tools"><PanelRight/><strong>检查器</strong><div className="grow"/>
      <button aria-label="收起面板" onClick={narrow ? close : () => guard(()=>setPanel(''))}><X/></button>
    </div>
    <div className="scroll">{selection ? <RunInspector selection={selection} groups={groups!} probe={probe} onClear={() => setProbe(null)} load={load}/> :
      detail?<section className="history-detail" tabIndex={-1}>
        <h3>历史 #{detail.row.number} · {detail.row.label}</h3>
        <p role={detail.error?'alert':undefined}>{detail.error|| (detail.row.state==='paused'?
          '暂停记录仅可查看，跨重启继续计算尚未开放':'这次运行没有可查看的结果。')}</p>
        {detail.error&&<button disabled={occupied} onClick={()=>select(detail.row)}>重试</button>}
        <button data-load-case disabled={!load} onClick={load}>载入参数到算例</button>
        <button disabled={occupied} title="不删除结果文件" onClick={()=>toggle(detail.row)}>{detail.row.hidden?'取消隐藏':'隐藏'}</button>
        <button disabled={occupied} onClick={()=>setup()}>返回算例</button>
      </section>: session && c &&
      <SetupInspector edit={snapshot?editor.open:undefined} c={c} manual={draft.manual} historyNumber={source?.kind==='history'?source.number:undefined} file={source?.kind==='file'} recommend={draft.recommend} form={form} locked={locked}
        paused={paused} warnings={snapshot?.report.warnings??[]} reset={resetCurrent} change={draft.change}/>}
    </div>
  </>}</aside>
  return <div className="app" onClick={() => setProject(false)}>
    <Header session={session} source={source} config={shown} dirty={draft.dirty||editor.dirty} file={save=>guard(()=>file(save))} project={project} setProject={setProject} reset={t=>guard(()=>switchPreset(t))}
      record={detail?.row} selection={selection} job={job} busy={occupied||editor.saving} ready={ready&&!detail&&!rail.error.includes('history.corrupt')} message={editing?'预览未应用':msg}
      history={narrow ? {count:rail.list.total, open:() => setDrawer('left')} : undefined}
      panel={narrow ? (drawer === 'right' ? '检查器' : '') : panel} setPanel={narrow ? () => setDrawer('right') : name=>guard(()=>setPanel(name))}
      run={() => execute()} control={action => call('job', {action}).catch(report)}
      files={jobId => call('show_files', {jobId}).catch(report)}/>
    <main>
      {!narrow && history}
      <article>
        {pending && <div className="replace-case" role="alert">
          <span title={pending.label}>{pending.changed&&pending.changed+'与原记录不同。'}{draft.dirty&&'当前改动尚未保存。'}{pending.row?'用历史 #'+pending.row.number+' 的参数替换？':'用「'+pending.label+'」替换？'}</span>
          <button disabled={choosing} onClick={cancelReplace}>取消</button>
          <button className="primary" disabled={choosing} onClick={()=>pending.row?loadParameters(pending.row,true):adopt(pending)}>替换草稿</button>
        </div>}
        {!pending && alert && <div className="error" role="alert"><CircleAlert/><span>{alert}</span>
          {!session ? <button onClick={connect}>{form.tpms ? '重新连接' : '重试'}</button> :
            err && <button aria-label="关闭提示" onClick={() => setErr('')}><X/></button>}
        </div>}
        {selection ? <div className="result-view" inert={choosing||!!pending}><Fields key={selection.run.job.id} f={selection.field} groups={groups!} probe={probe} onPick={setProbe}/></div> :
          detail ? <div className="history-empty">
            <CircleAlert/>
            <h3>{detail.error?'未能打开计算结果':detail.row.state==='paused'?'已保存暂停记录':'本次运行没有结果'}</h3>
            <p>{detail.error?'原算例和其他运行记录不受影响。可恢复原文件后重试，也可从检查器载入参数重新计算。':'可从检查器载入原参数，开始一次新的计算。'}</p>
            <button disabled={occupied} onClick={()=>setup()}>返回当前草稿</button>
          </div> : c ? <Plan p={displayDraft?.grid} input={displayDraft?.config} locked={busy||paused} invalid={editing?!!editor.problem:!!gridError}/> : <div className="grow"/>}
        <footer className={selection ? 'metrics' : ''}>{selection ? <Metrics metrics={selection.field.metrics} config={selection.run.config}/> : detail ? <>
          <div><small>求解网格</small><strong>{detail.row.actual_shape?.join(' × ')}</strong></div>
          <div><small>拓扑</small><strong>{detail.row.topology}</strong></div>
          <div><small>工质 A / B</small><strong>{fluidNames[detail.row.fluid_A]} / {fluidNames[detail.row.fluid_B]}</strong></div>
        </> : shown && <>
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
