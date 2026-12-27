import {Figures} from './Figure'
import {useState,useLayoutEffect} from 'react'
import {ArrowUpRight} from 'lucide-react'
import {fluidNames} from '../data'
import {displayGate} from '../diagnostics'
import {FactCalibration,formatMetric,h30MetricKeys,h30MetricName,isH30Metric,metricName,type Inspect} from './FactLink'
import {computePec,isCrossFlowDirs,resolveFact,sealed,verdict,type FactSet,type FactRef,type Reference} from './protocol'

type Props={set:FactSet;narrow:boolean;checked?:boolean;focus?:FactRef;inspect?:Inspect;retry:()=>void;compare?:(refs:Reference[])=>void}
function signed(x:number){return (x>0?'+':'')+Number(x.toPrecision(5))}
function deltaUnitLabel(key:string,unit?:string){
  if(unit==='Pa')return 'kPa'
  if(key==='energy_imbalance_rel')return '百分点'
  if(unit==='1')return ''
  if(unit==='W/(m2 K)')return 'W/(m²·K)'
  if(unit==='W/(m3 K)')return 'W/(m³·K)'
  return unit??''
}
export function Compare({set,narrow,focus,checked,inspect,compare,retry}:Props){
  const {comparison:diff,runs}=set
  const [target,choose]=useState(1)
  const [more,expand]=useState(false)
  const [showH30,toggleH30]=useState(false)
  const grouped=diff?.grouped_only===true
  const cols=grouped?diff.groups!.flatMap(g=>g.columns):runs.map((_,i)=>i).filter(i=>!narrow||!i||i===target)
  const keys=Object.keys(metricName)
  const hasH30=runs.some(r=>h30MetricKeys.some(k=>k in r.metrics))
  const pecFor=(side:'A'|'B',i:number)=>diff?.pec?.[side]?.[i]??computePec(runs[0]?.metrics,runs[i]?.metrics,side,i===0)
  const hasPec=!!diff&&!grouped&&hasH30
  useLayoutEffect(()=>{
    if(!focus)return
    if(focus.column)choose(focus.column)
    if(keys.indexOf(focus.metric)>=6)expand(true)
    if(isH30Metric(focus.metric))toggleH30(true)
    const frame=requestAnimationFrame(()=>{
      const el=document.getElementById('fact-'+set.seq+'-'+focus.column+'-'+focus.metric)
      el?.focus({preventScroll:true})
      el?.scrollIntoView({block:'center'})
    })
    return ()=>cancelAnimationFrame(frame)
  },[focus])
  const extra=diff?.columns.slice(1).flatMap((v,i)=>v.changed_factors.length?['#'+runs[i+1].number+'　'+v.changed_factors.join('、')]:[])??[]
  return <section className="comparison" data-columns={cols.length} data-evidence={set.seq}>
    <div className="rp-heading"><h2>{diff?'工况对比':'核验指标'}</h2>
      <span role="status">{checked?'原件已核验':checked===false?'生成时快照 · 原件未核实':'生成时快照 · 正在核验'}</span>
      {checked===false&&<button onClick={retry}>重新核验</button>}
      {!grouped&&narrow&&runs.length>2&&<select aria-label="对比目标" value={target} onChange={e=>choose(Number(e.target.value))}>
        {runs.slice(1).map((r,i)=><option key={r.job_id} value={i+1}>对比 #{r.number}</option>)}</select>}
    </div>
    {grouped&&<p role="note" data-testid="grouped-only">口径不同，仅分组并列，不跨组排名或计算统一差值/PEC。</p>}
    <div style={{overflowX:'auto'}}><table><thead>
    {grouped&&<tr><th scope="col">计算口径</th>{diff.groups!.map((g,i)=>
      <th key={i} scope="colgroup" colSpan={g.columns.length}>组 {i+1} · {g.policy_id}
        <small>{g.formula_version}</small><small style={{overflowWrap:'anywhere'}}>{g.resources_sha256}</small></th>)}</tr>}
    <tr><th scope="col">{diff?'指标 / 工况':'指标'}</th>{cols.map(i=>{
      const r=runs[i]
      return <th key={i} data-target={i===target} scope="col"><button data-inspect={i} disabled={!inspect||!checked} title="在工作台查看场图" onClick={()=>inspect?.(set,i)}>
        #{r.number} · {r.dimension}D<ArrowUpRight size={14}/></button>
        {grouped?<small>{diff.columns[i].physics_label} · {diff.columns[i].changed_factors.join('、')||'无差异项'}</small>:diff&&(i===0?<span>基准</span>:<button data-base={i} disabled={!checked||!compare} onClick={()=>compare?.([r,...runs.filter(x=>x!==r)].map(sealed))}>设为基准</button>)}</th>
    })}</tr></thead>
    <tbody><tr><th scope="row">执行依据</th>{cols.map(i=><td key={i}><FactCalibration run={runs[i]}/></td>)}</tr><tr><th scope="row">结构与工质</th>{cols.map(i=>{
      const r=runs[i]
      return <td key={i}>{r.topology} · {fluidNames[r.inlets.A.type]}–{fluidNames[r.inlets.B.type]}<small>{r.actual_shape.join(' × ')}</small></td>
    })}</tr>
    {keys.slice(0,more?keys.length:6).map(key=><tr key={key}><th scope="row">{metricName[key]}</th>{cols.map(i=>{
      const m=resolveFact(set,{fact_set_id:set.id,seq:set.seq,column:i,metric:key})
      const cell=diff?.rows.find(r=>r.metric===key)?.cells[i]
      const unit=m?.unit
      const dUnit=deltaUnitLabel(key,unit)
      return <td key={i} tabIndex={-1} id={'fact-'+set.seq+'-'+i+'-'+key} data-value={m?.value} title={m&&m.value+' '+unit}>
        {m?formatMetric(m,key):'未核实'}
        {!grouped&&i>0&&cell&&<small data-delta={cell.delta} data-relative={cell.relative_pct}>
          {cell.delta!==null&&<>Δ {signed(cell.delta/(unit==='Pa'?1000:1))}{dUnit?' '+dUnit:''} · </>}
          {cell.reason||signed(cell.relative_pct!)+'%'}</small>}
      </td>
    })}</tr>)}
    {hasPec&&(['A','B'] as const).map(side=>{
      const key=`PEC_${side}`
      return <tr key={key} className="pec-row" data-pec-row={side}><th scope="row">{h30MetricName[key]}</th>{cols.map(i=>{
        const p=pecFor(side,i)
        const ok=p.status==='available'&&p.value!==null
        const gain=ok&&i>0&&p.value!>1
        return <td key={i} className={gain?'pec-gain':undefined} data-pec={ok?p.value:undefined} title={ok?`${p.value} (相对基准 #${runs[0].number})`:p.reason}>
          {ok?Number(p.value!.toPrecision(4)):'—'}
          <small>{i===0?(ok?'基准':p.reason):ok?signed((p.value!-1)*100)+'%':p.reason}</small>
        </td>
      })}</tr>
    })}
    {showH30&&hasH30&&h30MetricKeys.map(key=><tr key={key} className="h30-compare-row"><th scope="row">{h30MetricName[key]}</th>{cols.map(i=>{
      const m=resolveFact(set,{fact_set_id:set.id,seq:set.seq,column:i,metric:key})
      const cell=diff?.engineering_rows?.find(r=>r.metric===key)?.cells[i]
      const unit=m?.unit
      const dUnit=deltaUnitLabel(key,unit)
      return <td key={i} tabIndex={-1} id={'fact-'+set.seq+'-'+i+'-'+key} data-value={m?.value} title={m&&m.value+' '+unit}>
        {m?formatMetric(m,key):'未核实'}
        {!grouped&&i>0&&cell&&<small data-delta={cell.delta} data-relative={cell.relative_pct}>
          {cell.delta!==null&&<>Δ {signed(cell.delta/(unit==='Pa'?1000:1))}{dUnit?' '+dUnit:''} · </>}
          {cell.reason||signed(cell.relative_pct!)+'%'}</small>}
      </td>
    })}</tr>)}
    <tr><th scope="row">桌面核查</th>{cols.map(i=>{
      const r=runs[i],gate=displayGate(r.nu_only_applicability,r.converged,r.physics_ok,r.applicability_ok,r.eligibility)
      return <td key={i} className={gate.ok?'green':'warn'} title={gate.notice}>{verdict(gate.status)}{gate.notice&&<small>未计入 Nu 范围</small>}</td>
    })}</tr></tbody></table></div>
    <div className="fact-toggles">
      <button className="fact-more" aria-expanded={more} onClick={()=>expand(!more)}>{more?'收起入口参数':'展开入口参数'}</button>
      {hasH30&&<button className="fact-more" data-h30-toggle aria-expanded={showH30} onClick={()=>toggleH30(!showH30)}>{showH30?'收起工程指标':'展开工程指标（H30）'}</button>}
    </div>
    {showH30&&hasH30&&runs.some(r=>isCrossFlowDirs(r.ports?.A?.dir,r.ports?.B?.dir))&&
      <p className="h30-basis-note">叉流按逆流端差计算，未作叉流修正（LMTD、UA、U、NTU 均为逆流基准表观值）。</p>}
    {diff&&!grouped&&<span className="diff-note">Δ 为各列减去基准 #{runs[0].number}{hasPec?'；PEC = (Nu/Nu₀)/(fD/fD₀)^(1/3)':''}。多项工况同时变化时，不能归因于单一因素。</span>}
    {!grouped&&extra.map(v=><p key={v}>{v}</p>)}
    <Figures set={set} target={target} choose={choose}/>
  </section>
}
