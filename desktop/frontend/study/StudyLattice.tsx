import {lazy,Suspense,useLayoutEffect,useMemo,useRef,useState} from 'react'
import type {SurfaceGrid} from '../Plan'
import type {Locked,Source} from '../mesh'
import {idx,phases,reading,type Field,type Probe} from '../data'
import {defaultMap,tables} from '../colormaps'
import {codes,displayed,quantities,tickLabels,units,type Quantity,type Scalars} from '../scalars'
import {cachedQuality,studyScalars} from './designFields'
import {qualityMarks,type CachedQuality,type SectionRequest} from './qualityMarks'
import {GeometryQuality} from './GeometryQuality'
import type {Vec} from './types'

const Surface=lazy(()=>import('../Surface'))
const metres=(mm:number)=>mm/1000
export function studyGrid(load:Locked):SurfaceGrid{
  return {domain_m:load.domain_mm.map(metres),ports:load.ports.map(p=>{
    const ranges_m:Record<string,[number,number]>={}
    p.ranges_mm.forEach(([a,b],i)=>{if('xyz'[i]!==p.face[0])ranges_m['xyz'[i]]=[metres(a),metres(b)]})
    return {side:p.side,role:p.role,face:p.face,flow_direction:p.flow,full_face:p.full_face,
      physical_opening:{center_m:p.center_mm.map(metres),ranges_m}}
  })}
}
function Legend({quantity:q,scalar,field}:{quantity:Quantity;scalar:Scalars;field:number}){
  const [lo,hi]=scalar.limits,table=tables[defaultMap],ticks=tickLabels(q,scalar.limits,lo===hi?0:4)
  return <div className="scale physical" data-field-phase={'ABS'[field]} data-longest-tick={ticks.reduce((a,b)=>a.length>b.length?a:b)}>
    <b>{quantities[q]} / {units[q]}</b>
    <small>{codes[q][field]} · 统一量程</small>
    <div style={{background:lo===hi?table.css[128]:table.gradient}}>
      {ticks.map((label,i)=><span key={i} style={{top:(ticks.length===1?50:100*i/(ticks.length-1))+'%'}}>{label}</span>)}
    </div>
  </div>
}
type Blocks={temperature?:Field;pressure?:Scalars;speed?:Scalars}
export function StudyLattice({load,generation,reload,fields,qcRevision}:{
  load:Locked;generation:number;reload:()=>void;fields:boolean;qcRevision?:string
}){
  const grid=useMemo(()=>studyGrid(load),[load])
  const [open,set]=useState(false),[clip,cut]=useState(false)
  const [stale,expire]=useState(false),[error,fail]=useState(''),[qcError,qcFail]=useState('')
  const [quality,cache]=useState<CachedQuality|null>(),[axis,choose]=useState(0),[section,locate]=useState<SectionRequest>()
  const ticket=useRef(0),panel=useRef<HTMLDivElement>(null)
  const [blocks,store]=useState<Blocks>({}),[quantity,select]=useState<Quantity>(),[field,show]=useState(2)
  const [probe,inspect]=useState<Probe|null>(null)
  const f=blocks.temperature,scalar=quantity&&blocks[quantity],screening=load.source.pick.grid==='screening'
  const marks=useMemo(()=>quality&&qualityMarks(quality.qc,load.domain_mm,quality.ports)||[],[quality,load])
  function check(e:unknown){
    if(/study\.stale_source|研究构型已失效|研究场来源或身份不匹配/.test(String(e)))expire(true)
    return String(e)
  }
  useLayoutEffect(()=>{
    if(!fields)return
    let live=true
    cache(undefined);qcFail('');locate(undefined)
    cachedQuality(load,generation).then(q=>{if(live)cache(q)},e=>{if(live)qcFail(check(e))})
    return ()=>{live=false}
  },[load,generation,fields,qcRevision])
  useLayoutEffect(()=>{
    if(!open||!quantity||scalar||screening||!fields)return
    let live=true
    const group=f?quantity:'temperature'
    studyScalars(load,generation,grid,group,f,()=>live).then(block=>{
      if(live)store(prev=>({...prev,[group]:block}))
    },e=>{if(live){fail(check(e));select(undefined)}})
    return ()=>{live=false}
  },[load,generation,grid,open,fields,screening,quantity,f,scalar])
  function chooseField(q?:Quantity){
    fail('');inspect(null);select(q)
    if(q!=='temperature'&&field===2)show(0)
  }
  function close(){
    set(false);store({});inspect(null);select(undefined);show(2);locate(undefined);cut(false)
  }
  function jump(xyz_mm:Vec){
    if(!quality)return
    set(true);cut(true)
    locate({ticket:++ticket.current,axis,xyz_mm,source_sha256:quality.source_sha256})
  }
  useLayoutEffect(()=>{if(section)panel.current?.scrollIntoView({block:'nearest'})},[section])
  const common={study:load,grid,generation,phasePlan:quality?.phase_plan_sha256}
  const source:Source=f&&scalar?{...common,f,field}:common
  const value=f&&probe&&scalar?reading(f,probe,field,scalar):undefined
  const fmt=(v:number)=>quantity?+displayed(quantity,v).toPrecision(8)+' '+units[quantity]:''
  if(load.shape[2]<=1)return null
  return <section aria-label="研究构型晶格" data-testid="study-lattice">
    <button aria-expanded={open} onClick={()=>open?close():set(true)}>{open?'关闭三维晶格':'查看三维晶格'}</button>
    {screening?<span> 筛选结果没有三维求解场 </span>:!fields&&<span> 仅几何预览（无热场） </span>}
    {open&&<button aria-pressed={clip} onClick={()=>cut(!clip)}>剖切</button>}
    {open&&fields&&!screening&&<>
      <div className="seg" role="group" aria-label="晶格着色">
        <button aria-pressed={!quantity} onClick={()=>chooseField()}>几何</button>
        {(['temperature','pressure','speed'] as const).map(q=>
          <button key={q} aria-pressed={q===quantity} onClick={()=>chooseField(q)}>{quantities[q]}</button>)}
      </div>
      {quantity&&<label>着色场 <select value={field} onChange={e=>{inspect(null);show(Number(e.target.value))}}>
        {codes[quantity].map((code,i)=><option key={code} value={i}>{phases[i]} · {code}</option>)}
      </select>　胞心插值展示，点击晶格探测。{f&&!f.converged&&<strong className="st-warn">求解未收敛。</strong>}</label>}
      {quantity&&!scalar&&<p role="status">正在读取求解场…</p>}
      {error&&<p role="alert">{error}</p>}
      {probe&&value!==undefined&&f&&scalar&&<p data-testid="study-probe">探针 · 表面插值 {fmt(value)} · 所在胞心 {fmt(scalar.values[field][idx(f,probe)])}
        {probe.world&&' · '+probe.world.map(x=>+(x*1000).toFixed(4)).join(' × ')+' mm'}
        <button onClick={()=>inspect(null)}>清除探针</button></p>}
    </>}
    {stale&&<button onClick={reload}>返回研究重新载入候选</button>}
    {open&&<div ref={panel} style={{position:'relative',height:'min(540px,65vh)'}}>
      <Suspense fallback={<p>正在准备晶格…</p>}>
        <Surface {...source} mode={clip?2:1} exit={close} onIssue={check} quantity={quantity}
          scalar={scalar} probe={probe} onPick={inspect} section={section} qualitySource={quality?.source_sha256} onLocate={jump} marks={marks}
          legend={scalar&&quantity&&<Legend quantity={quantity} field={field} scalar={scalar}/>}/>
      </Suspense>
    </div>}
    {fields&&(qcError?<p role="alert">{qcError}</p>:quality?<div>
      <label>定位剖切轴 <select value={axis} onChange={e=>choose(Number(e.target.value))}>
        {Array.from('XYZ',(name,i)=><option key={name} value={i}>{name}</option>)}
      </select>　点击质检坐标定位剖面</label>
      <GeometryQuality plan={quality} marks={marks} onLocate={jump}/>
    </div>:<p>芯体几何质检 · {quality===null?'尚未检查':'正在核对记录…'}</p>)}
  </section>
}
