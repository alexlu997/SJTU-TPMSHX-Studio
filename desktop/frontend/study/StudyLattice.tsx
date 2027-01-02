import {lazy,Suspense,useLayoutEffect,useMemo,useRef,useState} from 'react'
import type {SurfaceGrid} from '../Plan'
import type {Locked,Source} from '../mesh'
import {idx,phases,reading,type Field,type Probe} from '../data'
import {colorIndex,defaultMap,extent,tables,type Limits} from '../colormaps'
import {codes,displayed,quantities,tickLabels,units,type Quantity,type Scalars} from '../scalars'
import {cachedQuality,fieldDifference,sameFieldGrid,studyScalars,ticketReader,type Reader,type ReadField} from './designFields'
import {qualityMarks,type CachedQuality,type SectionRequest} from './qualityMarks'
import {GeometryQuality} from './GeometryQuality'
import type {Grid,Load,Vec} from './types'
import {format} from './projection'
import {Modal} from './StudyHistory'
import type {Study} from './state'

const Surface=lazy(()=>import('../Surface'))
const metres=(mm:number)=>mm/1000
export function studyGrid(load:Pick<Locked,'domain_mm'|'ports'>):SurfaceGrid{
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
export function StudyLattice({load,generation,reload,fields,qcRevision,initial}:{
  load:Locked|Reader;generation:number;reload:()=>void;fields:boolean;qcRevision?:string;initial?:ReadField
}){
  const readonly='read_capabilities' in load
  const domain=load.domain_mm??initial!.grid.domain_m.map(n=>n*1000) as Vec
  const [open,set]=useState(false),[clip,cut]=useState(false)
  const [stale,expire]=useState(false),[error,fail]=useState(''),[qcError,qcFail]=useState('')
  const [quality,cache]=useState<CachedQuality|null>(),[axis,choose]=useState(0),[section,locate]=useState<SectionRequest>()
  const ticket=useRef(0),panel=useRef<HTMLDivElement>(null)
  const [blocks,store]=useState<Blocks>({}),[quantity,select]=useState<Quantity|undefined>(readonly?'temperature':undefined),[field,show]=useState(2)
  const [probe,inspect]=useState<Probe|null>(null)
  const grid=useMemo(()=>readonly?{domain_m:initial!.grid.domain_m,ports:quality?studyGrid(quality).ports:[]}:studyGrid(load),[load,quality,initial])
  const f=blocks.temperature??initial,scalar=quantity==='temperature'?f:quantity&&blocks[quantity],screening=load.source.pick.grid==='screening'
  const marks=useMemo(()=>quality&&qualityMarks(quality.qc,domain,quality.ports)||[],[quality,load])
  function check(e:unknown){
    if(/study\.stale_source|研究构型已失效|研究场来源或身份不匹配/.test(String(e)))expire(true)
    return String(e)
  }
  useLayoutEffect(()=>{
    if(!fields||readonly&&!load.read_capabilities.cached_quality)return
    let live=true
    cache(undefined);qcFail('');locate(undefined)
    cachedQuality(load,generation,initial?.archive).then(q=>{if(live)cache(q)},e=>{if(live)qcFail(check(e))})
    return ()=>{live=false}
  },[load,generation,fields,qcRevision,initial])
  useLayoutEffect(()=>{
    if(!open||!quantity||scalar||screening||!fields)return
    let live=true
    const group=f?quantity:'temperature'
    studyScalars(load,generation,grid,group,f,()=>live).then(block=>{
      if(live)store(prev=>({...prev,[group]:block}))
    },e=>{if(live){fail(check(e));select(readonly?'temperature':undefined)}})
    return ()=>{live=false}
  },[load,generation,grid,open,fields,screening,quantity,f,scalar])
  function chooseField(q?:Quantity){
    fail('');inspect(null);select(q)
    if(q!=='temperature'&&field===2)show(0)
  }
  function close(){
    set(false);store({});inspect(null);select(readonly?'temperature':undefined);show(2);locate(undefined);cut(false)
  }
  function jump(xyz_mm:Vec){
    if(!quality)return
    set(true);cut(true)
    locate({ticket:++ticket.current,axis,xyz_mm,source_sha256:quality.source_sha256})
  }
  useLayoutEffect(()=>{if(section||readonly&&open)panel.current?.scrollIntoView({block:'nearest'})},[section,open,readonly])
  // Surface uses only the pinned mesh identity. Keep reader tickets out of editor and export commands.
  const meshIdentity:Pick<Locked,'source'|'study_token'|'topology'|'result_id'>=load
  // The uncolored surface shader requires all four physical openings.
  const havePorts=grid.ports.length===4
  const common={study:meshIdentity,grid,generation,phasePlan:quality?.phase_plan_sha256}
  const source=(f&&scalar?{...common,f,field}:common) as Source
  const value=f&&probe&&scalar?reading(f,probe,field,scalar):undefined
  const fmt=(v:number)=>quantity?+displayed(quantity,v).toPrecision(8)+' '+units[quantity]:''
  if(load.shape[2]<=1)return null
  return <section aria-label="研究构型晶格" data-testid="study-lattice" data-ports={havePorts}>
    <button aria-expanded={open} onClick={()=>open?close():set(true)}>{open?'关闭三维晶格':'查看三维晶格'}</button>
    {screening?<span> 筛选结果没有三维求解场 </span>:!fields&&<span> 仅几何预览（无热场） </span>}
    {open&&<button aria-pressed={clip} onClick={()=>cut(!clip)}>剖切</button>}
    {open&&fields&&!screening&&<>
      <div className="seg" role="group" aria-label="晶格着色">
        {havePorts&&<button aria-pressed={!quantity} onClick={()=>chooseField()}>几何</button>}
        {(['temperature','pressure','speed'] as const).filter(q=>q==='temperature'||!readonly||load.read_capabilities.export_field_group).map(q=>
          <button key={q} aria-pressed={q===quantity} onClick={()=>chooseField(q)}>{quantities[q]}</button>)}
      </div>
      {quantity&&<label>着色场 <select value={field} onChange={e=>{inspect(null);show(Number(e.target.value))}}>
        {codes[quantity].map((code,i)=><option key={code} value={i}>{phases[i]} · {code}</option>)}
      </select>　胞心插值展示，点击晶格探测。{f&&!readonly&&!f.converged&&<strong className="st-warn">求解未收敛。</strong>}</label>}
      {!havePorts&&<p>当前只读数据不含完整开口记录，晶格按求解场着色，未标注端口。</p>}
      {quantity&&!scalar&&<p role="status">正在读取求解场…</p>}
      {error&&<p role="alert">{error}</p>}
      {probe&&value!==undefined&&f&&scalar&&<p data-testid="study-probe">探针 · 表面插值 {fmt(value)} · 所在胞心 {fmt(scalar.values[field][idx(f,probe)])}
        {probe.world&&' · '+probe.world.map(x=>+(x*1000).toFixed(4)).join(' × ')+' mm'}
        <button onClick={()=>inspect(null)}>清除探针</button></p>}
    </>}
    {stale&&<button onClick={reload}>{readonly?'重新打开只读预览':'返回研究重新载入候选'}</button>}
    {open&&(havePorts||scalar)&&<div ref={panel} style={{position:'relative',height:'min(540px,65vh)'}}>
      <Suspense fallback={<p>正在准备晶格…</p>}>
        <Surface {...source} mode={clip?2:1} exit={close} onIssue={check} quantity={quantity}
          scalar={scalar} probe={probe} onPick={inspect} section={section} qualitySource={quality?.source_sha256} onLocate={jump} marks={marks}
          legend={scalar&&quantity&&<Legend quantity={quantity} field={field} scalar={scalar}/>}/>
      </Suspense>
    </div>}
    {fields&&(!readonly||load.read_capabilities.cached_quality)&&(qcError?<p role="alert">{qcError}</p>:quality?<div>
      <label>定位剖切轴 <select value={axis} onChange={e=>choose(Number(e.target.value))}>
        {Array.from('XYZ',(name,i)=><option key={name} value={i}>{name}</option>)}
      </select>　点击质检坐标定位剖面</label>
      <GeometryQuality plan={quality} marks={marks} onLocate={jump}/>
    </div>:<p>芯体几何质检 · {quality===null?'尚未检查':'正在核对记录…'}</p>)}
  </section>
}

type Volume={shape:number[];axes:Float64Array[];values:Float64Array;label:string}
type Plane={axis:number;index:number;angle:number}
function CellMap({volume,plane,limits,diff}:{volume:Volume;plane:Plane;limits:Limits;diff:boolean}){
  const canvas=useRef<HTMLCanvasElement>(null)
  useLayoutEffect(()=>{
    const ctx=canvas.current?.getContext('2d')
    if(!ctx)return
    const {shape,axes,values}=volume,{axis,index,angle}=plane
    const lengths=axes.map(a=>a[a.length-1]-a[0])
    const xy=[0,1,2].filter(i=>i!==axis)
    const radians=angle*Math.PI/180,c=Math.cos(radians),s=Math.sin(radians)
    function project(p:number[]){
      return axis<0?[c*p[0]+s*p[1],.5*(s*p[0]-c*p[1])-.866*p[2]]:[p[xy[0]],-p[xy[1]]]
    }
    const corners=Array.from({length:axis<0?8:1<<axes.length},(_,mask)=>project(lengths.map((len,i)=>mask&(1<<i)?len:0)))
    const left=Math.min(...corners.map(p=>p[0])),top=Math.min(...corners.map(p=>p[1]))
    const dx=Math.max(...corners.map(p=>p[0]))-left,dy=Math.max(...corners.map(p=>p[1]))-top
    const scale=Math.min(888/dx,548/dy)
    ctx.clearRect(0,0,900,560)
    const lut=tables[diff?'Coolwarm':defaultMap].css
    function face(normal:number,high:boolean){
      const [u,v]=[0,1,2].filter(i=>i!==normal),p=[0,0,0],cell=[0,0,0]
      cell[normal]=axis>=0?index:high?shape[normal]-1:0
      p[normal]=high?lengths[normal]:0
      function vertex(i:number,j:number){
        p[u]=axes[u][i]-axes[u][0]
        p[v]=axes[v][j]-axes[v][0]
        const [x,y]=project(p)
        ctx!.lineTo(450+(x-left-dx/2)*scale,280+(y-top-dy/2)*scale)
      }
      for(let i=0;i<shape[u];i++)for(let j=0;j<shape[v];j++){
        cell[u]=i;cell[v]=j
        const value=values[(cell[0]*shape[1]+cell[1])*(shape[2]??1)+cell[2]]
        ctx!.fillStyle=lut[colorIndex(value,limits)]
        ctx!.beginPath();vertex(i,j);vertex(i+1,j);vertex(i+1,j+1);vertex(i,j+1);ctx!.closePath()
        ctx!.fill()
        if(axis<0){ctx!.strokeStyle=ctx!.fillStyle;ctx!.lineWidth=.75;ctx!.stroke()}
      }
    }
    if(axis>=0)face(axis,false)
    else{face(0,s>0);face(1,c<0);face(2,true)}
  },[volume,plane,limits,diff])
  return <figure><figcaption>{volume.label}</figcaption>
    <canvas ref={canvas} width={900} height={560} aria-label={volume.label+' · '+(plane.axis<0?'三维外表面':'XYZ'[plane.axis]+' 轴切片')}/>
  </figure>
}
function Maps({volumes,unit,diff=false}:{volumes:Volume[];unit:string;diff?:boolean}){
  const shape=volumes[0].shape,three=shape.length===3
  const [axis,cut]=useState(three?-1:2),[position,move]=useState(.5),[angle,rotate]=useState(34)
  const ranges=volumes.map(v=>extent(v.values))
  const lo=Math.min(...ranges.map(r=>r[0])),hi=Math.max(...ranges.map(r=>r[1])),max=Math.max(Math.abs(lo),Math.abs(hi))
  const limits:Limits=diff?[-max,max]:[lo,hi]
  const index=axis<0?0:Math.round(position*((shape[axis]??1)-1))
  const colors=tables[diff?'Coolwarm':defaultMap]
  return <>
    {three&&<div className="st-line st-view-tools">
      <div role="group" className="st-layer" aria-label="同步视角">
        {['三维','X 切片','Y 切片','Z 切片'].map((name,i)=><button key={name} aria-pressed={axis===i-1} onClick={()=>cut(i-1)}>{name}</button>)}
      </div>
      {axis<0?<label>旋转 {angle}°<input type="range" min={-180} max={180} value={angle} onChange={e=>rotate(+e.target.value)}/></label>:
        <label>{'XYZ'[axis]} 层 {index+1}/{shape[axis]}<input type="range" min={0} max={shape[axis]-1} value={index}
          onChange={e=>move(+e.target.value/Math.max(1,shape[axis]-1))}/></label>}
    </div>}
    <div className="st-maps">{volumes.map(v=><CellMap key={v.label} volume={v} limits={limits} plane={{axis,index,angle}} diff={diff}/>)}</div>
    <div className="st-ramp"><span>{format(limits[0],7)}</span>
      <div style={{background:limits[0]===limits[1]?colors.css[128]:colors.preview}}/>
      <span>{format(limits[1],7)} {unit}</span></div>
    <small>{shape.join(' × ')} · {diff?'差值以零为中心':volumes.length>1?'两窗共用视角、切片与色标':'全场统一色标'}
      {axis>=0&&' · 横轴 '+['Y','X','X'][axis]+'，纵轴 '+['Z','Z','Y'][axis]}</small>
  </>
}

export function controlVolumes(binding:Load){
  if(binding.mode!=='editable')return
  const zones=binding.config.zones
  const spec=zones.config as Record<string,unknown>|undefined
  if(!zones.enabled||zones.axis!=='continuous'||!spec||spec.symmetric_y!==false||spec.spline_order!==1)return
  const values=spec.x_decision,shape=[spec.n_ctrl_x,spec.n_ctrl_y,spec.n_ctrl_z] as Grid
  const n=shape[0]*shape[1]*shape[2]
  if(!shape.every(x=>Number.isSafeInteger(x)&&x>=2&&x<=32)||n>512||
    !Array.isArray(values)||values.length!==2*n||!values.every(x=>Number.isFinite(x)&&x>0))return
  const axes=shape.map((m,i)=>Float64Array.from({length:m+1},(_,j)=>Math.min(1,Math.max(0,(j-.5)/(m-1)))*binding.domain_mm[i]))
  return ['胞元长度 L','壁厚 t'].map((label,i)=>({shape,axes,label,values:Float64Array.from(values.slice(i*n,(i+1)*n))}))
}
export function ControlSlices({binding}:{binding:Load}){
  const [field,select]=useState(0)
  const volumes=controlVolumes(binding)
  if(!volumes)return <small>完整 L / t 单元场可在 ParaView 的 VTR 文件中查看。</small>
  return <section className="st-group"><h3>官方构型 · 控制点切片</h3>
    <div className="st-layer">{volumes.map((v,i)=><button key={v.label} aria-pressed={field===i} onClick={()=>select(i)}>{v.label}</button>)}</div>
    <Maps volumes={[volumes[field]]} unit="mm"/>
  </section>
}

type TicketView=NonNullable<Study['state']['viewerSelection']>
type Frame={load:Reader;f:ReadField}
export async function readFrames(generation:number,viewer:TicketView,view:NonNullable<Study['reading']['view']>,live:()=>boolean){
  const frames:Frame[]=[]
  // Consume each descriptor before requesting the next block. Both share the exchange quota.
  for(const [i,ticket] of viewer.tickets!.entries()){
    if(!live())return
    const load=ticketReader(ticket,viewer.targets[i],view)
    const grid={domain_m:load.domain_mm?.map(metres)??[],ports:[]}
    const f=await studyScalars(load,generation,grid,'temperature',undefined,live,'study-read-'+i)
    if(!live())return
    if(!('archive' in f)||f.result_id!==load.result_id)throw Error('热场未匹配所选结果。')
    if(i&&!sameFieldGrid(frames[0].f,f))throw Error('两端网格不同，不能共用切片或计算差值。')
    frames.push({load,f})
  }
  return frames
}
function FieldWindows({viewer,study,retry}:{viewer:TicketView;study:Study;retry:()=>void}){
  const {generation}=study.state,view=study.reading.view!
  const [frames,set]=useState<Frame[]>(),[error,fail]=useState('')
  const [quantity,select]=useState<Quantity>('temperature'),[field,show]=useState(2)
  const [groups,keep]=useState<{quantity:Quantity;blocks:Scalars[]}>()
  const [difference,compare]=useState(false),[role,choose]=useState(0)
  useLayoutEffect(()=>{
    let live=true
    const current=()=>live&&study.viewerIsCurrent(viewer.viewerEpoch)
    readFrames(generation,viewer,view,current).then(next=>{if(current())set(next)},e=>{if(current())fail(String(e))})
    return ()=>{live=false}
  },[generation,viewer,view])
  useLayoutEffect(()=>{
    if(!frames||quantity==='temperature'||quantity===groups?.quantity)return
    let live=true
    const current=()=>live&&study.viewerIsCurrent(viewer.viewerEpoch)
    async function read(){
      const blocks:Scalars[]=[]
      for(const [i,{load,f}] of frames!.entries()){
        const scalar=await studyScalars(load,generation,f.grid,quantity,f,current,'study-read-'+i)
        if(!current())return
        blocks.push(scalar)
      }
      if(current())keep({quantity,blocks})
    }
    void read().catch(e=>{if(current())fail(String(e))})
    return ()=>{live=false}
  },[frames,generation,quantity,groups,viewer])
  if(error)return <p role="alert">{error} <button onClick={retry}>重新打开结果</button></p>
  if(!frames)return <p role="status">正在读取官方温度场…</p>
  const pair=frames.length===2
  const groupsAllowed=frames.every(r=>r.load.read_capabilities.export_field_group)
  const blocks=quantity==='temperature'?frames.map(r=>r.f):quantity===groups?.quantity?groups.blocks:undefined
  const diff=pair&&difference&&quantity==='temperature'
  const volumes=blocks&&(diff?[{...frames[0].f,label:'候选 #1 − 基线 #0',values:fieldDifference(frames[0].f,frames[1].f,field)}]:
    frames.map(({f,load},i)=>({
      shape:f.shape,axes:f.axes,label:load.source.label,
      values:quantity==='pressure'?blocks[i].values[field].map(v=>displayed(quantity,v)):blocks[i].values[field]
    })))
  const {load,f}=frames[role]
  return <>
    <div className="st-line st-view-tools">
      <div className="st-layer" role="group" aria-label="物理量">
        {(['temperature','pressure','speed'] as const).map(q=><button key={q} aria-pressed={q===quantity}
          disabled={q!=='temperature'&&!groupsAllowed} onClick={()=>{select(q);compare(false);if(q!=='temperature'&&field===2)show(0)}}>{quantities[q]}</button>)}
      </div>
      <div className="st-layer" role="group" aria-label="物理场">
        {codes[quantity].map((name,i)=><button key={name} aria-pressed={field===i} onClick={()=>show(i)}>{phases[i]} · {name}</button>)}
      </div>
      {pair&&quantity==='temperature'&&<button aria-pressed={diff} onClick={()=>compare(!diff)}>{diff?'返回双窗':'查看温差'}</button>}
    </div>
    {volumes?<Maps volumes={volumes} unit={units[quantity]} diff={diff}/>:<p role="status">正在读取{quantities[quantity]}场…</p>}
    <div className="st-group st-line">
      <small>只读预览 · 版本 {view.item.revision} · 不替换工作台草稿</small>
      {pair&&<div className="st-layer" role="group" aria-label="晶格构型">{['基线 #0','候选 #1'].map((name,i)=>
        <button key={name} aria-pressed={role===i} onClick={()=>choose(i)}>{name}</button>)}</div>}
    </div>
    {load.read_capabilities.export_study_mesh&&f.shape.length===3&&<StudyLattice key={load.study_token} generation={generation}
      fields load={load} initial={f} reload={retry}/>}
    <details><summary>结果身份与只读期限</summary>
      {frames.map(({load})=><p key={load.result_id}>{load.source.label} · {load.result_id} · 有效至 {new Date(load.expires_utc).toLocaleTimeString('zh-CN')}</p>)}
    </details>
  </>
}
export function DesignViewer({study,controls}:{study:Study;controls?:React.ReactNode}){
  const viewer=study.state.viewerSelection
  if(!viewer||!study.reading.view)return null
  const retry=()=>void study.previewDesign(viewer.targets)
  return <Modal variant="viewer" label={viewer.targets.length===2?'官方热场对比':'研究结果只读预览'} close={()=>void study.previewDesign([])}>
    {controls}
    <main className="st-scroll">
      {viewer.error?<p role="alert">{viewer.error} <button onClick={retry}>重新获取票据</button></p>:
        !viewer.tickets?<p role="status">正在核对构型与结果…</p>:
        <FieldWindows key={viewer.viewerEpoch} study={study} viewer={viewer} retry={retry}/>}
    </main>
  </Modal>
}
