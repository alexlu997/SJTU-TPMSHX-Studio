import {lazy,Suspense,useEffectEvent,useLayoutEffect,useMemo,useRef,useState,type MouseEvent} from 'react'
import {observeSize,relative} from './dpi'
import {Settings,Crosshair} from 'lucide-react'
import {bilinear,weights,cell,center,idx,phases,span,reading,scalePoint,type Field,type Probe} from './data'
import {bars,raster,sliceImage,type Capture} from './capture'
import {defaultMap,maps,tables,type ColorMap,type Limits} from './colormaps'
import {codes,displayed,quantities,tickLabels,units,type Quantity} from './scalars'
import {riskText} from './meshPolicy'
import {useFrameValue} from './useFrameValue'
import {clearMeshCache,phaseCodes} from './mesh'
import type {Groups} from './fieldGroups'
import {arrows,arrowLines,velocityPlane} from './arrows'
import {loadSurface,preparedSurface} from './bridge'
const LazySurface=lazy(loadSurface)

type Colors={map:ColorMap;independent:boolean;quantity:Quantity}
type Display={phase:-1|0|1|2;detail:number;ports:boolean;arrows:boolean;auto?:boolean}
function Palette({risk,map,select,independent,toggle,display,change,lattice,open,setOpen,quantity,slice}:Colors & {
  risk:string;open:boolean;setOpen:(value:boolean)=>void;slice:boolean
  select:(m:ColorMap)=>void;toggle:()=>void;display:Display;change:(d:Display)=>void;lattice:boolean
}){
  const root=useRef<HTMLDivElement>(null),trigger=useRef<HTMLButtonElement>(null)
  useLayoutEffect(()=>{
    if(!open)return
    root.current!.querySelector<HTMLButtonElement>('[aria-selected=true]')!.focus()
    function outside(e:PointerEvent){if(!root.current!.contains(e.target as Node))setOpen(false)}
    document.addEventListener('pointerdown',outside)
    return ()=>document.removeEventListener('pointerdown',outside)
  },[open])
  function close(){setOpen(false);trigger.current!.focus()}
  const swatch=(m:ColorMap)=><><i style={{background:tables[m].preview}}/>{m}</>
  return <div ref={root} className="palette" onBlur={e=>{
    if(!e.currentTarget.contains(e.relatedTarget))setOpen(false)
  }} onKeyDown={e=>{
    if(open&&e.key==='Escape'){close();return}
    if(!['ArrowDown','ArrowUp','Home','End'].includes(e.key)||!(e.target as HTMLElement).closest('[role=listbox]'))return
    e.preventDefault()
    const options=Array.from(e.currentTarget.querySelectorAll<HTMLButtonElement>('[role=option]'))
    const index=options.indexOf(e.target as HTMLButtonElement),last=options.length-1
    const next=e.key==='ArrowDown'?Math.min(last,index+1):Math.max(0,index-1)
    const i=e.key==='Home'?0:e.key==='End'?last:next
    options[i].focus();select(maps[i])
  }}>
    <button ref={trigger} aria-label="显示设置" title={`显示设置 · ${map}`} data-colormap={map} aria-haspopup="dialog"
      aria-expanded={open} aria-controls={open?'colormaps':undefined} onClick={()=>setOpen(!open)}><Settings/><span>显示设置</span><i style={{background:tables[map].preview}}/></button>
    {open&&<div role="dialog" id="colormaps" aria-label="显示设置"><strong>色表</strong>
      <div role="listbox" aria-label="色表">
        {maps.map(m=><button key={m} role="option" tabIndex={m===map?0:-1} aria-selected={m===map} data-colormap={m}
          onClick={()=>{select(m);close()}}>{swatch(m)}</button>)}
      </div>
      <button role="switch" aria-checked={!independent} onClick={toggle}>{quantity==='temperature'?'各相统一温标':'A/B 统一量程'}<span/></button>
      {slice&&quantity==='speed'&&<button role="switch" aria-checked={display.arrows} onClick={()=>change({...display,arrows:!display.arrows})}>速度方向箭头<span/></button>}
      {lattice&&(['detail','phase'] as const).map(key=>{
        const detail=key==='detail'
        return <div className="setting" key={key}>{detail?'晶格精细度':'晶格几何相'}
          <div className="seg" role="group" aria-label={detail?'精细度':'晶格相'}>
            {(detail?['低','中','高']:['跟随','流体 A','流体 B','固体 S']).map((name,i)=>{
              const value=detail?i:i-1
              return <button key={name} aria-pressed={display[key]===value} onClick={()=>change({...display,[key]:value})}>{name}</button>
            })}
          </div>
          {detail&&risk&&<small className="mesh-risk">{risk}</small>}</div>
      })}
      {lattice&&<button role="switch" aria-checked={!!display.auto} onClick={()=>change({...display,auto:!display.auto})}>超限时自动降一档<span/></button>}
      <button role="switch" aria-label="端口标注" aria-checked={display.ports} onClick={()=>change({...display,ports:!display.ports})}>端口标注<span/></button>
    </div>}
  </div>
}

