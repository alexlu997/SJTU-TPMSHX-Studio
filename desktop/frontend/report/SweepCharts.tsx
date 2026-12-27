import {FactCalibration} from './FactLink'
import {memo,useLayoutEffect,useRef,useState} from 'react'
import {GitCompare,Sparkles} from 'lucide-react'
import {call} from '../bridge'
import {fluidNames} from '../data'
import {formatMetric,h30MetricKeys,h30MetricName,metricName} from './FactLink'
import {computePec,isCrossFlowDirs,qualified,resolveFact,sealed,trendKeys,usable,verifiedPoints,
  type Axis,type ChartChoice,type FactRef,type FactSet,type InspectSweep,type Plot,type SweepView,type Trend,type VerifiedSample} from './protocol'
import type {Flow} from './useReport'

type Preference={metric:Trend;side:'A'|'B';mode:ChartChoice['kind']}
export type Preferences=Map<string,Preference>
type Props={view:SweepView;preferences:Preferences;sources:FactSet[];focus?:FactRef;disabled:boolean;canChat:boolean
  inspect?:InspectSweep;retry:(message?:string)=>void;flow:Flow}
const missing={pending:'待封存或对账',failed:'计算失败',paused:'已暂停',cancelled:'已取消',unavailable:'历史快照，原件未复核',retryable:'服务忙或离线，请重试'}
const reason:Record<string,string>={
  awaiting_submit:'等待提交',awaiting_reconcile:'待对账',awaiting_seal:'待封存',awaiting_result:'等待结果',
  insufficient_points:'该指标不足两个有效点',unit_mismatch:'单位不一致，不能共用坐标轴',
  mixed_conditions:'计算条件不一致，暂停标记非支配点',negative_values:'工程方向不明确，暂停标记非支配点'
}
export function chartTitle(c:ChartChoice){
  return c.kind==='trend'?metricName[c.metric]+'趋势':'换热量 Q 与 '+c.pressure_side+' 侧压降权衡'
}
export function defaults(view:SweepView,preferences:Preferences){
  const pref=preferences.get(view.key.sweep_id)
  const chosen:Plot[]=[]
  for(const kind of ['trend','tradeoff'] as const){
    const available=view.plots.filter(p=>p.available&&p.choice.kind===kind)
    const plot=available.find(({choice:c})=>c.kind==='trend'?c.metric===pref?.metric:c.pressure_side===pref?.side)??available[0]
    if(plot)chosen.push(plot)
  }
  return chosen
}
function parameter(s:VerifiedSample){
  const x=s.x
  if(x.kind==='categorical')return Object.hasOwn(fluidNames,x.key)?fluidNames[x.key as keyof typeof fluidNames]:x.key
  return x.value+' '+x.unit
}
function qualification(s:VerifiedSample){
  const q=s.qualification
  if(qualified(s))return '通过计算门槛'
  return ['仅供诊断',q.converged!==true&&'收敛未通过',q.physics_ok!==true&&'物理未通过',
    q.applicability_ok!==true&&'适用范围未通过',q.eligibility!=='eligible'&&'无设计资格'].filter(Boolean).join(' · ')
}
function description(s:VerifiedSample){
  const values=trendKeys.map(k=>metricName[k]+' '+(usable(k,s.metrics[k])?formatMetric(s.metrics[k]):'不可用'))
  return ['#'+s.number,parameter(s),...values,qualification(s),...s.changed_factors].join(' · ')
}

