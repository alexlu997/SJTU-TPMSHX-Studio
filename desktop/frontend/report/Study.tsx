import {useEffect,useRef,useState} from 'react'
import {formatMetric,allMetricName} from './FactLink'
import {pickLabel,type Block,type FactRef,type StudyColumn,type QcSet,type StudySet} from './protocol'
import type {StudyReference} from '../study/types'
import type {Flow} from './useReport'

const tasks={quick:'快速选型',quick_verify:'快速选型复核',continuous:'连续场优化',parametric:'参数化优化',fine:'精网格复核',preview:'离线几何预览'}
const state:Record<string,string>={completed:'已完成',cancelled:'已取消',paused:'已暂停',failed:'失败',running:'正在计算',submitted:'已提交',settling:'正在归档',unconfirmed:'未证实提交'}
const factors:Record<string,string>={grid:'网格等级',dimension:'维度',condition:'工况',ports:'边界',inlets:'工质及入口',policy:'标定口径',
  resources_sha256:'标定资源',formula_version:'公式版本',settings_sha256:'求解设置',actual_shape:'网格尺寸',build_sha256:'求解器版本',topology:'拓扑',
  geometry:'几何',variant:'构型',axes_sha256:'网格轴',units:'量纲',calibration:'标定条件',source:'来源'}
const names:Record<string,string>={...allMetricName,min_normal_mm:'最小法向壁厚',min_clearance_mm:'最小间隙',clearance_lower_mm:'间隙下界',min_required_mm:'工艺下限',unresolved_boxes:'未决区域数',
  screening_dP_A_Pa:'筛选 A 侧压降',screening_dP_B_Pa:'筛选 B 侧压降',screening_Q_W:'筛选换热量',screening_Q_cold_W:'筛选冷侧换热量',screening_dP_hot_frac:'筛选热侧压降比',screening_dP_cold_frac:'筛选冷侧压降比',
  screening_T_out_hot_K:'筛选热侧出口温度',screening_T_out_cold_K:'筛选冷侧出口温度'}

export function StudyApproval({block,flow,locked}:{block:Extract<Block,{kind:'study_proposal'}>;flow:Flow;locked:boolean}){
  const {data:p,approval,binding}=block
  const active=flow.studyCard?.study_proposal.study_proposal_hash===p.study_proposal_hash
  const status=approval&&flow.studyStatus[flow.doc?.id+'-'+approval.seq]
  const source=p.source_refs[0]
  return <section className="rp-study" data-study-card>
    <h3>{tasks[p.kind]} · {binding?state[status??'']??'已收到回执':approval?'未证实提交':active?'等待人工审批':'提案已失效'}</h3>
    <small>{'pick' in source?pickLabel(source):'基准研究 '+source.study_id.slice(0,8)+' · 版本 '+source.revision}{active&&' · 提案有效期 15 分钟'}</small>
    <p>{p.cost.threads} 个计算线程{p.cost.evaluations!==null?' · '+p.cost.evaluations+' 个评估点':''} · {p.grounding.map(g=>g.quote).join('，')||'使用原基准'}</p>
    {p.warnings.map(w=><p key={w}>{w}</p>)}
    <details><summary>核对任务和继承参数</summary><pre>{JSON.stringify(p.task,null,2)}</pre></details>
    {p.kind==='preview'&&<p>仅在本机生成预览。建模、传输和文件保存均需单独确认。</p>}
    {active&&<div className="rp-study-actions">
      <button disabled={flow.busy} onClick={flow.dismissStudy}>放弃提案</button>
      <button className="primary" data-study-approve disabled={locked||flow.busy||flow.sweepBusy} onClick={flow.approveStudy}>批准并执行</button></div>}
    {approval&&!binding&&<p>请核对研究历史，系统不会自动重算。</p>}
  </section>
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
    {comparison&&<p>{comparison.grouped_only?'仅分组展示，不能跨组排名':'同组对比，首列为基准'} · 差异因素 {comparison.changed_factors.map(k=>factors[k]??k).join('、')||'无'}</p>}
    {columns.map((c,i)=><div key={i}>
      <p>{pickLabel(c.reference)}</p>
      {'eligibility' in c?<small>{c.dimension}D · {c.topology} · {c.policy==='desktop_hx_v1'?'桌面实验标定':'历史原口径'} · {c.reference.pick.grid==='screening'?'仅初筛，无求解资格':
        (c.calibration_evidence?.status==='measured'?'实测范围内':c.calibration_evidence?.status==='extrapolated'?'外推':'标定未核实')+' · '+(c.eligibility==='eligible'?'满足设计条件':'未取得设计资格')}</small>:
        <p><strong>{c.state==='pass'?'通过':c.state==='fail'?'未通过':c.state==='warn'?'存在警告':'存在未决项'}</strong> · {c.coverage==='full_voxel'?'全域体素检查':c.coverage==='screening'?'筛选检查':'覆盖范围未确认'} · 失败 {c.failures.length} 项 · 未决 {c.unresolved.length} 项。
          {c.failures.includes('wall_thickness')?'壁厚不满足工艺要求。':!c.wall.certified?'壁厚尚未认证。':''}核查记录不授予建模许可。</p>}
      <dl>{Object.entries(c.metrics).map(([k,m])=><div key={k} data-focus={focus?.column===i&&focus.metric===k||undefined}>
        <dt>{names[k]??k}</dt><dd>{formatMetric(m,k)}</dd>
        {i>0&&typeof comparison?.rows[i]?.delta[k]==='number'&&<small>差值 {formatMetric({...m,value:comparison.rows[i].delta[k]},k)}</small>}</div>)}</dl>
      {comparison?.rows[i]?.pec&&<p>{(['A','B'] as const).map(side=>side+' 侧 PEC '+formatMetric(comparison.rows[i].pec?.[side],'PEC')).join(' · ')}</p>}
      {handoff&&<button disabled={!checked} onClick={()=>{fail('');void handoff(c.reference).catch(e=>fail(String(e)))}}>在 nTop 对话框中打开</button>}
    </div>)}
    {error&&<p role="alert">{error}</p>}
  </section>
}
