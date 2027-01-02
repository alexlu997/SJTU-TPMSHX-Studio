import {format} from './projection'
import type {Preview, Quality, Vec} from './types'
import type {CachedQuality,QualityMark} from './qualityMarks'

const labels:Record<string,string>={
  full_voxel:'全域体素检查',screening:'抽样筛查',pass:'通过',warn:'有警告',fail:'未通过',unresolved:'未决',
  not_checked:'尚未检查',not_modelled:'未建模',condition:'条件数',determinant:'雅可比行列式',
  period_error:'周期误差',rotation_deg:'旋转角 / °',row_cosine:'梯度夹角余弦',wall_thickness:'壁厚',
  openings:'物理开口',not_supplied:'未提供',x_min:'x 最小面',x_max:'x 最大面',y_min:'y 最小面',y_max:'y 最大面',z_min:'z 最小面',z_max:'z 最大面',
  global_h2:'全域切球证明',local_h2:'局部切球证明',full_box_continuous_v1:'整盒全域连续覆盖',
  continuous_topology_unresolved:'连续拓扑未决',fragment_rejoined_main:'残片已与主相重连',boundary_fragment_extent:'残片范围待核实',
  tube_unresolved:'未证明法向分离',missing_strict_anchor:'缺少主相或开口的严格见证',closed_component:'存在内部封闭分量',
  cross_flow:'两侧串流',diagonal_cross_flow:'对角邻接疑似串流',interval_distortion:'畸变区间未决',
  qc_capacity:'超出质检预算',qc_timeout:'质检超时',cover_depth:'细分深度已达上限',cover_boxes:'超过盒数上限',
  cover_capacity:'超过连续覆盖预算',cover_memory:'连续覆盖内存不足',cover_face:'物理面未决',cover_edge:'物理棱边未决',
  cover_face_witness:'缺少物理面正面积见证',cover_incomplete:'覆盖不完整',invalid_cover_port:'开口范围无效',
  rejoined_main:'主相重连',clipped:'独立裁切',split_clipped:'独立裁切（分裂）',uncertified:'证据不足',
  coarse_identity:'粗网格归属不一致',lost_child:'细分分量消失',child_capacity:'细分分量超过上限',artificial_face:'触及人工窗口边界',
  incomplete_components:'分量记录不完整',tile_capacity:'局部窗口超过预算',refinement_capacity:'细化超过预算',
  uncertified_site:'缺少已认证的见证点',mixed_ownership:'分量归属混合',open_cover_extent:'覆盖范围未闭合'
}
function label(s?:string|null){
  if(!s)return '未提供'
  const port=/^port_(exposed|blocked)_(\d+)$/.exec(s)
  if(port)return '开口 '+(Number(port[2])+1)+(port[1]==='exposed'?' 对侧暴露':' 堵塞')
  const component=/^([ABS])_(missing|island|cut_fragments|diagonal)$/.exec(s)
  if(component)return component[1]+' 相'+({missing:'缺失',island:'内部孤岛',cut_fragments:'裁切残片',diagonal:'仅对角相邻'} as Record<string,string>)[component[2]]
  return labels[s]??s
}
const value=(v:unknown):string=>v==null?'未提供':Array.isArray(v)?v.map(value).join(' × '):typeof v==='number'?format(v,8):String(v)
const mm=(v:unknown)=>v==null?'未提供':value(v)+' mm'