const axisLabel=(axis:Axis)=>axis.label+(axis.unit?' ('+axis.unit+')':'')
export function chartPosition(axis:Axis,n:number,vertical:boolean){
  const ratio=(n-axis.min)/(axis.max-axis.min)
  return vertical?662-Math.round(490*ratio):220+Math.round(1270*ratio)
}
export function targetRadius(cssWidth:number){
  return Math.max(30,Math.ceil(12*1600/Math.max(1,cssWidth)))
}
export function sameSamples(previous:SweepView,next:SweepView,indices:number[]){
  const keys=(v:SweepView)=>new Map(verifiedPoints(v).map(({index,sample:s})=>
    [index,JSON.stringify([s.job_id,s.row_version,s.result_id,s.expected_sha256,s.source.fact_set_id])]))
  const a=keys(previous),b=keys(next)
  return indices.filter(i=>a.has(i)&&a.get(i)===b.get(i))
}
const Graphic=memo(function Graphic({view,plot,selected,pick}:{view:SweepView;plot:Plot;selected?:number;pick:(i:number)=>void}){
  const [hover,show]=useState<number>()
  const svg=useRef<SVGSVGElement>(null),[width,resize]=useState(480)
  useLayoutEffect(()=>{
    const el=svg.current!
    const measure=()=>{const w=el.getBoundingClientRect().width;if(w)resize(w)}
    measure()
    const observer=new ResizeObserver(measure);observer.observe(el)
    return ()=>observer.disconnect()
  },[])
  const {choice,axes,ticks}=plot
  const x=(n:number)=>chartPosition(axes.x,n,false),y=(n:number)=>chartPosition(axes.y,n,true)
  const marks=plot.marks.map(m=>({...m,x:x(m.x),y:y(m.y)}))
  const points=verifiedPoints(view)
  const current=points.find(p=>p.index===hover)
  const byIndex=new Map(marks.map(m=>[m.index,m]))
  const hovered=hover===undefined?undefined:byIndex.get(hover)
  function nearest(e:React.MouseEvent<SVGGElement>,key:number){
    if(!e.detail&&e.type==='click')return key
    const rect=svg.current!.getBoundingClientRect()
    const u=1600*(e.clientX-rect.left)/rect.width,v=900*(e.clientY-rect.top)/rect.height
    const distance=(i:number)=>Math.hypot(byIndex.get(i)!.x-u,byIndex.get(i)!.y-v)
    return marks.reduce((best,m)=>distance(m.index)<distance(best)?m.index:best,key)
  }
  const frontier=new Set(plot.nondominated_indices)
  const title=chartTitle(choice)
  return <figure className="scan-graphic" aria-label={title}>
    <svg ref={svg} viewBox="0 0 1600 900" role="group" aria-label={title+'，按 Tab 查看点位，按回车选中'}>
      <title>{title}</title>
      <text x="66" y="64" className="scan-title">{title}</text>
      <text x="220" y="130">{axisLabel(axes.y)}</text>
      <text x="855" y="760" textAnchor="middle">{axisLabel(axes.x)}</text>
      {ticks.y.map((tick,i)=><g key={i}>
        <line x1="220" x2="1490" y1={y(tick.value)} y2={y(tick.value)} className="tick-line"/>
        <text x="200" y={y(tick.value)} dy=".32em" textAnchor="end" fontSize={tick.label.length>10?24:28}>{tick.label}</text>
      </g>)}
      {ticks.x.map((tick,i)=><g key={i}>
        <line x1={x(tick.value)} x2={x(tick.value)} y1="172" y2="662" className="tick-line"/>
        <text x={x(tick.value)} y="706" textAnchor="middle" fontSize={tick.label.length>10?24:28}>{tick.label}</text>
      </g>)}
      <path className="chart-axes" d="M220 172V662H1490"/>
      {choice.kind==='trend'&&view.axis_kind==='numeric'&&plot.segments.map(([a,b],i)=>{
        const first=byIndex.get(a),second=byIndex.get(b)
        return first&&second&&<line key={i} className="trend-line" x1={first.x} x2={second.x} y1={first.y} y2={second.y}/>
      })}
      {points.map(({index,sample:s})=>{
        const mark=byIndex.get(index)
        if(!mark)return null
        const ok=qualified(s),front=ok&&frontier.has(index)
        return <g key={index} tabIndex={0} role="button" aria-label={description(s)+(front?' · 当前样本非支配点':'')}
          data-chart-index={index} data-frontier={front} aria-pressed={selected===index} transform={'translate('+mark.x+' '+mark.y+')'}
          onMouseEnter={e=>show(nearest(e,index))} onMouseMove={e=>show(nearest(e,index))} onMouseLeave={()=>show(undefined)} onFocus={()=>show(index)} onBlur={()=>show(undefined)}
          onClick={e=>pick(nearest(e,index))} onKeyDown={e=>{
            if(e.key==='Escape'){show(undefined);e.stopPropagation()}
            if(e.key==='Enter'||e.key===' '){e.preventDefault();pick(index)}
          }}>
          <circle className="mark-target" r={targetRadius(width)}/>
          {front&&<circle r="23" className="frontier"/>}
          {ok?<circle r="13" className="accepted"/>:<rect x="-13" y="-13" width="26" height="26" className="diagnostic"/>}
          {selected===index&&<rect x="-30" y="-30" width="60" height="60" className="mark-selected"/>}
        </g>
      })}
      <text x="66" y="823" fontSize="26">原件已复核 · 绘制 {marks.length}/{view.points.length} 点 · 截至记录 {view.key.through_seq}</text>
      <text x="66" y="868" fontSize="25">{points.filter(p=>byIndex.has(p.index)).map(p=>'#'+p.sample.number).join('、')}</text>
    </svg>
    <div className="scan-key" tabIndex={0}>
      <span>实心圆 · 通过计算门槛</span><span>空心方块 · 仅供诊断</span>
      {frontier.size>0&&<strong>双圈 · 当前样本非支配点</strong>}
      <span>方框 · 已选择</span>
    </div>
    {current&&hovered&&<div role="tooltip" className="scan-tip"
      style={{top:width*.065+16,[hovered.x<800?'right':'left']:12}}>{description(current.sample)}</div>}
    {plot.notes.map((note,i)=><p className="rp-sweep-note" key={i}>{reason[note]??note}</p>)}
  </figure>
})

