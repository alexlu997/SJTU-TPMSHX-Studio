import {useEffectEvent,useLayoutEffect,useMemo,useRef,useState,type ReactNode} from 'react'
import {flushSync} from 'react-dom'
import * as T from 'three'
import type {FirstFrame,Probe} from './data'
import {gridMaterial,lattice,studioMaterial,pick,planes,setClip,setScale,updateGridScalars,updateLatticeScalars,vertexValue} from './geometry'
import {defaultMap,type ColorMap} from './colormaps'
import {cachedMeshPositions,digest,phaseCodes,projectionQueue,testing,transfers,useMesh,type Source} from './mesh'
import {useFrameValue} from './useFrameValue'
import {fallbackLevel,riskText,tooLarge} from './meshPolicy'
import {codes,type Quantity,type Scalars} from './scalars'
import {RotateCcw} from 'lucide-react'
import {frameImage,type Capture} from './capture'
import {viewport} from './viewport'
import {benchmark,connection,fieldTimings} from './bridge'
import {sectionFraction,type QualityMark,type SectionRequest} from './study/qualityMarks'
import './surface.css'

const labels=['流体 A','流体 B','固体 S']
function Options({items,index,select,name}:{items:string[];index:number;select:(i:number)=>void;name:string}){
  return <div role="group" aria-label={name} className="seg">{items.map((item,i)=><button key={item} aria-pressed={index===i} onClick={()=>select(i)}>{item}</button>)}</div>
}

