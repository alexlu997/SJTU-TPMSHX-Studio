import {useEffect, useState} from 'react'
import {ArrowDownToLine} from 'lucide-react'
import {fluidNames} from '../data'
import {message,study as query} from './api'
import {adjointGoal,adjointInput,adjointTask,canUse,format,pct,pressureRatios,qualificationLayers,sameKey,scale} from './projection'
import {Input,Select,type Edit} from './QuickDesign'
import {viewerTarget,type Study} from './state'
import type {Adjoint,AdjointCaps,Base,Certification,Detail,TraceRow,View} from './types'

type FormProps={study:Study;caps:AdjointCaps;base:()=>Promise<Base>;choose:React.ReactNode}
function Baseline({base}:{base:Base}){
  const {solver,geometry,fluid_A,fluid_B}=base.config
  return <div className="st-base">
    <b>{geometry.tpms} · 基准版本 {base.revision}</b>
    <p>实际网格 {solver.Nx} × {solver.Ny} × {solver.Nz}</p>
    {[fluid_A,fluid_B].map((side,i)=><p key={i}>{'AB'[i]} · {fluidNames[side.type]}　{side.T_in_K} K · {format(side.P_in_Pa/1000,7)} kPa<br/>
      {side.mass_flow_kg_s==null?'固定速度 '+side.u_mps+' m/s':'固定质量流量 '+side.mass_flow_kg_s+' kg/s'}</p>)}
  </div>
}
export function AdjointForm({study,caps,base,choose}:FormProps){
  const defaults=caps.default_settings
  const [raw,update]=useState(()=>adjointInput(defaults))
  const [locked,lock]=useState<Base>(),[error,fail]=useState(''),[working,wait]=useState(false)
  const edit:Edit={raw,set:(k,v)=>{fail('');update({...raw,[k]:v})}}
  const dims=2*Number(raw.n_ctrl_x)*Number(raw.n_ctrl_y)*Number(raw.n_ctrl_z)
  const budget=Number(raw.max_evaluations)
  let invalid=''
  if(locked)try{adjointTask(raw,locked,caps)}catch(e){invalid=message(e)}
  async function bring(){
    wait(true);fail('')
    try{lock(await base())}catch(e){fail(message(e))}finally{wait(false)}
  }
  async function start(){
    if(!locked||working||study.blocked||!caps.enabled)return
    wait(true);fail('')
    try{
      const current=await base()
      if(current.revision!==locked.revision||JSON.stringify(current.config)!==JSON.stringify(locked.config))
        throw Error('工作台基准已变更，请重新带入。')
      await study.submit(adjointTask(raw,locked,caps))
    }catch(e){fail(message(e))}finally{wait(false)}
  }
  function inputs(names:Record<string,string>){
    return Object.entries(names).map(([name,label])=><Input key={name} edit={edit} name={name} label={label}/>)
  }
  return <div className="st-form st-pane">
    <div className="st-form-head"><h3>优化设置</h3>
      <button disabled={working||study.blocked||!caps.enabled} onClick={bring}><ArrowDownToLine/>{locked?'重新带入基准':'带入工作台基准'}</button>
    </div>
    <div className="st-scroll">
      <fieldset disabled={working}>{choose}</fieldset>
      <fieldset disabled={working||!caps.enabled}>
        {locked?<Baseline base={locked}/>:<p>带入工作台已应用的三维工况。建议使用 {defaults.grid.join(' × ')} 网格与固定质量流量，沿用基准中的两侧入口约束。</p>}
        <div className="st-group">
          <h3>代理迭代优化 + 两次官方全求解复算</h3>
          <small>{adjointGoal}。代理最多评估 {Number.isSafeInteger(budget)&&budget>0?budget:'—'} 次，含初值和回退试探。</small>
        </div>
        <div className="st-group st-grid">
          <h3 className="st-span">三轴控制点 · {Number.isSafeInteger(dims)&&dims>0?dims:'—'} / {caps.limits.decision_dim.toLocaleString('zh-CN')} 维</h3>
          <div className="st-triple st-span">{inputs({n_ctrl_x:'X 轴',n_ctrl_y:'Y 轴',n_ctrl_z:'Z 轴'})}</div>
          {inputs({L_min:'L 下界 / mm',L_max:'L 上界 / mm',t_min:'t 下界 / mm',t_max:'t 上界 / mm',
            min_wall_mm:'最小壁厚 / mm',steps:'接受步数（1–20）',pressure_A:'A 压降倍数 ≥ 1',pressure_B:'B 压降倍数 ≥ 1'})}
          <small className="st-span">两侧压降上限分别按对应基线压降的倍数计算。</small>
          <Select edit={edit} label="分支策略" name="branch_policy" wide items={{reject:'严格拒绝',one_sided:'显式单侧'}}/>
          <small className="st-span st-warn">{raw.branch_policy==='reject'
            ?'严格拒绝时，遇到 DF 或活动通量尖点即停止求导，不取单侧导数，不跨 DF 分片。'
            :'显式单侧记录 DF 右单侧导数，允许跨片并重置曲率。请核对分片切换和官方复算。'}</small>
        </div>
        <details className="st-group">
          <summary>高级设置 · 滤波、梯度、预算与检查</summary>
          <div className="st-grid">
            {inputs({initial_L:'L 初值 / mm',initial_t:'t 初值 / mm',radius_L:'L 滤波半径 / m',radius_t:'t 滤波半径 / m'})}
            <small className="st-span">Helmholtz 滤波。下列梯度上限至少填写一项。</small>
            {inputs({max_grad_L:'L 梯度 / mm/mm',max_grad_t:'t 梯度 / mm/mm',smooth_weight:'平滑权重',penalty:'罚系数',max_evaluations:'评估预算（≤128）'})}
            <Select edit={edit} label="候选几何检查" name="qc" wide items={{on_demand:'按需检查',after_solve:'求解结束后检查'}}
              disabled={caps.phase_v2?[]:['after_solve']}/>
            <small className="st-span">网格上限 {caps.limits.adjoint_max_cells.toLocaleString('zh-CN')} 个单元，单侧流动自由度上限 {caps.limits.adjoint_max_flow_dof_per_side}，总状态量上限 {caps.limits.adjoint_max_total_dof}。启动后核验实际规模与内存。</small>
          </div>
        </details>
      </fieldset>
    </div>
    <div className="st-submit">
      {(error||invalid)&&<p role="alert">{error||invalid}</p>}
      <button className="primary" disabled={study.blocked||working||!locked||!!invalid||!caps.enabled} onClick={start}>开始伴随优化</button>
    </div>
  </div>
}

