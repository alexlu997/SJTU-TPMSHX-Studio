import {CalibrationBadge} from '../CalibrationBadge'
import {summaryLabel,qualificationText} from '../calibration'
import {Activity, useLayoutEffect, useRef, useState} from 'react'
import {ArrowLeft, ArrowRight, ArrowUpDown, History, Pause, Square, X} from 'lucide-react'
import {TopBar} from '../TopBar'
import {JobStatus, StopCalculation} from '../StopCalculation'
import type {AppMode, Job} from '../data'
import {message} from './api'
import {viewerTarget,type Study, type Tab} from './state'
import {adjointGoal, diagnosticOnly, canResume, canUse, checks, choiceForLayer, choiceLabel, columns, format, frontOrder, goals, gridInput, labels, layers, methods, pct,
  canCancel, ntopProgress, phases, projectDots, quickValue, rankRows, sameKey, samePick, sameRef, supportsBuild, tasks, tracks, type Layer, type Sort} from './projection'
import {Modal, StudyHistory} from './StudyHistory'
import {QuickDesign, templateNames, type SeedDraft} from './QuickDesign'
import {Optimization} from './Optimization'
import {ParetoChart, pointLabel} from './ParetoChart'
import {AdjointStudy,QualificationBadges} from './AdjointStudy'
import {ControlSlices,DesignViewer,StudyLattice} from './StudyLattice'
import {Paraview} from './Paraview'
import {designIdentity} from './designFields'
import {PortTable, SavedPackage, type ExportTarget} from './NtopDialog'
import type {Base, Detail, Evidence, Load, Metric, Pick, Progress, Row, View} from './types'

type Change=(mode:AppMode)=>void
type Export=(target:ExportTarget)=>void
type Loader=(pick:Pick,detail:Detail)=>Promise<void>
type Promote=(pick:Pick)=>Promise<void>
type Props={
  promote:Promote
  study:Study;change:Change;activity?:'running'|'paused'|'reading';job?:Job;control:(action:'pause'|'cancel')=>void
  seed:SeedDraft;base:()=>Promise<Base>;load:Loader;ntop:Export;reconnect:()=>void;offline:string;applying:boolean
}
const owners={idle:'就绪',run:'工作台计算中',run_paused:'工作台已暂停',sweep:'扫描中',study:'研究进行中',
  publishing:'正在发布',closing:'正在关闭',recovering:'正在核对任务'}
function progressText(p:Progress){
  return [p.n_evaluated!=null&&'已评估 '+p.n_evaluated+(p.design_budget?'/'+p.design_budget:''),
    p.n_usable!=null&&'可用 '+p.n_usable,p.n_failed!=null&&'失败 '+p.n_failed,p.n_pareto!=null&&'前沿 '+p.n_pareto,
    p.elapsed_s!=null&&'用时 '+format(p.elapsed_s)+' 秒',p.eta_s!=null&&'预计剩余 '+format(p.eta_s)+' 秒'].filter(Boolean).join(' · ')
}
export function StudyBar({study,back}:{study:Study;back?:()=>void}){
  const {snap:s,pending,control,caps,live}=study.state
  const kind=pending??s?.kind
  const notebook=kind==='ntop_check'||kind==='ntop_build'
  const beat=study.beat
  const counts=beat?'已接受 '+beat.accepted_steps+'/'+beat.max_steps+' 步 · 已评估 '+beat.evaluations+'/'+beat.max_evaluations+' 次':''
  const p=!notebook&&s?.progress&&'conditions_visible' in s.progress?s.progress:null
  const stage=notebook&&s?ntopProgress(s):(control==='cancel'||s?.cancel_requested)&&!s?.settled?'正在停止':
    (control==='pause'||s?.pause_requested)&&!s?.settled?beat?'等待安全检查点':'正在暂停':
    s&&!s.settled&&s.state==='running'&&(p||beat)?beat?.message_zh??p?.stage_zh:
    s?phases[s.state]:pending?'正在提交':caps?owners[caps.owner]:'正在读取能力…'
  const label=[kind&&tasks[kind],stage].filter(Boolean).join(' · ')
  return <div className={'st-bar'+(back?' st-global':'')}>
    <strong role="status" title={label}>{label}</strong>
    {study.busy&&<progress aria-label="任务进度" max="100" value={beat?.percent??p?.percent??undefined}/>}
    <span title={counts||(p?progressText(p):undefined)}>{counts||(p?progressText(p):!study.busy&&caps?.owner==='idle'?'本地研究 · 结果与普通运行分开保存':'')}</span>
    {!!study.pendingBuilds.length&&<button data-testid="ntop-pending" disabled={study.busy}
      onClick={()=>study.patch({recoveryId:study.pendingBuilds[0]})}>核对建模结果（{study.pendingBuilds.length}）</button>}
    {!study.busy&&(notebook||!!study.pendingBuilds.length)&&<button onClick={()=>void study.refreshCaps()}>刷新状态</button>}
    {!notebook&&s&&!s.settled&&s.actions.includes('pause')&&<button disabled={!!control||s.pause_requested||s.cancel_requested}
      onClick={()=>void study.control('pause')}><Pause/>暂停</button>}
    {s&&(notebook?canCancel(s):!s.settled&&s.actions.includes('cancel'))&&<button className="stop-action" disabled={control==='cancel'||s.cancel_requested}
      onClick={()=>void study.control('cancel')}><Square/>{notebook?kind==='ntop_check'?'取消检查':'取消建模':'停止'}</button>}
    {back&&study.busy||(!live&&!notebook&&(study.busy||s?.result?.type==='record'))?<button onClick={back??study.returnToTask}>返回任务<ArrowRight/></button>:null}
  </div>
}

