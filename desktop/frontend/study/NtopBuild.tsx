import {useEffect, useLayoutEffect, useRef, useState} from 'react'
import {FolderOpen} from 'lucide-react'
import {ntopConfigure, ntopErrors, ntopMessage, ntopRecover, recoverable, reveal, stagingMessage, StudyError} from './api'
import {canBuild, isResearch, canCancel, format, ntopProgress, numberInput, phases} from './projection'
import {Modal} from './StudyHistory'
import type {Study} from './state'
import type {NtopBuildReceipt, NtopCaps, NtopCheckResult, NtopConfigure, NtopMode, NtopProfile, NtopRecoverView, NtopTarget, Preview} from './types'

const modes={local:'本机 nTop',remote:'远程工位'}
const targets={shell_ntop:'加壳与四口',phase_ntop:'裸芯体'}
const short=(sha:string)=><code title={'SHA-256 '+sha}>{sha.slice(0,12)}</code>
const configured=(p?:NtopProfile)=>!!p?.configured&&(p.mode==='local'||p.credential_present)
type Operation='config'|'check'|'build'

function Profile({mode,generation,profile,busy,lock,change}:{
  mode:NtopMode;generation:number;profile?:NtopProfile;busy:boolean
  lock:(active:boolean)=>void;change:(p:NtopProfile)=>void
}){
  const [error,fail]=useState('')
  const serial=useRef(0),active=useRef(false)
  const remote=mode==='remote'
  useLayoutEffect(()=>{
    const n=++serial.current
    void ntopConfigure(generation,{mode,action:'inspect'}).then(p=>{
      if(p&&n===serial.current)change(p)
    }).catch(e=>{if(n===serial.current)fail(ntopMessage(e))})
    return ()=>{serial.current++}
  },[generation,mode])
  async function configure(action:NtopConfigure['action']){
    if(active.current||busy)return
    const n=++serial.current
    active.current=true;lock(true);fail('')
    try{
      const p=await ntopConfigure(generation,{mode,action,...(profile&&action!=='inspect'?{profile_id:profile.profile_id}:{})})
      if(p&&n===serial.current)change(p)
    }catch(e){if(n===serial.current)fail(ntopMessage(e))}
    finally{active.current=false;lock(false)}
  }
  return <div className="ntop-profile">
    <p role="status">{profile?<>{profile.label} · 配置版本 {profile.revision} · {profile.configured?'已配置':remote?'未设置工位地址':'需配置程序和模板'}
      {remote&&(profile.credential_present?' · 已有凭据':' · 无访问令牌')}</>:error?'暂未取得配置':'正在读取本次会话配置…'}</p>
    <fieldset className="ntop-buttons" disabled={busy}>
      {remote?<><button onClick={()=>void configure('set_endpoint')}>设置工位地址</button>
        <button disabled={!profile?.configured} onClick={()=>void configure('credential')}>输入访问令牌</button>
        <button onClick={()=>void configure('forget')}>清除凭据</button></>:
        <><button onClick={()=>void configure('choose_exe')}>选择 ntopcl.exe</button>
          <button onClick={()=>void configure('choose_templates')}>选择模板目录</button>
          <button onClick={()=>void configure('forget')}>重置</button></>}
      {error&&<button onClick={()=>void configure('inspect')}>刷新配置</button>}
    </fieldset>
    {remote&&<small>在系统窗口中配置。更换地址后需重新输入令牌，清除凭据也会重置地址。</small>}
    {error&&<p role="alert">{error}</p>}
  </div>
}

function Checked({check,expired}:{check:NtopCheckResult;expired:(v:boolean)=>void}){
  const [now,tick]=useState(Date.now)
  const until=Date.parse(check.expires_utc)
  useEffect(()=>{
    let timer:ReturnType<typeof setTimeout>
    function update(){
      const n=Date.now()
      tick(n)
      if(n>=until)expired(true)
      else timer=setTimeout(update,Math.min(1000,until-n))
    }
    update()
    return ()=>clearTimeout(timer)
  },[until])
  return <div data-testid="ntop-checked">
    <p><b>模板已核验</b>　{check.template} · {short(check.template_sha256)}</p>
    <p>引擎 {check.engine_version} · 输入输出结构已核验 {short(check.schema_sha256)} · 计划 K = {check.plan_K} · 模板 K = {check.template_K}</p>
    {now<until?<p className="st-ok" role="timer">检查有效期还剩 {Math.ceil((until-now)/1000)} 秒</p>:
      <p role="alert">环境检查已过期，请重新检查。</p>}
  </div>
}

