import {useEffect, useLayoutEffect, useRef, useState} from 'react'
import {CircleCheck, CircleX, FolderOpen} from 'lucide-react'
import {GeometryQuality} from './GeometryQuality'
import {QualificationBadges} from './AdjointStudy'
import {BuildFailure, BuildProgress, BuildReceipt, NtopBuild} from './NtopBuild'
import {message, ntopMessage, recoverable, reveal, StudyError} from './api'
import {canBuild, checks, choiceLabel, format, integer, canPublish, isResearch, researchDigest, samePreview, numberInput, phases, sampleCount, supportsBuild, tracks, warningDigest} from './projection'
import {Modal} from './StudyHistory'
import type {Study} from './state'
import type {Certification, Grid, NtopBuildReceipt, Port, Preview, Receipt, Sample, Source} from './types'

export type ExportTarget={
  certification?:Certification;minWall?:number
  source:Source;label:string;qualification:string;dimension:2|3;shape?:number[]|null;needsDepth?:boolean
}
const checklist=[
  '以 mm 建立右手坐标系，从原点建立外域。按映射核对 x、y、z，二维按声明深度沿 +z 拉伸，保持场不变。',
  '依照 ntop_formula_zh.md 和 ntop_mapping.json 导入相位与梯度图，核对未取模相位、角点、点数及插值设置。',
  '按法向偏置规则构建双壁，检查最薄处和两流道连通。隐式场仅供通过准入的小件建模。',
  '按 ports.csv 在指定面建立矩形开孔，核对中心、切向范围、整面标志和两侧流向。裁切外域、加壳并布置集流腔后，检查两侧隔离、进出口贯通、最小壁厚及泄漏。表中仅含物理开口，壳厚、法兰和集流腔需另行设计。',
  '记录 nTop 版本、导入设置、设计编号及 provenance.json 摘要。分别验证导入结果、实体几何和性能。跨版本兼容性与可制造性仍需实测。'
]
const checkNames={source:'来源',domain:'外域',coordinates:'坐标',fields:'参数场',ports:'开孔'}
const vector=(v:number[])=>v.map(n=>format(n,7)).join(' × ')
const range=(v:number[])=>v.map(n=>format(n,7)).join(' 至 ')
const faces={x_min:'x 最小面',x_max:'x 最大面',y_min:'y 最小面',y_max:'y 最大面',z_min:'z 最小面',z_max:'z 最大面'}
export function PortTable({ports}:{ports:Port[]}){
  return <div className="st-table-wrap"><table>
    <caption>物理开孔 · 中心与范围 / mm</caption>
    <thead><tr>{['开孔','所在面','流向','中心 (x, y, z)','x 范围','y 范围','z 范围','整面'].map(v=><th key={v}>{v}</th>)}</tr></thead>
    <tbody>{ports.map(p=><tr key={p.side+p.role}><th>{p.side} {p.role==='inlet'?'入口':'出口'}</th>
      <td>{faces[p.face]}</td><td>{p.flow.join(', ')}</td><td>{p.center_mm.map(n=>format(n,7)).join(', ')}</td>
      {p.ranges_mm.map((v,i)=><td key={i} title={v.join(' 至 ')}>{range(v)}</td>)}<td>{p.full_face?'是':'否'}</td>
    </tr>)}</tbody>
  </table></div>
}