function Status({row}:{row:Row}){
  const m=row.mark
  const status=row.status==='completed'?m.feasible===null?'未设约束':m.feasible?'可行':'不可行':
    {failed:'求解失败',rejected:'预筛拒绝',partial:'未完成'}[row.status]
  return <span className={m.check==='flipped'||row.status!=='completed'?'st-warn':m.feasible?'st-ok':''}>
    {[status,m.check&&checks[m.check],m.recommended&&(m.formal_eligible?'正式推荐':m.exploration_eligible?'探索推荐':'推荐待核验'),
      m.coarse_front&&'粗网格前沿',m.verified_front&&'复核前沿',m.formal_front&&'正式前沿',
      '正式资格'+qualificationText(m.formal_eligible),'探索资格'+qualificationText(m.exploration_eligible),
      ...new Set(row.calibration?.map(item=>summaryLabel(item.calibration_evidence)))].filter(Boolean).join(' · ')}
  </span>
}
function Tags({row}:{row:Row}){
  if(row.status!=='completed'||!row.mark.feasible||!row.rank)return null
  return <span className="st-tags">{row.rank.best&&<b>首选</b>}
    {row.rank.tags.map(tag=>quickValue(row,tag==='min-V'?'volume':tag==='min-wt'?'mass':'dp_hot')!=null&&<b key={tag}>{labels[tag]}</b>)}</span>
}
const measure=(row:Row,k:Sort)=>{
  const v=quickValue(row,k)
  return v==null?'无有效值':format(k.startsWith('dp_')?v*100:v)
}
function QuickTable({view,study,loadingRows}:{view:View;study:Study;loadingRows?:boolean}){
  const [sort,by]=useState<Sort>('volume'),[desc,reverse]=useState(false),[only,filter]=useState(false)
  const rows=rankRows(view.rows.items,sort,desc).filter(row=>!only||row.mark.feasible)
  const selected=study.reading.selected
  return <>
    <div className="st-line st-padded">
      <b>{view.partial?'搜索未完成':'全工况可行'} · {view.counts.feasible??'—'} / {view.counts.total}
        {loadingRows&&` · 正在加载其余构型（已载入 ${view.rows.items.length} / ${view.counts.total}）…`}</b>
      <label className="st-checkbox"><input type="checkbox" checked={only} onChange={e=>filter(e.target.checked)}/>仅看可行</label>
    </div>
    <div className="st-table-wrap st-fill">
      <table aria-label="选型构型">
        <thead><tr><th>构型 · 原行号</th>
          {(Object.keys(columns) as Sort[]).map(k=><th key={k} aria-sort={sort===k?desc?'descending':'ascending':'none'}>
            <button onClick={()=>{reverse(k===sort&&!desc);by(k)}}>{columns[k]}<ArrowUpDown/></button></th>)}
          <th>尺寸 / mm</th><th>状态与原因</th>
        </tr></thead>
        <tbody>{rows.map(r=><tr key={r.key.index} aria-selected={!!selected&&sameKey(selected,r.key)}
          onClick={()=>{if(!study.state.opening)void study.select(r.key)}}>
          <th><button disabled={study.state.opening} title={r.label_zh} onClick={e=>{e.stopPropagation();if(!study.state.opening)void study.select(r.key)}}>{r.label_zh} · #{r.key.index}</button>
            {!view.partial&&<Tags row={r}/>}</th>
          {(Object.keys(columns) as Sort[]).map(k=><td key={k}>{measure(r,k)}</td>)}
          <td>{r.domain_mm?.map(x=>format(x)).join(' × ')??'无有效值'}</td>
          <td><Status row={r}/>{r.reason_zh&&<p>{r.reason_zh}</p>}</td>
        </tr>)}</tbody>
      </table>
      {!rows.length&&<p className="st-padded">{only?'没有满足全部工况的构型，请取消筛选查看拒绝原因。':'没有可显示的构型。'}</p>}
    </div>
  </>
}
const layerName=(layer:Layer,continuous:boolean)=>continuous?layer==='fine'?'连续场精网格':'连续场粗网格':layers[layer]
function OptimizationResults({view,study,loadingRows}:{view:View;study:Study;loadingRows?:boolean}){
  const [layer,chooseLayer]=useState<Layer>('raw')
  const cont=view.item.family==='continuous',axes=view.axes
  const points=projectDots(view.points,layer)
  const rows=new Map(view.rows.items.map(r=>[r.key.index,r]))
  const keys=new Map(view.points.map(p=>[p.key.index,p.key]))
  const selected=study.reading.selected?.index
  const select=(index:number)=>{if(study.state.opening)return;const k=keys.get(index);if(k)void study.select(k,layer)}
  const order=frontOrder(view,layer)
  return <>
    <div className="st-line st-padded">
      <div className="st-layer" role="group" aria-label="证据层">
        {(Object.keys(layers) as Layer[]).map(k=>cont&&k==='rounded'?null:
          <button key={k} aria-pressed={k===layer} onClick={()=>{
            if(k===layer)return
            chooseLayer(k)
            if(study.reading.selected)void study.select(study.reading.selected,k)
          }}>
            {layerName(k,cont)}</button>)}
      </div>
      <small>已核查 {view.counts.checked} · {view.coverage?{none:'未核查',partial:'部分覆盖',complete:'全部覆盖'}[view.coverage]:'无覆盖数据'}
        {view.verified_scope&&'，仅限已查子集'}
        {loadingRows&&` · 正在加载明细（${view.rows.items.length}/${view.counts.total}）…`}</small>
    </div>
    <div className="st-scroll st-plot-area">
      {axes&&<ParetoChart key={layer} layerLabel={layerName(layer,cont)} points={points} order={order} axes={axes} selected={selected} choose={select}/>}
      <div className="st-table-wrap"><table aria-label="优化点">
        <thead><tr><th>原行号</th>{axes?.map(a=><th key={a.key}>{a.label_zh} / {a.unit}</th>)}<th>状态与证据</th></tr></thead>
        <tbody>{points.map(p=>{
          const row=rows.get(p.index)
          return <tr key={p.index} aria-selected={p.index===selected} onClick={()=>select(p.index)}>
            <th><button disabled={study.state.opening} onClick={e=>{e.stopPropagation();select(p.index)}}>方案 {p.index}</button></th>
            {axes&&<><td title={String(p.xy?.x??'')}>{format(p.xy?.x,7)}</td><td title={String(p.xy?.y??'')}>{format(p.xy?.y,7)}</td></>}
            <td>{pointLabel(p)}{row&&<div><Status row={row}/></div>}{row?.reason_zh&&<p>{row.reason_zh}</p>}</td>
          </tr>
        })}</tbody>
      </table></div>
      {!points.length&&<p>本次研究没有可用样本。请核对阶段和工况提示。</p>}
    </div>
  </>
}
function StudyResult({study,tab}:{study:Study;tab:Tab}){
  const {snap,live,opening}=study.state
  const reading=study.state[tab],v=reading.view,loadingRows=!!reading.loadingRows
  const p=snap?.progress&&'conditions_visible' in snap.progress?snap.progress:null
  if(live&&study.busy&&(study.beat||study.state.liveAdjoint||snap?.kind==='adjoint'))
    return <div className="st-pane st-results"><AdjointStudy study={study}/></div>
  if(live&&study.busy)return <div className="st-pane st-scroll st-padded" role="status">
    <h2>{p?.stage_zh??'正在准备任务…'}</h2>
    {p&&<><p>{progressText(p)}</p>
      {p.conditions_visible.map(c=><p key={c.condition_id}>工况 {c.condition_id} · {c.stage_zh} · {c.status_zh}</p>)}
      {p.axes&&<ParetoChart axes={p.axes} order={[]} points={p.points.map(x=>({...x,checked:false,flipped:false}))}/>}
      {!!p.points.length&&<p>实时点仅供查看，完成后可打开证据。</p>}
    </>}
    {snap?.warnings_zh.map((w,i)=><p key={i}>{w}</p>)}
    {v&&<button onClick={()=>study.patch({live:false})}>查看上一份记录</button>}
  </div>
  if(!v)return <div className="st-pane st-empty">
    <h2>{opening?'正在核对研究记录…':tab==='quick'?'按工况筛选构型':'比较优化方案'}</h2>
    {tab==='quick'?<>
      <p>带入工作台或手填入口温度、绝对压力和总质量流量。每个工况只设一个目标。</p>
      <dl><dt>入口条件</dt><dd>K、Pa、kg/s</dd><dt>换热量或热侧温降</dt><dd>W 或 K</dd><dt>两侧压降上限</dt><dd>各自入口压力的百分比</dd></dl>
      <p>搜索完成后，按体积、质量和两侧相对压降比较。选择具体一行做三维复核。</p>
    </>:<>
      <p>先带入已应用的工作台基准。同一研究使用一种拓扑，条件与求解设置随研究保存。</p>
      <dl><dt>参数化 3D</dt><dd>外域 m、胞元与壁厚 mm、窗口分数</dd><dt>连续梯度场</dt><dd>XY 或 XYZ 控制点、L 与 t 范围 mm</dd>
        <dt>伴随优化</dt><dd>代理迭代与原网格官方复算，限制双侧压降</dd>
        <dt>约束</dt><dd>双侧压降 Pa、换热下限 W</dd></dl>
      <p>研究完成后，在图表或点表中选择方案，核对各工况的指标与裕量。</p>
    </>}
  </div>
  const c=v.counts
  return <div className="st-pane st-results" aria-busy={opening||loadingRows}>
    <div className="st-results-head">
      <div className="st-line">
        <h2 title={v.item.label_zh}>{v.item.label_zh}</h2>
        <select value={v.attempt_id} aria-label="当前尝试" disabled={opening} onChange={e=>void study.open(v.item,e.target.value)}>
          {v.attempts.map(a=><option key={a.attempt_id} value={a.attempt_id}>{tasks[a.kind]} · {a.attempt_id.slice(0,8)} · {phases[a.state]}</option>)}
        </select>
      </div>
      <p>版本 {v.item.revision} · {phases[v.attempt_state]}{v.partial&&v.item.family!=='adjoint'&&' · 搜索未完成'}
        {v.item.integrity!=='valid'&&' · 证据待核验'}
        {v.item.mode&&' · '+(v.item.mode==='adjoint_q_dp'?adjointGoal:goals[v.item.mode])}{v.track&&' · '+tracks[v.track]}
        {v.input&&v.input.kind!=='quick'&&' · '+v.input.topology+' · 基准版本 '+v.input.base.revision}</p>
      <p>{v.physics_label}{v.read_only&&' · 只读，不能续算或复核'}
        {v.input?.kind==='quick'&&(v.input.mode==='full_3d'?' · 全三维实算':' · 均匀胞元筛选')}</p>
      {v.smoothness&&<p data-testid="gradient-policy">空间平滑梯度上限（mm/mm）· L {v.smoothness.max_grad_L??'未设'} · t {v.smoothness.max_grad_t??'未设'} · {v.proposal_policy}</p>}
      {v.search&&<p>{methods[v.search.method]??v.search.method} · 种子 {v.search.seed} · 已评估 {c.total}/{v.search.n_init+v.search.n_iter*v.search.q_batch}
        {' · 可用 '+c.usable+' · 失败 '+c.failed+' · 原始粗网格前沿 '+c.front}</p>}
      {loadingRows&&<p role="status">正在分页加载已核验构型（已加载 {v.rows.items.length} / {c.total}）…</p>}
      {v.warnings_zh.map((w,i)=><p className="st-warn" key={i}>{w}</p>)}
      {canResume(v)&&<button disabled={study.blocked||v.item.family==='adjoint'&&!study.state.caps?.adjoint?.enabled} onClick={()=>void study.submit({kind:'resume',ref:v.ref!})}>继续优化</button>}
    </div>
    {v.item.family==='adjoint'?<AdjointStudy key={v.attempt_id+v.projection_ref.evidence_sha256} study={study} view={v}/>:
      tab==='quick'?<QuickTable view={v} study={study} loadingRows={loadingRows}/>:<OptimizationResults key={v.attempt_id} view={v} study={study} loadingRows={loadingRows}/>}
  </div>
}