export function BuildProgress({study,checking=false}:{study:Study;checking?:boolean}){
  const {snap,control}=study.state
  if(!snap||snap.kind!==(checking?'ntop_check':'ntop_build')||snap.settled)return null
  return <>
    <span role="status">{ntopProgress(snap)}</span>
    {canCancel(snap)&&<button className="stop-action" disabled={!!control} onClick={()=>void study.control('cancel')}>
      {checking?'取消检查':'取消建模'}</button>}
  </>
}

type BuildProps={
  study:Study;caps:NtopCaps;plan:Preview;confirmed?:string;busy:boolean;lock:(op?:Operation)=>void
  done:(receipt:NtopBuildReceipt,template:string)=>void;rejected:(e:unknown)=>void
}

export function NtopBuild(props:BuildProps){
  if(isResearch(props.plan))return <p className="st-warn">研究级实验交接仅限离线 phase_v2 建模包。</p>
  return <BuildForm {...props}/>
}

function BuildForm({study,caps,plan,confirmed,busy,lock,done,rejected}:BuildProps){
  const [mode,choose]=useState<NtopMode>('local')
  const [stage,select]=useState<NtopTarget['stage']>(caps.stages.includes('shell_ntop')?'shell_ntop':'phase_ntop')
  const [thickness,edit]=useState('1.5')
  const [profile,setProfile]=useState<NtopProfile>(),[refresh,reload]=useState(0)
  const [check,checked]=useState<NtopCheckResult>(),[expired,expire]=useState(false)
  const [transfer,consent]=useState<string>()
  const [status,notify]=useState(''),[error,fail]=useState('')
  const serial=useRef(0),active=useRef(false)
  const remote=mode==='remote',supported=caps.modes.includes(mode)
  const {generation}=study.state
  const section=useRef<HTMLDivElement>(null)
  useLayoutEffect(()=>{
    section.current?.focus()
    return ()=>{serial.current++}
  },[])
  function reset(){
    serial.current++;checked(undefined);consent(undefined);expire(false);notify('');fail('')
  }
  function updateProfile(p:NtopProfile){
    if(profile&&(p.profile_id!==profile.profile_id||p.revision!==profile.revision||p.credential_present!==profile.credential_present))reset()
    setProfile(p)
  }
  let target:NtopTarget|undefined
  if(stage==='phase_ntop')target={stage}
  else{
    try{
      const t=numberInput(thickness,'壳厚')
      if(t>0.2)target={stage,t_shell_mm:t}
    }catch{/* Show the limit next to the field. */}
  }
  const ready=supported&&caps.stages.includes(stage)&&profile?.mode===mode&&configured(profile)&&!!target&&canBuild(plan)&&!busy&&!study.blocked
  const warningOk=plan.warning_sha256===(confirmed??null)
  const allowed=ready&&check&&!expired&&warningOk&&check.policy_sha256===caps.policy_sha256&&
    (!remote||!!transfer&&transfer===check.transfer_sha256)
  async function run(build:boolean){
    if(!ready||!profile||!target||active.current||build&&(!allowed||!check||Date.parse(check.expires_utc)<=Date.now()))return
    if(!build)reset()
    const n=serial.current
    active.current=true;lock(build?'build':'check');fail('');notify('')
    const input={preview:plan,mode,profile_id:profile.profile_id,target}
    try{
      const result=build&&check?
        await study.run({kind:'ntop_build',...input,check,confirmed,transfer}):
        await study.run({kind:'ntop_check',...input})
      if(n!==serial.current)return
      if(!result){notify('已取消选择，未提交建模。有效期内仍可使用本次检查。');return}
      if(!build&&result.type==='ntop_check')checked(result.value)
      else if(build&&check&&result.type==='ntop_build')done(result.value,check.template)
    }catch(e){
      if(n!==serial.current)return
      reset()
      if(e instanceof StudyError&&['credential_required','build_changed'].includes(e.issue.code)){
        setProfile(undefined);reload(x=>x+1)
      }
      const consumed=build&&(!(e instanceof StudyError)||e.accepted||recoverable(e.issue.code))
      if(consumed||e instanceof StudyError&&e.issue.code==='stale_source')rejected(e)
      else fail(ntopMessage(e))
    }finally{active.current=false;lock()}
  }
  return <div className="ntop-build" ref={section} tabIndex={-1} data-testid="ntop-build">
    <div className="ntop-options">
      <div><h3>执行位置</h3>
        <div className="ntop-choice" role="group" aria-label="执行位置">
          {(['local','remote'] as const).map(m=><button key={m} aria-pressed={m===mode} disabled={busy||!caps.modes.includes(m)}
            onClick={()=>{if(m!==mode){reset();setProfile(undefined);choose(m)}}}>{modes[m]}</button>)}
        </div>
        {supported?<Profile key={mode+refresh} mode={mode} generation={generation} profile={profile} busy={busy}
          lock={v=>lock(v?'config':undefined)} change={updateProfile}/>:<p>本机执行不可用。如需发送至工位，请手动选择远程工位。</p>}
      </div>
      <div><h3>建模目标</h3>
        <div className="ntop-choice" role="group" aria-label="建模目标">
          {(['shell_ntop','phase_ntop'] as const).map(s=><button key={s} aria-pressed={s===stage} disabled={busy||!caps.stages.includes(s)}
            onClick={()=>{if(s!==stage){reset();select(s)}}}>{targets[s]}</button>)}
        </div>
        {stage==='shell_ntop'?<>
          <label className="ntop-shell">壳厚 / mm<input name="t_shell_mm" inputMode="decimal" aria-invalid={!target}
            disabled={busy} value={thickness} onChange={e=>{reset();edit(e.target.value)}}/></label>
          <small>开口内外延伸量 η = 0.1 mm。壳厚须大于 0.2 mm。</small>
          {!target&&<p role="alert">请输入大于 0.2 mm 的有限壳厚。</p>}
        </>:<p>只生成芯体，不加外壳和四个开口。</p>}
      </div>
    </div>
    <div className="ntop-check">
      <div className="ntop-buttons"><button data-testid="ntop-check" disabled={!ready} onClick={()=>void run(false)}>检查环境</button>
        <small>只核验引擎与模板，不提交建模。</small></div>
      {check&&<Checked key={check.check_id} check={check} expired={expire}/>}
      {remote&&<p>生成时将发送 {plan.ordered_names.length} 件逆向包（几何与控制场、相位及梯度、端口、映射、来源和公式说明{plan.implicit.requested?'、隐式场':''}）、探针坐标和建模参数。</p>}
      {remote&&check?.transfer_sha256&&!expired&&<label className="st-checkbox">
        <input type="checkbox" data-testid="confirm-transfer" disabled={busy} checked={transfer===check.transfer_sha256}
          onChange={e=>consent(e.target.checked?check.transfer_sha256:undefined)}/>
        确认将上述数据发送至本次工位 · {short(check.transfer_sha256)}</label>}
      {error&&<p role="alert">{error}</p>}{status&&<p role="status">{status}</p>}
      <div className="ntop-buttons"><button className="primary" data-testid="ntop-generate" disabled={!allowed}
        onClick={()=>void run(true)}>选择文件夹并生成</button>
        {!warningOk&&<small>请先确认全部几何警告。</small>}</div>
    </div>
  </div>
}