export function orderComparePoints(points:ReturnType<typeof verifiedPoints>,compare:number[],activeBase?:ReturnType<typeof verifiedPoints>[number]){
  const selectedPoints=points.filter(p=>compare.includes(p.index))
  return activeBase&&selectedPoints.some(p=>p.index===activeBase.index)
    ?[activeBase,...selectedPoints.filter(p=>p.index!==activeBase.index)]
    :selectedPoints
}
export function SweepCharts({view,preferences,sources,focus,inspect,disabled,canChat,flow,retry}:Props){
  const {sweep_id}=view.key
  const points=verifiedPoints(view)
  const [pref,select]=useState<Preference>(()=>preferences.get(sweep_id)??{metric:'Q',side:'A',mode:'trend'})
  const [selection,pick]=useState<number>()
  const [checks,choose]=useState<number[]>(()=>points.length<=4?points.map(p=>p.index):[])
  const [pecBase,setPecBase]=useState<number|undefined>(()=>points[0]?.index)
  const previous=useRef(view)
  const selected=selection===undefined?undefined:sameSamples(previous.current,view,[selection])[0]
  const compare=sameSamples(previous.current,view,checks)
  const preservedBase=pecBase===undefined?undefined:sameSamples(previous.current,view,[pecBase])[0]
  const activeBase=points.find(p=>p.index===preservedBase)??points[0]
  const hasH30=points.some(p=>p.sample.engineering_metrics&&Object.keys(p.sample.engineering_metrics).length>0)
  const hasCrossFlow=points.some(p=>{
    const r=sources.find(s=>s.id===p.sample.source.fact_set_id)?.runs[0]
    return isCrossFlowDirs(r?.ports?.A?.dir,r?.ports?.B?.dir)
  })
  useLayoutEffect(()=>{
    if(view===previous.current)return
    previous.current=view
    pick(selected);choose(compare);setPecBase(preservedBase)
  },[view])
  const [saving,lock]=useState(false),[notice,notify]=useState('')
  const table=useRef<HTMLTableElement>(null)
  const plot=view.plots.find(({choice:c})=>c.kind===pref.mode&&(c.kind==='trend'?c.metric===pref.metric:c.pressure_side===pref.side))!
  const hasRetry=view.points.some(p=>p.status==='retryable')
  function change(next:Partial<Preference>){
    const value={...pref,...next}
    preferences.set(sweep_id,value);select(value);notify('')
  }
  function toggle(index:number){
    choose(prev=>prev.includes(index)?prev.filter(i=>i!==index):[...prev,index])
  }
  useLayoutEffect(()=>{
    if(!focus)return
    const point=points.find(p=>p.sample.source.fact_set_id===focus.fact_set_id&&p.sample.source.seq===focus.seq)
    if(!point)return
    pick(point.index)
    const row=table.current?.querySelector<HTMLElement>('[data-sweep-row="'+point.index+'"]')
    const target=document.getElementById('fact-'+focus.seq+'-0-'+focus.metric)??row
    if(target?.closest('details'))target.closest('details')!.open=true
    target?.focus({preventScroll:true});target?.scrollIntoView({block:'center'})
  },[focus])
  async function save(format:'svg'|'png'){
    if(!plot.available||disabled||saving)return
    lock(true);notify('')
    try{
      const request={key:view.key,view_digest:view.view_digest,choice:plot.choice,format}
      const out=await call<{label:string}|null>('report_sweep_save',{request})
      notify(out?'已保存 '+out.label:'已取消保存')
    }catch(e){notify(String(e));retry(String(e))}finally{lock(false)}
  }
  async function comparePoints(){
    if(disabled||saving||compare.length<2||compare.length>4)return
    const ordered=orderComparePoints(points,compare,activeBase)
    const references=ordered.map(p=>{
      const set=sources.find(s=>s.id===p.sample.source.fact_set_id)!
      return sealed(set.runs[0])
    })
    if(references.length===compare.length&&await flow.compare(references))choose([])
  }
  return <>
    {view.grouped_only&&<p>口径不同，逐点列示原件。请选点对比以查看分组，不跨组排名或计算统一差值/PEC。</p>}
    {!view.grouped_only&&points.length>=2&&<>
      <div className="rp-sweep-controls">
        <div className="seg" role="group" aria-label="扫描图类型">
          <button data-chart="trend" aria-pressed={pref.mode==='trend'} onClick={()=>change({mode:'trend'})}>趋势</button>
          <button data-chart="tradeoff" aria-pressed={pref.mode==='tradeoff'} onClick={()=>change({mode:'tradeoff'})}>权衡</button>
        </div>
        {pref.mode==='trend'?<select aria-label="趋势指标" data-chart-metric value={pref.metric}
          onChange={e=>change({metric:e.target.value as Trend})}>
          {trendKeys.map(k=><option key={k} value={k}>{metricName[k]} {k==='Q'?'Q':k.replace('dP','ΔP')}</option>)}
        </select>:<select aria-label="权衡压降侧别" data-chart-side value={pref.side}
          onChange={e=>change({side:e.target.value as 'A'|'B'})}>
          <option value="A">Q 与 A 侧压降</option><option value="B">Q 与 B 侧压降</option>
        </select>}
        <div className="rp-sweep-actions">{(['svg','png'] as const).map(format=>
          <button key={format} data-save-chart={format} disabled={disabled||saving||!plot.available}
            onClick={()=>void save(format)}>保存 {format.toUpperCase()}</button>)}</div>
      </div>
      {plot.available?<Graphic key={chartTitle(plot.choice)} view={view} plot={plot} selected={selected} pick={pick}/>:
        <p role="status">{chartTitle(plot.choice)} · {reason[plot.reason_code??'']??'有效点不足或单位不一致，请核对点表或切换指标。'}</p>}
    </>}
    {notice&&<p role="status">{notice}</p>}
    <div className="rp-sweep-table-wrap">
      <table className="rp-sweep-table verified-table" ref={table}>
        <caption>批准点位 · 原件已复核 {points.length}/{view.points.length} 点</caption>
        <thead><tr>
          <th scope="col">对比</th><th scope="col">点位与参数</th>
          {trendKeys.map(k=><th key={k} scope="col">{metricName[k]}</th>)}
          <th scope="col">原件与资格</th>
        </tr></thead>
        <tbody>{view.points.map(({index,status,reason_code,sample:s})=>{
          const source=s&&sources.find(v=>v.id===s.source.fact_set_id)
          return <tr key={index} data-sweep-row={index} data-state={status} data-selected={index===selected} tabIndex={0}
            onClick={()=>pick(index)} onKeyDown={e=>{if(e.target===e.currentTarget&&e.key==='Enter')pick(index)}}>
            <td className="rp-sweep-check">{s&&<label className="rp-sweep-check-hit">
              <input type="checkbox" checked={compare.includes(index)} aria-label={'选择 #'+s.number+' 参与对比'}
                disabled={disabled||!compare.includes(index)&&compare.length>=4} onChange={()=>toggle(index)}/>
            </label>}</td>
            <th scope="row">{index+1} · {s?parameter(s):'—'}</th>
            {s&&source?<>{trendKeys.map(k=>{
              const m=s.metrics[k],ok=usable(k,m)
              return <td key={k} tabIndex={-1} data-value={ok?m.value:undefined} title={ok?m.value+' '+m.unit:undefined}
                id={'fact-'+s.source.seq+'-0-'+k}>{ok?formatMetric(m):'—'}</td>
            })}
            <td>
              <FactCalibration run={source.runs[0]}/>
              <details><summary>#{s.number} · {qualified(s)?'原件已复核':'仅诊断'}</summary>
                <p>{qualification(s)}</p>
                <p>来源记录 {s.source.seq} · 第 1 列</p>
                {['u_A','u_B','T_in_A','T_in_B','P_in_A','P_in_B','energy_imbalance_rel'].map(metric=>{
                  const m=resolveFact(source,{...s.source,metric})
                  return m&&<p key={metric} tabIndex={-1} id={'fact-'+s.source.seq+'-0-'+metric}>{metricName[metric]} {formatMetric(m,metric)}</p>
                })}
                {h30MetricKeys.map(metric=>{
                  const m=resolveFact(source,{...s.source,metric})
                  return m&&<p key={metric} tabIndex={-1} id={'fact-'+s.source.seq+'-0-'+metric}>{h30MetricName[metric]} {formatMetric(m,metric)}</p>
                })}
                {isCrossFlowDirs(source.runs[0]?.ports?.A?.dir,source.runs[0]?.ports?.B?.dir)&&h30MetricKeys.some(k=>resolveFact(source,{...s.source,metric:k}))&&
                  <p className="h30-basis-note">叉流按逆流端差计算，未作叉流修正。</p>}
                {s.changed_factors.map((v,i)=><p key={i}>{v}</p>)}
              </details>
              <button data-inspect-sweep={index} disabled={disabled||!inspect||saving} onClick={()=>inspect?.(view,index)}>查看原件</button>
            </td></>:<td colSpan={6}>{status==='verified'?'证据冲突，请核对原件':reason[reason_code??'']??missing[status]}</td>}
          </tr>
        })}</tbody>
      </table>
    </div>
    {!view.grouped_only&&hasH30&&points.length>=2&&activeBase&&<details className="rp-sweep-h30">
      <summary>工程性能指标（H30）与相对基准 PEC</summary>
      <div className="rp-sweep-h30-head">
        <label>PEC 基准点
          <select aria-label="PEC 基准点" data-pec-baseline value={activeBase.index} onChange={e=>setPecBase(Number(e.target.value))}>
            {points.map(p=><option key={p.index} value={p.index}>第 {p.index+1} 点 · #{p.sample.number} ({parameter(p.sample)})</option>)}
          </select>
        </label>
        <small>PEC = (Nu / Nu₀) / (fD / fD₀)^(1/3)，实时按所选基准点重算{hasCrossFlow?'；叉流按逆流端差计算，未作叉流修正':''}</small>
      </div>
      <div className="rp-sweep-table-wrap">
        <table className="rp-sweep-table" aria-label="扫描工程指标与 PEC">
          <thead><tr>
            <th scope="col">点位</th><th scope="col">LMTD</th><th scope="col">UA</th><th scope="col">U</th><th scope="col">ε</th><th scope="col">NTU</th>
            <th scope="col">Nu A / B</th><th scope="col">Re A / B</th><th scope="col">fD A / B</th><th scope="col">fF A / B</th>
            <th scope="col">PEC A</th><th scope="col">PEC B</th>
          </tr></thead>
          <tbody>{points.map(({index,sample:s})=>{
            const em=s.engineering_metrics
            const isBase=index===activeBase.index
            const pA=computePec(activeBase.sample.engineering_metrics,em,'A',isBase)
            const pB=computePec(activeBase.sample.engineering_metrics,em,'B',isBase)
            const pair=(ka:string,kb:string)=>(em?.[ka]?.status==='available'?formatMetric(em[ka],ka):'—')+' / '+(em?.[kb]?.status==='available'?formatMetric(em[kb],kb):'—')
            return <tr key={index} data-pec-sweep-row={index} data-selected={isBase}>
              <th scope="row">{index+1} · {parameter(s)}{isBase&&' (基准)'}</th>
              <td>{em?.LMTD?.status==='available'?formatMetric(em.LMTD,'LMTD'):'—'}</td>
              <td>{em?.UA?.status==='available'?formatMetric(em.UA,'UA'):'—'}</td>
              <td>{em?.U?.status==='available'?formatMetric(em.U,'U'):'—'}</td>
              <td>{em?.effectiveness?.status==='available'?formatMetric(em.effectiveness,'effectiveness'):'—'}</td>
              <td>{em?.NTU?.status==='available'?formatMetric(em.NTU,'NTU'):'—'}</td>
              <td>{pair('Nu_A','Nu_B')}</td>
              <td>{pair('Re_A','Re_B')}</td>
              <td>{pair('f_D_A','f_D_B')}</td>
              <td>{pair('f_F_A','f_F_B')}</td>
              <td className={!isBase&&pA.status==='available'&&pA.value!>1?'pec-gain':undefined} title={pA.reason||undefined}>
                {pA.status==='available'&&pA.value!==null?Number(pA.value.toPrecision(4)):'—'}
              </td>
              <td className={!isBase&&pB.status==='available'&&pB.value!>1?'pec-gain':undefined} title={pB.reason||undefined}>
                {pB.status==='available'&&pB.value!==null?Number(pB.value.toPrecision(4)):'—'}
              </td>
            </tr>
          })}</tbody>
        </table>
      </div>
    </details>}
    <div className="rp-sweep-actions">
      {(hasRetry||!flow.sweepBusy)&&<button data-recheck-sweep onClick={()=>retry()} disabled={saving}>重新核验</button>}
      {points.length>=2&&<button data-sweep-compare disabled={disabled||saving||compare.length<2} onClick={comparePoints}>
        <GitCompare size={14}/>对比所选（{compare.length} 点）</button>}
      {canChat&&points.length>=2&&<>
        <button data-sweep-summarize disabled={disabled||saving} onClick={()=>void flow.analyze(view)}>
          <Sparkles size={14}/>让 AI 分析本次扫描</button>
        <small>将发送本次已复核的 {points.length}/{view.points.length} 点</small>
      </>}
    </div>
  </>
}