function Scale({map,independent,limits,small=false,value,quantity,fieldPhase,domainPhase}:Colors & {
  limits:Limits;small?:boolean;value?:number;fieldPhase?:string;domainPhase?:string
}){
  const [lo,hi]=limits,table=tables[map],ticks=tickLabels(quantity,limits,lo===hi?0:small?2:4)
  const temp=quantity==='temperature'
  return <div className={'scale'+(small?' compact':'')+(temp?'':' physical')}
    data-longest-tick={ticks.reduce((a,b)=>a.length>b.length?a:b)}
    data-field-phase={fieldPhase} data-domain-phase={domainPhase}>
    <b>{{temperature:'T',pressure:'P',speed:'|u|'}[quantity]} / {units[quantity]}</b>
    <small>{temp?(independent?'独立温标':'统一温标'):(quantity==='pressure'?'绝对压力':'速度大小')+' · '+(independent?'独立量程':'统一量程')}</small>
    <div style={{background:lo===hi?table.css[128]:table.gradient}}>
      {value!==undefined&&<i className="pointer" data-exact={value} data-kelvin={temp?value:undefined} style={{top:`${scalePoint(value,limits).y}%`}}/>}
      {ticks.map((label,i)=><span key={i} style={{top:`${ticks.length===1?50:100*i/(ticks.length-1)}%`}}>{label}</span>)}
    </div>
  </div>
}

type Paths=Map<number,{lines:string;width:number;k:number}>
function Vectors({f,groups,p,k,width,paths}:{paths:Paths;f:Field;groups:Groups;p:number;k:number;width:number}){
  const height=width*span(f.axes[1])/span(f.axes[0])
  const [sample,setPlane]=useState<{k:number;p:number;values:Float64Array[]}>()
  const buffers=useRef<Float64Array[]>(undefined)
  const plane=sample?.k===k&&sample.p===p?sample.values:undefined
  useLayoutEffect(()=>{
    let active=true
    setPlane(undefined)
    groups.vector(p,values=>{
      if(!active)return
      const plane=velocityPlane(f,k,values,buffers.current)
      if(f.shape.length===3)buffers.current=plane
      setPlane({k,p,values:plane})
    })
    return ()=>{active=false}
  },[f,groups,p,k])
  const lines=useMemo(()=>plane&&width?arrowLines(arrows(f,plane,width,height,groups.cache.speed!.ranges[p][1])):'',
    [f,groups,p,k,plane,width,height])
  useLayoutEffect(()=>{
    if(plane)paths.set(p,{lines,width,k})
    return ()=>{paths.delete(p)}
  },[paths,p,lines,width,plane,k])
  return width>0&&plane?<svg className="vectors" aria-hidden="true" viewBox={`0 0 ${width} ${height}`}>
    <path d={lines}/>
  </svg>:null
}

function PortBars({f,k}:{f:Field;k:number}){
  return bars(f,k).map(({vertical,side,role,face,start:s,length:l})=>{
    const start=100*s+'%',length=100*l+'%'
    return <i key={side+role} className={`port-bar ${side.toLowerCase()} ${face}`}
      style={vertical?{top:start,height:length}:{left:start,width:length}}/>
  })
}