export function BuildFailure({error}:{error:StudyError}){
  return <p role="alert" className="st-warn">{ntopMessage(error)}</p>
}

export function BuildReceipt({study,receipt:r,template,recheck}:{
  study:Study;receipt:NtopBuildReceipt;template?:string;recheck:(error?:unknown)=>void
}){
  const {probes:p}=r
  const names=r.stage==='phase_ntop'?['Core','CoreFluidA','CoreFluidB']:['Core','Final','FluidA','FluidB','Outer']
  const peaks=[
    ['坐标 / mm',p.max_xyz_mm,p.max_error_rows.xyz],['相位 ΔP / rad',p.max_phase_rad,p.max_error_rows.phase],
    ['梯度 ΔJ（归一化）',p.max_grad_rel,p.max_error_rows.gradient],['表面 ΔF/T',p.max_surface_frac,p.max_error_rows.surface]
  ] as const
  const title=useRef<HTMLHeadingElement>(null)
  useLayoutEffect(()=>{title.current?.focus()},[])
  return <section className="st-summary ntop-receipt" data-testid="ntop-receipt">
    <h3 ref={title} tabIndex={-1}>建模结果已交付 · {modes[r.mode]} · {targets[r.stage]}{r.stage==='shell_ntop'&&' · 壳厚 '+r.t_shell_mm+' mm'}</h3>
    <p>{r.folder_label} · 含 {r.bundle_count} 件逆向包</p>
    <p>引擎 {r.engine_version} · {r.topology} · 模板 {template} {short(r.template_sha256)} · 计划 {short(r.plan_sha256)}</p>
    <dl>
      <div><dt>模型大小 / 字节</dt><dd>{r.model_bytes.toLocaleString('zh-CN')}</dd></div>
      {r.volumes_mm3.map((v,i)=><div key={names[i]}><dt>{names[i]} / mm³</dt><dd title={String(v)}>{format(v,9)}</dd></div>)}
    </dl>
    <p className="st-ok">闭合误差 {format(r.closure_rel*100,8)}%（上限 0.5%） · 探针通过 {p.count} / {p.count}</p>
    <dl>{peaks.map(([name,v,row])=><div key={name}><dt>最大误差 · {name}</dt>
      <dd title={String(v)}>{format(v,8)} <small>行索引 {row}</small></dd></div>)}
      <div><dt>投影诊断</dt><dd>{p.diagnostics?'已提供':'未提供'}</dd></div>
      <div><dt>足点</dt><dd>{p.foot_points?'已提供':'未提供'}</dd></div></dl>
    <details><summary>核对请求与摘要</summary><p>原请求 {r.request_id}</p>
      {([['执行',r.execution_sha256],['计划',r.plan_sha256],['模板',r.template_sha256],['来源',r.provenance_sha256],
        ['回执',r.receipt_sha256],['交付目录',r.tree_sha256]]).map(([k,h])=><p key={k}>{k} <code className="st-hash">{h}</code></p>)}
    </details>
    {r.warnings_zh.map((w,i)=><p className="st-warn" key={i}>{w}</p>)}
    <p>请另行核验流道密封与异机重算。打开目录不会启动 nTop。</p>
    {r.reveal_token?<button onClick={()=>void reveal(study.state.generation,r.reveal_token!).catch(e=>{if(title.current)recheck(e)})}>
      <FolderOpen/>打开所在文件夹</button>:<button onClick={()=>recheck()}>核对上次结果</button>}
  </section>
}

