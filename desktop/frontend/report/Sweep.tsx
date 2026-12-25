import {useEffect,useMemo,useState} from 'react'
import {GitCompare,Play,Sparkles,Square} from 'lucide-react'
import {displayGate} from '../diagnostics'
import type {Entry} from '../workbench/historyState'
import {formatMetric} from './FactLink'
import {
  sealed,verdict,
  type Binding,type FactSet,type Reference,type SweepApproved,type SweepCard,
  type SweepProposed,type SweepRuntimeSnapshot
} from './protocol'
import type {Flow} from './useReport'

type Props={
  proposed:SweepProposed
  approved?:SweepApproved
  card?:SweepCard
  runtime?:SweepRuntimeSnapshot
  bindings:Binding[]
  sets:FactSet[]
  entries:Entry[]
  flow:Flow
  locked:boolean
  canChat:boolean
}
const stateLabel:Record<string,string>={
  queued:'排队中',running:'计算中',completed:'已完成',failed:'失败',
  paused:'已暂停',cancelled:'已取消',skipped:'已跳过',submitted:'已提交',unfinished:'未完成'
}

export function Sweep({proposed,approved,card,runtime,bindings,sets,entries,flow,locked,canChat}:Props){
  const [selected,setSelected]=useState<number[]>(()=>proposed.points.map(p=>p.index))
  const [policy,setPolicy]=useState<'stop_on_error'|'continue_on_error'>('stop_on_error')
  const [comparePick,setComparePick]=useState<string[]>([])
  const [error,setError]=useState('')

  useEffect(()=>{
    setSelected(proposed.points.map(p=>p.index))
    setError('')
  },[proposed.sweep_id])

  const live=runtime?.sweep_id===proposed.sweep_id?runtime:undefined
  const running=!!live&&['running','stopping'].includes(live.state)

  // Map each approved point request_id -> Binding -> sealed FactSet/v1.
  const rows=useMemo(()=>{
    const indices=approved?approved.selected_indices:proposed.points.map(p=>p.index)
    return indices.map((ptIdx,pos)=>{
      const pt=proposed.points[ptIdx]
      const reqId=approved?.point_requests[pos]
      const rt=live?.points[pos]
      const binding=reqId?bindings.find(b=>b.request_id===reqId):undefined
      const jobId=rt?.job_id??binding?.job_id
      const set=jobId?sets.find(s=>s.origin==='binding'&&s.runs[0]?.job_id===jobId):undefined
      const run=set?.runs[0]
      const entry=jobId?entries.find(e=>e.job_id===jobId):undefined
      const entryState=entry?.state&&['failed','cancelled','paused','running','submitted'].includes(entry.state)?entry.state:undefined
      const state=rt?.state??(run?'completed':binding?(entryState??'unfinished'):approved?'cancelled':'pending')
      return {pt,pos,reqId,rt,binding,set,run,state}
    })
  },[proposed,approved,live,bindings,sets,entries])

  const completedRuns=useMemo(()=>rows.filter(r=>r.run&&r.set).map(r=>({label:r.pt.label,run:r.run!,set:r.set!})),[rows])
  useEffect(()=>{
    if(!running&&completedRuns.length>=2&&completedRuns.length<=4&&comparePick.length===0){
      setComparePick(completedRuns.map(c=>c.run.job_id))
    }
  },[running,completedRuns.length])

  const selectedCells=proposed.points
    .filter(p=>selected.includes(p.index))
    .reduce((sum,p)=>sum+p.cell_count,0)

  function togglePoint(idx:number){
    setError('')
    setSelected(prev=>prev.includes(idx)?prev.filter(i=>i!==idx):[...prev,idx].sort((a,b)=>a-b))
  }
  function toggleCompare(jobId:string){
    setComparePick(prev=>prev.includes(jobId)?prev.filter(x=>x!==jobId):prev.length>=4?prev:[...prev,jobId])
  }

  async function onApprove(){
    if(!card||selected.length<2)return
    setError('')
    try{
      await flow.approveSweep(proposed.sweep_id,proposed.sweep_hash,card.sweep_token,selected,policy)
    }catch(e){setError(String(e))}
  }

  function onCompare(){
    const refs:Reference[]=completedRuns
      .filter(c=>comparePick.includes(c.run.job_id))
      .map(c=>sealed(c.run))
    if(refs.length>=2&&refs.length<=4)void flow.compare(refs)
  }

  function onSummarize(){
    if(!canChat||completedRuns.length===0)return
    const refs=completedRuns.slice(0,8).map(c=>sealed(c.run))
    const list=completedRuns.map(c=>`#${c.run.number} (${proposed.parameter_label}=${c.label}, 别名 r${c.set.seq}c1)`).join('、')
    void flow.send(`请基于已封存的本次参数扫描结果（${list}）分析 ${proposed.parameter_label} 变化对换热量 Q、出口温度与压降的影响，并给出下一步工程建议。`,refs,false)
  }

  const is3d=proposed.points.some(p=>p.actual_shape.length===3)
  const doneCount=rows.filter(r=>['completed','failed','paused','cancelled'].includes(r.state)).length

  return <section className="rp-sweep" data-sweep={proposed.sweep_id} data-sweep-phase={approved?(running?'running':'done'):'proposed'}>
    <div className="rp-heading">
      <h3>参数扫描 · {proposed.base_label} · {proposed.parameter_label}</h3>
      <span className="rp-sweep-meta">
        {proposed.auto_grid?'自动推荐网格':'保留原网格'} · {approved?`${approved.selected_indices.length} 点`:`${selected.length}/${proposed.points.length} 点`}
      </span>
      {!approved&&card&&<button className="primary" data-sweep-approve
        disabled={locked||flow.busy||flow.sweepBusy||selected.length<2}
        onClick={()=>void onApprove()}><Play size={14}/>批准并开始扫描（{selected.length} 点）</button>}
      {running&&live&&<button className="danger" data-sweep-stop
        disabled={live.state==='stopping'}
        onClick={()=>void flow.stopSweep(proposed.sweep_id)}><Square size={14}/>{live.state==='stopping'?'正在停止…':'停止扫描'}</button>}
    </div>

    {proposed.base_changes&&proposed.base_changes.length>0&&<p className="rp-sweep-note" data-sweep-base-changes>
      固定修改项：{proposed.base_changes.map(c=>`${c.field_label} = ${c.quote}`).join(' · ')}
    </p>}

    {!approved&&<div className="rp-sweep-controls">
      <span>总网格单元：<strong>{selectedCells.toLocaleString('zh-CN')}</strong>{(is3d||selectedCells>100000)&&<em className="rp-sweep-warn">（计算量较大，请确认点位数量）</em>}</span>
      <label>单点失败策略
        <select data-sweep-policy value={policy} disabled={!card||flow.busy} onChange={e=>setPolicy(e.target.value as 'stop_on_error'|'continue_on_error')}>
          <option value="stop_on_error">遇单点失败即停（推荐）</option>
          <option value="continue_on_error">跳过失败点继续后续点</option>
        </select>
      </label>
      <small>批量扫描强制人工审批，不会随「自动求解」跳过。</small>
    </div>}

    {running&&live&&<div className="rp-progress" role="status">
      <span>正在扫描第 {Math.min(live.current_pos+1,live.total)} / {live.total} 点（{live.points[live.current_pos]?.label}）</span>
      <progress value={doneCount} max={live.total}/>
    </div>}

    {live?.message&&<p className="rp-sweep-note" role="status">{live.message}</p>}
    {error&&<p role="alert">{error}</p>}
    {!approved&&!card&&!flow.busy&&<p className="rp-sweep-note">此扫描计划已过期或失效，请重新提出扫描条件。</p>}

    <div className="rp-sweep-table-wrap">
      <table className="rp-sweep-table">
        <thead>
          <tr>
            {(!approved||(completedRuns.length>=2&&!running))&&<th scope="col" className="rp-sweep-check">选</th>}
            <th scope="col">{proposed.parameter_label}</th>
            {!approved?<>
              <th scope="col">预检网格</th>
              <th scope="col">单元数</th>
              <th scope="col">预检提示</th>
            </>:<>
              <th scope="col">运行</th>
              <th scope="col">状态</th>
              <th scope="col">换热量 Q</th>
              <th scope="col">A/B 压降</th>
              <th scope="col">能量不平衡</th>
              <th scope="col">桌面核查</th>
            </>}
          </tr>
        </thead>
        <tbody>
          {rows.map(({pt,rt,binding,run,state})=>{
            const num=rt?.number??binding?.number??run?.number
            const gate=run?displayGate(run.nu_only_applicability,run.converged,run.physics_ok,run.applicability_ok,run.eligibility):undefined
            return <tr key={pt.index} data-sweep-row={pt.index} data-state={state}>
              {!approved&&<td className="rp-sweep-check">
                <label className="rp-sweep-check-hit">
                  <input type="checkbox" aria-label={`选择点位 ${pt.label}`} disabled={!card||flow.busy}
                    checked={selected.includes(pt.index)} onChange={()=>togglePoint(pt.index)}/>
                </label>
              </td>}
              {approved&&completedRuns.length>=2&&!running&&<td className="rp-sweep-check">
                {run?<label className="rp-sweep-check-hit">
                  <input type="checkbox" aria-label={`选择 #${run.number} 参与对比`}
                    checked={comparePick.includes(run.job_id)}
                    disabled={!comparePick.includes(run.job_id)&&comparePick.length>=4}
                    onChange={()=>toggleCompare(run.job_id)}/>
                </label>:null}
              </td>}
              <td><strong>{pt.label}</strong></td>
              {!approved?<>
                <td>{pt.actual_shape.join(' × ')}</td>
                <td>{pt.cell_count.toLocaleString('zh-CN')}</td>
                <td>{pt.warning_count>0?<details><summary>{pt.warning_count} 条提示</summary>{pt.warnings.map((w,i)=><p key={i}>{w}</p>)}</details>:'无'}</td>
              </>:<>
                <td>{num?`#${num}`:'—'}</td>
                <td>{stateLabel[state]??state}{rt?.error?<small className="rp-sweep-err">{rt.error}</small>:null}</td>
                <td>{run?formatMetric(run.metrics.Q):'—'}</td>
                <td>{run?`${formatMetric(run.metrics.dP_A)} / ${formatMetric(run.metrics.dP_B)}`:'—'}</td>
                <td>{run?formatMetric(run.metrics.energy_imbalance_rel):'—'}</td>
                <td className={gate?(gate.ok?'green':'warn'):undefined}>{gate?verdict(gate.status):'—'}</td>
              </>}
            </tr>
          })}
        </tbody>
      </table>
    </div>

    {approved&&!running&&completedRuns.length>0&&<div className="rp-sweep-actions">
      {completedRuns.length>=2&&<button type="button" data-sweep-compare
        disabled={flow.busy||locked||!!flow.card||comparePick.length<2||comparePick.length>4}
        title="从本次扫描已完成点位中选择 2–4 个发起原生工况对比与双图巡检"
        onClick={onCompare}><GitCompare size={14}/>对比所选（{comparePick.length} 点）</button>}
      <button type="button" data-sweep-summarize
        disabled={flow.busy||locked||!canChat}
        title="显式发送本次已封存扫描结果给当前模型进行工程解读（不会自动联网）"
        onClick={onSummarize}><Sparkles size={14}/>请 AI 解读本次扫描</button>
    </div>}
  </section>
}
