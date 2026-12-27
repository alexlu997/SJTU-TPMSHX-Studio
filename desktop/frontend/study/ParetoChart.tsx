import {useLayoutEffect, useMemo, useRef, useState} from 'react'
import {chartLayout, format, tooltipPosition, type ChartPoint} from './projection'
import type {Axis} from './types'

type Props={
  layerLabel?:string;points:ChartPoint[];axes:[Axis,Axis];order:number[];selected?:number;choose?:(index:number)=>void
}
const axisLabel=(a:Axis)=>a.label_zh+' / '+a.unit+'（越'+(a.better==='min'?'小':'大')+'越好）'
export const pointLabel=(p:ChartPoint)=>!p.xy?'此层无有效值':[
  p.feasible===null?'未设约束':p.feasible?'可行':'不可行',
  p.formalFront?'正式前沿':p.explorationFront?'探索前沿':p.front&&'前沿',p.formal&&'正式资格',p.exploration&&'探索资格',
  p.checked&&'已复核',p.flipped&&'翻转',p.recommended&&(p.formal?'正式推荐':p.exploration?'探索推荐':'推荐待核验')].filter(Boolean).join(' · ')

function SymbolMark({p,selected}:{p:ChartPoint;selected?:boolean}){
  return <>
    {p.feasible===false?<path stroke="var(--text-muted)" strokeWidth="2" d="M-4 -4L4 4M-4 4L4 -4"/>:
      <circle r="4" stroke="var(--accent-focus)" strokeWidth="1.6" fill={p.feasible?'var(--accent-main)':'var(--surface-input)'}/>}
    {(p.front||p.formalFront||p.explorationFront)&&<path stroke="var(--ok)" strokeWidth="1.6" fill="none" d="M0 -8L8 0L0 8L-8 0Z"/>}
    {p.checked&&<circle stroke="var(--accent-focus)" strokeWidth="1.3" fill="none" r="10"/>}
    {p.flipped&&<g transform="translate(9 -9)"><path d="M0 -6L6 5H-6Z" fill="var(--err)"/><path d="M0 -3V1M0 2V3.5" stroke="white" strokeWidth="1.6"/></g>}
    {selected&&<rect x="-13" y="-13" width="26" height="26" rx="3" fill="none" stroke="var(--text-primary)" strokeWidth="2"/>}
  </>
}
const legend:Partial<ChartPoint>[]=[{feasible:true},{feasible:false},{feasible:null},{front:true},{checked:true},{flipped:true}]