export function MetricList({items,rounded=[]}:{items:Metric[];rounded?:Metric[]}){
  const params=new Map(rounded.map(m=>[m.key,m]))
  const all=[...items,...rounded.filter(m=>!items.some(p=>p.key===m.key))]
  return <dl className="st-metrics">{all.map((m,i)=>{
    const after=params.get(m.key)
    return <div key={i}><dt>{m.label_zh} {m.unit}</dt><dd title={String(m.value??'')}>
      {format(m.value,7)}{after&&' → '+format(after.value,7)}
    </dd>
      {(m.limit!=null||m.residual!=null)&&<small>限值 {format(m.limit)} {m.unit} · 相对约束残差（无量纲）{format(m.residual)}</small>}
      {m.reason_zh&&<small className="st-warn">{m.reason_zh}</small>}
    </div>
  })}</dl>
}
export function EvidenceList({items,official=false}:{items:Evidence[];official?:boolean}){
  return <>{items.map((e,i)=><div key={i} className="st-group">
    <h3>{choiceLabel(e,official)}</h3>
    <small>{e.shape?.join(' × ')} · {e.eligible===null?'原生设计资格未定':e.eligible?'原生设计资格通过':'原生设计资格未通过'}</small>
    {e.calibration_evidence&&<CalibrationBadge calibration_evidence={e.calibration_evidence}
      exploration_eligible={e.exploration_eligible} formal_eligible={e.eligible}/>}
    <MetricList items={e.metrics}/>
    {e.reasons_zh.map((s,j)=><p key={j} className="st-warn">{s}</p>)}
  </div>)}</>
}
const matches=(e:Evidence,p:Pick)=>e.grid===p.grid&&e.variant===p.variant&&e.condition_id===p.condition_id
export function qualification(d:Detail,p:Pick){
  if(d.row.source==='official'){
    const cert=d.certification
    return d.row.label_zh+' · '+(cert?.design.eligible?'设计资格通过，交接前须复核几何。':
      '设计资格未通过 · '+(cert?.design.reasons.join('、')||'证据待核实'))
  }
  const m=d.row.mark
  if(p.grid==='screening')return '筛选构型，未做三维复核。端口由研究模板生成。'
  if(m.check==='flipped')return '复核未通过，请检查翻转原因。'
  return [m.check?checks[m.check]:'未核查',p.grid==='coarse'?'粗网格构型':'精网格构型','不代表实验验证'].join(' · ')
}
function Candidate({study,load,ntop,close,promote}:{study:Study;promote:Promote;load:Loader;ntop:Export;close:()=>void}){
  const v=study.reading.view!,d=study.reading.detail
  const [option,setOption]=useState<number>(),[coarse,setCoarse]=useState(''),[fine,setFine]=useState('')
  const [error,fail]=useState(''),[loading,wait]=useState(false)
  const features=study.state.caps!.features
  if(!d)return <p role="status">正在核验方案…</p>
  const {row}=d,m=row.mark
  const quick=v.item.family==='quick',continuous=v.item.family==='continuous',adjoint=v.item.family==='adjoint'
  const feature=quick?features.quick_verify:continuous?features.continuous_fine:features.fine
  const index=option??choiceForLayer(d.choices,study.reading.layer,continuous)
  const choice=d.choices[index],pick=choice?.pick
  const layer=pick?(pick.grid==='fine'?'fine':pick.variant==='rounded'?'rounded':'raw'):study.reading.layer??'raw'
  const dot=v.points.find(p=>sameKey(p.key,row.key))
  const layerLabel=layerName(layer,continuous)
  const enabled=canUse(v)&&row.status==='completed'
  const ready=enabled&&!study.blocked&&!loading
  const verify=!adjoint&&!v.read_only&&!v.item.read_only&&!d.read_only&&feature.enabled&&d.verify.enabled&&(quick?m.feasible:sameRef(v.ref,v.item.head)&&(continuous||v.recommendation_revision!=null))
  const evidence=pick&&d.metrics.find(e=>matches(e,pick))
  const template=v.input?.kind==='quick'?v.input.port_template:v.input?.kind==='parametric'?v.input.parametric_space.port_template:null
  function check(){
    try{
      fail('')
      const grid=gridInput(fine,continuous)
      void study.submit(quick?{kind:'quick_verify',key:row.key,coarse_grid:gridInput(coarse),fine_grid:grid}:
        {kind:'fine',key:row.key,recommendation_revision:continuous?null:v.recommendation_revision,fine_grid:grid})
    }catch(e){fail(message(e))}
  }
  function exportPoint(){
    const sourceBase=v.input&&'base' in v.input?v.input.base.config:undefined
    const two=evidence?.shape?evidence.shape[2]===1:sourceBase?.solver.Nz===1&&pick.grid!=='fine'
    ntop({source:{kind:'candidate',pick},certification:d?.certification,
      minWall:v.input?.kind==='adjoint'?v.input.adjoint.min_wall_mm:undefined,dimension:two?2:3,shape:d?.quality?.counts??evidence?.shape,
      needsDepth:two&&!!sourceBase&&!sourceBase.geometry.Lz_m,
      label:row.label_zh+' · 行 '+row.key.index+' · 版本 '+v.item.revision,qualification:qualification(d!,pick)})
  }
  return <>
    <div className="st-line"><h2>{row.label_zh} · 行 {row.key.index}</h2>
      <button aria-label="关闭候选详情" onClick={close}><X/></button></div>
    {adjoint&&d.certification?<QualificationBadges cert={d.certification}/>:quick?<Status row={row}/>:<p>{layerLabel} · {dot?pointLabel(projectDots([dot],layer)[0]):'此层无有效值'}</p>}
    <p>{d.physics_label}{d.read_only&&' · 只读'}</p>
    {d.quality&&<details><summary>求解后几何检查 · {d.quality.counts.join(' × ')} 点</summary>
      <p>工艺最小壁厚 {format(d.quality.sample.min_wall_mm)} mm</p>
      <p>质检 SHA-256　<code className="st-hash">{d.quality.qc_sha256}</code></p>
    </details>}
    {Object.entries(d.smoothness_checks??{}).map(([field,x])=><section key={field} data-testid="gradient-check">
      <h3>{field} 梯度 · {x.feasible?'可行':'不可行'}</h3>
      <p>最大邻边斜率 {x.max_edge_slope} · 梯度上界 {x.grad_upper} · 限值 {x.limit} mm/mm</p>
      <p>最差区间 [{x.worst_span.join(', ')}] · 缩放系数 {x.reduction_factor}</p>
    </section>)}
    {!v.partial&&<Tags row={row}/>}
    <p>{row.topology} · {row.domain_mm?.map(n=>format(n)).join(' × ')??'尺寸无有效值'} mm</p>
    {quick&&<p>胞元 {format(row.L_mm)} mm · 壁厚 {format(row.t_mm)} mm</p>}
    {template&&<p>研究端口 · {templateNames[template.kind]}</p>}
    {row.reason_zh&&<p className="st-warn">{row.reason_zh}</p>}
    {d.flip_reasons_zh.map((r,i)=><p key={i} className="st-warn">翻转原因 · {r}</p>)}
    {d.warnings_zh.map((r,i)=><p key={i} className="st-warn">{r}</p>)}
    {!!d.choices.length&&<div className="st-group st-stack">
      <label>操作所用证据<select value={index} onChange={e=>{fail('');setOption(+e.target.value)}}>
        {!choice&&<option value={-1} disabled>此层无证据，请明确选择</option>}
        {d.choices.map((c,i)=><option key={i} value={i}>{choiceLabel(c.pick,adjoint)}</option>)}
      </select></label>
      {choice&&<><small>{qualification(d,pick)}{evidence?.shape&&<> · <span className="st-nowrap">{evidence.shape.join(' × ')}</span></>}</small>
      {pick.grid!=='screening'&&study.state.caps?.adjoint?.readonly_design&&
        <button className="primary" disabled={!enabled||!evidence?.result_id||choice.read?.enabled===false||study.state.opening}
          onClick={()=>{
            try{void study.previewDesign([viewerTarget(d,pick)])}catch(e){fail(message(e))}
          }}>只读预览热场与晶格</button>}
      <button disabled={!ready||!choice.load.enabled} onClick={async()=>{
        wait(true);fail('')
        try{await load(pick,d)}catch(e){fail(message(e))}finally{wait(false)}
      }}>{quick?'载入工作台做 3D 复核':adjoint?'载入工作台与导出 VTR':'载入到工作台'}</button>
      {!choice.load.enabled&&<small>{choice.load.reason_zh}</small>}
      <button data-report-candidate disabled={!ready||!choice.load.enabled}
        onClick={()=>{wait(true);fail('');void promote(pick).catch(e=>fail(String(e))).finally(()=>wait(false))}}>发送到报告</button>
      {(!adjoint||row.role==='candidate')&&<button data-export-ntop disabled={!ready||!choice.export.enabled||!features.ntop.enabled||!features.phase_v2.enabled||!features.phase_qc.enabled} onClick={exportPoint}>
        {adjoint?'运行几何检查与交接':supportsBuild(study.state.caps?.ntop_build_v1)&&pick.grid!=='screening'?'导出与 nTop 建模':'导出 nTop 逆向包'}</button>}
      {adjoint&&study.state.editorBinding&&samePick(study.state.editorBinding.source.pick,pick)&&
        <ControlSlices binding={study.state.editorBinding}/>}
      {adjoint&&study.busy&&<small>求解期间可只读浏览。载入与导出需等待当前任务结束。</small>}
      {(!features.ntop.enabled||!choice.export.enabled)&&<small>{features.ntop.reason_zh||choice.export.reason_zh}</small>}
      </>}
    </div>}
    <div className="st-group st-stack">
      {verify&&<>
        {quick&&<label>粗网格（可选）<input value={coarse} placeholder="nx × ny × nz" onChange={e=>setCoarse(e.target.value)}/></label>}
        <label>精网格{continuous?'（严格加密，必填）':'（可选）'}<input value={fine} placeholder="nx × ny × nz" onChange={e=>setFine(e.target.value)}/></label>
      </>}
      {!adjoint&&<button className="primary" disabled={!ready||!verify} onClick={check}>
        {quick?'直接 3D 复核（选中行）':continuous?'连续场三维复算':'触发 3D 精细复核'}
      </button>}
      {!adjoint&&!verify&&<small>{feature.reason_zh||d.verify.reason_zh||'请打开当前有效版本，选择可复核的方案。'}</small>}
      {error&&<p role="alert">{error}</p>}
      {study.state.error&&<p role="alert">{study.state.error}</p>}
    </div>
    {d.params.length>0&&<><h3>{d.rounded_params.length?'参数 · 原始 → 取整':'设计参数'}</h3><MetricList items={d.params} rounded={d.rounded_params}/></>}
    {d.low_re_share.some(n=>n!=null)&&<p>低 Re 热份额 A / B　{d.low_re_share.map(pct).join(' / ')}</p>}
    <EvidenceList items={d.metrics} official={adjoint}/>
  </>
}