type Props=Source & {
  marks?:QualityMark[];qualitySource?:string;section?:SectionRequest;onLocate?:(xyz:import('./study/types').Vec)=>void
  dismissSettings?:()=>void;exit?:()=>void;fallback?:()=>void;setDetail?:(i:number)=>void;auto?:boolean;onUpdating?:(value:boolean)=>void;pending?:boolean
  remember?:import("./viewport").Pose;initial?:import("./viewSpec").ViewSpec;onIssue?:(message:string)=>void;capture?:Capture;mode?:number;display?:{phase:number;detail:number;ports:boolean};settingsOpen?:boolean;legend?:ReactNode
  map?:ColorMap;independent?:boolean;quantity?:Quantity;scalar?:Scalars;probe?:Probe|null;onPick?:(p:Probe|null)=>void
}
export default function Surface(props:Props){
  const [epoch,bump]=useState(0)
  useLayoutEffect(()=>{
    const restore=()=>bump(v=>v+1)
    window.addEventListener('tm1-restore',restore)
    return ()=>window.removeEventListener('tm1-restore',restore)
  },[])
  return <Scene key={epoch} {...props}/>
}
function Scene(props:Props){
  const {grid,f,field,onPick,probe,map=defaultMap,independent,quantity='temperature',scalar}=props
  const code=field===undefined?'':codes[quantity][field]
  const limits=scalar&&field!==undefined?(independent?scalar.ranges[field]:scalar.limits):undefined
  const pose=useRef<import('./viewport').Pose>({})
  const [ports,setShowPorts]=useState(true)
  const [automatic,setAutomatic]=useState(false),[adjusted,setAdjusted]=useState(false)
  const [picking,setPicking]=useState('')
  const target=useRef<HTMLDivElement>(null),view=useRef<ReturnType<typeof viewport>>(undefined)
  const [failed,setFailed]=useState(false),mode=props.mode??1
  const [setupPhase,setPhase]=useState(2),[setupDetail,setDetail]=useState(0)
  const {phase,detail,ports:showPorts}=props.display??{phase:setupPhase,detail:setupDetail,ports}
  const [axis,setAxis]=useState(props.remember?.axis??props.initial?.axis??1),[fraction,setFraction]=useState(props.remember?.fraction??props.initial?.fraction??.5)
  const slider=useFrameValue(value=>{onPick?.(null);setFraction(value)})
  useLayoutEffect(()=>{
    const section=props.section
    if(!section||!props.study||section.source_sha256!==props.qualitySource)return
    slider.cancel()
    const {axis,xyz_mm}=section
    setAxis(axis)
    setFraction(sectionFraction(axis,xyz_mm,grid.domain_m))
    onPick?.(null)
  },[props.section,props.study,props.qualitySource,grid])
  useLayoutEffect(()=>{if(props.remember)Object.assign(props.remember,{axis,fraction})},[props.remember,axis,fraction])
  const distance=grid.domain_m[axis]*fraction,clipping=mode===2,hasMesh=mode!==0
  const {mesh,error,key,retry}=useMesh(props,phase,detail,hasMesh&&!failed,!props.initial&&!props.study)
  const d=mesh?.descriptor
  const [projectionError,setProjectionError]=useState('')
  const frame=useMemo(()=>({grid,f,mesh,hasMesh,key,code,scalar,limits}),[grid,f,mesh,hasMesh,key,code,scalar,limits])
  const [committed,commitFrame]=useState<typeof frame>()
  const ready=!!committed&&frame===committed&&!props.pending&&!failed&&!projectionError
  useLayoutEffect(()=>props.onUpdating?.(!ready),[ready,props.onUpdating])
  const auto=props.auto??automatic
  const lower=fallbackLevel(detail,error,false,!!props.initial)
  function reduce(level:number){
    onPick?.(null);setAdjusted(true)
    const choose=props.setDetail??setDetail
    choose(level)
  }
  useLayoutEffect(()=>{
    if(error)props.dismissSettings?.()
    if(error&&auto&&fallbackLevel(detail,error,true,!!props.initial)===1)reduce(1)
  },[error,auto,key,detail,props.initial])
  useLayoutEffect(()=>{
    if(!ready||!adjusted)return
    const timer=setTimeout(()=>setAdjusted(false),4500)
    return ()=>clearTimeout(timer)
  },[ready,adjusted])
  const queue=useRef<ReturnType<typeof projectionQueue>>(undefined)
  useLayoutEffect(()=>{
    setProjectionError('')
    if(!f||!hasMesh||failed)return
    let live=true
    const fail=()=>{if(live){setProjectionError('无法计算晶格场值，请切换到外表面后重试。')}}
    try{
      queue.current=projectionQueue(f)
      queue.current.onError(fail)
    }catch{fail()}
    return ()=>{live=false;queue.current?.dispose();queue.current=undefined}
  },[f,hasMesh,failed])
  const hit=useRef<(h?:T.Intersection)=>void>(()=>{})
  useLayoutEffect(()=>{
    hit.current=h=>{
      if(!ready||failed||projectionError)return
      const p=h&&f?pick(h,f,code):null
      if(p)p.phase=field
      onPick?.(p)
    }
  },[f,field,code,onPick,ready,failed,projectionError])
  type Draw={obj:T.Mesh<T.BufferGeometry,T.ShaderMaterial>;mesh?:typeof mesh;field?:string;origin?:number}
  const surface=useRef<Draw>(undefined)
  function release(){
    const obj=surface.current?.obj
    if(!obj)return
    obj.removeFromParent()
    obj.geometry.dispose();obj.material.dispose()
    surface.current=undefined
  }
  const viewportField=props.study?undefined:f
  useLayoutEffect(()=>{
    const v=viewport(target.current!,grid,h=>hit.current(h),()=>setFailed(true),viewportField,props.input,props.initial?.camera,props.remember??pose.current)
    if(!v){setFailed(true);return}
    view.current=v
    return ()=>{release();v.dispose();view.current=undefined}
  },[grid,viewportField,props.input])
  const locate=useEffectEvent((xyz:import('./study/types').Vec)=>props.onLocate?.(xyz))
  useLayoutEffect(()=>{
    view.current?.markers(ready?props.marks:undefined,xyz=>locate(xyz))
  },[props.marks,ready,grid])
  useLayoutEffect(()=>{
    view.current?.measure()
  },[grid,clipping,props.settingsOpen,quantity])
  useLayoutEffect(()=>{
    view.current?.mark(probe?.world)
  },[probe,grid])
  useLayoutEffect(()=>{view.current?.guides(showPorts,quantity==='temperature')},[grid,showPorts,quantity])
  useLayoutEffect(()=>{
    view.current?.cancelPick()
    if(view.current)setClip(view.current.clip,clipping?axis:-1,distance)
  },[grid,clipping,axis,distance])
  // Retain the last draw until all data for the next frame is available.
  useLayoutEffect(()=>{
    const v=view.current
    if(!v||failed)return
    v.cancelPick()
    if(hasMesh&&!mesh?.indices.length){
      if(probe?.world)onPick?.(null)
      return
    }
    let active=true
    const same=surface.current&&surface.current.mesh===mesh
    if(!same&&probe?.world)onPick?.(null)
    const commit=(projected?:Float32Array)=>{
      if(!active||v!==view.current)return
      if(!same){
        release()
        const obj=mesh?lattice(mesh,v.clip,f??grid):new T.Mesh(planes(f!),gridMaterial(f!))
        v.data.add(obj)
        if(mesh)transfers.geometryRebuilds++;else transfers.shellBuilds++
        surface.current={obj,mesh}
        v.setPicker(mesh&&f?obj:undefined,setPicking)
      }else if(props.study&&mesh&&surface.current&&!!surface.current.obj.material.uniforms.lut!==!!f){
        const obj=surface.current.obj
        obj.material.dispose()
        obj.material=studioMaterial(f??grid,mesh.descriptor.domain_m,v.clip)
        v.setPicker(f?obj:undefined,setPicking)
        surface.current.field=undefined
      }
      const current=surface.current!
      if(f&&scalar&&limits&&field!==undefined){
        const origin=limits[0],values=scalar.values[field]
        const out=mesh?updateLatticeScalars(current.obj,mesh,f,values,origin,projected):
          updateGridScalars(current.obj.material,values,origin)
        if(current.field&&current.field!==code)transfers.recolorCount++
        current.field=code;current.origin=origin
        transfers.displayField=code;transfers.displayOrigin=origin
        if(testing)void digest(new Uint8Array(out.buffer as ArrayBuffer,out.byteOffset,out.byteLength)).then(hash=>{if(active)transfers.displayHash=hash})
      }
      if(mesh&&f&&!same){
        const alive=cachedMeshPositions(props.study??f)
        if(!alive.includes(mesh.positions))alive.push(mesh.positions)
        queue.current?.retain(alive)
      }
      commitFrame(frame)
    }
    let cancel:(()=>void)|undefined
    if(mesh&&f&&scalar&&limits){
      cancel=queue.current?.project(mesh.positions,scalar.values[field],limits[0],result=>{
        if(!active)return
        if(benchmark){fieldTimings.planMs=result.planMs;fieldTimings.projectMs=result.projectMs}
        flushSync(()=>commit(result.out))
      })
    }else commit()
    return ()=>{active=false;cancel?.();transfers.displayHash='';transfers.displayField=''}
  },[frame,failed])
  useLayoutEffect(()=>{
    if(!probe||field===undefined||!ready)return
    const obj=surface.current?.obj
    if(!obj||probe.geometryEpoch!==obj.id||probe.resultId!==f?.result_id){onPick?.(null);return}
    const v=probe.vertex
    const vertex=v&&{...v,field:code,value:vertexValue(obj,v.indices,v.weights)}
    if(probe.phase!==field||v&&(v.field!==code||v.value!==vertex?.value)){
      onPick?.(Object.assign([...probe] as Probe,probe,{phase:field,vertex}))
    }
  },[probe,field,code,limits,onPick,mesh,ready,f])
  const first=useRef(true)
  useLayoutEffect(()=>{
    const v=view.current,current=surface.current,obj=current?.obj
    if(!v||failed)return
    if(obj?.material.uniforms.showPorts)obj.material.uniforms.showPorts.value=showPorts
    if(ready&&obj&&limits)setScale(obj.material,map,limits)
    if(!ready){if(obj)v.render();return}
    if(!obj?.visible||!v.render()||!first.current||!f)return
    first.current=false
    const generation=f.generation,submitted_ms=performance.now()
    if(!generation||generation!==connection()||mode!==0||code!=='Ts'||current?.field!=='Ts'||error||!v.visible())return
    if(benchmark)fieldTimings.submitted=submitted_ms
    const frame=requestAnimationFrame(()=>{
      const scene=target.current?.closest<HTMLElement>('.scene')
      if(generation!==connection()||view.current!==v||surface.current!==current||current.field!=='Ts'||
        scene?.dataset.ready!=='true'||scene.dataset.mode!=='0'||scene.dataset.field!=='Ts'||
        !scene.querySelector('.scale[data-field-phase="S"]')||!v.visible())return
      const detail:FirstFrame={generation,job_id:f.job_id,result_id:f.result_id,view_epoch:v.epoch,
        field:'Ts',mode:0,submitted_ms,raf_ms:performance.now(),visible:true}
      window.dispatchEvent(new CustomEvent('tm1-first-frame',{detail}))
    })
    const cancel=()=>cancelAnimationFrame(frame)
    window.addEventListener('blur',cancel)
    document.addEventListener('visibilitychange',cancel)
    return ()=>{
      cancel()
      window.removeEventListener('blur',cancel)
      document.removeEventListener('visibilitychange',cancel)
    }
  },[grid,mode,mesh,f,field,failed,axis,distance,map,limits,showPorts,ready,code,error])
  const issueMessage=failed?'三维视口不可用，请重试':error||(hasMesh?(projectionError||(d&&!d.vertex_count?'所选相为空':'')):'')
  const reportIssue=useEffectEvent((message:string)=>props.onIssue?.(message))
  useLayoutEffect(()=>{
    if(issueMessage)reportIssue(issueMessage)
  },[issueMessage])
  const canCapture=!!props.capture&&!!f&&!!limits&&ready&&!failed&&(!hasMesh||(!!d?.vertex_count&&!error&&!projectionError))
  const captureScene=useEffectEvent(()=>{
    const v=view.current
    if(!v||!f||!limits||slider.pending.current||surface.current?.field!==code)throw Error('场图正在更新，请稍后重试。')
    const cut=clipping?' · '+'XYZ'[axis]+' = '+Number((distance*1000).toPrecision(6))+' mm':''
    return frameImage(v.capture(),f.topology+' · '+f.shape.join('×')+' · '+code+' · '+['外表面','晶格','剖切'][mode]+
      (hasMesh?' · '+labels[phase]+' 域':'')+cut,{map,independent:!!independent,quantity},limits)
  })
  useLayoutEffect(()=>{
    const {capture}=props
    if(!capture||!canCapture||!view.current||!surface.current?.obj.visible)return
    capture.current=captureScene
    return ()=>{capture.current=null}
  },[canCapture,props.capture,frame])
  function change(set:(i:number)=>void,i:number){onPick?.(null);set(i)}
  function stop(e:React.SyntheticEvent){e.stopPropagation()}
  const risk=riskText(grid,phase)
  const old=committed?.grid===grid?committed.mesh?.descriptor:undefined
  const previous=old?'上次有效画面 · '+old.phase+' 相 · '+['低','中','高'][['low','medium','high'].indexOf(old.detail)]+'档':
    committed?.f===f&&f&&committed&&!committed.hasMesh?'上次有效画面 · 外表面':''
  const status=error||projectionError||(hasMesh&&!d?'正在提取晶格…':hasMesh&&!d?.vertex_count?'此相为空，未生成网格':!ready?'正在更新读数…':'')
  return <div className="scene" data-camera={props.initial?.camera} data-triangles={d?.triangle_count} data-topology={d?.topology} data-mode={mode} data-ready={ready} data-geometry={ready?surface.current?.obj.id:undefined} data-phase={phaseCodes[phase]} data-field={code}>
    {(!f||props.study)&&<div className="scene-tools">
      <Options name="晶格相" items={labels} index={phase} select={i=>change(setPhase,i)}/>
      <Options name="精细度" items={['低','中','高']} index={detail} select={i=>change(setDetail,i)}/>
      {risk&&<small className="mesh-risk">{risk}</small>}
      <label className="mesh-auto"><input type="checkbox" checked={automatic} onChange={e=>setAutomatic(e.target.checked)}/>超限时自动降一档</label>
      <label className="port-switch"><input type="checkbox" checked={showPorts} onChange={e=>setShowPorts(e.target.checked)}/>端口标注</label>
    </div>}
    {d?.phase_plan_sha256&&!props.initial&&<details className="mesh-method" data-testid="mesh-method">
      <summary>{d.wall_rule} · {d.source_mode} · 相位方案 {d.phase_plan_sha256.slice(0,12)}{d.warnings_zh?.length?' · 有采样警告':''}</summary>
      <code>{d.phase_plan_sha256}</code>{d.warnings_zh?.map((w,i)=><div key={i}>{w}</div>)}
    </details>}
    <div className="scene-frame">
      <div className="surface" ref={target}/>
      {clipping&&<div className="clip-controls" onPointerDown={stop} onPointerUp={stop} onClick={stop} onWheel={stop}>
        <Options name="剖切方向" items={['X','Y','Z']} index={axis} select={i=>change(setAxis,i)}/>
        <input type="range" aria-label="切面位置" min="0" max="1" step="0.0001" value={fraction}
          aria-valuetext={`${(distance*1000).toFixed(3)} mm`} onChange={e=>slider.queue(e.target.valueAsNumber)} onPointerUp={slider.flush} onBlur={slider.flush} onKeyUp={slider.flush}/>
        <output>{+(distance*1000).toFixed(3)} mm</output>
      </div>}
      <div className="gizmo" role="group" aria-label="视角" onPointerDown={stop} onPointerUp={stop} onClick={stop} onWheel={stop}>
        <div className="gizmo-dial"/>
        <button data-key="i" aria-keyshortcuts="I" title="切换到等轴视图 · I" onClick={()=>view.current?.orient('iso')}>等轴</button>
        <button data-key="r" aria-keyshortcuts="R" title="复位视角和缩放 · R" onClick={()=>view.current?.orient('reset')}><RotateCcw size={13} aria-hidden/>复位</button>
      </div>
      {props.legend}
    </div>
    {failed?<div className="scene-status">当前设备无法使用 WebGL 2
      {!props.initial&&<button onClick={props.fallback??props.exit}>{props.study?'关闭晶格':f?'改用二维切片':'返回网格'}</button>}</div>:
      status?<div className="scene-status" role={error||projectionError?'alert':'status'}>
        {tooLarge(error)?error!.includes('sampling')?'晶格采样点超过上限':error!.includes('geometry')?'晶格顶点或三角形超过上限':'晶格网格超过上限':status}
        {previous&&<div>{previous}</div>}
        {lower!==undefined&&<button onClick={()=>reduce(lower)}>改用{lower?'中':'低'}档</button>}
        {error&&!props.initial&&<button onClick={retry}>重新提取</button>}
        {(error||projectionError||hasMesh&&d&&!d.vertex_count)&&props.exit&&<button onClick={props.exit}>{props.study?'关闭晶格':f?'返回外表面':'返回网格'}</button>}
      </div>:adjusted||picking?<div className="scene-note" role="status">{adjusted?'仅调整显示精细度，求解网格不变':picking}</div>:null}
  </div>
}
