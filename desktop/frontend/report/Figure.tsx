import {createContext,useContext,useLayoutEffect,useRef,useState} from 'react'
import {Expand,ImagePlus,RotateCcw} from 'lucide-react'
import {call} from '../bridge'
import {quantities,type Quantity} from '../scalars'
import {phases} from '../data'
import {figures} from './figureCache'
import {initialView,mixedDimensions,type FigureRecord,type View} from '../viewSpec'
import type {FactSet} from './protocol'
import type {Request} from './ViewportHost'

type Channel={records:FigureRecord[];hash:string;queue:Request[];enabled:boolean;inspect:boolean
  request:(job:Omit<Request,'key'>)=>void;cancel:(key:number)=>void}
export const FigureChannel=createContext<Channel|null>(null)

function Picture({item,set,channel}:{item:FigureRecord;set:FactSet;channel:Channel}){
  const ref=useRef<HTMLCanvasElement>(null)
  const [status,show]=useState('正在读取场图…')
  useLayoutEffect(()=>{
    const c=ref.current!
    let stop:(()=>void)|undefined,version=0,active=true
    show('正在读取场图…')
    const observer=new IntersectionObserver(([entry])=>{
      if(!active)return
      if(!entry.isIntersecting){
        if(stop){stop();stop=undefined;show('正在读取场图…')}
        return
      }
      if(stop)return
      const tick=++version
      show('正在读取场图…')
      stop=figures.reserve(item.width,item.height,async live=>{
        try{
          const bytes=await call<ArrayBuffer>('report_read_figure',{id:set.thread_id,seq:item.seq,hash:channel.hash})
          if(!live())return
          const bitmap=await createImageBitmap(new Blob([bytes],{type:'image/png'}))
          try{
            if(!live())return
            if(bitmap.width!==item.width||bitmap.height!==item.height)throw Error('场图尺寸已变化')
            c.width=bitmap.width;c.height=bitmap.height
            c.getContext('bitmaprenderer')!.transferFromImageBitmap(bitmap)
            show('')
          }finally{bitmap.close()}
        }catch(e){
          if(live())show(String(e))
          throw e
        }
      },()=>{if(tick===version)c.width=c.height=0})
    },{root:c.closest('.rp-log')})
    observer.observe(c)
    return ()=>{active=false;observer.disconnect();stop?.()}
  },[item.seq,set.id,channel.hash])
  const v=item.view
  const label=phases[v.phase]+' · '+quantities[v.quantity]
  return <>
    <button title="打开场图巡检" className="figure-image" data-picture={item.seq} data-png={item.png_sha256} aria-label={'巡检 '+label}
      disabled={!!status||!channel.inspect} onClick={()=>channel.request({set,column:item.column,view:v,inspect:item})}>
      <canvas ref={ref} width={0} height={0} style={{aspectRatio:item.width+'/'+item.height}}/>
      {status?<span role="status">{status}</span>:<Expand size={16}/>}
    </button>
    <figcaption>已生成图 · {label} · {v.mode===3?(v.z_m===null?'二维':'z = '+Number((v.z_m*1000).toPrecision(5))+' mm'):['外表面','晶格','剖切'][v.mode]}
      <span>{v.map} · 独立量程</span></figcaption>
  </>
}

function Slot({set,column,channel,slice}:{set:FactSet;column:number;channel:Channel;slice:boolean}){
  const run=set.runs[column],dim3=run.dimension===3
  const items=channel.records.filter(f=>f.fact_set_id===set.id&&f.column===column)
  const [chosen,select]=useState<number>()
  const last=items.at(-1)
  const item=items.find(f=>f.seq===chosen)??last
  const [view,update]=useState<View>(()=>item?.view??initialView(run.actual_shape,slice))
  const [custom,markCustom]=useState(false)
  const task=channel.queue.find(j=>j.set.id===set.id&&j.column===column)
  useLayoutEffect(()=>{
    if(!item&&!task&&!custom&&dim3)update(v=>v.mode===(slice?3:1)?v:{...v,mode:slice?3:1})
  },[slice,dim3,item,task,custom])
  function change(patch:Partial<View>){
    if(task)channel.cancel(task.key)
    if('mode' in patch)markCustom(true)
    update({...view,...patch})
  }
  const selected=view.quantity
  return <figure data-figure={column}>
    <div className="figure-options">
      <strong>#{run.number}</strong>
      {item&&(['mode','quantity','phase','k'] as const).some(k=>view[k]!==item.view[k])&&<small>待生成设置</small>}
      <select aria-label="场图物理量" value={selected} onChange={e=>change({quantity:e.target.value as Quantity,phase:view.phase===2?0:view.phase})}>
        {Object.entries(quantities).map(([q,name])=><option value={q} key={q}>{name}</option>)}
      </select>
      <select aria-label="场图采样相" value={view.phase} onChange={e=>change({phase:+e.target.value})}>
        {phases.slice(0,selected==='temperature'?3:2).map((name,i)=><option value={i} key={i}>{name}</option>)}
      </select>
      {dim3&&<select aria-label="场图视图" value={view.mode} onChange={e=>change({mode:+e.target.value})}>
        {['外表面','晶格','剖切','二维切片'].map((name,i)=><option value={i} key={i}>{name}</option>)}
      </select>}
      {dim3&&view.mode===3&&<label>层 <input aria-label="场图切片层" type="range" min="0" max={run.actual_shape[2]-1}
        value={view.k} onChange={e=>change({k:+e.target.value})}/>{view.k+1}</label>}
      {task?<button onClick={()=>channel.cancel(task.key)} data-cancel-figure>{task===channel.queue[0]?'停止生成':'取消排队'}</button>:
        <button data-generate disabled={!channel.enabled} onClick={()=>{select(undefined);channel.request({set,column,view})}}>
          {item?<RotateCcw size={14}/>:<ImagePlus size={15}/>}{item?'重新生成':'生成场图'}</button>}
    </div>
    {item&&<Picture key={item.seq} item={item} set={set} channel={channel}/>}
    {items.length>1&&<select aria-label="场图记录" value={item?.seq} onChange={e=>{
      const record=items.find(f=>f.seq===+e.target.value)!
      select(record.seq);change(record.view)
    }}>{items.map(f=><option key={f.seq} value={f.seq}>图 {f.seq} · {quantities[f.view.quantity]} · {phases[f.view.phase]}</option>)}</select>}
  </figure>
}

export function Figures({set,target=1,choose}:{set:FactSet;target?:number;choose?:(column:number)=>void}){
  const channel=useContext(FigureChannel)
  const other=target
  if(!channel)return null
  const columns=set.runs.length===1?[0]:[0,other]
  const slice=mixedDimensions(columns.map(i=>set.runs[i].dimension))
  return <div className="figure-group">
    {set.runs.length>2&&<label>对照场图<select aria-label="对照场图工况" value={other}
      onChange={e=>choose?.(Number(e.target.value))}>{set.runs.slice(1).map((r,i)=><option key={r.job_id} value={i+1}>#{r.number}</option>)}</select></label>}
    <div className="figure-pair">{columns.map(i=>
      <Slot key={i} channel={channel} set={set} column={i} slice={slice}/>)}</div>
  </div>
}