export function LockedDesign({promote,load,detail,change,exit,ntop,reason,generation,mesh,build,fields,qcRevision}:{
  promote:Promote
  generation:number;mesh:boolean;fields:boolean;qcRevision?:string;build:boolean;load:Load&{mode:'locked'};detail:Detail;change:Change;exit:()=>void;ntop:Export;reason?:string
}){
  const [sending,send]=useState(false),[reportError,reportFail]=useState('')
  const {pick,label}=load.source
  const availability=detail.choices.find(c=>samePick(c.pick,pick))?.export
  return <div className="st-locked">
    <TopBar mode="workbench" change={change}><h2>研究构型 · 已锁定</h2><div className="grow"/>
      <button onClick={exit}><ArrowLeft/>退出并恢复草稿</button></TopBar>
    <div className="st-scroll st-locked-body">
      <h2>{label} · {choiceLabel(pick,!!detail.certification)}</h2>
      <p>只读研究构型 · 版本 {pick.key.ref.revision} · 原行 {pick.key.index}。原草稿已保留。</p>
      <p>{load.topology} · 尺寸 {load.domain_mm.join(' × ')} mm · 网格 {load.shape.join(' × ')}</p>
      <p>胞元长度 {load.L_range_mm.join(' 至 ')} mm · 壁厚 {load.t_range_mm.join(' 至 ')} mm</p>
      {load.warnings_zh.map((w,i)=><p className="st-warn" key={i}>{w}</p>)}
      <button data-report-locked disabled={sending} onClick={()=>{send(true);reportFail('');void promote(pick).catch(e=>reportFail(String(e))).finally(()=>send(false))}}>发送到报告</button>
      {reportError&&<p role="alert">{reportError}</p>}
      {detail.certification&&<><QualificationBadges cert={detail.certification}/><ControlSlices binding={load}/></>}
      {(!detail.certification||detail.row.role==='candidate')&&<button className="primary" disabled={!!reason||!availability?.enabled} onClick={()=>ntop({
        source:{kind:'candidate',pick},certification:detail.certification,label:label+' · 版本 '+pick.key.ref.revision,qualification:qualification(detail,pick),
        dimension:load.shape[2]===1?2:3,shape:detail.quality?.counts??load.shape,minWall:detail.quality?.sample.min_wall_mm
      })}>{detail.certification?'运行几何检查与交接':build&&pick.grid!=='screening'?'导出与 nTop 建模':'导出 nTop 逆向包'}</button>}
      <p>{reason??availability?.reason_zh}</p>
      {fields&&load.result_id&&<Paraview key={load.study_token} generation={generation} is3D={load.shape[2]>1}
        official={detail.row.role} diagnostic_only={detail.certification&&diagnosticOnly(detail.certification,detail.row.role)}
        source={{kind:'study',...designIdentity(load),expected_result_id:load.result_id}}/>}
      {pick.grid==='screening'&&(!mesh||load.shape[2]<=1)&&<p>筛选结果没有三维求解场</p>}
      {mesh&&load.shape[2]>1&&<StudyLattice fields={fields} qcRevision={qcRevision} key={generation+load.study_token} load={load} generation={generation}
        reload={()=>{exit();change('study')}}/>}
      <PortTable ports={load.ports}/><EvidenceList items={detail.metrics} official={!!detail.certification}/>
    </div>
  </div>
}