function Topology({graph:g,ports}:{graph:NonNullable<Quality['continuous_topology']>;ports:Preview['ports']}){
  const leaves=Object.values(g.leaf_counts)
  const failed=!!g.failures?.length
  return <details open data-testid="continuous-topology">
    <summary>整盒全域连续拓扑 · <span className={g.certified?'st-ok':'st-warn'}>{g.certified?'拓扑通过':failed?'未通过':'未决'}</span></summary>
    <p>{label(g.scope)}（{g.scope}） · 体叶盒数 {leaves.length?leaves.reduce((n,x)=>n+x,0).toLocaleString('zh-CN'):'未提供'}
      {g.represented_leaves!=null&&' · 平铺后 '+g.represented_leaves.toLocaleString('zh-CN')} · 最大深度 {g.max_depth} · 未决盒 {g.unresolved_boxes}</p>
    {g.volume_boxes!=null&&<p>体盒总数 {g.volume_boxes.toLocaleString('zh-CN')} · 总评估盒数 {g.boxes_evaluated.toLocaleString('zh-CN')}</p>}
    {!g.certified&&<p role="alert">{[...g.failures??[],g.reason||g.code].filter(Boolean).map(label).join('、')||'连续覆盖尚未完成'}</p>}
    <p>连续分量　{(['A','B','S'] as const).map(k=>k+' 相 '+value(g.components_continuous[k])).join(' · ')}</p>
    <details><summary>物理面正面积见证 · {g.regions?.length?g.regions.filter(r=>r.face_mask&&r.face_radius_lower_mm>0).length+' / '+g.regions.length:'未提供'}</summary>
      {g.regions?.map((r,i)=><p key={i}>{r.phase} 相 · 分量 {i} · {r.face_mask&&r.face_radius_lower_mm>0?
        label(r.face)+' · 半径下界 '+mm(r.face_radius_lower_mm):'缺少正面积见证'}</p>)}
    </details>
    {ports.map((port,i)=>{
      const o=g.openings?.find(o=>o.port_index===i&&o.side===port.side)
      return <p key={i} className={o?'':'st-warn'}>开口 {i+1} · {port.side} {port.role==='inlet'?'入口':'出口'} · {label(port.face)} · {o?
        <>分量 {o.root} · 半径下界 {mm(o.radius_lower_mm)}</>:'缺少连续开口见证'}</p>
    })}
  </details>
}
function Fragments({audit:a}:{audit:NonNullable<Quality['fragment_audit']>}){
  return <details open={!!a.records.length||!!a.reason||!!a.failures.length}>
    <summary>残片审计 · {a.records.length} 条记录</summary>
    {(a.reason||!!a.failures.length)&&<p role="alert">{[...a.failures,a.reason].filter(Boolean).map(label).join('、')}</p>}
    {a.records.map(r=><p key={r.phase+r.first} className={r.outcome==='rejoined_main'?'':'st-warn'}>
      <b>{r.phase} 相 · {label(r.outcome)}</b>　{r.outcome==='unresolved'&&label(r.reason)}
      扩窗轨迹（格） {Array.from(new Set(r.attempts.map(x=>x.halo))).join(' → ')||'未提供'}
      {r.attempts.length>0&&' · 细化 '+Array.from(new Set(r.attempts.map(x=>x.scale+'×'))).join('、')}
      {r.face_witness?.map(w=><span key={w.root}> · {label(w.face)}半径下界 {mm(w.radius_lower_mm)}</span>)}
    </p>)}
  </details>
}

