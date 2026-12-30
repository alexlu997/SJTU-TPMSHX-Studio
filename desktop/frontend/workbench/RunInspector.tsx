import {Paraview} from '../study/Paraview'
import {CalibrationBadge} from '../CalibrationBadge'
import {ArchiveParameters} from './ArchiveParameters'
import {center, idx, interpolated, phases, reading, type Field, type Metric, type Probe} from '../data'
import {useLayoutEffect,useState} from 'react'
import {runtime,type measureFrame} from '../computeClient'
import {fieldGate} from '../diagnostics'
import {Diagnostics} from '../DiagnosticSummary'
import {formatMetric} from '../report/FactLink'
import {qualification, type Selection} from './history'
import type {Groups} from '../fieldGroups'
import {codes,displayed,units,type Quantity} from '../scalars'

function Row({name, value, cls = ''}: {name: string; value: string; cls?: string}) {
  return <div className="row"><span>{name}</span><strong className={cls}>{value}</strong></div>
}

function Value({name, q, value, main = false, signed = false}: {name:string;q:Quantity;value:number;main?:boolean;signed?:boolean}) {
  const unit=q==='pressure'?'Pa':units[q]
  const tiny=signed&&value!==0&&Math.abs(value)<.00005
  return <div className="row"><span>{name}</span>
    <strong className={main?'reading':''} title={`${value} ${unit}`} data-exact={value} data-unit={unit}>
      {signed&&value>0?'+':''}{tiny?value.toExponential(3):displayed(q,value).toFixed(4)} {units[q]}</strong>
  </div>
}

function AllValues({groups,index,side}:{groups:Groups;index:number;side:number}){
  const [components,setComponents]=useState<number[]>()
  useLayoutEffect(()=>{
    let active=true
    setComponents(undefined)
    groups.all()
    groups.vector(side,values=>{if(active)setComponents(values.map(a=>a[index]))})
    return ()=>{active=false}
  },[groups,index,side])
  return <div className="all-values">
    {(['temperature','pressure','speed'] as const).map(q=>{
      const label={temperature:'温度',pressure:'绝对压力',speed:'速度大小'}[q]
      return <div key={q}>{groups.cache[q]?.values.map((a,i)=><Value key={i} name={`${label} ${'ABS'[i]}`} q={q} value={a[index]}/>)??<p>{label} · {groups.warning?'未加载':'读取中…'}</p>}</div>
    })}
    <h3>{phases[side]} · 单元中心速度分量</h3>
    {components?.map((v,i)=><Value key={i} name={'uvw'[i]} value={v} q="speed" signed/>)??<p>{groups.warning?'未加载':'读取中…'}</p>}
  </div>
}

function Readings({f, probe, groups}: {f: Field; probe: Probe; groups: Groups}) {
  const position = probe.world ?? probe.cursor!
  const {scalar,quantity:q,view:{phase}}=groups,index=idx(f,probe)
  const [open,setOpen]=useState(false)
  const value=reading(f,probe,phase,scalar)
  if(value===undefined||groups.wanted!==q)return <p role="status">正在更新读数…</p>
  const source=probe.vertex?'顶点插值':probe.smooth?'双线性插值':'单元值'
  return <>
    <Value main name={`${codes[q][phase]} ${source}`} q={q} value={value}/>
    <Row name="光标 / mm" value={position.map(v => (1000*v).toFixed(4)).join('，')}/>
    <Row name="单元索引（从 0 起）" value={probe.slice(0,f.shape.length).join('，')}/>
    <Row name="中心 / mm" value={f.axes.map((a,i) => center(a,probe[i]).toFixed(4)).join('，')}/>
    {scalar.values.map((a,i) => <div className="cell-value" key={i}>
      <Value name={phases[i]+' 原值'} q={q} value={a[index]}/>
      {probe.smooth && <Value name="插值显示" q={q} value={interpolated(f,i,probe,scalar)}/>}
    </div>)}
    <details onToggle={e=>setOpen(e.currentTarget.open)}><summary>全部物理量</summary>
      {open&&<AllValues groups={groups} index={index} side={phase===1?1:0}/>}
    </details>
  </>
}