export function ParetoChart({points,axes,order,selected,choose,layerLabel='实时点'}:Props){
  const box=useRef<HTMLDivElement>(null)
  const [{width,height},size]=useState({width:460,height:220})
  const [hover,setHover]=useState<number>(),[stop,tab]=useState<number>()
  const [group,setGroup]=useState<number>()
  useLayoutEffect(()=>{
    const watcher=new ResizeObserver(([entry])=>{
      const {width,height}=entry.contentRect
      if(width&&height)size({width:Math.max(240,Math.floor(width)),height:Math.max(164,Math.floor(height))})
    })
    watcher.observe(box.current!)
    return ()=>watcher.disconnect()
  },[])
  const plot=useMemo(()=>chartLayout(points,order,width,height),[points,order,width,height])
  const current=hover==null?undefined:plot?.lookup.get(hover)
  const focus=stop!=null&&plot?.lookup.has(stop)?stop:selected!=null&&plot?.lookup.has(selected)?selected:plot?.dots[0].index
  const overlap=group!=null&&plot?.lookup.get(group)?.group
  const activate=(index:number,ids:number[])=>{
    if(ids.length>1){
      setGroup(index)
      requestAnimationFrame(()=>box.current?.querySelector<HTMLButtonElement>('.st-overlap button')?.focus())
    }else choose?.(index)
  }
  function move(index:number){
    tab(index)
    box.current?.querySelector<SVGGElement>('[data-point="'+index+'"]')?.focus({preventScroll:true})
  }
  function dismiss(){
    if(group!=null)move(group)
    setGroup(undefined);setHover(undefined)
  }
  return <div className="st-chart" onKeyDown={e=>{
    if(e.key==='Escape'){e.preventDefault();e.stopPropagation();dismiss()}
  }}>
    <div className="st-axis">{axisLabel(axes[1])}</div>
    <div className="st-plot" ref={box}>
      {!plot?<p>此证据层暂无有效坐标，请查看下方明细。</p>:
        <svg role="group" aria-label={axisLabel(axes[0])+'，'+axisLabel(axes[1])+'。方向键浏览，回车选择，退出键关闭提示。'} viewBox={'0 0 '+width+' '+height}>
          {plot.y.ticks.map(y=><g key={y} transform={'translate(0 '+plot.y.at(y)+')'}>
            <line x1="76" x2={width-17} stroke="var(--border-divider)"/>
            <text x="70" y="4" textAnchor="end">{format(y,3)}</text>
          </g>)}
          {plot.x.ticks.map(x=><g key={x} transform={'translate('+plot.x.at(x)+' 0)'}>
            <line y1="12" y2={height-27} stroke="var(--border-divider)"/>
            <text y={height-6} textAnchor="middle">{format(x,3)}</text>
          </g>)}
          {plot.lines.map(([a,b],i)=><line key={i} x1={a.cx} x2={b.cx} y1={a.cy} y2={b.cy} stroke="var(--ok)" strokeWidth="1.5"/>)}
          {plot.dots.map((p,i)=><g key={p.index} data-point={p.index} tabIndex={focus===p.index?0:-1} role={choose?'button':'img'}
            aria-label={layerLabel+'，方案 '+p.index+'，'+pointLabel(p)+'，'+axes[0].label_zh+' '+p.xy.x+' '+axes[0].unit+'，'+
              axes[1].label_zh+' '+p.xy.y+' '+axes[1].unit+'，同坐标 '+p.group.length+' 项'}
            aria-pressed={choose?selected===p.index:undefined} transform={'translate('+p.cx+' '+p.cy+')'}
            onFocus={()=>{setHover(p.index);tab(p.index)}} onBlur={()=>setHover(undefined)}
            onPointerEnter={()=>setHover(p.index)} onPointerLeave={()=>setHover(undefined)}
            onClick={()=>choose&&activate(p.index,p.group)}
            onKeyDown={e=>{
              const n=plot.dots.length
              const j=({ArrowRight:(i+1)%n,ArrowDown:(i+1)%n,ArrowLeft:(i+n-1)%n,ArrowUp:(i+n-1)%n,Home:0,End:n-1} as Record<string,number>)[e.key]
              if(j!=null){e.preventDefault();move(plot.dots[j].index)}
              if(choose&&(e.key==='Enter'||e.key===' ')){e.preventDefault();choose(p.index)}
            }}>
            <circle r="10" fill="transparent"/>
            <SymbolMark p={p} selected={selected===p.index||current===p}/>
          </g>)}
        </svg>}
      {current&&plot&&!overlap&&<div className="st-tooltip" role="tooltip" style={tooltipPosition(current,plot.dots,width,height)}>
        <b>方案 {current.index}{current.group.length>1?' · 重合 '+current.group.length+' 项':''}</b>
        <span>{pointLabel(current)}</span>
        <span>x　{format(current.xy.x,7)}{axes[0].unit==='1'?'':' '+axes[0].unit}</span>
        <span>y　{format(current.xy.y,7)}{axes[1].unit==='1'?'':' '+axes[1].unit}</span>
      </div>}
      {overlap&&plot&&<div className="st-overlap" role="group" aria-label="同坐标方案">
        <div className="st-line"><b>同坐标 · {overlap.length} 项</b><button onClick={dismiss}>关闭</button></div>
        {overlap.map(i=><button key={i} onClick={()=>{setGroup(undefined);choose?.(i)}}>方案 {i} · {pointLabel(plot.lookup.get(i)!)}</button>)}
      </div>}
    </div>
    <div className="st-axis st-x">{axisLabel(axes[0])}</div>
    <div className="st-legend">{legend.map((p,i)=><span key={i}>
      <svg aria-hidden="true" viewBox="-13 -15 30 30"><SymbolMark p={{xy:null,index:0,feasible:true,front:false,checked:false,flipped:false,...p}}/></svg>
      {['可行','不可行','未设约束','前沿','已复核','翻转'][i]}
    </span>)}</div>
  </div>
}
