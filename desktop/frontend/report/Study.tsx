import {useEffect,useRef,useState} from 'react'
import {formatMetric,allMetricName} from './FactLink'
import {fluidNames} from '../data'
import {pickLabel,type AdjointEvidence,type Block,type FactRef,type StudyColumn,type StudyProposal,type QcSet,type StudySet} from './protocol'
import type {StudyReference} from '../study/types'
import type {Flow} from './useReport'

const tasks={quick:'快速选型',quick_verify:'快速选型复核',continuous:'连续场优化',parametric:'参数化优化',adjoint:'伴随优化',fine:'精网格复核',preview:'离线几何预览'}
const state:Record<string,string>={completed:'已完成',cancelled:'已取消',paused:'已暂停',failed:'失败',running:'正在计算',submitted:'已提交',settling:'正在归档',unconfirmed:'未证实提交'}
const factors:Record<string,string>={grid:'网格等级',dimension:'维度',condition:'工况',ports:'边界',inlets:'工质及入口',policy:'标定口径',
  resources_sha256:'标定资源',formula_version:'公式版本',settings_sha256:'求解设置',actual_shape:'网格尺寸',build_sha256:'求解器版本',topology:'拓扑',
  geometry:'几何',variant:'构型',axes_sha256:'网格轴',units:'量纲',calibration:'标定条件',source:'来源'}
const names:Record<string,string>={...allMetricName,min_normal_mm:'最小法向壁厚',min_clearance_mm:'最小间隙',clearance_lower_mm:'间隙下界',min_required_mm:'工艺下限',unresolved_boxes:'未决区域数',
  Q_adv_A:'A 侧对流放热量',Q_adv_B:'B 侧对流放热量',mass_flow_A:'A 侧入口质量流量',mass_flow_B:'B 侧入口质量流量',
  screening_dP_A_Pa:'筛选 A 侧压降',screening_dP_B_Pa:'筛选 B 侧压降',screening_Q_W:'筛选换热量',screening_Q_cold_W:'筛选冷侧换热量',screening_dP_hot_frac:'筛选热侧压降比',screening_dP_cold_frac:'筛选冷侧压降比',
  screening_T_out_hot_K:'筛选热侧出口温度',screening_T_out_cold_K:'筛选冷侧出口温度'}

function AdjointPlan({proposal}:{proposal:Extract<StudyProposal,{kind:'adjoint'}>}){
  const {task,cost}=proposal,{config}=task.base,spec=task.field_spec
  return <>
    <p>沿用基准工况 · {task.topology} · {config.flags.variable_rho_cp?'变密度与比热':'固定密度与比热'} · 桌面实验标定（{config.extrap.allow?'允许外推':'禁止外推'}）</p>
    <dl>
      {(['A','B'] as const).map((s,i)=>{
        const inlet=config[`fluid_${s}`]
        return <div key={s}><dt>{s} 侧 · {fluidNames[inlet.type]}</dt>
          <dd>{inlet.T_in_K} K · {inlet.P_in_Pa} Pa</dd>
          <dd>{inlet.type==='co2'||inlet.type==='sco2'?'按温度、压力和状态方程计算焓':'按温度积分比热计算焓'}</dd>
          <dd>{inlet.mass_flow_kg_s!=null?'固定质量流量 '+inlet.mass_flow_kg_s+' kg/s':'固定速度 '+inlet.u_mps+' m/s'}</dd>
          <dd>压降上限为基线的 {task.adjoint.pressure_factor[i]} 倍</dd></div>
      })}
      <div><dt>三维网格</dt><dd>{cost.grid.join(' × ')}</dd></div>
      <div><dt>胞元尺寸与壁厚控制量</dt><dd>{spec.n_ctrl_x} × {spec.n_ctrl_y} × {spec.n_ctrl_z} × 2，共 {cost.control_dim} 维</dd></div>
    </dl>
    <p>{cost.threads} 个计算线程，最多 {cost.steps} 步、{cost.evaluations} 次评估。每次评估含一次正向和最多三次转置求解，合计上限 {cost.solves_bound} 次求解。</p>
    <p>预算含两次官方全求解复算，用原网格分别核对基线和候选。代理迭代仅用于搜索。{cost.qc==='after_solve'?'求解后检查候选几何。':'几何核查按需另行启动。'}</p>
    <p>依次核对复算与数值改善、物理适用性、设计资格、几何核查与交接条件。换热量提高仍可能超出压降或标定范围。</p>
    <strong>此批准仅用于启动研究，不授予 nTop 或研究交接权限。</strong>
    <small>不包含警告确认、发送、工作区外导出或恢复。变更参数或模型后须重新提案。</small>
  </>
}