export function NtopRecovery({study,id}:{study:Study;id:string}){
  const {generation,recoveries}=study.state
  const [view,inspect]=useState<NtopRecoverView>()
  const [receipt,saved]=useState(recoveries[id]?.receipt)
  const [profile,setProfile]=useState<NtopProfile>()
  const [action,working]=useState<'inspect'|'fetch'|'cancel'|'reconcile'|'config'>()
  const [error,fail]=useState(''),[status,notify]=useState('')
  const active=useRef(false)
  const code=recoveries[id]?.code
  const local=!!view&&(view.staging==='unverified'||view.state==='completed'||view.state==='publishing'||view.code==='publish_unknown'||
    view.code==='delivery_unverified'||code==='delivery_unverified'||code==='publish_unknown')
  const remote=view?.mode==='remote'&&view.pending&&!local&&['submit_unknown','cancel_unknown','download_pending','save_cancelled',
    'remote_unreachable','credential_required'].includes(view.code??'')
  const ready=!action&&!study.blocked
  const ids=[...new Set([id,...study.pendingBuilds])]
  function close(){
    if(action)return
    if(receipt?.reveal_token)study.recovery(id)
    study.patch({recoveryId:undefined})
  }
  async function run(op:'inspect'|'fetch'|'cancel'|'reconcile'){
    if(active.current||!ready)return
    active.current=true;working(op);fail('');notify('')
    try{
      if(op==='inspect'){
        inspect(undefined);setProfile(undefined)
        const info=await ntopRecover(generation,{request_id:id,action:'inspect'})
        inspect(info)
        if(!info.pending&&info.state!=='completed'&&info.state!=='publishing')study.recovery(id)
        return
      }
      if(!view)return
      const result=await study.run({kind:'ntop_recover',action:op,view})
      if(!result){notify('已取消选择，未下载。');return}
      if(result.type==='ntop_build'){
        inspect(undefined);saved(result.value)
      }
    }catch(e){
      inspect(undefined);setProfile(undefined)
      if(e instanceof StudyError&&e.issue.code==='cancelled')notify('已确认作业取消。')
      else fail(ntopMessage(e))
    }finally{active.current=false;working(undefined)}
  }
  const snap=study.state.snap
  const running=action&&action!=='inspect'&&action!=='config'&&snap?.kind==='ntop_build'&&!snap.settled
  return <Modal label="核对 nTop 建模结果" variant="export" close={close} frozen={!!action}>
    <div className="st-scroll ntop-recovery">
      {ids.length>1?<label>选择原建模请求<select value={id} disabled={!!action} onChange={e=>study.patch({recoveryId:e.target.value})}>
        {ids.map(k=><option key={k}>{k}</option>)}</select></label>:<p>原建模请求　<code>{id}</code></p>}
      {receipt?<BuildReceipt study={study} receipt={receipt} recheck={e=>{
        saved(undefined);study.recheckDelivery(receipt,e)
      }}/>:<>
        <h3>只核对原请求，不重新提交建模</h3>
        {code&&<p className="st-warn">{ntopErrors[code]}（{code}）</p>}
        {!view&&recoveries[id]?.staging&&<p className="st-warn">{stagingMessage(recoveries[id].staging)}</p>}
        <div className="ntop-buttons"><button data-testid="ntop-inspect" disabled={!ready} onClick={()=>void run('inspect')}>核对状态</button>
          <button disabled={!!action} onClick={()=>void study.refreshCaps()}>刷新状态</button>
          <small>先读取本地记录。工位的最终状态须通过原作业核实。</small></div>
        {view&&<>
          <p role="status">{modes[view.mode]} · 记录状态 {phases[view.state]}{view.pending?' · 待核对':''}</p>
          {view.code&&view.code!==code&&<p className="st-warn">{ntopErrors[view.code]}（{view.code}）</p>}
          {view.staging&&<p role="status" className="st-warn">{stagingMessage(view.staging)}</p>}
          {local&&<div className="ntop-buttons"><button className="primary" disabled={!ready} onClick={()=>void run('reconcile')}>复核本地交付</button>
            <small>重新核对原保存目录和全部文件，核验通过后才能打开。</small></div>}
          {remote&&<>
            <p>请使用原工位和当前有效令牌。继续下载只会查找原作业并保存已有输出。</p>
            <Profile mode="remote" generation={generation} profile={profile} busy={!!action}
              lock={v=>working(v?'config':undefined)} change={setProfile}/>
            <div className="ntop-buttons">
              <button className="primary" disabled={!ready||!configured(profile)} onClick={()=>void run('fetch')}>{view.staging?'选择新位置保存原作业':'继续下载保存'}</button>
              {view.code!=='download_pending'&&view.code!=='save_cancelled'&&
                <button className="stop-action" disabled={!ready||!configured(profile)} onClick={()=>void run('cancel')}>撤销工位作业</button>}
            </div>
          </>}
        </>}
      </>}
      {error&&<p role="alert">{error}</p>}
      {running&&study.state.error&&<p role="alert">{study.state.error}</p>}
    </div>
    <div className="st-actions">
      {running?<BuildProgress study={study}/>:<span role="status">{action==='fetch'?'请选择本机保存位置…':action?'正在核对…':status}</span>}
      <button disabled={!!action} onClick={close}>{receipt?'完成':'关闭'}</button>
    </div>
  </Modal>
}