export function QualificationBadges({cert}:{cert:Certification}){
  return <section aria-label="四层资格">
    <dl className="st-qualifications">{qualificationLayers(cert).map(layer=><div key={layer.label}>
      <dt>{layer.label}</dt><dd className={layer.warn?'st-warn':''}>{layer.value}</dd></div>)}</dl>
    {(['baseline','candidate'] as const).map(role=>{
      const physical=cert.physical?.[role],design=cert.design_by_role?.[role]
      const reasons=[...(physical?.reasons??[]),...(design?.reasons??[]).filter(r=>!cert.design.reasons.includes(r))]
      return reasons.length>0&&<p key={role} className="st-warn">{role==='baseline'?'基线':'候选'}拒绝原因 · {reasons.join('、')}</p>
    })}
    {cert.design.reasons.length>0&&<p className="st-warn">设计拒绝原因 · {cert.design.reasons.join('、')}</p>}
    {cert.watermark&&<small className="st-warn">{cert.watermark} · 设计资格未通过，禁止直接用于制造。</small>}
  </section>
}

function Curve({rows,pressure=false}:{rows:TraceRow[];pressure?:boolean}){
  const series=pressure?['A','B']:['Q']
  const values=rows.map(r=>pressure?pressureRatios(r):[r.Q_adv_A_W])
  const width=420,height=166
  const x=scale(rows.map(r=>r.step),82,width-14,rows.length)
  const y=scale(pressure?[...values.flat(),1]:values.flat(),height-32,16,4)
  const ticks=rows.filter((r,i)=>i===rows.length-1||i%Math.ceil(rows.length/7)===0)
  const label=pressure?'ΔP / ΔPmax · A、B 侧':'A 侧放热量 Q / W'
  return <figure className="st-curve">
    <figcaption>{label}{pressure&&<span><i/> A　<i/> B</span>}</figcaption>
    <svg viewBox={'0 0 '+width+' '+height} role="img" aria-label={label+' 随接受步的变化'}>
      {y.ticks.map(t=><g key={t}>
        <line x1={79} x2={width-8} y1={y.at(t)} y2={y.at(t)} stroke="var(--border-divider)"/>
        <text x={72} y={y.at(t)+4} textAnchor="end">{format(t,7)}</text>
      </g>)}
      {pressure&&<g><line x1={79} x2={width-8} y1={y.at(1)} y2={y.at(1)} stroke="var(--warn)" strokeDasharray="5 3"/>
        <text x={86} y={y.at(1)-5} fill="var(--warn)">上限 1.0</text></g>}
      {series.map((s,i)=><g key={s} className={'st-series-'+i}>
        <polyline fill="none" stroke="currentColor" strokeWidth={2} strokeDasharray={i?'5 3':undefined}
          points={rows.map((r,j)=>x.at(r.step)+','+y.at(values[j][i])).join(' ')}/>
        {rows.map((r,j)=><circle key={r.seq} cx={x.at(r.step)} cy={y.at(values[j][i])} r={3} fill="currentColor">
          <title>{'步 '+r.step+' · '+s+' '+format(values[j][i],9)}</title></circle>)}
      </g>)}
      <text x={72} y={height-9} textAnchor="end">接受步</text>
      {ticks.map(r=><text key={r.seq} textAnchor="middle" x={x.at(r.step)} y={height-9}>{r.step}</text>)}
    </svg>
  </figure>
}
export function AcceptedTrace({rows,error,task,restarts,reset,finished=false}:{
  rows:TraceRow[];error?:string;task?:Adjoint;restarts?:number;reset?:boolean;finished?:boolean
}){
  const [step,select]=useState<number>()
  const row=rows.find(r=>r.step===step)??rows.at(-1)
  const cells=row?.df_patches.reduce((n,p)=>n+p.cells,0)??0
  if(!row)return <p role={error?'alert':'status'}>{error||(finished?'本次尝试没有可读的接受点。':'等待首个已保存的接受点…')}</p>
  return <section className="st-trace">
    <div className="st-line"><h3>代理收敛曲线</h3><small>步 0 为初值，回退试探仅计入评估预算</small></div>
    {error&&<p role="alert">{error}</p>}
    <div className="st-curves"><Curve rows={rows}/><Curve rows={rows} pressure/></div>
    <details><summary>接受步数值与罚项（{rows.length} 个点）</summary>
      <div className="st-table-wrap"><table aria-label="接受步数值">
        <thead><tr>{['步','评估序号','Q / W','A 压降比','B 压降比','热目标','平滑罚项','压降罚项','综合目标','回退次数'].map(k=><th key={k}>{k}</th>)}</tr></thead>
        <tbody>{rows.map(r=><tr key={r.seq}><th>{r.step}</th>
          {[r.evaluation,r.Q_adv_A_W,...pressureRatios(r),r.heat_objective,r.penalties.smooth,r.penalties.pressure,r.merit,r.backtracks]
            .map((v,i)=><td key={i}>{format(v,8)}</td>)}</tr>)}</tbody>
      </table></div>
    </details>
    <div className="st-group st-line"><h3>代理几何 · 区间摘要</h3>
      <label>接受步<select value={step??''} onChange={e=>select(e.target.value===''?undefined:Number(e.target.value))}>
        <option value="">最新 · {rows.at(-1)!.step}</option>
        {rows.map(r=><option key={r.seq} value={r.step}>步 {r.step}</option>)}
      </select></label>
    </div>
    <div className="st-table-wrap"><table aria-label="DF 分片与单元分布">
      <thead><tr><th>L 区间 / mm</th><th>t 区间 / mm</th><th>单元数</th><th>占比</th></tr></thead>
      <tbody>{row.df_patches.map((p,i)=><tr key={i}><td>{p.L_mm.join(' – ')}</td><td>{p.t_mm.join(' – ')}</td>
        <td>{p.cells}</td><td><meter min={0} max={cells} value={p.cells} aria-label="单元占比"/> {pct(p.cells/cells)}</td></tr>)}</tbody>
    </table></div>
    <small>按单元统计，不含空间位置。{reset&&'已重置 L-BFGS-B 曲率，重启 '+(restarts??0)+' 次。'}</small>
    <details><summary>梯度、分支与求解诊断 · 步 {row.step}</summary>
      <p>最大梯度 L / t　{format(row.max_grad_L)} / {format(row.max_grad_t)} mm/mm
        {task&&' · 上限 '+(task.smoothness.max_grad_L??'未设')+' / '+(task.smoothness.max_grad_t??'未设')}</p>
      <p>{row.df_side==='right'?'DF 右单侧导数':'严格拒绝'} · DF 分片切换 {row.df_crossings} · 节点吸附变化 {row.snap_changes} · 距节点 L / t　{row.node_distance_mm.map(x=>format(x)).join(' / ')} mm</p>
      <p>回放缺陷 {format(row.replay_defect)} · 线性残差 {format(row.linear_residual)} · 重启 {restarts??0} 次{reset?' · 曲率已重置':''}</p>
      <p>线性迭代次数　{Object.entries(row.iterations_by_rhs).map(([k,v])=>k+' '+v).join(' · ')}</p>
      <p>代理控制量摘要　<code className="st-hash">{row.control_sha256}</code></p>
    </details>
  </section>
}

