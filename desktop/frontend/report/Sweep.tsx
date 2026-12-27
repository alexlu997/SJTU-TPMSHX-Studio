import {CalibrationBadge} from '../CalibrationBadge'
import {useEffect,useState} from 'react'
import {Play,Square} from 'lucide-react'
import {fluidNames,pressure} from '../data'
import {ComputeLimit} from './Settings'
import {SweepCharts,type Preferences} from './SweepCharts'
import type {FactRef,FactSet,InspectSweep,SweepApproved,SweepCard,SweepProposed,SweepReading,SweepRuntimeSnapshot} from './protocol'
import type {Flow} from './useReport'

type Props={
  proposed:SweepProposed
  approved?:SweepApproved
  card?:SweepCard
  runtime?:SweepRuntimeSnapshot
  reading?:SweepReading
  sources:FactSet[]
  focus?:FactRef
  inspect?:InspectSweep
  preferences:Preferences
  retry:(message?:string)=>void
  flow:Flow
  locked:boolean
  canChat:boolean
}

export function Sweep({proposed,approved,card,runtime,reading,sources,focus,inspect,preferences,retry,flow,locked,canChat}:Props){
  const [selected,setSelected]=useState<number[]>(()=>proposed.points.map(p=>p.index))
  const [policy,setPolicy]=useState<'stop_on_error'|'continue_on_error'>('stop_on_error')

  useEffect(()=>{
    setSelected(proposed.points.map(p=>p.index))
  },[proposed.sweep_id])

  const live=runtime?.sweep_id===proposed.sweep_id?runtime:undefined
  const running=!!live&&['running','stopping'].includes(live.state)

  const selectedCells=proposed.points
    .filter(p=>selected.includes(p.index))
    .reduce((sum,p)=>sum+p.cell_count,0)

  function togglePoint(idx:number){
    setSelected(prev=>prev.includes(idx)?prev.filter(i=>i!==idx):[...prev,idx].sort((a,b)=>a-b))
  }
  const missingEvidence=proposed.points.some(p=>selected.includes(p.index)&&p.calibration_evidence?.stage!=='prepared')
  async function onApprove(){
    if(!card||missingEvidence||selected.length<2)return
    await flow.approveSweep(proposed.sweep_id,proposed.sweep_hash,card.sweep_token,selected,policy)
  }

  const is3d=proposed.points.some(p=>p.actual_shape.length===3)
  const doneCount=live?.points.filter(p=>p.state==='completed').length??0
  const checked=reading?.view?.points.filter(p=>p.status==='verified').length??0
  const rechecking=reading?.checking||reading?.view&&reading.view.key.hash!==flow.doc?.hash
  const disabled=!!rechecking||locked||flow.busy||flow.sweepBusy||!!flow.card||!!flow.sweepCard
  return <section tabIndex={-1} className="rp-sweep" data-sweep={proposed.sweep_id} data-sources={sources.map(s=>s.seq).join(' ')}
    data-sweep-phase={approved?(running?'running':'done'):'proposed'}>
    <div className="rp-heading">
      <h3>参数扫描 · {proposed.base_label} · {proposed.parameter_label}</h3>
      <span className="rp-sweep-meta">
        {proposed.auto_grid?'自动推荐网格':'保留原网格'} · {approved?`${approved.selected_indices.length} 点`:`${selected.length}/${proposed.points.length} 点`}
      </span>
      {!approved&&card&&<button className="primary" data-sweep-approve
        disabled={locked||flow.busy||flow.sweepBusy||missingEvidence||selected.length<2}
        onClick={()=>void onApprove()}><Play size={14}/>批准并开始扫描（{selected.length} 点）</button>}
      {running&&live&&<button className="danger" data-sweep-stop
        disabled={live.state==='stopping'}
        onClick={()=>void flow.stopSweep(proposed.sweep_id)}><Square size={14}/>{live.state==='stopping'?'正在停止…':'停止扫描'}</button>}
    </div>

    {proposed.base_kind==='run'&&proposed.points.some(p=>p.calibration_evidence)&&<p>历史基准已复制到当前实验口径，请逐点核对预检依据。</p>}
    {approved&&<details><summary>已批准点位的预检依据</summary>
      {proposed.points.filter(p=>approved.selected_indices.includes(p.index)).map(p=><div key={p.index}>{p.label}
        <CalibrationBadge calibration_evidence={p.calibration_evidence}/></div>)}</details>}
    {!approved&&proposed.base_changes&&proposed.base_changes.length>0&&<p className="rp-sweep-note" data-sweep-base-changes>
      固定修改项：{proposed.base_changes.map(c=>`${c.field_label} = ${c.quote}`).join(' · ')}
    </p>}

    {!approved&&card?.inlets&&<details className="rp-sweep-note">
      <summary>核对两侧入口</summary>
      {card.inlets.map(p=><div key={p.index}>
        <strong>{proposed.points.find(pt=>pt.index===p.index)?.label}</strong>
        {(['A','B'] as const).map(side=>{
          const f=p[`fluid_${side}`]
          return <p key={side}>{side} 侧 · {fluidNames[f.type]} · {f.T_in_K} K · 绝压 {pressure(f.P_in_Pa)} ·
            {f.mass_flow_kg_s==null?` ${f.u_mps} m/s`:` ${f.mass_flow_kg_s} kg/s`}</p>
        })}
      </div>)}
    </details>}

    {!approved&&<div className="rp-sweep-controls">
      <span>总网格单元：<strong>{selectedCells.toLocaleString('zh-CN')}</strong>{(is3d||selectedCells>100000)&&<em className="rp-sweep-warn">（计算量较大，请确认点位数量）</em>}</span>
      <label>单点失败策略
        <select data-sweep-policy value={policy} disabled={!card||flow.busy} onChange={e=>setPolicy(e.target.value as 'stop_on_error'|'continue_on_error')}>
          <option value="stop_on_error">遇单点失败即停（推荐）</option>
          <option value="continue_on_error">跳过失败点继续后续点</option>
        </select>
      </label>
      {card&&<ComputeLimit shape={proposed.points.every(p=>p.actual_shape.join()===proposed.points[0].actual_shape.join())?proposed.points[0].actual_shape:undefined}/>}
      <small>批量扫描强制人工审批，不会随「自动求解」跳过。</small>
    </div>}

    {running&&live&&<div className="rp-progress" role="status">
      <span>正在扫描第 {Math.min(live.current_pos+1,live.total)} / {live.total} 点 · 已完成 {doneCount}/{live.total} · 已复核 {checked}/{live.total}</span>
      <progress value={doneCount} max={live.total}/>
    </div>}

    {live?.message&&<p className="rp-sweep-note" role="status">{live.message}</p>}
    {!approved&&!card&&!flow.busy&&<p className="rp-sweep-note">此扫描计划已过期或失效，请重新提出扫描条件。</p>}

    {rechecking&&<p role="status">正在重新核验点位，下方为上次核验结果。</p>}
    {approved?<>{reading?.error?<div role="alert">{reading.error} <button onClick={()=>retry()}>重新核验</button></div>:
      reading?.view?<SweepCharts key={proposed.sweep_id} view={reading.view} focus={focus} sources={sources}
        preferences={preferences} retry={retry} inspect={inspect} disabled={disabled} canChat={canChat} flow={flow}/>:
        <p role="status">正在复核 {approved.selected_indices.length} 个点位…</p>}
    </>:<div className="rp-sweep-table-wrap">
      <table className="rp-sweep-table">
        <thead><tr>
          <th scope="col" className="rp-sweep-check">选</th>
          <th scope="col">{proposed.parameter_label}</th>
          <th scope="col">预检网格</th>
          <th scope="col">单元数</th>
          <th scope="col">预检提示</th>
        </tr></thead>
        <tbody>{proposed.points.map(pt=><tr key={pt.index} data-sweep-row={pt.index}>
          <td className="rp-sweep-check"><label className="rp-sweep-check-hit">
            <input type="checkbox" aria-label={'选择点位 '+pt.label} disabled={!card||flow.busy}
              checked={selected.includes(pt.index)} onChange={()=>togglePoint(pt.index)}/>
          </label></td>
          <td><strong>{pt.label}</strong><CalibrationBadge calibration_evidence={pt.calibration_evidence}/></td>
          <td>{pt.actual_shape.join(' × ')}</td>
          <td>{pt.cell_count.toLocaleString('zh-CN')}</td>
          <td>{pt.warning_count>0?<details><summary>{pt.warning_count} 条提示</summary>
            {pt.warnings.map((w,i)=><p key={i}>{w}</p>)}</details>:'无'}</td>
        </tr>)}</tbody>
      </table>
    </div>}
  </section>
}