export function StudyWorkspace({promote,study,change,activity,job,control,seed,base,load,ntop,reconnect,offline,applying}:Props){
  const {caps,error,tab,recovered,live}=study.state
  const previous=useRef(caps)
  if(caps)previous.current=caps
  const inputs=caps??previous.current
  const [history,show]=useState(false),[result,showResult]=useState(false)
  const [wide,resize]=useState(()=>matchMedia('(min-width: 1240px)').matches)
  const trigger=useRef<HTMLElement|null>(null)
  const selected=study.reading.selected
  useLayoutEffect(()=>{
    const query=matchMedia('(min-width: 1240px)')
    const update=()=>resize(query.matches)
    update();query.addEventListener('change',update)
    return ()=>query.removeEventListener('change',update)
  },[])
  useLayoutEffect(()=>{
    if(selected){
      if(document.activeElement instanceof HTMLElement&&!document.activeElement.closest('.st-detail'))trigger.current=document.activeElement
      if(wide)document.querySelector<HTMLElement>('.st-detail')?.focus({preventScroll:true})
    }
  },[selected,wide])
  useLayoutEffect(()=>{if(study.reading.view||live)showResult(true)},[study.reading.view,live])
  const close=()=>{void study.select();trigger.current?.focus({preventScroll:true})}
  const hasDetail=!!selected&&!live&&!!caps
  const detail=hasDetail&&<div className="st-pane st-scroll st-detail" tabIndex={-1}
    onKeyDown={e=>{if(e.key==='Escape'){e.preventDefault();close()}}}>
    <Candidate promote={promote} key={selected.row_sha256+selected.index+study.reading.layer} study={study} load={load} ntop={ntop} close={close}/>
  </div>
  const tabs:Tab[]=['quick','optimization']
  return <div className="st-workspace" inert={applying}>
    {study.visible&&<TopBar mode="study" change={change} activity={activity}>
      <div className="grow"/>
      {activity==='running'&&job?<div className="job-bar"><JobStatus job={job}/><StopCalculation job={job} control={control}/></div>:
        <small role="status">{offline?'已离线':study.busy?'本地任务运行中':caps?owners[caps.owner]:'正在读取能力…'}</small>}
      {offline&&<button onClick={reconnect}>重新连接</button>}
    </TopBar>}
    <div className="st-nav">
      {tabs.map(t=><button key={t} aria-pressed={tab===t} onClick={()=>study.switchTab(t)}>{t==='quick'?'快速选型':'多目标优化'}</button>)}
      <div className="grow"/><button className="st-mobile" onClick={()=>showResult(!result)}>{result?'编辑输入':'查看结果'}</button>
      <button disabled={!caps} onClick={()=>{show(true);void study.history()}}><History/>研究记录</button>
    </div>
    <StudyBar study={study}/>
    {study.state.viewerSelection&&<DesignViewer key={study.state.viewerSelection.viewerEpoch} study={study}
      controls={study.busy&&<StudyBar study={study}/>}/>}
    {history&&<StudyHistory study={study} close={()=>show(false)}/>}
    {hasDetail&&!wide&&<Modal label="候选详情" close={close} variant="drawer">{detail}</Modal>}
    {error&&<div className="st-alert" role="alert"><span>{error}</span>
      <button onClick={()=>{study.patch({error:''});void study.refreshCaps()}}>刷新状态</button>
      <button aria-label="关闭提示" onClick={()=>study.patch({error:''})}><X/></button>
    </div>}
    <div className={'st-body'+(hasDetail&&wide?' st-expanded':'')+(result?' st-show-results':'')}>
      <div className="st-inputs">
        {inputs?.defaults?<>
          <Activity mode={tab==='quick'?'visible':'hidden'}><QuickDesign study={study} caps={inputs} seed={seed} base={base}/></Activity>
          <Activity mode={tab==='optimization'?'visible':'hidden'}><Optimization study={study} caps={inputs} base={base} seed={seed}/></Activity>
        </>:<div className="st-pane st-padded"><p>{offline||caps?.features.quick.reason_zh||'尚未取得后端默认输入，请刷新状态。'}</p>
          <button onClick={()=>void study.refreshCaps()}>刷新状态</button></div>}
      </div>
      <div className="st-output">
        {recovered?<div className="st-pane st-padded st-scroll">
          <button onClick={()=>study.patch({recovered:undefined})}>返回研究</button>
          <SavedPackage receipt={recovered} generation={study.state.generation}/>
        </div>:
          tabs.map(t=><Activity key={t} mode={t===tab?'visible':'hidden'}><StudyResult study={study} tab={t}/></Activity>)}
      </div>
      {wide&&detail}
    </div>
  </div>
}