const measures=[
  ['Q_adv_A_W','A 侧放热 Q','W'],['dP_A_Pa','A 压降','Pa'],['dP_B_Pa','B 压降','Pa'],
  ['Q_adv_B_W','B 侧放热','W'],['T_out_A_K','A 出口温度','K'],['T_out_B_K','B 出口温度','K']
] as const
type MetricKey=typeof measures[number][0]
function officialValue(d:Detail,key:MetricKey,unit:string){
  const m=d.metrics[0].metrics.find(m=>m.key===key&&m.unit===unit)
  return m?.value??null
}
function Difference({label,a,b}:{label:string;a:number|null;b:number|null}){
  const delta=a!=null&&b!=null?b-a:null
  return <tr><th>{label}</th><td>{format(a,8)}</td><td>{format(b,8)}</td>
    <td>{format(delta,7)}</td><td>{delta!=null&&a?pct(delta/Math.abs(a)):'—'}</td></tr>
}
export function OfficialComparison({details,rows}:{details:Detail[];rows:TraceRow[]}){
  const [a,b]=details
  const values=measures.slice(0,3)
  return <>
    <div className="st-table-wrap"><table aria-label="原网格官方复算对比">
      <thead><tr><th>指标</th><th>基线 #0</th><th>候选 #1</th><th>变化量</th><th>相对变化</th></tr></thead>
      <tbody>
        {values.map(([key,label,unit])=><Difference key={key} label={label+' / '+unit}
          a={officialValue(a,key,unit)} b={officialValue(b,key,unit)}/>)}
        {(['A','B'] as const).map(side=><Difference key={side} label={side+' 入口质量流量 / (kg/s)'}
          a={a.inlet_mass_kg_s?.[side]??null} b={b.inlet_mass_kg_s?.[side]??null}/>)}
      </tbody>
    </table></div>
    <details><summary>代理与官方偏差 · 以代理值为参照</summary>
      {details.map((d,i)=>{
        const source=rows.find(r=>r.step===d.row.source_step&&r.control_sha256===d.row.control_sha256)
        return <div key={i} className="st-table-wrap">
          <h3>{i?'候选 #1':'基线 #0'} · 来源步 {d.row.source_step}</h3>
          {source?<table><thead><tr><th>指标</th><th>代理</th><th>官方</th><th>偏差</th><th>相对偏差</th></tr></thead>
            <tbody>{measures.map(([key,label,unit])=><Difference key={key} label={label+' / '+unit}
              a={source[key]} b={officialValue(d,key,unit)}/>)}</tbody></table>:<p>未匹配接受点与控制量摘要。</p>}
        </div>
      })}
    </details>
    <small>原网格复算未验证网格收敛性。微小增益仍需加密复核。</small>
  </>
}

