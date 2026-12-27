import {APPROVED_MEASURED_INDEX,LEGACY_CO2_NOTE,calibrationLabel,qualificationText,reasons,stages,type Physics,type EvidenceSide,type LegacyCO2} from './calibration'
import {fluidNames} from './data'

const display=(x:unknown)=>x==null?'未提供':typeof x==='string'?x:JSON.stringify(x)
const name=(x:string)=>fluidNames[x as keyof typeof fluidNames]??x
const windowText=(v?:boolean|null)=>v==null?'未知':v?'窗内':'窗外'
function Side({side,s}:{side:string;s:EvidenceSide}){
  const {drag:d,thermal:t}=s
  const recordText=APPROVED_MEASURED_INDEX&&s.measured_match&&s.reasons?.length===0&&typeof s.campaign_record_id==='string'&&s.campaign_record_id.trim()
    ?s.campaign_record_id.trim():'未核实'
  return <details>
    <summary>{side} 侧 · {name(s.fluid)} · 标定速度{windowText(s.window_match.calibration)}</summary>
    <p>{s.topology} · {s.role==='hot'?'热侧':'冷侧'} · 来源 {name(s.source_fluid)} · 实测记录 {recordText}</p>
    <p>入口 {s.resolved_u_mps} m/s</p>
    <p>标定窗 {display(s.calibration_u_mps)} m/s · {windowText(s.window_match.calibration)}</p>
    <p>运行窗 {display(s.runtime_u_mps)} m/s · {windowText(s.window_match.runtime)}</p>
    <p>应用窗 {display(s.application_u_mps)} m/s · {windowText(s.window_match.application)}</p>
    <p>阻力 · {d.mode} · {d.campaign} · {d.scope} · {d.transfer_law}</p>
    <p>渗透率倍率 {d.sK} · 惯性项倍率 {display(d.sF_or_range)}</p>
    <p>换热 · {t.base_model} · {t.mode==='correlation'?'原关联式':t.mode} · {t.alpha_applied?'应用 α '+display(t.alpha):'未应用 α'} {t.parameter_version}</p>
    <details><summary>完整侧别记录</summary><pre>{JSON.stringify(s,null,2)}</pre></details>
  </details>
}
type Props=Physics&{legacy_co2?:LegacyCO2;converged?:boolean|null;exploration_eligible?:boolean|null;formal_eligible?:boolean|null}
export function CalibrationBadge(p:Props){
  const {calibration_evidence:e,legacy_co2:old}=p
  const label=calibrationLabel(p)
  const trustedNote=p.read_only&&e===null&&p.physics_note===LEGACY_CO2_NOTE?LEGACY_CO2_NOTE:null
  return <details className="calibration" data-testid="calibration" data-stage={e?.stage}>
    <summary>{e&&stages[e.stage]+' · '}{label}{p.read_only&&' · 只读'}</summary>
    {trustedNote&&<p>{trustedNote}</p>}
    {p.read_only&&e===null&&old?.verified===true&&<p>原档普通 CO₂ 固定修正 · {old.sides.join('、')} 侧 · {old.application_version}<br/>
      K 倍率 {display(old.scale_K)} · F 倍率 {display(old.scale_F)} · 压力倍率 {display(old.pressure_multiplier)} · Nu 倍率 {display(old.nu_multiplier)} · Nu 下限倍率 {display(old.nu_floor_multiplier)}</p>}
    {e?.stage==='prepared'?<p>预检仅预测适用范围，实际执行以求解终态为准。</p>:<>
      <p>求解收敛 · {e?.stage==='screening'?'筛选阶段未实算':p.converged==null?'未核实':p.converged?'已收敛':'未收敛'}</p>
      <p>探索评分资格 · {qualificationText(p.exploration_eligible)}　正式设计资格 · {qualificationText(p.formal_eligible)}</p>
    </>}
    {e&&<><p>{e.policy_id} · {e.formula_version}</p>
      {(['A','B'] as const).map(k=>e.sides?.[k]&&<Side key={k} side={k} s={e.sides[k]}/>)}
      {!!e.overall.reasons.length&&<details><summary>全部原因（{e.overall.reasons.length}）</summary>
        {e.overall.reasons.map((r,i)=><details key={i}><summary>{r.side} · {r.target} · {Object.hasOwn(reasons,r.code)?reasons[r.code]:r.code}</summary>
          <p>{r.code} · 观测 {display(r.observed)} · 参照 {display(r.reference)} · 单位 {r.unit} · 次数 {r.count} · 样本 {display(r.sample_index)}</p>
        </details>)}</details>}
      <p>证据 SHA-256 · {e.overall.evidence_sha256}</p><p>资源 SHA-256 · {e.resources_sha256}</p></>}
  </details>
}