function isCrossFlowPreview(grid:Field['grid']){
  const a=grid.ports?.find(p=>p.side==='A'&&p.role==='inlet')?.flow_direction
  const b=grid.ports?.find(p=>p.side==='B'&&p.role==='inlet')?.flow_direction
  if(!a||!b||a.length<2||b.length<2)return false
  const dot=a[0]*b[0]+a[1]*b[1]+(a[2]??0)*(b[2]??0)
  return Number.isFinite(dot)&&Math.abs(dot)<0.5
}

function EngineeringMetrics({metrics,crossFlow}:{metrics?:Record<string,Metric>;crossFlow:boolean}){
  if(!metrics||!Object.keys(metrics).length)return null
  const fmt=(k:string)=>{
    const m=metrics[k]
    return m?.status==='available'&&m.value!==null?formatMetric(m,k):'—'
  }
  const titleOf=(k:string)=>{
    const m=metrics[k]
    return m?.status==='available'&&m.value!==null?`${m.value} ${m.unit}`:undefined
  }
  const sideRows:[string,string,string][]= [
    ['hv','h_v_A','h_v_B'],
    ['hA','h_A_A','h_A_B'],
    ['Nu','Nu_A','Nu_B'],
    ['Re','Re_A','Re_B'],
    ['fD (达西)','f_D_A','f_D_B'],
    ['fF (范宁)','f_F_A','f_F_B'],
  ]
  return <section className="h30-section">
    <details className="h30-panel" open>
      <summary>工程性能指标（H30）</summary>
      <div className="h30-group">
        <Row name="LMTD" value={fmt('LMTD')}/>
        <Row name="总热导 UA" value={fmt('UA')}/>
        <Row name="总传热系数 U" value={fmt('U')}/>
        <Row name="有效度 ε" value={fmt('effectiveness')}/>
        <Row name="传热单元数 NTU" value={fmt('NTU')}/>
      </div>
      {crossFlow&&<p className="h30-basis-note">叉流按逆流端差计算，未作叉流修正。</p>}
      <table className="h30-side-table" aria-label="双侧流动与换热工程指标">
        <thead><tr><th scope="col">指标</th><th scope="col">A 侧</th><th scope="col">B 侧</th></tr></thead>
        <tbody>{sideRows.map(([label,ka,kb])=><tr key={label}>
          <th scope="row">{label}</th>
          <td title={titleOf(ka)}>{fmt(ka)}</td>
          <td title={titleOf(kb)}>{fmt(kb)}</td>
        </tr>)}</tbody>
      </table>
    </details>
  </section>
}

