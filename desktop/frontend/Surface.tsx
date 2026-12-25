import {useLayoutEffect,useRef,useState,type ReactNode} from 'react'
import * as T from 'three'
import type {Probe} from './data'
import {gridMaterial,lattice,pick,planes,setClip,setScale,updateGridScalars,updateLatticeScalars,vertexValue} from './geometry'
import {defaultMap,type ColorMap} from './colormaps'
import {digest,phaseCodes,testing,transfers,useMesh,type Source} from './mesh'
import {codes,type Quantity,type Scalars} from './scalars'
import {RotateCcw} from 'lucide-react'
import {frameImage,type Capture} from './capture'
import {viewport} from './viewport'
import {benchmark,fieldTimings} from './bridge'
import './surface.css'

const labels=['流体 A','流体 B','固体 S']
function Options({items,index,select,name}:{items:string[];index:number;select:(i:number)=>void;name:string}){
  return <div role="group" aria-label={name} className="seg">{items.map((item,i)=><button key={item} aria-pressed={index===i} onClick={()=>select(i)}>{item}</button>)}</div>
}

type Props=Source & {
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
  const [ports,setShowPorts]=useState(true)
  const target=useRef<HTMLDivElement>(null),view=useRef<ReturnType<typeof viewport>>(undefined)
  const [failed,setFailed]=useState(false),mode=props.mode??1
  const [setupPhase,setPhase]=useState(2),[setupDetail,setDetail]=useState(0)
  const {phase,detail,ports:showPorts}=props.display??{phase:setupPhase,detail:setupDetail,ports}
  const [axis,setAxis]=useState(props.remember?.axis??props.initial?.axis??1),[fraction,setFraction]=useState(props.remember?.fraction??props.initial?.fraction??.5)
  useLayoutEffect(()=>{if(props.remember)Object.assign(props.remember,{axis,fraction})},[props.remember,axis,fraction])
  const distance=grid.domain_m[axis]*fraction,clipping=mode===2,hasMesh=mode!==0
  const {mesh,error}=useMesh(props,phase,detail,hasMesh&&!failed)
  const d=mesh?.descriptor
  const [ready,setReady]=useState(false)
  const hit=useRef<(h?:T.Intersection)=>void>(()=>{})
  useLayoutEffect(()=>{
    hit.current=h=>{
      const p=h&&f?pick(h,f,code):null
      if(p)p.phase=field
      onPick?.(p)
    }
  },[f,field,code,onPick])
  useLayoutEffect(()=>{
    const v=viewport(target.current!,grid,h=>hit.current(h),()=>setFailed(true),f,props.input,props.initial?.camera,props.remember)
    if(!v){setFailed(true);return}
    view.current=v
    return ()=>{v.dispose();view.current=undefined}
  },[grid,f,props.input])
  useLayoutEffect(()=>{
    view.current?.measure();view.current?.mark(probe?.world)
  },[probe,grid,clipping,props.settingsOpen,quantity,phase,field])
  const surface=useRef<{obj:T.Mesh<T.BufferGeometry,T.ShaderMaterial>;field?:string;origin?:number}>(undefined)
  useLayoutEffect(()=>{
    const v=view.current
    if(!v||failed)return
    const obj=hasMesh?(mesh?.indices.length?lattice(mesh,v.clip,f??grid):null):
      f?new T.Mesh(planes(f),gridMaterial(f)):null
    setReady(!!obj)
    if(obj){
      v.data.add(obj)
      if(hasMesh)transfers.geometryRebuilds++;else transfers.shellBuilds++
      surface.current={obj}
    }
    return ()=>{
      if(!obj)return
      surface.current=undefined;v.data.remove(obj);obj.geometry.dispose()
      obj.material.dispose()
    }
  },[grid,hasMesh,mesh,f,failed])
  useLayoutEffect(()=>{view.current?.guides(showPorts,quantity==='temperature')},[grid,showPorts,quantity])
  useLayoutEffect(()=>{
    if(view.current)setClip(view.current.clip,clipping?axis:-1,distance)
  },[grid,clipping,axis,distance])
  useLayoutEffect(()=>{
    const current=surface.current
    if(!current||!f||!scalar||!limits||failed)return
    const origin=limits[0],values=scalar.values[field],obj=current.obj
    const out=mesh?updateLatticeScalars(obj,mesh,f,values,origin):updateGridScalars(obj.material,values,origin)
    if(current.field&&current.field!==code)transfers.recolorCount++
    current.field=code;current.origin=origin
    transfers.displayField=code;transfers.displayOrigin=origin
    let active=true
    if(testing)void digest(new Uint8Array(out.buffer as ArrayBuffer,out.byteOffset,out.byteLength)).then(hash=>{if(active)transfers.displayHash=hash})
    return ()=>{active=false;transfers.displayHash='';transfers.displayField=''}
  },[grid,mesh,hasMesh,f,scalar,field,code,limits?.[0],failed])
  useLayoutEffect(()=>{
    if(!probe||field===undefined)return
    // A triangle pick belongs to one geometry, including when the next phase is cached.
    if(probe.vertex&&!surface.current){onPick?.(null);return}
    if(!surface.current)return
    const v=probe.vertex
    const value=v?vertexValue(surface.current.obj,v.indices,v.weights):undefined
    if(probe.phase!==field||v&&(v.field!==code||v.value!==value)){
      onPick?.(Object.assign([...probe] as Probe,probe,{phase:field,vertex:v&&{...v,field:code,value}}))
    }
  },[probe,field,code,limits,onPick,mesh])
  useLayoutEffect(()=>{
    const v=view.current,obj=surface.current?.obj
    if(!v||failed)return
    if(obj&&!f)obj.material.uniforms.showPorts.value=showPorts
    if(obj&&limits)setScale(obj.material,map,limits)
    v.render()
    if(benchmark&&obj&&f&&mode===0&&fieldTimings.unpacked&&!fieldTimings.submitted)fieldTimings.submitted=performance.now()
  },[grid,mode,mesh,f,field,failed,axis,distance,map,limits,showPorts])
  useLayoutEffect(()=>{
    const {capture}=props,v=view.current
    if(failed||error||hasMesh&&d&&!d.vertex_count)props.onIssue?.(error||(failed?'三维视口不可用，请重试':'所选相为空'))
    if(!capture||!v||!f||!limits||!ready||failed||!surface.current||hasMesh&&(!d?.vertex_count||error))return
    capture.current=()=>{
      const cut=clipping?' · '+'XYZ'[axis]+' = '+Number((distance*1000).toPrecision(6))+' mm':''
      return frameImage(v.capture(),f.topology+' · '+f.shape.join('×')+' · '+code+' · '+['外表面','晶格','剖切'][mode]+
        (hasMesh?' · '+labels[phase]+' 域':'')+cut,{map,independent:!!independent,quantity},limits)
    }
    return ()=>{capture.current=null}
  })
  function change(set:(i:number)=>void,i:number){onPick?.(null);set(i)}
  function stop(e:React.SyntheticEvent){e.stopPropagation()}
  const status=error||(!d?'正在提取晶格…':!d.vertex_count?'此相为空，未生成网格':'')
  return <div className="scene" data-camera={props.initial?.camera} data-triangles={d?.triangle_count} data-topology={d?.topology} data-mode={mode} data-ready={ready&&!failed} data-phase={phaseCodes[phase]} data-field={code}>
    {!f&&<div className="scene-tools">
      <Options name="晶格相" items={labels} index={phase} select={i=>change(setPhase,i)}/>
      <Options name="精细度" items={['低','中','高']} index={detail} select={i=>change(setDetail,i)}/>
      <label className="port-switch"><input type="checkbox" checked={showPorts} onChange={e=>setShowPorts(e.target.checked)}/>端口标注</label>
    </div>}
    <div className="scene-frame">
      <div className="surface" ref={target}/>
      {clipping&&<div className="clip-controls" onPointerDown={stop} onPointerUp={stop} onClick={stop} onWheel={stop}>
        <Options name="剖切方向" items={['X','Y','Z']} index={axis} select={i=>change(setAxis,i)}/>
        <input type="range" aria-label="切面位置" min="0" max="1" step="0.0001" value={fraction}
          aria-valuetext={`${(distance*1000).toFixed(3)} mm`} onChange={e=>change(setFraction,e.target.valueAsNumber)}/>
        <output>{+(distance*1000).toFixed(3)} mm</output>
      </div>}
      <div className="gizmo" role="group" aria-label="视角" onPointerDown={stop} onPointerUp={stop} onClick={stop} onWheel={stop}>
        <div className="gizmo-dial"/>
        <button data-key="i" aria-keyshortcuts="I" title="切换到等轴视图 · I" onClick={()=>view.current?.orient('iso')}>等轴</button>
        <button data-key="r" aria-keyshortcuts="R" title="复位视角和缩放 · R" onClick={()=>view.current?.orient('reset')}><RotateCcw size={13} aria-hidden/>复位</button>
      </div>
      {props.legend}
    </div>
    {failed?<div className="scene-status">当前设备无法使用 WebGL 2，{f?'请切换到二维切片。':'请使用端口布局或求解网格。'}</div>:
      hasMesh&&status&&<div className="scene-status" role={error?'alert':'status'}>{status}</div>}
  </div>
}
