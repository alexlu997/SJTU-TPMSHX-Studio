import {ArchiveParameters,MigrationNotice} from './workbench/ArchiveParameters'
import {CalibrationBadge} from './CalibrationBadge'
import type {Migration} from './data'
import {Activity, lazy, Suspense, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState} from 'react'
import {flushSync} from 'react-dom'
import {createRoot} from 'react-dom/client'
import {CircleAlert, PanelRight, PauseCircle, X} from 'lucide-react'
import {activeJob,jobReceiver,type Control} from './jobState'
import {png} from './capture'
import {reference as reportRef} from './report/protocol'
import {benchmark, call, historyFind, open, preview, saveImage} from './bridge'
import {fluidNames, heat, pressure, type AppMode, type Case, type Template, type Field, type Job, type Probe, type Session} from './data'
import {Fields} from './Fields'
import {gridErrorMessage, Plan} from './Plan'
import {JobStatus,StopCalculation} from './StopCalculation'
import {Header} from './workbench/Header'
import {HistoryRail} from './workbench/HistoryRail'
import {SetupInspector} from './workbench/SetupInspector'
import {RunInspector} from './workbench/RunInspector'
import {CaseEditor} from './workbench/CaseEditor'
import {useEditor} from './workbench/useEditor'
import {useDraft} from './workbench/useDraft'
import {historySource, sameEntry, submissionSource, type Entry} from './workbench/historyState'
import {useHistory} from './workbench/useHistory'
import {Settings,type SettingsTab} from './report/Settings'
import {measureFrame,runtime,solveLabel,type Completion} from './computeClient'
import {actionFor,modalOpen,workbenchKeys} from './hotkeys'
import type {FactSet,SweepView} from './report/protocol'
import {archive,fromOpened,type Opened,openEvidence,loadRun,copyHistory,reference,type Run,type Selection} from './workbench/history'
import {useReport} from './report/useReport'
import {Shell} from './report/Shell'
import {Drawer} from './Drawer'
import {useFieldGroups} from './fieldGroups'
import {clearMeshCache} from './mesh'
import './theme.css'
import {study as queryStudy} from './study/api'
import {checkLoad, useStudy, type LoadGuard} from './study/state'
import {Modal} from './study/StudyHistory'
import type {ExportTarget} from './study/NtopDialog'
import {supportsBuild} from './study/projection'
import type {StudyReference,Base, Detail as StudyDetail, Load, Pick as StudyPick} from './study/types'
import './study/study.css'

const StudyWorkspace=lazy(()=>import('./study/StudyWorkspace').then(m=>({default:m.StudyWorkspace})))
const StudyBar=lazy(()=>import('./study/StudyWorkspace').then(m=>({default:m.StudyBar})))
const LockedDesign=lazy(()=>import('./study/StudyWorkspace').then(m=>({default:m.LockedDesign})))
const NtopDialog=lazy(()=>import('./study/NtopDialog').then(m=>({default:m.NtopDialog})))
const NtopRecovery=lazy(()=>import('./study/NtopBuild').then(m=>({default:m.NtopRecovery})))