export function RunInspector({ntop,receipt,updating,selection, groups, probe, onClear,load,save,timing,frame}: {ntop?:{open:()=>void;reason?:string;build?:boolean};receipt?:string;updating?:boolean;timing?:string;frame?:ReturnType<typeof measureFrame>;save?:(kind:'png'|'csv')=>void;load?:()=>void;selection: Selection; groups: Groups; probe: Probe | null; onClear: () => void}) {
  const {field: f, run: {job: {warnings}}} = selection
  const run=runtime(selection.run.job)
  const energy = f.metrics.energy_imbalance_rel.value
  const {physical} = f.requirements
  const {status,applicability,ok,lines,notice} = fieldGate(f,warnings)
  const reasons = Object.keys(f.requirements).filter(key=>f.requirements[key]!==true)
  const failed = [!f.converged && '求解未收敛', physical === false && '物理核查未通过', applicability === false && '适用范围未通过'].filter(Boolean)
  const rejected = failed.length > 0 || status === 'rejected'
  const badge = (passed: boolean) => passed ? 'badge green' : 'badge warn'
  const check = (v: boolean) => v === true ? '通过' : v === false ? '未通过' : '未核实'
  return <>
    <section tabIndex={-1} className={'verdict'+(ok ? ' pass' : '')}>
      <h3 title={notice}>{ok ? '通过计算门槛' : rejected ? '不可用于设计' : '设计资格未核实'}</h3>
      <p>{ok ? '当前算例通过核查，不代表实验验证。' : failed.length ? failed.join('、')+'。' : rejected ? '设计资格未通过。' : '核查信息不完整，请核实后再使用。'}</p>
      <Diagnostics key={selection.run.job.id} lines={lines} ok={ok} reasons={reasons}/>
    </section>
    <CalibrationBadge {...selection.run.entry} calibration_evidence={selection.run.job.calibration_evidence}
      converged={f.converged} formal_eligible={f.status==='eligible'?true:f.status==='rejected'?false:null}/>
    {selection.run.entry&&<ArchiveParameters key={selection.run.job.id+':'+selection.run.entry.row_version} row={selection.run.entry}/>}
    {(selection.run.entry||ntop)&&<div className="result-save">
      <button data-load-case disabled={!load} onClick={load}>{selection.run.entry?.read_only?'复制为当前实验口径草稿':'载入参数到算例'}</button>
      <button title="导出当前场图 PNG" aria-label="导出场图 PNG" data-export-png disabled={!save} onClick={()=>save?.('png')}>PNG</button>
      <button title="导出指标 CSV" aria-label="导出指标 CSV" data-export-csv disabled={!save} onClick={()=>save?.('csv')}>CSV</button>
      {ntop&&<button data-export-ntop title={ntop.reason} disabled={!!ntop.reason} onClick={ntop.open}>{ntop.build?'导出与 nTop 建模':'导出 nTop 逆向包'}</button>}
    </div>}
    {selection.run.entry&&<Paraview key={f.result_id} generation={f.generation} is3D={f.shape.length===3}
      source={{kind:'history',job_id:f.job_id,row_version:selection.run.entry.row_version,expected_result_id:f.result_id}}/>}
    {ntop?.reason&&<p className="save-receipt">{ntop.reason}</p>}
    {receipt&&<p className="save-receipt" role="status">{receipt}</p>}
    <section><h3>结果核查</h3>
      <Row name="收敛状态" value={f.converged ? '已收敛' : '未收敛'} cls={badge(f.converged)}/>
      <Row name="能量不平衡率" value={energy == null ? '—' : (energy*100).toFixed(4)+' %'}/>
      <Row name="物理检查" cls={badge(physical)} value={check(physical)}/>
      <Row name="适用范围" cls={badge(applicability)} value={check(applicability)}/>
      <Row name="设计资格" cls={badge(ok)} value={qualification(status)}/>
    </section>
    <EngineeringMetrics metrics={f.engineeringMetrics} crossFlow={isCrossFlowPreview(f.grid)}/>
    <section className="readings" data-probe={!updating && probe && '__TM1_SELF_CHECK__' in window ?
      JSON.stringify({world: probe.world, index: probe.slice(), vertex: probe.vertex}) : undefined}>
      <h3>定点读数{probe && <button onClick={onClear}>清除</button>}</h3>
      {updating?<p role="status">正在更新读数…</p>:probe ? <Readings f={f} groups={groups} probe={probe}/> : <p>点击场图或切片，读取单元原值。</p>}
    </section>
    {run&&run.result_id===f.result_id&&<section data-run-details><h3>本次计算</h3>
      <Row name="线程上限" value={String(run.cpu_limit)}/>
      {run.effective_threads&&<Row name="实际使用线程" value={String(run.effective_threads)}/>}
      {timing&&<p>{timing}</p>}
      {frame&&<>
        <Row name="启动至完成" value={Math.ceil(frame.complete)+' ms'}/>
        <Row name="启动至首帧" value={Math.ceil(frame.frame)+' ms'}/>
        <Row name="收到完成至首帧" value={Math.floor(frame.lower)+' ms'}/>
        <Row name="首帧估计区间宽度" value={Math.ceil(frame.upper-frame.lower)+' ms'}/>
        {frame.afterSolve!==undefined&&<Row name="求解结束至首帧" value={'≤ '+Math.ceil(frame.afterSolve)+' ms'}/>}
        <p>首帧取可见场图提交后的下一帧。上界包含状态查询往返。</p>
      </>}
    </section>}
    <section><h3>计算网格</h3>
      <Row name="尺寸 / mm" value={f.grid.domain_m.map(v => +(v*1000).toFixed(3)).join(' × ')}/>
      <Row name="实际网格" value={f.shape.join(' × ')}/>
      <Row name="单元数" value={f.shape.reduce((a,b) => a*b,1).toLocaleString()}/>
    </section>
  </>
}