type GridProps=Colors & {paths:Paths;groups:Groups;vectors:boolean;smooth:boolean;f:Field;p:number;k:number;probe:Probe|null;onPick:(p:Probe)=>void;multi:boolean;width:number;ports:boolean}
function Grid({paths,f,p,k,probe,onPick,smooth,map,independent,multi,width,ports,quantity,groups,vectors}:GridProps){
  const {scalar}=groups
  const canvas=useRef<HTMLCanvasElement>(null),hover=useRef<HTMLDivElement>(null)
  const rectRef=useRef<DOMRect|null>(null)
  const [x,y]=f.axes,L=span(x),H=span(y),limits=independent?scalar.ranges[p]:scalar.limits
  const px=(v:number)=>(v-x[0])/L,py=(v:number)=>1-(v-y[0])/H
  const draw=useEffectEvent((force=false)=>{
    const c=canvas.current!,b=c.getBoundingClientRect()
    rectRef.current=b
    const w=Math.round(b.width*devicePixelRatio),h=Math.round(b.height*devicePixelRatio)
    if(!w||!h||!force&&c.width===w&&c.height===h)return
    if(c.width!==w)c.width=w
    if(c.height!==h)c.height=h
    raster(c.getContext('2d')!,f,p,k,scalar,smooth,map,limits,w,h)
  })
  useLayoutEffect(()=>observeSize(canvas.current!,()=>draw()),[])
  useLayoutEffect(()=>{
    rectRef.current=null
    const invalidate=()=>{rectRef.current=null}
    window.addEventListener('scroll',invalidate,{capture:true,passive:true})
    window.addEventListener('resize',invalidate)
    const obs=typeof ResizeObserver==='undefined'?undefined:new ResizeObserver(invalidate)
    const el=canvas.current
    if(obs&&el){
      const body=el.closest('.field-body')
      if(body)obs.observe(body)
      if(el.parentElement)obs.observe(el.parentElement)
      if(el.parentElement?.parentElement&&el.parentElement.parentElement!==body)obs.observe(el.parentElement.parentElement)
    }
    return ()=>{
      obs?.disconnect()
      window.removeEventListener('scroll',invalidate,{capture:true})
      window.removeEventListener('resize',invalidate)
    }
  },[f,p,width,multi,independent])
  useLayoutEffect(()=>{
    hover.current!.hidden=true
    draw(true)
  },[f,p,k,smooth,map,limits,scalar])
  function locate(e:MouseEvent<HTMLCanvasElement>,lock:boolean){
    const rect=lock?(rectRef.current=e.currentTarget.getBoundingClientRect()):(rectRef.current??(rectRef.current=e.currentTarget.getBoundingClientRect()))
    const [rx,ry]=relative(e,rect),u=x[0]+L*rx,v=y[0]+H*ry
    if(rx<0||ry<0||rx>1||ry>1)return
    const point:Probe=[cell(x,u),cell(y,v),k]
    if(lock){point.phase=p;point.cursor=[u,v];point.smooth=smooth;groups.set({phase:p});onPick(point);return}
    const h=hover.current!,t=smooth?bilinear(f,p,k,weights(x,u),weights(y,v),scalar):scalar.values[p][idx(f,point)]
    h.hidden=false
    h.style.setProperty('--cx',rx*rect.width+'px')
    h.style.setProperty('--cy',(1-ry)*rect.height+'px')
    h.dataset.flip=String(rx>.5);h.dataset.above=String(ry<.5)
    const label=`${displayed(quantity,t).toFixed(4)} ${units[quantity]}`
    if(h.firstElementChild!.textContent!==label)h.firstElementChild!.textContent=label
  }
  const nx=width<300?2:4,ny=width*H/L<110?2:4
  return <div className="plot">
    <div className="plot-title"><b>{phases[p]} · {codes[quantity][p]}</b><span>{tickLabels(quantity,scalar.ranges[p],1).reverse().join('–')} {units[quantity]}</span></div>
    <canvas aria-label={`${phases[p]}${quantities[quantity]}场`} ref={canvas} style={{aspectRatio:L/H}} onClick={e=>locate(e,true)}
      onMouseEnter={e=>{rectRef.current=e.currentTarget.getBoundingClientRect()}}
      onMouseMove={e=>locate(e,false)} onMouseLeave={()=>{hover.current!.hidden=true}}/>
    {vectors&&<Vectors paths={paths} f={f} groups={groups} p={p} k={k} width={width}/>}
    {ports&&<PortBars f={f} k={k}/>}
    <div className="y-axis"><em>y / mm</em>{Array.from({length:ny+1},(_,i)=><span key={i} style={{bottom:100*i/ny+'%'}}>{+((y[0]+H*i/ny)*1000).toFixed(2)}</span>)}</div>
    {(!multi||p===scalar.values.length-1)&&<div className="x-axis"><em>x / mm</em>{Array.from({length:nx+1},(_,i)=><span key={i} style={{left:100*i/nx+'%'}}>{+((x[0]+L*i/nx)*1000).toFixed(2)}</span>)}</div>}
    <div className="cursor" ref={hover} hidden><span/></div>
    {probe&&<i className="probe" style={{left:px(probe.cursor![0])*100+'%',top:py(probe.cursor![1])*100+'%'}}/>}
    {independent&&multi&&<Scale map={map} quantity={quantity} independent limits={limits} value={probe?reading(f,probe,p,scalar):undefined} small/>}
  </div>
}
type Remember = import('./viewport').Pose & Partial<{smooth:boolean;map:ColorMap;mode:number;k:number;display:Display}>
export function Fields({onUpdating,f,probe,onPick,groups,capture,initial,onIssue,remember}:{onUpdating?:(value:boolean)=>void;remember?:Remember;initial?:import("./viewSpec").ViewSpec;onIssue?:(message:string)=>void;capture:Capture;f:Field;probe:Probe|null;onPick:(p:Probe|null)=>void;groups:Groups}){
  // Use the resolved component on the first commit when the preview loaded it.
  const [Surface]=useState(()=>preparedSurface??LazySurface)
  const paths=useMemo(()=>new Map() as Paths,[f])
  const dim3=f.shape.length===3
  const {quantity,scalar,view:{phase,sel,independent}}=groups
  const sides=phases.slice(0,scalar.values.length),temp=quantity==='temperature'
  const [smooth,setSmooth]=useState(remember?.smooth??initial?.smooth??false),[map,setMap]=useState<ColorMap>(remember?.map??initial?.map??defaultMap)
  const [mode,setMode]=useState(remember?.mode??initial?.mode??(dim3?0:3))
  const [display,setDisplay]=useState<Display>(remember?.display??{phase:initial?initial.domain as 0|1|2:-1,detail:initial?.detail??0,ports:initial?.ports??true,arrows:initial?.arrows??false})
  const [open,setOpen]=useState(false)
  const surface=mode!==3
  const [k,setK]=useState(remember?.k??initial?.k??Math.floor((f.shape[2]??1)/2))
  useLayoutEffect(()=>{
    if(!remember)return
    Object.assign(remember,{map,mode,k,display,smooth})
  },[remember,map,mode,k,display,smooth])
  const layer=useFrameValue(value=>{setK(value);onPick(null)})
  useLayoutEffect(()=>{
    if(!surface){
      clearMeshCache(f)
      onUpdating?.(groups.wanted!==quantity)
    }else layer.cancel()
  },[surface,f,groups.wanted,quantity,onUpdating])
  const bounds=useRef<HTMLDivElement>(null),[w,setW]=useState(0)
  // Keep the same cell scale for two and three panels, even at the height limit.
  const ratio=span(f.axes[0])/span(f.axes[1]),n=sel===-1?phases.length:1
  useLayoutEffect(()=>{
    if(surface||!bounds.current)return
    // Keep 80 px for Y labels and 152 px for the legend, its gap and the right inset.
    const obs=new ResizeObserver(([e])=>setW(Math.max(40,Math.min(e.contentRect.width-232,(e.contentRect.height-84-(n-1)*46)/n*ratio))))
    obs.observe(bounds.current);return ()=>obs.disconnect()
  },[surface,n,ratio])
  const onStep=useEffectEvent((e:Event)=>{
    layer.cancel()
    setK(last=>Math.max(0,Math.min(f.shape[2]-1,last+(e as CustomEvent<number>).detail)))
    onPick(null)
  })
  useLayoutEffect(()=>{
    if(!dim3||surface)return
    window.addEventListener('tm1-step',onStep)
    return ()=>window.removeEventListener('tm1-step',onStep)
  },[dim3,surface])
  const colors={map,independent,quantity},limits=independent?scalar.ranges[phase]:scalar.limits
  const vectors=!surface&&quantity==='speed'&&display.arrows
  const effectivePhase=display.phase===-1?phase:display.phase
  const dimensions=`${f.topology} · ${f.axes.map(a=>+(1000*span(a)).toFixed(3)).join('×')} mm`
  const sliceCapture=useEffectEvent(()=>{
    if(layer.pending.current||vectors&&(paths.size!==(sel===-1?sides.length:1)||[...paths.values()].some(path=>path.k!==k)))throw Error('正在更新切片，请稍后重试。')
    return sliceImage(f,scalar,sel,k,smooth,colors,display.ports,vectors?paths:undefined)
  })
  const sliceReady=!surface&&groups.wanted===quantity
  useLayoutEffect(()=>{
    if(!sliceReady)return
    capture.current=sliceCapture
    return ()=>{capture.current=null}
  },[sliceReady,capture])
  const value=probe?reading(f,probe,phase,scalar):undefined
  return <>
    {groups.warning&&<div className="error" role="status">{groups.warning}</div>}
    <div className="tools field-tools" data-quantity={quantity} aria-busy={groups.wanted!==quantity}>
      <div className="seg" role="group" aria-label="物理量">{(Object.keys(quantities) as Quantity[]).map((q,i)=>
        <button key={q} data-key={i+1} title={quantities[q]+' · '+(i+1)} aria-keyshortcuts={String(i+1)} aria-pressed={quantity===q} onClick={()=>groups.choose(q,(mode===1||mode===2)&&display.phase===-1)}>{quantities[q]}</button>)}</div>
      <div className="seg" role="group" aria-label="采样相">{!surface&&<button aria-pressed={sel===-1} onClick={()=>groups.set({sel:-1})}>{temp?'三相':'双相'}</button>}
        {sides.map((s,i)=><button key={i} aria-label={s} aria-pressed={(surface?phase:sel)===i} onClick={()=>groups.set({phase:i,sel:surface&&sel===-1?-1:i})}>{!surface&&i<2?'AB'[i]:s}</button>)}
      </div>
      {surface?<><strong>显示为</strong><div className="seg" role="group" aria-label="三维模式">
        {['外表面','晶格','剖切','二维'].map((s,i)=><button key={s} aria-pressed={mode===i} onClick={()=>{setMode(i);onPick(null)}}>{s}</button>)}
      </div></>:<>
        <div className="seg">{['原始单元','连续插值'].map((s,i)=><button key={s} aria-pressed={smooth===!!i} onClick={()=>{
          setSmooth(!!i);if(probe)onPick(Object.assign([...probe] as Probe,probe,{smooth:!!i}))
        }}>{s}</button>)}</div>
        {dim3&&<><label title="切片步进 · [ / ]">z<input aria-keyshortcuts="[ ]"  aria-label="切片位置" type="range" min={0} max={f.shape[2]-1} value={k} onChange={e=>layer.queue(e.target.valueAsNumber)} onBlur={layer.flush} onPointerUp={layer.flush} onKeyUp={layer.flush}/>{center(f.axes[2],k).toFixed(2)} mm</label>
          <button onClick={()=>{setMode(0);onPick(null)}}>三维</button></>}
      </>}
      <span className="field-head">{dimensions}</span>
      <Palette risk={riskText(f.grid,effectivePhase)} {...colors} open={open} setOpen={setOpen} select={setMap} slice={!surface} toggle={()=>groups.set({independent:!independent})} display={display} lattice={mode===1||mode===2}
        change={d=>{
          if(d.detail!==display.detail||(d.phase===-1?phase:d.phase)!==effectivePhase)onPick(null)
          setDisplay(d)
        }}/>
    </div>
    <div className="field-body" ref={bounds}>
      {surface?<Suspense fallback={<p>正在准备三维视图…</p>}>
        <Surface dismissSettings={()=>setOpen(false)} onUpdating={onUpdating} pending={groups.wanted!==quantity} auto={display.auto}
          setDetail={detail=>setDisplay(old=>({...old,detail}))} exit={initial?undefined:()=>{setMode(0);onPick(null)}}
          fallback={()=>{setMode(3);onPick(null)}} remember={remember} initial={initial} onIssue={onIssue} capture={capture} grid={f.grid} f={f} scalar={scalar} field={phase} mode={mode} display={{...display,phase:effectivePhase}} settingsOpen={open} onPick={onPick} probe={probe} {...colors}
          legend={<Scale {...colors} limits={limits} value={value}
            fieldPhase={phaseCodes[phase]} domainPhase={mode===0?undefined:phaseCodes[effectivePhase]}/>} />
      </Suspense>:
      <div className="plots" style={{width:w}}>
        {sides.map((_,i)=>(sel===-1||sel===i)&&<Grid paths={paths} key={i} vectors={vectors} groups={groups} smooth={smooth} p={i} f={f} k={k} probe={probe} onPick={onPick} {...colors} multi={n>1} width={w} ports={display.ports}/>)}
        {(!independent||n===1)&&<Scale {...colors} limits={limits} value={value}/>}
      </div>}
    </div>
    {!surface&&<div className="hint"><Crosshair/>{vectors&&dim3&&<span>面内矢量 (u, v) · 底色为三维速度幅值 |u|</span>}
      {probe?<>原始单元（从 0 起）　{probe.slice(0,f.shape.length).join('，')}　{!(vectors&&dim3)&&sides.map((s,i)=>s+' '+displayed(quantity,scalar.values[i][idx(f,probe)]).toFixed(temp?2:4)+' '+units[quantity]).join('　')}<button onClick={()=>onPick(null)}>清除</button></>:vectors&&dim3?null:smooth?'单元中心双线性插值 · 边界保持最近中心值 · 点击对照原值':'点击读取原始单元'+quantities[quantity]}</div>}
  </>
}