function OfficialResults({study,view}:{study:Study;view:View}){
  const [details,store]=useState<Detail[]>(),[error,fail]=useState(''),[retry,reload]=useState(0)
  const generation=study.state.generation
  useEffect(()=>{
    let live=true
    fail('');store(undefined)
    const rows=view.rows.items.slice().sort((a,b)=>a.key.index-b.key.index)
    void Promise.all(rows.map(async(r,i)=>{
      const d=await query(generation,{op:'detail',key:r.key})
      if(!sameKey(r.key,d.row.key)||r.key.index!==i||r.role!==d.row.role||d.row.result_id!==r.result_id||
        r.config_sha256!==d.row.config_sha256||r.source_step!==d.row.source_step||
        r.control_sha256!==d.row.control_sha256||r.sampled_sha256!==d.row.sampled_sha256)
        throw Error('官方结果身份与当前研究不一致。')
      return d
    })).then(data=>{if(live)store(data)},e=>{if(live)fail(message(e))})
    return ()=>{live=false}
  },[generation,view,retry])
  if(error)return <p role="alert">{error} <button onClick={()=>reload(retry+1)}>重新核验</button></p>
  if(!details)return <p role="status">正在核对两端官方证据…</p>
  const canRead=study.state.caps?.adjoint?.readonly_design&&details.every(d=>d.choices[0].read?.enabled)
  function compare(){
    try{void study.previewDesign(details!.map(d=>viewerTarget(d,d.choices[0].pick)))}catch(e){fail(message(e))}
  }
  return <section className="st-official">
    <div className="st-line"><h3>原网格官方复算 · 基线 #0 → 候选 #1</h3>
      <button className="primary" onClick={compare} disabled={!canRead||study.state.opening}>双窗热场对比</button>
    </div>
    {!canRead&&<p className="st-warn">{details.find(d=>d.choices[0].read?.enabled===false)?.choices[0].read?.reason_zh||'当前服务未开放两端的只读热场。'}</p>}
    <OfficialComparison details={details} rows={study.historyTrace.rows}/>
    <div className="st-line st-row-actions">
      {details.map((d,i)=><button key={i} disabled={study.state.opening} aria-pressed={study.reading.selected?.index===i}
        onClick={()=>void study.select(d.row.key)}>{i?'查看候选 #1 与几何检查':'查看基线 #0'}</button>)}
    </div>
  </section>
}
const terminationLabels:Record<string,string>={
  step_budget:'已达到接受步数上限',evaluation_budget:'已用完评估预算',paused:'已保存检查点并暂停',
  no_feasible_ascent:'未找到满足约束的改进方向',official_recompute_failed:'官方复算失败'
}
export function AdjointStudy({study,view}:{study:Study;view?:View}){
  const live=!view
  const task=view?.input?.kind==='adjoint'?view.input:live?study.state.liveAdjoint:undefined
  const beat=live?study.beat:undefined
  const trace=live?study.liveTrace:study.historyTrace
  const budget=beat??view?.budget
  const cert=view?.certification
  return <div className="st-scroll st-adjoint">
    {live&&<h2>{beat?.message_zh??'正在准备伴随优化…'}</h2>}
    <div className="st-line">
      {budget&&<b>已接受 {budget.accepted_steps}/{budget.max_steps} 步 · 已评估 {budget.evaluations}/{budget.max_evaluations} 次</b>}
      {task&&<small>{adjointGoal} · {task.adjoint.branch_policy==='one_sided'?'显式单侧':'严格拒绝'}</small>}
    </div>
    {live&&study.state.snap?.warnings_zh.map((w,i)=><p className="st-warn" key={i}>{w}</p>)}
    {cert&&<QualificationBadges cert={cert}/>}
    {view?.termination&&<p>终止记录 · {terminationLabels[view.termination]??view.termination}{view.reason&&' · '+view.reason}</p>}
    {view&&canUse(view)&&cert?.states.recompute==='passed'&&view.rows.items.length===2?
      <OfficialResults key={view.projection_ref.evidence_sha256} study={study} view={view}/>:view&&<p>没有可供对比的完整官方复算结果。</p>}
    <AcceptedTrace key={view?.attempt_id??study.state.snap?.attempt_id} {...trace} task={task} finished={!live}
      restarts={view?.restart_count??beat?.restart_count} reset={view?.curvature_reset??beat?.curvature_reset}/>
    {task&&<details><summary>本次研究的基准和预算</summary><Baseline base={task.base}/>
      <p>控制点 {task.field_spec.n_ctrl_x} × {task.field_spec.n_ctrl_y} × {task.field_spec.n_ctrl_z}
        {' · 压降倍数 A / B　'+task.adjoint.pressure_factor.join(' / ')} · 最小壁厚 {task.adjoint.min_wall_mm} mm</p>
      <p>最多接受 {task.adjoint.steps} 步，评估 {task.adjoint.max_evaluations} 次。</p></details>}
    {live&&study.reading.view&&<button onClick={()=>study.patch({live:false})}>查看上一份记录</button>}
  </div>
}
