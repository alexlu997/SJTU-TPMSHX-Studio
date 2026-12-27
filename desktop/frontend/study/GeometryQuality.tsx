import type {Preview} from './types'

const labels:Record<string,string>={
  full_voxel:'全域体素检查',screening:'抽样筛查',pass:'通过',warn:'有警告',fail:'未通过',unresolved:'未决',
  not_checked:'尚未检查',not_modelled:'未建模',condition:'条件数',determinant:'雅可比行列式',
  period_error:'周期误差',rotation_deg:'旋转角 / °',row_cosine:'梯度夹角余弦'
}
const label=(s?:string)=>s?labels[s]??s:'未提供'
const value=(v:unknown)=>v==null?'未提供':Array.isArray(v)?v.join(' × '):String(v)

export function GeometryQuality({plan:p}:{plan:Preview}){
  const {qc:q,implicit:i}=p
  const {wall:w,refinement:r}=q
  return <section className="st-quality" data-testid="geometry-quality" aria-label="芯体几何质检">
    <h3>芯体几何质检 · {label(q.state)}</h3>
    <p>芯体 {label(q.core)} · {label(q.coverage)} · 边界 {label(q.boundary)} · 集流腔密封 {label(q.manifold_seal)}</p>
    <p>原始 {p.source_dimension}D · 控制场 {p.control_dimension}D · 建模 {p.geometry_dimension}D · 法向偏置双壁 normal_offset_v2</p>
    <p>相位 SHA-256　<code className="st-hash">{p.phase_plan_sha256}</code></p>
    {q.coverage==='screening'&&<p className="st-warn">仅用于进一步建模，抽样不能证明全域无缺陷。</p>}
    <p>未建模外壳和集流腔，芯体检查不能证明密封或制造合格。</p>
    {(['failures','unresolved','warnings'] as const).map((k,j)=>
      <p className={q[k].length?'st-warn':''} key={k}>{['失败','未决','警告'][j]} · {q[k].join('、')||'无'}</p>)}
    {w&&<details open><summary>壁厚与净距 · {label(w.state)}</summary>
      <p>最小法向壁厚 {value(w.min_normal_mm)} mm · 最小对壁间隙 {value(w.min_clearance_mm)} mm · 要求 {value(w.min_required_mm)} mm</p>
      <p>全域下界{w.certified?'已核实':'未核实，仅报告采样值'} · 净距下界 {value(w.clearance_lower_mm)} mm · 可达半径下界 {value(w.reach_lower_mm)} mm</p>
      <p>最薄处 {value(w.min_normal_xyz_mm)} mm · 最差坐标 {value(w.worst_xyz_mm)} mm</p><p>{w.reason_zh}</p>
    </details>}
    {q.distortion&&<details><summary>周期、雅可比与畸变</summary>
      {Object.entries(q.distortion.checks??{}).map(([k,c])=><p key={k}>{label(k)} · {label(c.state)} · 观测 {JSON.stringify(c.observed)}
        {' · 限值 '}{JSON.stringify(c.limit)} · 最差坐标 {value(c.worst_xyz_mm)} mm · {c.reason_zh}</p>)}
    </details>}
    {q.components&&<details><summary>三相连通、孤岛与串流 · {value(q.checked_counts)} 体素</summary>
      <div className="st-table-wrap"><table><thead><tr><th>邻域 / 相</th><th>连通块</th><th>内部孤岛</th><th>边角残片</th><th>混合根（串流检查）</th></tr></thead>
        <tbody>{Object.entries(q.components).flatMap(([n,phases])=>Object.entries(phases).map(([phase,c])=>
          <tr key={n+phase}><th>{n} / {phase==='void'?'空隙':phase}</th><td>{c.count}</td><td>{c.internal}</td><td>{c.boundary_fragments}</td><td>{c.mixed_roots}</td></tr>))}</tbody>
      </table></div>
    </details>}
    {q.ports&&<details><summary>开口贯通与对侧暴露 · {q.port_scope}</summary>
      {q.ports.map((port,j)=><p className={port.opposite_mm2>0||!port.connected_mm2?'st-warn':''} key={j}>
        {port.side} {port.role==='inlet'?'入口':'出口'} · {port.face} · 本侧 {port.own_mm2} mm² · 连通 {port.connected_mm2} mm² · 对侧暴露 {port.opposite_mm2} mm²</p>)}
    </details>}
    {r&&<p>加密复核 · {r.passed?'通过':'未通过'} · {r.direction} · 最大相位差 {r.max_phase_rad} rad · 雅可比相对误差 {r.relative_J} · 壁厚相对误差 {r.relative_t}</p>}
    <h3>隐式场 · {i.requested?i.eligible?'允许附带':'禁止附带':'未请求'}</h3>
    <p>至少 {value(i.required_counts)} 点，共 {value(i.required_points)} 点{i.over_limit&&'（超限）'}。允许步长 {value(i.allowed_step_mm)} mm · 实际 {value(i.actual_step_mm)} mm</p>
    {i.qc&&<p>隐式场复核 · {label(i.qc.state)} {i.qc.reason_zh}</p>}
    {i.reasons_zh.map((reason,j)=><p className="st-warn" key={j}>{reason}</p>)}
    {i.requested&&!i.eligible&&<p role="alert">15 件方案未通过。若只需 14 件相位公式包，请取消勾选隐式场后重新预览。</p>}
    <details><summary>{p.export_allowed?'拟发布':'已阻断'} · {p.ordered_names.length} 件 · 预计 {p.estimated_bytes.toLocaleString('zh-CN')} 字节</summary>
      <ol>{p.ordered_names.map(name=><li key={name}>{name}</li>)}</ol></details>
    <details><summary>完整质检数据</summary><pre>{JSON.stringify({qc:q,implicit:i},null,2)}</pre></details>
  </section>
}