export function GeometryQuality({plan:p,marks,onLocate}:{plan:Preview|CachedQuality;marks?:QualityMark[];onLocate?:(v:Vec)=>void}){
  const q=p.qc,i='implicit' in p?p.implicit:undefined
  function coordinate(id:string,xyz?:Vec){
    const m=marks?.find(item=>item.id===id)
    return m&&onLocate?<button type="button" data-locate={id} title={'剖切定位 · '+m.label} onClick={()=>onLocate(m.xyz_mm)}>{mm(m.xyz_mm)}</button>:mm(xyz)
  }
  const {wall:w,refinement:r}=q
  return <section className="st-quality" data-testid="geometry-quality" aria-label="芯体几何质检">
    <h3>芯体几何质检 · {label(q.state)}</h3>
    <p>芯体 {label(q.core)} · {label(q.coverage)} · 边界 {label(q.boundary)} · 集流腔密封 {label(q.manifold_seal)}</p>
    {'source_dimension' in p&&<p>原始 {p.source_dimension}D · 控制场 {p.control_dimension}D · 建模 {p.geometry_dimension}D · 法向偏置双壁 normal_offset_v2</p>}
    <p>相位 SHA-256　<code className="st-hash">{p.phase_plan_sha256}</code></p>
    {q.coverage==='screening'&&<p className="st-warn">仅用于进一步建模，抽样不能证明全域无缺陷。</p>}
    <p>本次质检只覆盖芯体。加壳后仍须复核密封、流道隔离和制造要求。</p>
    {(['failures','unresolved','warnings'] as const).map((k,j)=>
      <p className={q[k].length?'st-warn':''} key={k}>{['失败','未决','警告'][j]} · {q[k].map(label).join('、')||'无'}</p>)}
    {w&&<details open><summary>壁厚与净距 · {label(w.state)}</summary>
      <p className={w.certified===true?'st-ok':'st-warn'}>{w.certified===true?'法向分离已证明':'法向分离尚未证明'}
        {w.tube?' · '+label(w.tube.method)+'（'+w.tube.method+'） · 最差切球余量下界 '+mm(w.tube.min_margin_lower_mm):' · 旧版统一下界'}</p>
      <p>实测最小法向厚度 {mm(w.min_normal_mm)} · 工艺门槛 {mm(w.min_required_mm)} · 最小对壁间隙 {mm(w.min_clearance_mm)}</p>
      <p>净距下界 {mm(w.clearance_lower_mm)} · 可达半径下界 {mm(w.reach_lower_mm)}</p>
      <p>最薄处 {coordinate('thin',w.min_normal_xyz_mm)} · 最差坐标 {coordinate('worst',w.worst_xyz_mm)}</p><p>{w.reason_zh}</p>
    </details>}
    {marks?.filter(m=>m.pair||m.id.startsWith('opening-')||m.id.endsWith('-first')||m.id.endsWith('-box'))
      .map(m=><p key={m.id}>{m.label}　{coordinate(m.id)}</p>)}
    {q.continuous_topology&&<Topology graph={q.continuous_topology} ports={p.ports}/>}
    {q.fragment_audit&&<Fragments audit={q.fragment_audit}/>}
    {q.ports?.some(port=>port.opposite_mm2>0)&&<p className="st-warn">开口暴露对侧流道，需选择性封堵。</p>}
    {q.distortion&&<details><summary>周期、雅可比与畸变</summary>
      {Object.entries(q.distortion.checks??{}).map(([k,c])=><p key={k}>{label(k)} · {label(c.state)} · 观测 {JSON.stringify(c.observed)}
        {' · 限值 '}{JSON.stringify(c.limit)} · 最差坐标 {coordinate('distortion-'+k,c.worst_xyz_mm)} · {c.reason_zh}</p>)}
    </details>}
    {q.components&&<details><summary>三相连通、孤岛与串流 · {value(q.checked_counts)} 体素</summary>
      <div className="st-table-wrap"><table><thead><tr><th>邻域 / 相</th><th>连通块</th><th>内部孤岛</th><th>边角残片</th><th>混合根（串流检查）</th></tr></thead>
        <tbody>{Object.entries(q.components).flatMap(([n,phases])=>Object.entries(phases).map(([phase,c])=>
          <tr key={n+phase}><th>{n} / {phase==='void'?'空隙':phase}</th><td>{c.count}</td><td>{c.internal}</td><td>{c.boundary_fragments}</td><td>{c.mixed_roots}</td></tr>))}</tbody>
      </table></div>
    </details>}
    {q.ports&&<details><summary>开口贯通与对侧暴露 · {label(q.port_scope)}</summary>
      {q.ports.map((port,j)=><p className={port.opposite_mm2>0||!port.connected_mm2?'st-warn':''} key={j}>
        开口 {j+1} · {port.side} {port.role==='inlet'?'入口':'出口'} · {label(port.face)} · 本侧 {value(port.own_mm2)} mm² · 连通 {value(port.connected_mm2)} mm² · 对侧暴露 {value(port.opposite_mm2)} mm²</p>)}
    </details>}
    {r&&<p>加密复核 · {r.passed?'通过':'未通过'} · {r.direction} · 最大相位差 {r.max_phase_rad} rad · 雅可比相对误差 {r.relative_J} · 壁厚相对误差 {r.relative_t}</p>}
    {i&&'implicit' in p&&<><h3>隐式场 · {i.requested?i.eligible?'允许附带':'禁止附带':'未请求'}</h3>
    <p>至少 {value(i.required_counts)} 点，共 {value(i.required_points)} 点{i.over_limit&&'（超限）'}。允许步长 {value(i.allowed_step_mm)} mm · 实际 {value(i.actual_step_mm)} mm</p>
    {i.qc&&<p>隐式场复核 · {label(i.qc.state)} {i.qc.reason_zh}</p>}
    {i.reasons_zh.map((reason,j)=><p className="st-warn" key={j}>{reason}</p>)}
    {i.requested&&!i.eligible&&<p role="alert">15 件方案未通过。若只需 14 件相位公式包，请取消勾选隐式场后重新预览。</p>}
    <details><summary>{p.export_allowed?'拟发布':'已阻断'} · {p.ordered_names.length} 件 · 预计 {p.estimated_bytes.toLocaleString('zh-CN')} 字节</summary>
      <ol>{p.ordered_names.map(name=><li key={name}>{name}</li>)}</ol></details></>}
    <details><summary>完整质检数据</summary><pre>{JSON.stringify({qc:q,implicit:i},null,2)}</pre></details>
  </section>
}