export function StudyApproval({block,flow,locked}:{block:Extract<Block,{kind:'study_proposal'}>;flow:Flow;locked:boolean}){
  const {data:p,approval,binding}=block
  const card=flow.studyCard
  const pending=card?.study_proposal.study_proposal_hash===p.study_proposal_hash&&!approval
  const service=flow.data?.services.find(e=>e.service.provider_id===flow.data?.active)?.service
  const changed=p.kind==='adjoint'&&!!service&&(card?.provider_id!==service.provider_id||card.model!==service.model)
  const active=pending&&!changed
  useEffect(()=>{
    if(!pending||p.kind!=='adjoint'||!card)return
    if(changed){flow.dismissStudy();return}
    if(!card.expires_utc_ms)return
    const timer=setTimeout(flow.dismissStudy,Math.max(0,card.expires_utc_ms-Date.now()))
    return ()=>clearTimeout(timer)
  },[pending,p.kind,card,changed,flow.dismissStudy])
  const status=approval&&flow.studyStatus[flow.doc?.id+'-'+approval.seq]
  const source=p.source_refs[0]
  return <section className="rp-study" data-study-card>
    <h3>{tasks[p.kind]} · {binding?state[status??'']??'已收到回执':approval?'未证实提交':active?'等待人工审批':'提案已失效'}</h3>
    <small>{'pick' in source?pickLabel(source):'基准研究 '+source.study_id.slice(0,8)+' · 版本 '+source.revision+(p.kind==='adjoint'?' · 尝试 '+source.attempt_id:'')}{active&&' · 提案有效期 15 分钟'}</small>
    {p.kind==='adjoint'?<AdjointPlan proposal={p}/>:<p>{p.cost.threads} 个计算线程{p.cost.evaluations!==null?' · '+p.cost.evaluations+' 个评估点':''} · {p.grounding.map(g=>g.quote).join('，')||'使用原基准'}</p>}
    {p.warnings.map(w=><p key={w}>{w}</p>)}
    <details><summary>核对任务和继承参数</summary><pre>{JSON.stringify(p.task,null,2)}</pre></details>
    {p.kind==='preview'&&<p>仅在本机生成预览。建模、传输和文件保存均需单独确认。</p>}
    {active&&<div className="rp-study-actions">
      <button disabled={flow.busy} onClick={flow.dismissStudy}>放弃提案</button>
      <button className="primary" data-study-approve disabled={locked||flow.busy||flow.sweepBusy} onClick={flow.approveStudy}>{p.kind==='adjoint'?'批准并启动本次研究':'批准并执行'}</button></div>}
    {approval&&!binding&&<p>请核对研究历史，系统不会自动重算。</p>}
  </section>
}
const verdict:Record<string,string>={passed:'通过',failed:'未通过',improved:'有改善',no_gain:'无改善',constraint_failed:'违反压降约束',
  unverified:'未核实',eligible:'合格',rejected:'拒绝',not_run:'未检查',pass:'通过',warn:'有警告',fail:'未通过',unresolved:'有未决项',
  disabled:'不可交接',ready:'满足交接条件',research_only:'仅限研究级交接'}