function Summary({p}:{p:Preview}){
  const stamp=p.stamp
  return <div className="st-summary">
    <div className="st-line"><h3>采样预览 · {p.topology} · {p.dimension}D</h3>
      <span>{stamp.integrity==='result_verified'?'结果归档已核验':'筛选记录已核验，开孔来自模板'}</span></div>
    <div className="st-checks">{(Object.keys(checkNames) as (keyof typeof checkNames)[]).map(k=>
      <span key={k} className={p.checks[k]?'st-ok':'st-warn'}>{p.checks[k]?<CircleCheck/>:<CircleX/>}
        {checkNames[k]}{p.checks[k]?'通过':'未通过'}</span>)}</div>
    {stamp.converged===false&&<p className="st-warn">求解未收敛，仅可核对几何。</p>}
    <p>{[stamp.check&&checks[stamp.check],stamp.track&&tracks[stamp.track]].filter(Boolean).join(' · ')}</p>
    {p.certification&&<>
      <h3>本次采样的资格与交接状态</h3>
      <QualificationBadges cert={p.certification}/>
      <small>此处显示当前采样计划的几何检查，已封存的研究记录保持原状。</small>
    </>}
    <GeometryQuality plan={p}/>
    <dl>
      {p.sample.min_wall_mm!=null&&<div><dt>工艺最小壁厚 / mm</dt><dd>{format(p.sample.min_wall_mm,7)}</dd></div>}
      <div><dt>总采样点</dt><dd>{p.point_count.toLocaleString('zh-CN')}</dd></div>
      <div><dt>实际控制点</dt><dd>{p.control_count.toLocaleString('zh-CN')}</dd></div>
      <div><dt>预计文件体积</dt><dd>{p.estimated_bytes.toLocaleString('zh-CN')} 字节</dd></div>
      <div><dt>外域体积 / mm³</dt><dd>{format(p.envelope_volume_mm3,8)}</dd></div>
      <div><dt>外域尺寸 / mm</dt><dd>{vector(p.domain_mm)}</dd></div>
      <div><dt>深度来源</dt><dd>{p.depth_source==='archive'?'原始归档':'建模拉伸'}</dd></div>
      {p.ranges_mm.map((v,i)=><div key={i}><dt>{'xyz'[i]} 实际采样 / mm</dt><dd title={v.join(' 至 ')}>{range(v)}</dd></div>)}
      <div><dt>胞元长度 L / mm</dt><dd>{range(p.L_range_mm)}</dd></div>
      <div><dt>物理壁厚 t / mm</dt><dd>{range(p.t_range_mm)}</dd></div>
      <div><dt>文件大小</dt><dd>以发布回执为准</dd></div>
    </dl>
    <PortTable ports={p.ports}/>
    <details><summary>来源校验摘要</summary>
      <p>来源 SHA-256　<code className="st-hash">{stamp.source_sha256}</code></p>
      <p>配置 SHA-256　<code className="st-hash">{stamp.config_sha256}</code></p>
      {stamp.result_id&&<p>结果　{stamp.result_id} · <code className="st-hash">{stamp.result_sha256}</code></p>}
      {stamp.metrics_sha256&&<p>指标　<code className="st-hash">{stamp.metrics_sha256}</code></p>}
      <p>采样计划　<code className="st-hash">{p.plan_sha256}</code></p>
    </details>
  </div>
}
export function SavedPackage({receipt,generation}:{receipt:Receipt;generation:number}){
  const [error,fail]=useState('')
  return <div className="st-summary">
    {receipt.watermark&&<p className="st-research"><b>{receipt.watermark}</b> · {receipt.disclaimer_zh}
      <br/>设计拒绝原因 · {receipt.design?.reasons.join('、')}</p>}
    <h3>已发布 {receipt.files.length} 个文件</h3><p>{receipt.folder_label}</p>
    <ul>{receipt.files.map(f=><li key={f.name} title={'SHA-256 '+f.sha256}>{f.name} · {f.bytes.toLocaleString('zh-CN')} 字节 · SHA-256 <code className="st-hash">{f.sha256}</code></li>)}</ul>
    <p>来源记录摘要　<code className="st-hash">{receipt.provenance_sha256}</code></p>
    {receipt.warnings_zh.map((w,i)=><p className="st-warn" key={i}>{w}</p>)}
    {receipt.reveal_token?<button onClick={()=>{fail('');void reveal(generation,receipt.reveal_token!).catch(e=>fail(message(e)))}}>
      <FolderOpen/>打开所在文件夹</button>:<p>请在本次选择的父文件夹内查看。</p>}
    {error&&<p role="alert">{error}</p>}
  </div>
}
export function ResearchNotice({plan}:{plan:Preview}){
  return <div className="st-research">
    <strong>research_unqualified · 设计资格未通过</strong>
    <p>{plan.disclaimer_zh}</p>
    <p>设计拒绝原因</p>
    <ul>{plan.design?.reasons.map((reason,i)=><li key={i}><code>{reason}</code></li>)}</ul>
    <p>离线包保留此水印与免责声明。</p>
  </div>
}

