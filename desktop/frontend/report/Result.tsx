import {FactCalibration} from './FactLink'
import {solveLabel} from '../computeClient'
import {Figures} from './Figure'
import type {FactRef,FactSet} from './protocol'
import {useEffect,useLayoutEffect,useRef,useState} from 'react'
import {heat,pressure} from '../data'
import {ArrowUpRight,CircleCheck,TriangleAlert} from 'lucide-react'
import {call,connection,historyBatch} from '../bridge'
import type {Job,Metric} from '../data'
import type {Entry,Page} from '../workbench/historyState'
import {checkFacts,isCrossFlowDirs,reference,sealed,verdict,type EvidenceRun,type Facts,type Binding} from './protocol'
import {formatMetric,h30MetricKeys,h30MetricName,isH30Metric} from './FactLink'
import {displayGate} from '../diagnostics'
import {Diagnostics} from '../DiagnosticSummary'
import {Progress} from './Progress'

export type RunProps={job?:Job;control:(action:'pause'|'cancel')=>void;view?:(row:Entry)=>void;entries:Entry[]}
function metric(m:Metric){
  if(m.value===null)return '未核实'
  return m.unit==='1'?Number((100*m.value).toPrecision(5))+' %':m.value.toLocaleString('zh-CN',{maximumFractionDigits:3})+' '+m.unit
}
// Coalesce all references mounted in the same React commit.
let waiting=new Map<string,((row:Entry|undefined|null)=>void)[]>()
function batchLookup(jobId:string){
  return new Promise<Entry|undefined|null>(resolve=>{
    const generation=connection()
    if(!waiting.size)queueMicrotask(async()=>{
      const group=waiting
      waiting=new Map()
      try{
        if(generation!==connection())throw Error('已断开连接')
        const rows=await historyBatch([...group.keys()])
        const byId=new Map(rows.map(row=>[row.job_id,row]))
        for(const [id,callbacks] of group)callbacks.forEach(fn=>fn(byId.get(id)))
      }catch{
        for(const callbacks of group.values())callbacks.forEach(fn=>fn(null))
      }
    })
    const list=waiting.get(jobId)??[]
    list.push(resolve);waiting.set(jobId,list)
  })
}
async function findEntry(binding:Binding,live:()=>boolean){
  const found=await batchLookup(binding.job_id)
  if(found!==null||!live())return found??undefined
  for(const visibility of ['visible','hidden']){
    let cursor:string|null=null
    do{
      const page:Page=await call('history_list',{visibility,limit:30,cursor})
      if(!live())return
      const row=page.items.find(r=>r.job_id===binding.job_id)
      if(row)return row
      cursor=page.next_cursor
    }while(cursor)
  }
}
export function Result({binding,job,view,control,entries,proof,evidence,focus,seal,checked,recheck}:RunProps&{checked?:boolean;recheck:()=>void;binding:Binding;proof?:EvidenceRun;evidence?:FactSet;focus?:FactRef;seal?:(r:ReturnType<typeof reference>)=>void}){
  const current=job?.id===binding.job_id?job:undefined
  const active=!!current&&['submitted','running'].includes(current.state)
  const [result,set]=useState<{row:Entry;facts?:Facts}>()
  const [error,fail]=useState('')
  const [retry,refresh]=useState(0)
  const [more,expand]=useState(false)
  const [showH30,toggleH30]=useState(false)
  const known=entries.find(r=>r.job_id===binding.job_id)
  useEffect(()=>{
    let live=true
    set(prev=>prev?.facts&&proof&&prev.facts.job_id===proof.job_id&&prev.facts.row_version===proof.row_version&&
      prev.facts.result_sha256===proof.result_sha256&&(prev.facts as EvidenceRun).metrics_sha256===proof.metrics_sha256?prev:undefined)
    fail('')
    if(active||proof&&!checked)return
    async function load(){
      const row=known??await findEntry(binding,()=>live)
      if(!live)return
      if(!row||row.number!==binding.number)throw Error('本次运行已变更，请核对运行历史。')
      const ref=proof?sealed(proof):reference(row)
      const facts=row.state==='completed'?checkFacts(ref,await call('report_facts',{reference:ref})):undefined
      if(proof&&(!facts||row.row_version!==proof.row_version||row.job_id!==proof.job_id||
        proof.metrics_sha256!==(facts as EvidenceRun).metrics_sha256))throw Error('原始指标已变化')
      if(live)set({row,facts})
    }
    void load().catch(e=>{if(live){set(undefined);fail(String(e))}})
    return ()=>{live=false}
  },[binding.job_id,known?.row_version,active,retry,proof?.result_sha256,checked])
  const sealing=useRef(false)
  useEffect(()=>{
    if(result?.facts&&!proof&&seal&&!sealing.current){
      sealing.current=true
      seal(reference(result.row))
    }
  },[result,!!proof,!!seal])
  useLayoutEffect(()=>{
    if(!focus||!evidence||focus.fact_set_id!==evidence.id||!result?.facts)return
    if(/^(u|T_in|P_in)_[AB]$/.test(focus.metric)&&!more){
      expand(true)
      return
    }
    if(isH30Metric(focus.metric)&&!showH30){
      toggleH30(true)
      return
    }
    const frame=requestAnimationFrame(()=>{
      const el=document.getElementById('fact-'+evidence.seq+'-0-'+focus.metric)
      el?.focus({preventScroll:true})
      el?.scrollIntoView({block:'center'})
    })
    return ()=>cancelAnimationFrame(frame)
  },[focus,evidence?.id,evidence?.seq,Boolean(result?.facts),more,showH30])
  if(active)return <Progress job={current} number={binding.number} control={control}/>
  if(evidence&&!checked)return <div className="rp-heading" data-evidence={evidence.seq} data-job={binding.job_id}>
    <strong>#{binding.number}</strong>{checked===false?'历史快照，原件未复核':'正在复核原件…'}
    {checked===false&&<button onClick={recheck}>重新核验</button>}
  </div>
  const row=result?.row,f=result?.facts
  if(!f||!row)return <div className="rp-heading" data-evidence={evidence?.seq} data-job={binding.job_id}>
    <strong>#{binding.number}</strong>{error||(!row?'正在核验结果…':row.state==='paused'?'已保存暂停点':row.state==='cancelled'?'计算已停止':'暂无可用结果')}
    {error&&<button onClick={()=>refresh(retry+1)}>重试</button>}
    {row&&<button disabled={!view} onClick={()=>view?.(row)}>在工作台查看</button>}
  </div>
  const m=f.metrics
  const gate=displayGate(f.nu_only_applicability,f.converged,f.physics_ok,f.applicability_ok,f.eligibility,f.diagnostics)
  const timing=solveLabel(current,f.result_id)
  return <section data-evidence={evidence?.seq} data-facts={f.job_id} data-result-id={f.result_id}>
    <div className="rp-heading"><h3>#{f.number} · 求解器核验事实</h3>
      {timing&&<small>{timing}{checked&&' · 原件已复核'}</small>}
      <button data-view disabled={!view} onClick={()=>view?.(row)}>在工作台查看场图<ArrowUpRight/></button>
    </div>
    <FactCalibration run={f}/>
    <div className="rp-facts">
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-Q':undefined}><span>换热量 Q</span><strong data-q={m.Q.value} title={m.Q.value==null?undefined:m.Q.value+" "+m.Q.unit}>{heat(m.Q.value)} {m.Q.unit}</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-T_out_A':undefined}><span>A 侧出口温度</span><strong>{metric(m.T_out_A)}</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-T_out_B':undefined}><span>B 侧出口温度</span><strong>{metric(m.T_out_B)}</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-energy_imbalance_rel':undefined}><span>能量不平衡率</span><strong>{metric(m.energy_imbalance_rel)}</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-dP_A':undefined}><span>A 侧压降</span><strong title={m.dP_A.value==null?undefined:m.dP_A.value+" Pa"}>{pressure(m.dP_A.value)}</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-dP_B':undefined}><span>B 侧压降</span><strong title={m.dP_B.value==null?undefined:m.dP_B.value+" Pa"}>{pressure(m.dP_B.value)}</strong></div>
    </div>
    {(proof||h30MetricKeys.some(k=>k in m))&&<div className="fact-toggles">
      {proof&&<button className="fact-more" aria-expanded={more} onClick={()=>expand(!more)}>{more?'收起入口参数':'展开入口参数'}</button>}
      {h30MetricKeys.some(k=>k in m)&&<button className="fact-more" data-h30-toggle aria-expanded={showH30} onClick={()=>toggleH30(!showH30)}>{showH30?'收起工程指标':'展开工程指标（H30）'}</button>}
    </div>}
    {proof&&more&&<div className="rp-facts rp-inlets">
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-u_A':undefined}><span>A 入口速度</span><strong>{proof.inlets.A.u_mps} m/s</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-u_B':undefined}><span>B 入口速度</span><strong>{proof.inlets.B.u_mps} m/s</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-T_in_A':undefined}><span>A 入口温度</span><strong>{proof.inlets.A.T_in_K} K</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-T_in_B':undefined}><span>B 入口温度</span><strong>{proof.inlets.B.T_in_K} K</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-P_in_A':undefined}><span>A 入口压力</span><strong>{pressure(proof.inlets.A.P_in_Pa)}</strong></div>
      <div tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-P_in_B':undefined}><span>B 入口压力</span><strong>{pressure(proof.inlets.B.P_in_Pa)}</strong></div>
    </div>}
    {showH30&&h30MetricKeys.some(k=>k in m)&&<>
      {isCrossFlowDirs((proof?.ports??f.ports)?.A?.dir,(proof?.ports??f.ports)?.B?.dir)&&<p className="h30-basis-note">叉流按逆流端差计算，未作叉流修正（LMTD、UA、U、NTU 均为逆流基准表观值）。</p>}
      <div className="rp-facts rp-h30-grid">
      {h30MetricKeys.map(k=>{
        const v=m[k]
        if(!v)return null
        return <div key={k} tabIndex={-1} id={evidence?'fact-'+evidence.seq+'-0-'+k:undefined}>
          <span>{h30MetricName[k]}</span>
          <strong title={v.value==null?undefined:v.value+' '+v.unit}>{formatMetric(v,k)}</strong>
        </div>
      })}
    </div></>}
    <div className="rp-grid-summary">实际网格　<strong>{f.actual_shape.join(' × ')}</strong>
      <span className="rp-checks">{([['收敛',f.converged],['物理',f.physics_ok],['适用范围',gate.applicability]] as const)
        .map(([name,v])=><span key={name} className={v?'badge green':'badge warn'}>
          {v?<CircleCheck/>:<TriangleAlert/>}{name}{v===null?'未核实':v?'通过':'未通过'}</span>)}</span>
    </div>
    <div className="rp-gate"><strong data-verdict={gate.status}>{verdict(gate.status)}</strong>{gate.notice??'由检查程序判定，不是 AI 写的'}</div>
    <Diagnostics key={f.result_id} lines={gate.lines} ok={gate.ok} reasons={f.reasons}/>
    {evidence&&<Figures set={evidence}/>}
  </section>
}