const concise=(v:number)=>Number(v.toPrecision(6))
function AdjointResult({a}:{a:AdjointEvidence}){
  const s=a.states,t=a.trace,d=a.comparison
  const qc=[...a.qc_failures,...a.qc_unresolved,...a.qc_warnings]
  return <>
    <p><strong>官方{a.role==='baseline'?'基线':'候选'}</strong> · 原网格全求解 · 控制网格 {a.control_shape.join(' × ')}</p>
    <p>复算{verdict[s.recompute]}，比较{verdict[s.comparison]} · 物理{verdict[s.physical]} · 设计{verdict[s.design]} · 几何{verdict[s.qc]} · {verdict[s.handoff]}（未授予权限）</p>
    {!!a.design_reasons.length&&<p>设计资格原始原因　{a.design_reasons.join('、')}</p>}
    {!!a.calibration_warnings.length&&<p>标定提示　{a.calibration_warnings.join('、')}</p>}
    {qc.length>0&&<p>几何核查记录　{qc.join('、')}</p>}
    <p>压降余量　A 侧 {concise(d.margin_Pa.dP_A)} Pa，B 侧 {concise(d.margin_Pa.dP_B)} Pa</p>
    <p>入口质量流量变化（候选减基线）　A 侧 {concise(d.inlet_mass_change_kg_s.A)} kg/s，B 侧 {concise(d.inlet_mass_change_kg_s.B)} kg/s</p>
    <details><summary>控制范围与代理步来源</summary>
      {a.control_ranges_mm.map((range,i)=><p key={i}>{i?'壁厚':'胞元尺寸'}控制范围 {range.map(concise).join('–')} mm，采样范围 {a.sampled_ranges_mm[i].map(concise).join('–')} mm</p>)}
      <p>代理步 {a.source_step} / {t.accepted_steps} · 已评估 {t.evaluations} 次。最大回放偏差 {concise(t.max_replay_defect)}，最大线性残差 {concise(t.max_linear_residual)}。仅作来源说明。</p>
    </details>
  </>
}
export type Handoff=(reference:StudyReference)=>Promise<void>
export function StudyEvidence({set,checked,focus,retry,handoff}:{set:StudySet|QcSet;checked?:boolean;focus?:FactRef;retry:()=>void;handoff?:Handoff}){
  const box=useRef<HTMLElement>(null)
  const [error,fail]=useState('')
  useEffect(()=>{if(focus)box.current?.scrollIntoView({block:'center'})},[focus])
  const qc=set.format==='QcFactSet/v1'
  const columns:(StudyColumn|QcSet)[]=qc?[set]:set.columns
  const comparison=qc?null:set.comparison
  return <section ref={box} className="rp-study" data-evidence={set.seq}>
    <h3>{qc?'几何核查':'研究候选'} · 记录 {set.seq}</h3>
    <small>{checked?'原件已复核':checked===false?'封存记录，原件未复核':'正在复核原件'}</small>
    {checked===false&&<button onClick={retry}>重新核验</button>}
    {set.origin==='get_study_summary'&&<p>同次伴随研究的两次官方复算。变化量按候选减基线计算。</p>}
    {comparison&&<p>{comparison.grouped_only?'仅分组展示，不能跨组排名':'同组对比，首列为基准'} · 差异因素 {comparison.changed_factors.map(k=>factors[k]??k).join('、')||'无'}</p>}
    {columns.map((c,i)=><div key={i}>
      <p>{pickLabel(c.reference)}</p>
      {'adjoint' in c&&c.adjoint&&<><small>尝试 {c.reference.pick.key.ref.attempt_id}</small><AdjointResult a={c.adjoint}/></>}
      {'eligibility' in c?<small>{c.dimension}D · {c.topology} · {c.policy==='desktop_hx_v1'?'桌面实验标定':'历史原口径'} · {c.reference.pick.grid==='screening'?'仅初筛，无求解资格':
        (c.calibration_evidence?.status==='measured'?'实测范围内':c.calibration_evidence?.status==='extrapolated'?'外推':'标定未核实')+' · '+(c.eligibility==='eligible'?'满足设计条件':'未取得设计资格')}</small>:
        <p><strong>{c.state==='pass'?'通过':c.state==='fail'?'未通过':c.state==='warn'?'存在警告':'存在未决项'}</strong> · {c.coverage==='full_voxel'?'全域体素检查':c.coverage==='screening'?'筛选检查':'覆盖范围未确认'} · 失败 {c.failures.length} 项 · 未决 {c.unresolved.length} 项。
          {c.failures.includes('wall_thickness')?'壁厚不满足工艺要求。':!c.wall.certified?'壁厚尚未认证。':''}核查记录不授予建模许可。</p>}
      <dl>{Object.entries(c.metrics).map(([k,m])=><div key={k} data-focus={focus?.column===i&&focus.metric===k||undefined}>
        <dt>{names[k]??k}</dt><dd>{formatMetric(m,k)}</dd>
        {'adjoint' in c&&c.adjoint&&c.adjoint.role==='candidate'?
          <OfficialDelta a={c.adjoint} name={k} unit={m.unit}/>:
          i>0&&typeof comparison?.rows[i]?.delta[k]==='number'&&<small>差值 {formatMetric({...m,value:comparison.rows[i].delta[k]},k)}</small>}</div>)}</dl>
      {comparison?.rows[i]?.pec&&<p>{(['A','B'] as const).map(side=>side+' 侧 PEC '+formatMetric(comparison.rows[i].pec?.[side],'PEC')).join(' · ')}</p>}
      {handoff&&!('adjoint' in c&&c.adjoint)&&<button disabled={!checked} onClick={()=>{fail('');void handoff(c.reference).catch(e=>fail(String(e)))}}>在 nTop 对话框中打开</button>}
    </div>)}
    {error&&<p role="alert">{error}</p>}
  </section>
}
function OfficialDelta({a,name,unit}:{a:AdjointEvidence;name:string;unit:string}){
  const d=a.comparison
  if(!Object.hasOwn(d.difference,name))return null
  const key=name as keyof typeof d.difference,r=d.relative[key]
  return <small>较本次基线 {concise(d.difference[key])} {unit} · {r==null?'相对变化不可用':concise(r*100)+'%'}</small>
}