export function NtopDialog({study,target,close}:{study:Study;target:ExportTarget;close:()=>void}){
  return <PlanDialog key={study.state.generation+JSON.stringify(target)} study={study} target={target} close={close}/>
}
function PlanDialog({study,target,close}:{study:Study;target:ExportTarget;close:()=>void}){
  const {dimension,source,shape,certification}=target
  const [counts,change]=useState(()=>[0,1,2].map(i=>String(Math.max(2,shape?.[i]??2))))
  const [extra,include]=useState(false),[implicit,resize]=useState(['','',''])
  const [needDepth,requireDepth]=useState(!!target.needsDepth),[depth,extrude]=useState(''),[wall,setWall]=useState(String(target.minWall??''))
  const [plan,ready]=useState<Preview>(),[receipt,saved]=useState<Receipt>()
  const [modeling,model]=useState(false)
  const [offline,chooseOffline]=useState(false),[second,askAgain]=useState(false),[ack,acknowledge]=useState(false)
  function resetConsent(){askAgain(false);acknowledge(false)}
  const [built,delivered]=useState<{receipt:NtopBuildReceipt;template:string}>()
  const [buildError,showFailure]=useState<StudyError>()
  const [confirmed,confirm]=useState<string>()
  const [error,fail]=useState(''),[status,notify]=useState('')
  const [busy,working]=useState<'preview'|'save'|'check'|'build'|'config'>(),[unknown,block]=useState(false)
  const ticket=useRef(0),active=useRef(false)
  const {caps,snap,generation}=study.state
  const saving=busy==='save',checking=busy==='preview'
  const building=busy==='check'||busy==='build'
  const done=!!receipt||!!built
  const notebook=caps?.ntop_build_v1
  const research=!!plan&&isResearch(plan)
  const researchEnabled=caps?.adjoint?.research_handoff===true&&caps.adjoint.phase_v2===true
  const supports=!research&&(!certification||certification.handoff_if_qc_passes==='ready')&&supportsBuild(notebook)&&!(source.kind==='candidate'&&source.pick.grid==='screening')
  const modeSwitch=useRef<HTMLDivElement>(null)
  const enabled=caps?.features.phase_v2.enabled&&caps.features.phase_qc.enabled
  const max=caps?.limits.max_phase_points
  function invalidate(){
    ticket.current++
    resetConsent();chooseOffline(false)
    ready(undefined);model(false);confirm(undefined);fail('');notify('');showFailure(undefined)
  }
  useLayoutEffect(()=>()=>{ticket.current++},[])
  useEffect(()=>{
    if(!plan?.preview_token||busy)return
    const timer=setTimeout(()=>{invalidate();fail('预览已过期，请重新预览。')},Math.max(0,Date.parse(plan.expires_utc)-Date.now()))
    return ()=>clearTimeout(timer)
  },[plan,busy])
  useLayoutEffect(()=>{if(plan)modeSwitch.current?.focus()},[plan])
  async function preview(){
    if(active.current||!enabled||!max||study.blocked||unknown)return
    invalidate()
    const current=ticket.current
    active.current=true
    working('preview')
    try{
      const grid=(values:string[],limit:number)=>{
        const n=values.map(x=>integer(x,'各轴采样点数',2)) as Grid
        sampleCount(n,'boundaries',3,limit)
        return n
      }
      const sample:Sample={route:'phase_v2',sampling:'boundaries',counts:grid(counts,max),
        ...(wall.trim()?{min_wall_mm:numberInput(wall,'工艺最小壁厚')}:{}),
        ...(needDepth?{extrusion_depth_mm:numberInput(depth,'建模拉伸深度')}:{}),
        ...(extra?{implicit_counts:grid(implicit,caps.limits.max_implicit_points)}:{})}
      if(target.minWall!==undefined&&(sample.min_wall_mm===undefined||sample.min_wall_mm<target.minWall))
        throw Error('工艺最小壁厚不得低于伴随研究约束 '+target.minWall+' mm。')
      notify('正在核验来源和芯体几何…')
      const result=await study.run({kind:'preview',source,sample})
      if(current!==ticket.current)return
      if(result?.type!=='preview')throw Error('预览未完成。')
      const p=result.value
      // The Worker applies the archived minimum when the locked view omits it.
      if(certification){
        if(p.stamp.role!=='candidate'||p.certification?.evidence_sha256.candidate!==certification.evidence_sha256.candidate||
          p.design?.eligible!==certification.design.eligible||p.design?.status!==certification.design.status||
          JSON.stringify(p.design.reasons)!==JSON.stringify(certification.design.reasons))
          throw Error('候选来源或设计资格已变化，请重新打开研究记录。')
      }
      if(p.stamp.role==='candidate'&&source.kind==='candidate'&&source.pick.key.index===1&&
        p.certification?.evidence_sha256.candidate===source.pick.key.row_sha256&&
        sample.min_wall_mm===undefined&&p.sample.min_wall_mm&&p.sample.min_wall_mm>0)
        sample.min_wall_mm=p.sample.min_wall_mm
      if(!samePreview(p,source,sample,dimension,max))throw Error('预览与当前来源或采样不一致，请重新预览。')
      const expectedWarn=await warningDigest(p.plan_sha256,p.warnings_zh)
      const ackDigest=p.export_allowed&&isResearch(p)?await researchDigest(p.plan_sha256):undefined
      if(current!==ticket.current)return
      if(ackDigest&&p.research_acknowledgment_sha256!==ackDigest)throw Error('研究级实验交接摘要不一致，请重新预览。')
      if(p.warning_sha256!==expectedWarn)throw Error('警告摘要与警告内容不一致，请重新预览。')
      ready(p);notify('')
      if(!canPublish(p))fail(p.reason_zh||'质检、预览凭据或文件清单不符合要求，请核对后重新预览。')
      else notify(p.warning_sha256?'请阅读全部警告。':'预览已核验')
    }catch(e){
      if(current!==ticket.current)return
      if(e instanceof StudyError&&e.issue.code==='depth_required'&&dimension===2)requireDepth(true)
      fail(message(e));notify('')
    }finally{active.current=false;working(undefined)}
  }
  const cancellable=checking&&snap?.kind==='preview'&&!snap.settled&&snap.actions.includes('cancel')&&!snap.cancel_requested&&!study.state.control
  function cancel(){
    if(!cancellable)return
    invalidate()
    notify('本次预览已取消，结果将丢弃。')
    void study.control('cancel')
  }
  const allowed=!!plan&&canPublish(plan)&&(!plan.warning_sha256||confirmed===plan.warning_sha256)&&
    !!enabled&&!busy&&!study.blocked&&!unknown&&!modeling&&(!research||researchEnabled&&offline)
  function rejectBuild(e:unknown){
    invalidate()
    if(e instanceof StudyError&&e.requestId&&(e.issue.recovery_code||recoverable(e.issue.code))){
      close();study.patch({recoveryId:e.requestId})
    }else if(e instanceof StudyError&&(e.issue.details||e.issue.staging))showFailure(e)
    else fail(ntopMessage(e))
  }
  async function publish(){
    if(!allowed||!plan||active.current||research&&(!second||!ack))return
    const current=ticket.current
    active.current=true
    working('save');fail('');notify('请选择已有的本地父文件夹…')
    try{
      const acknowledgment=research?await researchDigest(plan.plan_sha256):undefined
      if(current!==ticket.current)return
      resetConsent()
      const result=await study.run({kind:'export',preview:plan,confirmed,research:acknowledgment})
      if(current!==ticket.current)return
      if(!result){notify('已取消选择，未生成文件。');return}
      if(result.type!=='export')throw Error('回执不完整，请核对发布状态。')
      saved(result.value);ready(undefined);notify(research?'研究级离线包已发布':'已发布')
    }catch(e){
      if(current!==ticket.current)return
      if(e instanceof StudyError&&e.issue.code==='publish_unknown')block(true)
      invalidate();fail(message(e))
    }finally{active.current=false;working(undefined)}
  }
  function axes(values:string[],update:(v:string[])=>void,prefix:string){
    return values.map((v,i)=><label key={i}>{prefix}{'xyz'[i]} 点数<input inputMode="numeric" value={v}
      onChange={e=>{invalidate();update(values.map((n,j)=>i===j?e.target.value:n))}}/></label>)
  }
  const progress=saving&&snap?.kind==='export'&&!snap.settled?
    snap.state==='publishing'?'正在发布，完成前请勿关闭':'正在生成，完成前请勿关闭 · '+(snap.progress?.stage_zh||phases[snap.state]):status
  return <Modal label={supports?'导出与 nTop 建模':'导出 nTop 逆向包'} variant="export" close={close} frozen={!!busy}>
    <div className="st-scroll">
      <p><b>{target.label}</b> · {dimension}D{source.kind==='candidate'&&' · '+choiceLabel(source.pick,!!certification||!!plan?.certification)}</p>
      <p className="st-warn">{target.qualification}</p>
      {buildError&&<BuildFailure error={buildError}/>}
      {built?<BuildReceipt study={study} {...built} recheck={e=>{
        close();study.recheckDelivery(built.receipt,e)
      }}/>:receipt?<SavedPackage receipt={receipt} generation={generation}/>:<>
        <fieldset className="st-sampling" disabled={!!busy||unknown}>
          <legend>相位公式包（14 件）· 含边界采样</legend>
          {axes(counts,change,'相位 ')}
          {needDepth&&<label>建模拉伸深度 mm<input name="extrusion_depth_mm" value={depth} inputMode="decimal" onChange={e=>{invalidate();extrude(e.target.value)}}/></label>}
          <label>工艺最小壁厚 mm<input name="min_wall_mm" value={wall} placeholder="可选" inputMode="decimal" onChange={e=>{invalidate();setWall(e.target.value)}}/></label>
          <label className="st-checkbox"><input type="checkbox" name="include_implicit" disabled={!caps?.features.implicit.enabled}
            checked={extra} onChange={e=>{invalidate();include(e.target.checked)}}/>附带预采样隐式场 tpms_implicit.csv（15 件）</label>
          {extra&&axes(implicit,resize,'隐式 ')}
        </fieldset>
        <small>相位图上限 {max?.toLocaleString('zh-CN')} 点。隐式图另计，最多 {caps?.limits.max_implicit_points.toLocaleString('zh-CN')} 点。
          {dimension===2&&'二维场沿 +z 拉伸，热工性能仍为二维结果。'}</small>
        {!enabled&&<p role="alert">当前计算服务不支持相位建模与芯体质检。</p>}
        {plan&&<>
          {research&&plan.watermark==='research_unqualified'&&<>
            <ResearchNotice plan={plan}/>
            {!researchEnabled&&<p role="alert">计算服务未启用研究级实验交接。</p>}
            <label className="st-checkbox"><input type="checkbox" data-testid="research-offline" checked={offline}
              disabled={!!busy||!researchEnabled||!canPublish(plan)}
              onChange={e=>{resetConsent();chooseOffline(e.target.checked)}}/>研究级实验交接（离线 phase_v2 建模包）</label>
          </>}
          {supports&&(canBuild(plan)||modeling)?<div className="ntop-choice ntop-route" ref={modeSwitch} tabIndex={-1} role="group" aria-label="交付内容">
            <button aria-pressed={!modeling} disabled={!!busy} onClick={()=>model(false)}>仅保存逆向包（{plan.ordered_names.length} 件）</button>
            <button data-testid="ntop-build-mode" aria-pressed={modeling} disabled={!!busy} onClick={()=>model(true)}>生成并保存 .ntop（含逆向包）</button>
          </div>:!research&&notebook&&canPublish(plan)&&<p className="st-warn">当前来源或几何证据不满足建模条件，仅可保存逆向包。</p>}
          {modeling?<details><summary>查看采样与几何质检 · {plan.topology} · {plan.ordered_names.length} 件</summary><Summary p={plan}/></details>:<Summary p={plan}/>}
          {!!plan.warnings_zh.length&&<section className="st-warn" aria-label="全部几何警告">
            <h3>全部几何警告（{plan.warnings_zh.length}）</h3>
            <ol>{plan.warnings_zh.map((w,j)=><li key={j}>{w}</li>)}</ol>
            {plan.warning_sha256&&<label className="st-checkbox"><input type="checkbox" data-testid="confirm-warnings"
              disabled={!!busy||!canPublish(plan)} checked={confirmed===plan.warning_sha256}
              onChange={e=>{
                confirm(e.target.checked?plan.warning_sha256!:undefined)
                notify(e.target.checked?'已确认当前方案的全部警告。':'请阅读全部警告。')
              }}/>我已阅读上述全部几何警告并确认导出</label>}
          </section>}
          {modeling&&notebook&&supports&&<NtopBuild key={notebook.policy_sha256} study={study} plan={plan} caps={notebook} confirmed={confirmed} busy={!!busy}
            lock={working} rejected={rejectBuild} done={(receipt,template)=>{invalidate();delivered({receipt,template});notify('已核验并交付')}}/>}
        </>}
      </>}
      {!built&&<details open={!modeling}><summary>nTop 操作者核对清单</summary>
        <ol>{checklist.map((s,i)=><li key={i}>{s}</li>)}</ol></details>}
    </div>
    <div className="st-actions">
      {building&&snap&&!snap.settled?<BuildProgress study={study} checking={busy==='check'}/>:
        error?<span role="alert">{error}</span>:<span role="status">{busy==='build'?'请选择本机保存位置…':busy==='check'?'正在检查环境…':progress}</span>}
      {!busy&&study.blocked&&<button onClick={()=>void study.refreshCaps()}>刷新状态</button>}
      {!done&&!checking&&<button data-testid="ntop-preview" disabled={!!busy||study.blocked||!enabled||unknown} onClick={preview}>检查几何并预览</button>}
      {checking&&<button data-testid="cancel-preview" disabled={!cancellable} onClick={cancel}>取消预览</button>}
      <button disabled={!!busy} onClick={close}>{done?'完成':'关闭'}</button>
      {!done&&!modeling&&<button className="primary" data-testid="ntop-save" disabled={!allowed}
        onClick={()=>research?askAgain(true):void publish()}>{research?'核对研究级交接声明':'选择文件夹并保存'}</button>}
    </div>
    {second&&research&&plan&&<Modal label="再次确认研究级实验交接" close={resetConsent} frozen={!!busy}>
      <div className="st-scroll">
        <ResearchNotice plan={plan}/>
        <p>离线 phase_v2 计划　<code className="st-hash">{plan.plan_sha256}</code></p>
        <label className="st-checkbox"><input type="checkbox" data-testid="research-ack" checked={ack} disabled={!!busy}
          onChange={e=>acknowledge(e.target.checked)}/>我已核对拒绝原因，理解设计资格未通过，仅作离线研究。</label>
      </div>
      <div className="st-actions">
        <button disabled={!!busy} onClick={resetConsent}>返回</button>
        <button className="primary" data-testid="research-save" disabled={!ack||!allowed} onClick={publish}>选择文件夹并保存研究包</button>
      </div>
    </Modal>}
  </Modal>
}
