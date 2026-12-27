import {lazy,Suspense,useMemo,useState} from 'react'
import type {SurfaceGrid} from '../Plan'
import type {Locked} from '../mesh'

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
export function StudyLattice({load,generation,reload}:{load:Locked;generation:number;reload:()=>void}){
  const grid=useMemo(()=>studyGrid(load),[load])
  const [open,set]=useState(false),[clip,cut]=useState(false)
  const [stale,expire]=useState(false)
  if(load.shape[2]<=1)return null
  return <section aria-label="研究构型晶格" data-testid="study-lattice">
    <button aria-expanded={open} onClick={()=>set(!open)}>{open?'关闭三维晶格':'查看三维晶格'}</button>
    <span> 仅几何预览（无热场） </span>
    {open&&<button aria-pressed={clip} onClick={()=>cut(!clip)}>剖切</button>}
    {stale&&<button onClick={reload}>返回研究重新载入候选</button>}
    {open&&<div style={{position:'relative',height:'min(540px,65vh)'}}>
      <Suspense fallback={<p>正在准备晶格…</p>}>
        <Surface study={load} grid={grid} generation={generation} mode={clip?2:1} exit={()=>set(false)}
          onIssue={message=>{if(/study\.stale_source|研究构型已失效/.test(message))expire(true)}}/>
      </Suspense>
    </div>}
  </section>
}