function Metrics({metrics,config}: Pick<Field,'metrics'>&{config:Case}) {
  const {Q} = metrics
  return <>
    <div><small>换热量 Q</small><strong data-q={Q.value} title={Q.value==null?undefined:Q.value+' '+Q.unit}>{heat(Q.value)}</strong> {Q.unit}</div>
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
type ResumeCheck = {allowed:boolean;reason:string;mismatches:string[];job_id:string;number:number;checkpoint_phase:number|null}
type Imported=Migration&{label:string;config:Case;file_sha256?:string}
type Detail = {row:Entry;error?:string;resume?:ResumeCheck;checking?:boolean;continuing?:boolean}

function App() {
  const [mode,setMode]=useState<AppMode>(benchmark||'__TM1_SELF_CHECK__' in window?'workbench':'report')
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
  const [runBusy, setRunBusy] = useState(false)
  const [rebuilding,setRebuilding]=useState(false)
  const runWatch=useRef(0)
  const [msg, setMsg] = useState('正在连接计算服务…')
  const [err, setErr] = useState('')
  const [job, setJob] = useState<Job>()
  const controller=useRef<((action:Control)=>void)|undefined>(undefined)
  const control=(action:Control)=>controller.current?.(action)
  const [loadingResult,setLoadingResult]=useState<{label:string;error?:string;retry?:()=>void}>()
  const rail=useHistory(session?.generation)
  const [detail,setDetail]=useState<Detail>()
  const [origin,setOrigin]=useState<Entry>()
  const read=useRef(0)
  const [selection, setSelection] = useState<Selection>()
  const [studyLock,setStudyLock]=useState<{load:Load&{mode:'locked'};detail:StudyDetail;generation:number}>()
  const [loadedSource,setLoadedSource]=useState<Load>()
  const [ntop,setNtop]=useState<ExportTarget>()
  const [replacement,replaceStudy]=useState<{load:Load&{mode:'editable'};guard:LoadGuard}>()
  const [applying,setApplying]=useState(false)
  const navigation=useRef(0)
  useLayoutEffect(()=>{navigation.current++},[mode,studyLock])
  const [updating,setUpdating]=useState(false)
  const [probe, setProbe] = useState<Probe | null>(null)
  const remembered=useMemo(()=>({}),[selection?.field])
  const groups = useFieldGroups(selection?.field,mode==='workbench'&&!studyLock)
  const epoch = useRef(0), connecting = useRef(false)
  const draft = useDraft(session, () => {setErr(''); setMsg('参数已更改')},mode==='workbench'&&!studyLock&&!selection&&!detail&&!loadingResult)
  const {source, form, c, snapshot} = draft
  const planPose=useMemo<import('./viewport').Pose&{mode?:number}>(()=>({}),[source])
  const [pending,setPending]=useState<Imported&{template?:Template;row?:Entry;changed?:string;origin?:string}>()
  const [choosing,setChoosing]=useState(false)
  const editor=useEditor(draft,session)
  const editing=!!editor.trial&&!!session
  const blocking=editing&&(editor.dirty||editor.saving)
  const shown=blocking?editor.trial!.edit.config:c
  const displayDraft=blocking?editor.display:draft.display
  const grid = blocking?editor.current?.snapshot.grid:snapshot?.grid
  const ready = !blocking && !!grid?.axes && !grid.errors.length
  const gridError = draft.gridError || grid?.errors.map(gridErrorMessage).join(' ') ||
    (grid && !grid.axes ? '网格无效，请检查参数。' : '')
  const alert = offline || job?.controlError || err || (!blocking && !selection && !detail && gridError)
  const paused = job?.state === 'paused'
  const flow=useReport(benchmark||'__TM1_SELF_CHECK__' in window?undefined:session?.generation,job=>{void execute(undefined,job)},()=>study.refreshCaps())
  const [inspectedSweep,rememberSweep]=useState<{thread:string;sweep:string}>()
  const [sweepTarget,returnToSweep]=useState<{thread:string;sweep:string}>()
  const [visitedReport,visit]=useState(mode==='report')
  useLayoutEffect(()=>{if(mode==='report')visit(true)},[mode])
  useEffect(()=>{if(flow.sweepTick&&session)void rail.refresh(rail.list.visibility)},[flow.sweepTick])
  const [tab,setTab]=useState<SettingsTab>()
  const modalBusy=choosing||!!pending||applying||!!replacement||!!tab
  const readingBusy=!!loadingResult&&!loadingResult.error||!!detail?.checking
  const externalCompute=runBusy||flow.anySweepBusy||rebuilding
  const study=useStudy(benchmark||'__TM1_SELF_CHECK__' in window?undefined:session,mode==='study',
    externalCompute||modalBusy||paused)
  const computeBusy=externalCompute||study.busy
  const mutationBusy=computeBusy||modalBusy||readingBusy
  const historyVisibility=useRef(rail.list.visibility)
  historyVisibility.current=rail.list.visibility
  const [visitedStudy,visitStudy]=useState(false)
  const [visitedWorkbench,visitWorkbench]=useState(mode==='workbench')
  useLayoutEffect(()=>{
    if(mode==='study')visitStudy(true)
    if(mode==='workbench')visitWorkbench(true)
  },[mode])
  const loadState=useRef<LoadGuard>(null)
  loadState.current={generation:session?.generation,workspace:session?.workspace_id,revision:draft.currentRevision(),
    editing:!!editor.trial,active:mode==='study',ticket:study.selectionTicket()}
  function currentLoad(){
    return {...loadState.current!,revision:draft.currentRevision(),ticket:study.selectionTicket()}
  }
  async function base():Promise<Base>{
    const before=currentLoad(),page=navigation.current
    if(before.editing)throw Error('请先在工作台应用或取消编辑，当前输入已保留。')
    if(!before.active||!session||mutationBusy||paused)throw Error('工作台尚未就绪，请稍后再试。')
    const {revision,config}=await draft.ensure()
    const after=currentLoad()
    if(page!==navigation.current||after.generation!==before.generation||!after.active||after.editing||revision!==after.revision||before.revision!==revision)
      throw Error('工作台草稿已变化，请重新带入。')
    return {revision,config}
  }
  async function seed(){
    const page=navigation.current
    const input=await base()
    const result=await study.run({kind:'seed',base:input})
    if(page!==navigation.current||result?.type!=='seed'||result.value.base_revision!==input.revision||currentLoad().revision!==input.revision||
      currentLoad().editing||!currentLoad().active)throw Error('基准已变更，请重新带入。')
    return {base:input,seed:result.value}
  }
  async function applyStudy(loaded:Load&{mode:'editable'},before:LoadGuard){
    checkLoad(before,currentLoad(),loaded.source.pick,loaded)
    const generation=before.generation!,revision=draft.revision()
    setApplying(true)
    try{
      const next=await preview(revision,loaded.config,false,true)
      checkLoad(before,currentLoad(),loaded.source.pick,loaded)
      if(next.revision!==revision||!next.grid.axes||next.grid.errors.length||
        next.grid.actual_shape?.join()!==loaded.shape.slice(0,next.grid.dimension).join())
        throw Error('工作台未能复现所选网格，已保留原草稿。')
      await call('apply_preview',{revision},generation)
      checkLoad(before,currentLoad(),loaded.source.pick,loaded)
      draft.apply(next,{...loaded.source,baseline:next.config})
      setLoadedSource(loaded)
      setup()
      setStudyLock(undefined)
      setMode('workbench')
      setMsg('已载入研究构型')
    }finally{setApplying(false);replaceStudy(undefined)}
  }
  async function loadStudy(pick:StudyPick,detail:StudyDetail){
    const before=currentLoad(),page=navigation.current
    const input=await base()
    checkLoad(before,currentLoad(),pick)
    const result=await study.run({kind:'load',pick,base:input})
    if(page!==navigation.current)throw Error('已离开原研究页面，草稿保持不变。')
    if(result?.type!=='load')throw Error('未取得所选构型，请刷新后重试。')
    const loaded=result.value
    checkLoad(before,currentLoad(),pick,loaded)
    if(loaded.mode==='locked'){
      setStudyLock({load:loaded,detail,generation:before.generation!})
      setMode('workbench')
    }else if(draft.dirty)replaceStudy({load:loaded,guard:before})
    else await applyStudy(loaded,before)
  }
  const frameStart=useRef<number|undefined>(undefined)
  const [completed,record]=useState<Completion>()
  const [frame,setFrame]=useState<ReturnType<typeof measureFrame>>()
  const solve=solveLabel(selection?.run.job,selection?.field.result_id)
  const timing=solve&&(frame?solve+' · 首帧 ≤'+Math.ceil(frame.upper)+' ms':solve)
  useLayoutEffect(()=>{
    if(!completed||!selection||frame||mode!=='workbench'||tab)return
    const {generation,runtime:r}=completed,f=selection.field
    if(generation!==session?.generation||r.job_id!==f.job_id||r.result_id!==f.result_id||
      r.attempt_no!==runtime(selection.run.job)?.attempt_no)return
    function receive(e:Event){
      if(frameStart.current!==completed?.start||document.visibilityState!=='visible'||!document.hasFocus())return
      const canvas=document.querySelector<HTMLCanvasElement>('.result-view .scene[data-ready=true][data-mode="0"][data-field=Ts] canvas[data-owner=workbench]')
      const detail=(e as CustomEvent).detail
      if(!canvas||!detail||String(detail.view_epoch)!==canvas.dataset.epoch||!canvas.clientWidth||!canvas.clientHeight)return
      const value=measureFrame(completed!,detail,performance.now())
      if(value)setFrame(old=>old??value)
    }
    window.addEventListener('tm1-first-frame',receive)
    return ()=>window.removeEventListener('tm1-first-frame',receive)
  },[completed,selection,session,frame,mode,tab])
  useLayoutEffect(()=>{
    const invalidate=()=>{frameStart.current=undefined;record(undefined)}
    if(mode!=='workbench'||tab)invalidate()
    window.addEventListener('blur',invalidate)
    document.addEventListener('visibilitychange',invalidate)
    return ()=>{window.removeEventListener('blur',invalidate);document.removeEventListener('visibilitychange',invalidate)}
  },[mode,tab])
  const onSettingsKey=useEffectEvent((e:KeyboardEvent)=>{
    if(e.defaultPrevented||mode==='study'||actionFor(e,!!tab||choosing||!!pending||!!drawer||project||editing)!=='settings'||modalOpen())return
    e.preventDefault()
    setTab(mode==='workbench'?'compute':'models')
  })
  useLayoutEffect(()=>{
    if(mode==='study')return
    window.addEventListener('keydown',onSettingsKey)
    return ()=>window.removeEventListener('keydown',onSettingsKey)
  },[mode==='study'])
  const locked = mutationBusy || paused

  useLayoutEffect(()=>{
    if(editing){setPanel('检查器');setDrawer(narrow?'right':null)}
  },[editing,narrow,mode])
  function guard(action:()=>void) {
    setProject(false)
    editor.back(action)
  }

  function setup(keepRail=false) {
    clearMeshCache()
    setStudyLock(undefined)
    read.current++
    setLoadingResult(undefined)
    rememberSweep(undefined)
    frameStart.current=undefined;record(undefined);setFrame(undefined)
    if(!keepRail||drawer!=='left')close()
    setDetail(undefined)
    setSelection(undefined)
    setProbe(null)
    setPanel('检查器')
    setProject(false)
    setMsg(paused ? '已暂停' : '就绪')
  }
  function switchPreset(t:Template) {
    setPending(undefined)
    draft.template(t)
    setErr('')
    setup()
  }
  function openExample(template?:Template) {
    if(!session||locked||editor.saving)return
    setMode('workbench')
    guard(()=>{
      if(!template){void file(false);return}
      if(!draft.dirty){switchPreset(template);return}
      setPending({...template,template})
      requestAnimationFrame(()=>document.querySelector<HTMLElement>('.replace-case button')?.focus())
    })
  }
  function resetCurrent() {
    draft.replace(source!)
    setErr('')
    setMsg('就绪')
  }
  function adopt(file:Imported) {
    if(!file.file_sha256)throw Error('导入文件缺少来源摘要')
    draft.replace({kind:'file',label:file.label,file_sha256:file.file_sha256,baseline:file.config,migration:file.migration,changes:file.changes})
    setPending(undefined)
    setErr('')
    setup()
  }
  async function file(save:boolean) {
    if(modalBusy||!save&&locked||save&&!snapshot)return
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
        const candidate=await call<Imported|null>('import_case')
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
      runWatch.current++
      clearMeshCache()
      setNtop(undefined)
      replaceStudy(undefined)
      setApplying(false)
      controller.current=undefined
      draft.invalidate()
      setPending(undefined)
      setChoosing(false)
      setup()
      setJob(undefined)
      setOrigin(undefined)
      setSession(undefined)
      setRunBusy(false)
      setRebuilding(false)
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
    setLoadingResult({label:`正在读取结果 #${row.number}…`})
    setMsg(`正在读取结果 #${row.number}…`)
    setErr('')
    setProbe(null)
    setDetail(undefined)
    setSelection(undefined)
    try {
      const run=live??await archive(row)
      if(ticket!==read.current)return
      const result=await loadRun(run,()=>ticket===read.current)
      if(ticket!==read.current)return
      setLoadingResult(undefined)
      setSelection(result)
      setPanel('检查器')
      setMsg('计算完成')
    } catch(e) {
      if(ticket!==read.current)return
      setLoadingResult({label:'未能打开计算结果',error:String(e),retry:()=>void select(row)})
      setDetail({row,error:String(e)})
      setMsg('结果无法打开')
      setPanel('检查器')
      if(narrow)setDrawer('right')
    }
  }
  async function checkResume(row:Entry) {
    const ticket=++read.current
    setDetail({row,checking:true})
    setMsg('检查暂停点…')
    try {
      const resume=await call<ResumeCheck>('history_resume_check',reference(row))
      if(ticket!==read.current)return
      if(resume.job_id!==row.job_id||resume.number!==row.number)throw Error('暂停点已改变，请重新选择')
      if(row.read_only)resume.allowed=false
      setDetail({row,resume})
      setMsg(resume.allowed?'可继续计算':'暂停点不可用')
    } catch(e){
      if(ticket===read.current){
        setDetail({row,error:String(e)})
        setMsg('检查失败')
      }
    }
  }
  async function returnToDraft(){
    if(modalBusy||paused&&flow.anySweepBusy)return
    if(paused){
      setChoosing(true)
      const current=epoch.current
      try{await call('job',{action:'detach',expectedJobId:job.id},session?.generation)}
      catch(e){setErr(String(e));return}
      finally{setChoosing(false)}
      if(current!==epoch.current)return
      setJob(undefined)
      setOrigin(undefined)
    }
    setup()
    setMsg('就绪')
    setErr('')
  }
  async function select(row:Entry) {
    if(modalBusy||blocking)return
    if(editing)editor.cancel(()=>{})
    setup()
    setErr('')
    if(row.state!=='completed'){
      if(narrow)setDrawer('right')
      if(row.state==='paused')await checkResume(row)
      else {setDetail({row}); setMsg('暂无结果')}
      return
    }
    await display(row)
  }
  async function execute(row?:Entry,submitted?:Job) {
    if(!session||!submitted&&(mutationBusy||blocking))return
    if(row&&paused&&job.id!==row.job_id)return
    if(editing&&!blocking)editor.cancel(()=>{})
    const start=performance.now()
    const resumed=row??(paused?origin:undefined)
    if(!submitted&&!resumed&&!paused&&(!ready||!snapshot||!source||!grid))return
    const current=epoch.current,watch=++runWatch.current
    setRunBusy(true)
    if(!submitted){setErr('');setup()}
    const page=navigation.current,ticket=read.current,revision=draft.currentRevision()
    const watching=()=>current===epoch.current&&watch===runWatch.current
    const follow=()=>watching()&&page===navigation.current&&ticket===read.current&&revision===draft.currentRevision()
    if(!submitted&&!resumed&&mode==='workbench'&&document.visibilityState==='visible'&&document.hasFocus())
      frameStart.current=start
    setOrigin(resumed)
    if(resumed)setDetail({row:resumed,continuing:true})
    try {
      setMsg(paused||resumed?'正在恢复…':'正在预检…')
      if (!paused) setJob(undefined)
      const initial = submitted??(paused ? await call<Job>('job', {action:'resume',expectedJobId:job.id},session.generation) :
        resumed ? await call<Job>('history_resume',reference(resumed)) :
        await call<Job>('simulate', {config:snapshot!.config,revision:snapshot!.revision,
          source:submissionSource(source!,snapshot!.config)}))
      if(!watching())return
      const generation=session.generation
      const receiver=jobReceiver(generation,initial,start,setJob,paused&&!submitted?job:undefined)
      const live=()=>watching()&&controller.current===send
      async function request(action:Control|'status'){
        const requested=performance.now()
        const next=await call<Job>('job',{action,expectedJobId:initial.id},generation)
        if(live())receiver.accept(generation,next,requested,performance.now())
      }
      async function send(action:Control){
        if(!live()||!receiver.sending(action))return
        try{await request(action);if(live())receiver.sending()}
        catch(e){if(live())receiver.sending(undefined,String(e))}
      }
      controller.current=send
      if(!receiver.accept(generation,initial,start,performance.now()))throw Error('任务身份不一致，请核对运行历史。')
      while(receiver.active()){
        await Promise.race([receiver.done,new Promise(resolve=>setTimeout(resolve,180))])
        if(!live())return
        if(receiver.active())await Promise.race([receiver.done,request('status')])
      }
      const {job:s,request:requested,received,restored}=await receiver.done
      if(!live())return
      controller.current=undefined
      const r=runtime(s)
      if(!submitted&&s.state==='completed'&&follow()){
        if(frameStart.current===start&&r?.stage==='completed'&&r.result_id)
          record({generation,runtime:r,start,request:requested,received})
        setMsg('加载场图…')
      }
      const visibility=resumed?.hidden?'hidden':'visible'
      const refresh=()=>void rail.refresh(visibility,false,resumed?.root_job_id)
      if(!follow()){
        if(s.state==='paused'&&!restored){
          const entry=await rail.locate(s.id,resumed)
          if(!watching())return
          setOrigin(entry)
        }
        if(watching())void rail.refresh(historyVisibility.current)
        return
      }
      if(restored){
        setOrigin(resumed)
        setDetail(undefined)
        setMsg('已暂停 · 可恢复')
        setErr(s.state==='cancelled'?'已取消续算，原暂停点已保留。':'续算未完成，原暂停点已保留。请核查后重试。')
        refresh()
        return
      }
      const entry=s.state==='completed'&&!submitted||s.state==='paused'||resumed?await rail.locate(s.id,resumed):undefined
      if(!watching())return
      if(!follow()){
        setOrigin(s.state==='paused'?entry:undefined)
        void rail.refresh(historyVisibility.current)
        return
      }
      if(submitted){
        refresh()
        setOrigin(s.state==='paused'?entry:undefined)
        setMsg(s.state==='paused'?'已暂停':s.state==='completed'?'计算完成':'计算已停止')
        return
      }
      if(resumed){
        setDetail(undefined)
        if(s.state==='paused'&&entry)setOrigin(entry)
        else setOrigin(undefined)
      }
      if (s.state === 'completed') {
        if(!entry||entry.job_id!==s.id||entry.state!=='completed'){
          const retry=async()=>{
            const ticket=++read.current
            setLoadingResult({label:'正在重新核验结果…'})
            const found=await rail.locate(s.id,resumed)
            if(!watching()||ticket!==read.current)return
            if(found?.job_id===s.id&&found.state==='completed')await display(found)
            else missing()
          }
          function missing(){
            setLoadingResult({label:'计算已完成',error:'尚未找到本次结果，请重试核验。',retry})
          }
          missing();refresh();return
        }
        rail.present(entry)
        if(resumed)await display(entry)
        else await display(entry,{entry,number:entry.number,label:entry.label,job:s,topology:entry.topology,grid:grid!,
          config:snapshot!.config,resolved:snapshot!.resolved})
        if(watching())void rail.refresh(historyVisibility.current)
      } else if(resumed&&entry?.state==='paused'){
        rail.present(entry)
        refresh()
        if(s.resumeFailed)setErr(s.state==='cancelled'?'已取消续算，原暂停点已保留。':'续算未完成，原暂停点已保留。请核查后重试。')
        if(narrow)setDrawer('right')
        await checkResume(entry)
      } else if (s.state === 'paused') {
        if(entry)rail.present(entry)
        refresh()
        setOrigin(entry)
        setMsg('已暂停 · 可恢复')
      } else {
        refresh()
        if(s.state==='cancelled')setMsg('已取消')
        else throw Error(s.error||'计算未完成，请检查输入与求解记录。')
      }
    } catch (e) {
      if (follow()) {
        setErr(String(e))
        setMsg(paused ? '已暂停，请核查' : '请核查')
        if(resumed){
          if(narrow)setDrawer('right')
          await checkResume(resumed)
        }
      }
    } finally {
      if(watching()){
        controller.current=undefined
        setRunBusy(false)
      }
    }
  }

  const selected=selection?.run.job.id??detail?.row.job_id
  async function toggle(row:Entry){
    if(mutationBusy||blocking||rail.loading)return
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
    if(locked||blocking)return
    const current=epoch.current
    setRebuilding(true)
    try{
      const report=await call<{entries:number;skipped:number}>('history_rebuild')
      if(current!==epoch.current)return
      setup()
      rail.setUndo(undefined)
      setMsg(`已重建 ${report.entries} 条记录，跳过 ${report.skipped} 条`)
      await rail.refresh()
    }catch(e){if(current===epoch.current)setErr(String(e))}
    finally{if(current===epoch.current)setRebuilding(false)}
  }
  function restoreLoadFocus(){
    if(narrow)setDrawer('right')
    requestAnimationFrame(()=>document.querySelector<HTMLElement>('[data-load-case]')?.focus())
  }
  async function loadParameters(row:Entry,confirm=false){
    if(choosing||computeBusy||paused||blocking)return
    const current=epoch.current, revision=draft.currentRevision()
    setChoosing(true)
    setErr('')
    try{
      const candidate=await copyHistory(row)
      const origin=JSON.stringify([candidate.source,candidate.migration,candidate.changes])
      if(current!==epoch.current||revision!==draft.currentRevision())return
      const changed=[candidate.gridChanged&&'实际网格',candidate.flowChanged&&'流量换算'].filter(Boolean).join('、')
      if(!confirm&&(draft.dirty||changed||candidate.migration||candidate.changes?.length)){
        close()
        setPending({label:row.label,config:candidate.config,row,changed,origin,migration:candidate.migration,changes:candidate.changes})
        requestAnimationFrame(()=>document.querySelector<HTMLElement>('.replace-case button')?.focus())
        return
      }
      if(confirm&&(!pending?.row||!sameEntry(row,pending.row)||pending.changed!==changed||pending.origin!==origin||
          JSON.stringify(candidate.config)!==JSON.stringify(pending.config)))throw Error('历史参数已改变，请重新选择')
      setPending(undefined)
      draft.replace(historySource(candidate.source,candidate.config,candidate))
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
  const [issue,showIssue]=useState('')
  const [jump,setJump]=useState<{field:Field;key:string}>()
  useLayoutEffect(()=>{
    if(!jump||!groups||selection?.field!==jump.field)return
    const q=jump.key.startsWith('u_')?'speed':jump.key.includes('P_')?'pressure':'temperature'
    if(groups.warning){setJump(undefined);return}
    if(groups.quantity!==q){
      if(groups.wanted!==q)groups.choose(q)
      return
    }
    const side=jump.key.endsWith('_B')?1:0
    groups.set({phase:side,sel:side})
    setJump(undefined)
  },[jump,groups,groups?.quantity,groups?.warning,selection])
  const currentDoc=useRef(flow.doc)
  currentDoc.current=flow.doc
  async function inspectSweep(view:SweepView,index:number){
    const {key,view_digest}=view
    const sample=view.points.find(p=>p.index===index&&p.status==='verified')?.sample
    const doc=flow.doc
    if(!sample||!session||session.generation!==view.generation||!doc||doc.id!==key.id||
      doc.hash!==key.hash||doc.seq!==key.through_seq||modalBusy||blocking)return
    const ticket=++read.current,current=epoch.current
    const page=navigation.current
    const live=()=>ticket===read.current&&currentDoc.current===doc&&current===epoch.current&&page===navigation.current
    setChoosing(true);showIssue('')
    try{
      const opened=await call<Opened>('report_sweep_inspect',{request:{key,view_digest,index}})
      if(!live())return
      if(opened.result_id!==sample.result_id||opened.job_id!==sample.job_id||opened.item.number!==sample.number||
        opened.item.row_version!==sample.row_version||opened.item.state!=='completed')throw Error('扫描原件已变化，请重新核验。')
      const result=await loadRun(fromOpened(opened.item,opened),live)
      if(!live())return
      const f=result.field
      if(f.axes.some((axis,i)=>{
        const edges=f.grid.axes?.['xyz'[i]]?.edges
        return !edges||axis.length!==opened.item.actual_shape[i]+1||edges.length!==axis.length||
          axis.some((v,j)=>!Number.isFinite(v)||!Number.isFinite(edges[j])||Math.abs(v-edges[j])>1e-12)
      }))throw Error('实际网格与封存记录不一致')
      if(editing)editor.cancel(()=>{})
      setup();setErr('');setMode('workbench');setSelection(result);setMsg('计算完成')
      rememberSweep({thread:key.id,sweep:key.sweep_id})
    }catch(e){if(live())throw e}
    finally{if(current===epoch.current)setChoosing(false)}
  }
  async function inspect(set:FactSet,column:number,metric?:string){
    const doc=flow.doc,run=set.runs[column]
    if(!doc||doc.id!==set.thread_id||!run||blocking||modalBusy)return
    const current=epoch.current,ticket=++read.current,page=navigation.current
    const live=()=>current===epoch.current&&ticket===read.current&&currentDoc.current===doc&&page===navigation.current
    setChoosing(true);showIssue('')
    try{
      const result=await openEvidence(doc.hash,set,column,live)
      if(!live())return
      if(editing)editor.cancel(()=>{})
      setup();setErr('');setMode('workbench');setSelection(result);setMsg('计算完成')
      setJump(metric?{field:result.field,key:metric}:undefined)
    }catch(e){if(ticket===read.current)showIssue(String(e))}
    finally{if(current===epoch.current)setChoosing(false)}
  }
  const workbenchKeyActive=mode==='workbench'&&!tab&&!studyLock&&!ntop&&!study.state.recoveryId
  const onWorkbenchKey=useEffectEvent((e:KeyboardEvent)=>{
    const keys=workbenchKeys(!!session&&!selection&&!detail&&!loadingResult&&!locked&&ready&&!rail.error.includes('history.corrupt'),
      ()=>void execute(),()=>guard(()=>void file(true)))
    keys(e)
  })
  useLayoutEffect(()=>{
    if(!workbenchKeyActive)return
    window.addEventListener('keydown',onWorkbenchKey)
    return ()=>window.removeEventListener('keydown',onWorkbenchKey)
  },[workbenchKeyActive])
  const [receipt,announce]=useState('')
  useLayoutEffect(()=>announce(''),[selection])
  const capture=useRef<(()=>HTMLCanvasElement)|null>(null)
  async function saveResult(kind:'csv'|'png'){
    const entry=selection?.run.entry
    if(!selection||!entry||modalBusy||!groups||groups.quantity!==groups.wanted)return
    const ref={...reportRef(entry),expected_result_id:selection.field.result_id}
    const current=epoch.current
    setChoosing(true);setErr('')
    announce(kind==='png'?'正在准备场图…':'正在核验指标…')
    try{
      if(kind==='png'&&!capture.current)throw Error('场图尚未就绪，请稍后重试')
      const image=kind==='png'?await png(capture.current!(),entry.number):undefined
      if(current!==epoch.current)return
      announce('等待选择位置并写入文件…')
      const saved=image?await saveImage(ref,image):
        await call<{label:string}|null>('export_metrics',{references:[ref]})
      if(current===epoch.current)announce(saved?'已保存 '+saved.label:'已取消保存')
    }catch(e){if(current===epoch.current)announce('保存失败 · '+String(e))}
    finally{if(current===epoch.current)setChoosing(false)}
  }
  const report=(e:unknown)=>setErr(String(e))
  const features=study.state.caps?.features
  const ntopFeature=features&&[features.ntop,features.phase_v2,features.phase_qc].find(f=>!f.enabled)||features?.ntop
  const ntopReason=!ntopFeature?.enabled?ntopFeature?.reason_zh||'此计算服务暂不支持逆向包。':
    mutationBusy||study.blocked?'任务占用中，请稍后再试。':undefined
  async function exportRun(){
    if(!selection||ntopReason||!session)return
    const {run,field}=selection
    const ticket=read.current,page=navigation.current
    setChoosing(true)
    try{
      const entry=run.entry??await historyFind(run.job.id)
      if(page!==navigation.current||ticket!==read.current||loadState.current?.generation!==session.generation||loadState.current.active)return
      if(!entry||entry.state!=='completed'||entry.job_id!==run.job.id||entry.job_id!==field.job_id||
        run.resultId&&run.resultId!==field.result_id||field.generation!==session.generation)
        throw Error('无法核对当前结果的归档，请重新打开此条历史。')
      setNtop({source:{kind:'run',job_id:entry.job_id,row_version:entry.row_version,result_id:field.result_id},
        label:'运行 #'+entry.number+' · '+entry.label+' · 版本 '+entry.row_version,
        qualification:field.converged?'已收敛，待核验归档':'未收敛，仅用于几何建模',
        dimension:entry.dimension,shape:field.shape,needsDepth:entry.dimension===2&&!run.resolved.geometry.Lz_m})
    }catch(e){if(ticket===read.current)report(e)}
    finally{setChoosing(false)}
  }
  const history=<HistoryRail version={session?.hello.package_version} state={rail} selected={selected}
    editing={blocking} busy={mutationBusy} readingBusy={modalBusy||rebuilding} paused={paused?job.id:undefined} setup={()=>{setup();setErr('')}}
    select={select} toggle={toggle} rebuild={rebuild} close={narrow?close:undefined}/>
  const target=selection?.run.entry??detail?.row
  const load=target&&!locked?()=>guard(()=>loadParameters(target)):undefined
  const pauseRow=detail?.row.state==='paused'
  const reason=detail?.checking?'正在核对构建和检查点…':detail?.continuing?'正在沿用原参数继续计算，当前草稿保持不变。':
    detail?.error||detail?.resume?.reason||(pauseRow?'已核对本机构建和检查点。':'这次运行没有可查看的结果。')
  const pauseTitle=detail?.continuing?'正在继续计算':detail?.checking?'正在检查暂停点':
    detail?.resume?.allowed?'可从暂停点继续计算':'暂时无法继续计算'
  const back=paused?returnToDraft:()=>setup()
  const inspector = <aside>{editing?<CaseEditor ui={editor}/>:<>
    <div className="tools"><PanelRight/><strong>检查器</strong><div className="grow"/>
      <button aria-label="收起面板" onClick={narrow ? close : () => guard(()=>setPanel(''))}><X/></button>
    </div>
    <div className="scroll" onBlur={draft.flush}>{selection ? <RunInspector ntop={{open:exportRun,reason:ntopReason,build:supportsBuild(study.state.caps?.ntop_build_v1)}} receipt={receipt} updating={updating||groups?.wanted!==groups?.quantity} timing={timing} frame={frame} save={modalBusy||groups?.quantity!==groups?.wanted?undefined:saveResult} selection={selection} groups={groups!} probe={probe} onClear={() => setProbe(null)} load={load}/> :
      detail?<section className="history-detail" tabIndex={-1}>
        <h3>历史 #{detail.row.number} · {detail.row.label}</h3>
        <p role={detail.error||detail.resume?.allowed===false?'alert':undefined}>{reason}</p>
        {pauseRow&&detail.resume?.allowed&&<button className="primary" disabled={mutationBusy||paused&&job.id!==detail.row.job_id}
          onClick={()=>execute(detail.row)}>继续计算 #{detail.row.number}</button>}
        {pauseRow&&detail.resume?.allowed===false&&<small>差异项 · {detail.resume.mismatches.join('、')}</small>}
        {pauseRow&&!detail.continuing&&!detail.checking&&!detail.resume?.allowed&&
          <button disabled={modalBusy} onClick={()=>checkResume(detail.row)}>重试检查</button>}
        {!pauseRow&&detail.error&&<button disabled={modalBusy} onClick={()=>select(detail.row)}>重试</button>}
        <p>{detail.row.physics_label}{detail.row.read_only&&' · 只读'}</p>
        <ArchiveParameters key={detail.row.job_id+':'+detail.row.row_version} row={detail.row}/>
        <button data-load-case disabled={!load} onClick={load}>{detail.row.read_only?'复制为当前实验口径草稿':'载入参数到算例'}</button>
        <button disabled={mutationBusy||paused&&job.id===detail.row.job_id} title="不删除结果文件" onClick={()=>toggle(detail.row)}>{detail.row.hidden?'取消隐藏':'隐藏'}</button>
        <button disabled={modalBusy||paused&&flow.anySweepBusy} onClick={back}>{paused?'保留暂停点并返回草稿':'返回算例'}</button>
      </section>: session && c && <>
      {source?.kind==='study'&&loadedSource&&<section className="study-origin">
        <h3>{JSON.stringify(source.baseline)===JSON.stringify(c)?'来自研究构型':'基于研究修改'}</h3>
        <p>{source.label} · 版本 {source.pick.key.ref.revision} · 原行 {source.pick.key.index}</p>
        <p>载入网格 {loadedSource.shape.join(' × ')}</p>
        {loadedSource.warnings_zh.map((w,i)=><p key={i}>{w}</p>)}
        <small>重新计算后独立核查，不继承研究资格。</small>
      </section>}
      {source&&(source.kind==='history'||source.kind==='file')&&<MigrationNotice {...source}/>}
      {snapshot&&!loadingResult&&<section>
        <div data-testid="actual-shape">实际网格 · {snapshot.grid.actual_shape?.join(' × ')??'待核实'}</div>
        <CalibrationBadge calibration_evidence={snapshot.report.calibration_evidence}/>
      </section>}
      <SetupInspector edit={snapshot?editor.open:undefined} c={c} manual={draft.manual} refine={draft.refine} fine={draft.fine} historyNumber={source?.kind==='history'?source.number:undefined} file={source?.kind==='file'} recommend={draft.recommend} form={form} locked={locked}
        paused={paused} warnings={snapshot?.report.warnings??[]} reset={resetCurrent} change={draft.change}/></>}
    </div>
  </>}</aside>
  const sweep=flow.anySweepBusy?flow.sweepRuntime:undefined
  const destination=mode!=='report'?(inspectedSweep??(sweep?{thread:sweep.thread_id,sweep:sweep.sweep_id}:undefined)):undefined
  function change(next:AppMode){
    if(mode===next||applying)return
    if(next==='report')reports()
    else{close();setProject(false);setMode(next)}
    requestAnimationFrame(()=>Array.from(document.querySelectorAll<HTMLButtonElement>('.mode-switch [data-mode="'+next+'"]'))
      .find(b=>b.getClientRects().length)?.focus({preventScroll:true}))
  }
  async function promote(pick:StudyPick){
    const nav=navigation.current
    await flow.promote(pick)
    if(nav!==navigation.current)return
    record(undefined);close();setProject(false);returnToSweep(undefined);setMode('report')
  }
  async function openStudyNtop(reference:StudyReference){
    if(!session||ntopReason)throw Error(ntopReason||'计算服务不可用')
    const gen=session.generation,nav=navigation.current,{pick}=reference
    const {qualification}=await import('./study/StudyWorkspace')
    const detail=await queryStudy(gen,{op:'detail',key:pick.key})
    const choice=detail.choices.find(c=>c.pick.condition_id===pick.condition_id&&c.pick.grid===pick.grid&&c.pick.variant===pick.variant)
    if(!choice?.export.enabled)throw Error('当前候选不支持导出。')
    const evidence=detail.metrics.find(c=>c.condition_id===pick.condition_id&&c.grid===pick.grid&&c.variant===pick.variant)
    await call('report_study_resolve',{pick,expected:reference},gen)
    if(nav!==navigation.current||gen!==loadState.current?.generation)return
    setNtop({source:{kind:'candidate',pick},label:detail.row.label_zh+' · 版本 '+pick.key.ref.revision,
      qualification:qualification(detail,pick),dimension:evidence?.shape?.[2]===1?2:3,shape:evidence?.shape})
  }
  function reports(){
    record(undefined);close();setProject(false);setMode('report')
    if(!destination)return
    returnToSweep(destination)
    const thread=flow.items.find(t=>t.id===destination.thread)
    if(thread&&thread.id!==flow.doc?.id)void flow.act('open',thread)
  }
  const banner=(sweep||destination)&&<div className="sweep-banner" role="status">
    {sweep?'扫描 '+Math.min(sweep.current_pos+1,sweep.total)+'/'+sweep.total:'正在查看扫描原件'}
    {destination&&<button onClick={reports}>返回报告</button>}
    {sweep&&<button disabled={sweep.state==='stopping'} onClick={()=>void flow.stopSweep(sweep.sweep_id)}>
      {sweep.state==='stopping'?'正在停止…':'停止扫描'}</button>}
  </div>
  const settings=tab&&<Settings shape={selection?.field.shape??grid?.actual_shape??undefined} data={flow.data} update={flow.update} initialTab={tab} memory={flow.memory}
    appBusy={flow.busy} onSavedMemory={flow.syncMemory} close={()=>setTab(undefined)}/>
  const activity=activeJob(job)?'running':paused?'paused':readingBusy?'reading':undefined
  return <>{settings}{banner}
    {mode==='workbench'&&job&&activeJob(job)&&(selection||studyLock)&&<div className="sweep-banner" role="status">
      <JobStatus job={job}/><StopCalculation job={job} key={job.id} control={control}/>
    </div>}
    {ntop&&session&&<Suspense fallback={null}><NtopDialog key={session.generation+JSON.stringify(ntop)} study={study} target={ntop} close={()=>setNtop(undefined)}/></Suspense>}
    {session&&study.state.recoveryId&&study.state.generation===session.generation&&study.state.caps?.ntop_build_v1&&
      <Suspense fallback={null}><NtopRecovery key={session.generation+study.state.recoveryId} study={study} id={study.state.recoveryId}/></Suspense>}
    {replacement&&<Modal label="确认替换草稿" close={()=>{if(!applying)replaceStudy(undefined)}}>
      <p>工作台还有未保存的改动。用「{replacement.load.source.label}」替换当前草稿？载入后需手动开始计算。</p>
      <div className="st-actions"><button disabled={applying} onClick={()=>replaceStudy(undefined)}>取消</button>
        <button className="primary" disabled={applying} onClick={()=>void applyStudy(replacement.load,replacement.guard)
          .catch(e=>{replaceStudy(undefined);study.fail(e)})}>替换草稿</button></div>
    </Modal>}
    {mode!=='study'&&(study.busy||study.pendingBuilds.length>0)&&<Suspense fallback={null}><StudyBar study={study} back={()=>{study.returnToTask();change('study')}}/></Suspense>}
    {(mode==='study'||visitedStudy)&&<Suspense fallback={<p role="status">正在载入研究页…</p>}><Activity mode={mode==='study'?'visible':'hidden'}>
      <StudyWorkspace promote={promote} study={study} change={change} activity={activity} seed={seed} base={base} load={loadStudy}
        ntop={setNtop} reconnect={connect} offline={offline} job={job} control={control} applying={applying}/>
    </Activity></Suspense>}
    {(visitedReport||mode==='report')&&<Activity mode={mode==='report'?'visible':'hidden'}>
    <Shell handoff={openStudyNtop} active={mode==='report'} sweepTarget={sweepTarget} arrived={()=>returnToSweep(undefined)} openSettings={setTab} inspectSweep={modalBusy||blocking?undefined:inspectSweep} issue={issue} clearIssue={()=>showIssue('')} inspect={modalBusy||blocking?undefined:inspect} session={session} offline={offline} reconnect={connect} narrow={narrow}
    flow={flow} rail={rail} locked={locked||blocking} job={job}
    control={control}
    view={modalBusy||blocking?undefined:row=>{setMode('workbench');void select(row)}} change={change}
    openCase={locked||editor.saving?undefined:openExample} activity={activity}/>
    </Activity>}
    {mode==='workbench'&&studyLock&&<Suspense fallback={null}><LockedDesign promote={promote} {...studyLock} fields={!!features?.study_fields?.enabled} qcRevision={study.state.snap?.kind==='preview'&&study.state.snap.settled?study.state.snap.job.request_id:undefined} mesh={!!features?.study_mesh.enabled&&studyLock.generation===session?.generation} change={change} exit={()=>setStudyLock(undefined)}
      ntop={setNtop} build={supportsBuild(study.state.caps?.ntop_build_v1)} reason={ntopReason}/></Suspense>}
    {(mode==='workbench'||visitedWorkbench)&&<Activity mode={mode==='workbench'&&!studyLock?'visible':'hidden'}>
    <div className="app" onClick={() => setProject(false)}>
    {mode==='workbench'&&!studyLock&&<Header settings={()=>setTab('compute')} timing={timing} change={change} session={session} source={source} config={shown} dirty={draft.dirty||editor.dirty} file={save=>guard(()=>file(save))} project={project} setProject={setProject} reset={t=>guard(()=>{draft.switchTemplate(t);setErr('');setup()})}
      undoSwitch={draft.undoSwitch&&!editing?()=>{draft.undoSwitch!();setErr('');setup()}:undefined}
      record={detail?.row} selection={selection} job={job} busy={selection?modalBusy:mutationBusy||editor.saving} ready={ready&&!loadingResult&&!detail&&!rail.error.includes('history.corrupt')} message={blocking?'预览未应用':editing&&ready?'就绪':msg}
      history={narrow ? {count:rail.list.total, open:() => setDrawer('left')} : undefined}
      panel={narrow ? (drawer === 'right' ? '检查器' : '') : panel} setPanel={narrow ? () => setDrawer('right') : name=>guard(()=>setPanel(name))}
      run={() => execute()} detach={returnToDraft} control={control}
      files={jobId => call('show_files', {jobId}).catch(report)}/>}
    <main>
      {!narrow && history}
      <article>
        {pending && <div className="replace-case" role="alert">
          <MigrationNotice {...pending}/>
          <span title={pending.label}>{pending.changed&&pending.changed+'与原记录不同。'}{draft.dirty&&'当前改动尚未保存。'}{pending.row?'用历史 #'+pending.row.number+' 的参数替换？':'用「'+pending.label+'」替换？'}</span>
          <button disabled={choosing} onClick={cancelReplace}>取消</button>
          <button className="primary" disabled={choosing} onClick={()=>pending.row?loadParameters(pending.row,true):pending.template?switchPreset(pending.template):adopt(pending)}>替换草稿</button>
        </div>}
        {!pending && alert && <div className="error" role="alert"><CircleAlert/><span>{alert}</span>
          {!session ? <button onClick={connect}>{form.tpms ? '重新连接' : '重试'}</button> :
            err && <button aria-label="关闭提示" onClick={() => setErr('')}><X/></button>}
        </div>}
        {loadingResult?<div className="result-view"><div className="history-empty" role="status" aria-busy={!loadingResult.error}>
          <h3>{loadingResult.label}</h3>
          {loadingResult.error?<><p>{loadingResult.error}</p><button onClick={loadingResult.retry}>重试核验</button>
            <button onClick={()=>setup()}>返回草稿</button></>:<progress aria-label="正在读取场图"/>}
        </div></div>:selection ? <div className="result-view" inert={choosing||!!pending}><Fields onUpdating={setUpdating} remember={remembered} capture={capture} key={selection.run.job.id} f={selection.field} groups={groups!} probe={probe} onPick={setProbe}/></div> :
          detail ? <div className="history-empty">
            {pauseRow?<PauseCircle/>:<CircleAlert/>}
            <h3>{pauseRow?pauseTitle:detail.error?'未能打开计算结果':'本次运行没有结果'}</h3>
            <p>{pauseRow?(detail.resume?.allowed?'继续计算将沿用历史 #'+detail.row.number+' 的参数，不会替换当前草稿。':reason):
              detail.error?'原算例和其他运行记录不受影响。可恢复原文件后重试，也可从检查器载入参数重新计算。':'可从检查器载入原参数，开始一次新的计算。'}</p>
            {!detail.continuing&&<button disabled={modalBusy||paused&&flow.anySweepBusy} onClick={back}>返回当前草稿</button>}
          </div> : c ? <Plan remember={planPose} stale={!!displayDraft&&displayDraft!==(blocking?editor.current?.snapshot:snapshot)} p={displayDraft?.grid} input={displayDraft?.config} locked={computeBusy||paused} invalid={blocking?!!editor.problem:!!gridError}/> : <div className="history-empty" role="status">{offline?'已离线':session?'正在读取算例…':'正在连接计算服务…'}</div>}
        <footer className={selection ? 'metrics' : ''}>{selection ? <Metrics metrics={selection.field.metrics} config={selection.run.config}/> : detail ? <>
          <div><small>求解网格</small><strong>{detail.row.actual_shape?.join(' × ')}</strong></div>
          <div><small>拓扑</small><strong>{detail.row.topology}</strong></div>
          <div><small>工质 A / B</small><strong>{fluidNames[detail.row.fluid_A]} / {fluidNames[detail.row.fluid_B]}</strong></div>
        </> : shown && <>
          <div><small>求解网格</small><strong>{grid?.actual_shape?.join(' × ') ?? '—'}</strong></div>
          <div><small>入口 A · {fluidNames[shown.fluid_A.type]}</small><strong>{blocking?+shown.fluid_A.T_in_K.toFixed(2):form.ta ? +Number(form.ta).toFixed(2) : '—'}</strong> K</div>
          <div><small>入口 B · {fluidNames[shown.fluid_B.type]}</small><strong>{blocking?+shown.fluid_B.T_in_K.toFixed(2):form.tb ? +Number(form.tb).toFixed(2) : '—'}</strong> K</div>
        </>}</footer>
      </article>
      {!narrow && panel && inspector}
      {narrow && drawer && <Drawer key={drawer} side={drawer} close={()=>guard(close)}>{drawer === 'left' ? history : inspector}</Drawer>}
    </main>
  </div></Activity>}</>
}
createRoot(document.getElementById('root')!).render(<App/>)
if ('__TM1_SELF_CHECK__' in window) void import('./verify').then(m => m.verify())
