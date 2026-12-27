import {CalibrationBadge} from '../CalibrationBadge'
import {applyKey} from './validation'
import {useEffect,useLayoutEffect,useRef} from 'react'
import {ArrowLeft,Check,ChevronRight,Info} from 'lucide-react'
import {fluidNames} from '../data'
import {gridWarning} from '../Plan'
import type {Controller} from './useEditor'
import {
  advanced,axes,clearDepth,destination,dimension,direction,directions,ends,eos,hasDepth,
  fillTypical,undoTypical,massSides,numeric,optional,portPrefix,regular,sides,span,switchMode,textOf,three,windowMode,
  type Group,type Side
} from './editorModel'
import './editor.css'

const titles={domain:'外域与导热',fluid:'工质与入口',ports:'端口设置',solver:'求解设置'}
const shortcuts={domain:'外域',fluid:'流体',ports:'端口',solver:'求解'}
type Props={ui:Controller}
type FieldProps=Props & {path:string;label:string;unit?:string}

function Value({ui,path,label,unit}:FieldProps){
  const {edit}=ui.trial!
  const error=edit.errors[path]??(ui.problem?.field===path?ui.problem.message:undefined)
  const reset=optional(path)
  function set(text:string){ui.change(e=>numeric(e,path,text))}
  const raw=textOf(edit,path)
  const compact=!error&&raw.length>9&&Number.isFinite(+raw)?String(+(+raw).toPrecision(6)):undefined
  return <div className="edit-field">
    <label><span>{label}</span>
      <span className="edit-number" title={compact?raw:undefined}>
        <input data-field={path} aria-label={label} inputMode="decimal" spellCheck={false} autoComplete="off"
          aria-invalid={!!error} value={raw} onChange={e=>set(e.target.value)}
          placeholder={reset?'引擎默认':path==='geometry.Lz_m'&&!three(edit.config)?'未指定':'必填'}/>
        {compact&&<span aria-hidden="true">{compact}</span>}
        {unit&&<small>{unit}</small>}
      </span>
    </label>
    {reset&&raw!==''&&<button className="default-value" data-default={path}
      onClick={()=>set('')} aria-label={label+'使用引擎默认'}>使用引擎默认</button>}
    {error&&<p className="field-error">{error}</p>}
  </div>
}
function Options({name,choices,value,onChange}:{name:string;choices:string[];value:number;onChange:(v:number)=>void}){
  return <div className="edit-choice" role="group" aria-label={name}>
    {choices.map((label,i)=><button key={label} aria-pressed={value===i} onClick={()=>{if(value!==i)onChange(i)}}>{label}</button>)}
  </div>
}
function SideTabs({ui}:Props){
  return <Options name="流体侧" choices={sides.map(s=>s+' 侧 · '+fluidNames[ui.trial!.edit.config[`fluid_${s}`].type])} value={ui.page.side==='A'?0:1}
    onChange={i=>ui.setPage({...ui.page,side:sides[i]})}/>
}
function Domain({ui}:Props){
  const {edit}=ui.trial!,c=edit.config,volume=three(c)
  return <>
    <h4>求解维度</h4>
    <Options name="求解维度" choices={['二维 2D','三维 3D']} value={+volume} onChange={i=>{
      if(!i)ui.setPrompt({kind:'down',dirs:{}})
      else if(sides.some(s=>c[`bc_${s}`].uniform_inlet_2d))ui.setPrompt({kind:'up'})
      else ui.change(e=>dimension(e,true))
    }}/>
    <h4>矩形外域</h4>
    <Value ui={ui} path="geometry.L_dom_m" label="X 长度" unit="mm"/>
    <Value ui={ui} path="geometry.H_dom_m" label="Y 高度" unit="mm"/>
    <Value ui={ui} path="geometry.Lz_m" label={volume?'Z 深度':'物理深度'} unit="mm"/>
    {!volume&&<>
      <p>物理深度仅用于换算总质量流量。</p>
      {hasDepth(c)&&<button className="edit-link" data-clear-depth onClick={()=>ui.setPrompt({kind:'depth'})}>清除深度</button>}
    </>}
    {volume&&edit.manual&&<Value ui={ui} path="solver.Nz" label="Z 网格数 Nz"/>}
    <Value ui={ui} path="geometry.delta_levelset" label="等值面偏置 δ"/>
    <p>可填正值、负值或零。几何有效范围由预检确定。</p>
    <h4>固体导热</h4>
    <Value ui={ui} path="geometry.k_s_W_mK" label="导热率" unit="W/(m·K)"/>
    <p>局部端口尺寸不随外域变化。</p>
  </>
}
function Fluid({ui}:Props){
  const {edit,revision}=ui.trial!,c=edit.config,side=ui.page.side
  const name=`fluid_${side}` as const, inlet=c[name],mass=inlet.mass_flow_kg_s!==null
  const flows=ui.current?.flows,unit=mass?'m/s':'kg/s'
  const derived=mass?flows?.[`u_${side}_mps`]:flows?.[`mass_flow_${side}_kg_s`]
  return <>
    <SideTabs ui={ui}/>
    <h4>工质{!ui.current&&!ui.problem?' · '+side+' 侧待核验':''}</h4>
    <div className="edit-choice" role="group" aria-label="工质">
      {(['air','water','sco2','co2'] as const).map(type=><button key={type} data-fluid={type} aria-pressed={inlet.type===type}
        onClick={()=>{if(type!==inlet.type)ui.change(e=>{e.config[name].type=type;if(e.undo?.side===side)delete e.undo},revision)}}>{fluidNames[type]}</button>)}
    </div>
    {inlet.type==='sco2'&&<p>入口 280–700 K，绝压 7.9–16 MPa（含端点）。沿程状态也须在物性范围内。</p>}
    {inlet.type==='co2'&&<p>支持稳定单相液体、气体及超临界状态。饱和、两相和临界点不可用。两侧将共用 CO₂ 几何模型。</p>}
    <Value ui={ui} path={name+'.P_in_Pa'} label="入口绝对压力" unit="kPa"/>
    <Value ui={ui} path={name+'.T_in_K'} label="入口温度" unit="K"/>
    {ui.repair?.side===side&&<div className="inlet-fix">
      <p>{ui.repair.changes.map(f=>f.label).join('，')}{ui.repair.changes.length===1&&
        (ui.repair.changes[0].path.endsWith('Pa')?'，温度保持不变':'，绝压保持不变')}</p>
      <button data-typical onClick={()=>ui.change(e=>fillTypical(e,ui.repair!),revision)}>填入典型值</button>
    </div>}
    {edit.undo?.side===side&&<div className="inlet-fix">已填入典型值
      <button data-undo-typical onClick={()=>ui.change(undoTypical,revision)}>撤销</button></div>}
    {!mass&&ui.initial&&ui.initial[name].type!==inlet.type&&ui.initial[name].u_mps===inlet.u_mps&&
      <p>沿用原入口速度 {inlet.u_mps} m/s，请核对是否适合新工质。</p>}
    {c.fluid_A.T_in_K===c.fluid_B.T_in_K&&<p>两侧入口同温，请核对换热方向。</p>}
    <h4>入口控制</h4>
    <div className="edit-choice" role="group" aria-label="入口控制">
      {[false,true].map((target,i)=><button key={i} data-flow={target?'mass':'velocity'} aria-pressed={mass===target}
        disabled={mass!==target&&(!flows||!hasDepth(c))}
        onClick={()=>{if(flows&&target!==mass)ui.change(e=>switchMode(e,side,target,flows,revision),revision)}}>
        {target?'总质量流量':'入口速度'}</button>)}
    </div>
    <Value ui={ui} path={name+(mass?'.mass_flow_kg_s':'.u_mps')} label={mass?'总质量流量':'入口速度'} unit={mass?'kg/s':'m/s'}/>
    {!hasDepth(c)?<button className="edit-link" onClick={()=>ui.setPage({group:'domain',side})}>请先填写物理深度<ChevronRight/></button>:
      <div className="conversion"><span>对应{mass?'入口速度':'总质量流量'}</span>
        <output data-derived={derived} title={derived===undefined?'':String(derived)+' '+unit}>
          {derived===undefined?(ui.problem?'待校验':'换算中…'):Number(derived.toPrecision(8))+' '+unit}
        </output>
      </div>}
  </>
}

function Ports({ui}:Props){
  const {edit}=ui.trial!,c=edit.config,side=ui.page.side,port=c[`bc_${side}`]
  const volume=three(c),dir=port.dir
  return <>
    <SideTabs ui={ui}/>
    <h4>流向</h4>
    <Options name="流向" choices={directions.slice(0,volume?6:4)} value={dir}
      onChange={next=>{
        if(Math.floor(dir/2)!==Math.floor(next/2))ui.setPrompt({kind:'direction',dir:next})
        else ui.change(e=>direction(e,side,next))
      }}/>
    <p>{directions[dir][1]} 轴 · {dir%2?'最大面 → 最小面':'最小面 → 最大面'}</p>
    {!volume&&<label className="check-line"><input type="checkbox" data-field={`bc_${side}.uniform_inlet_2d`}
      checked={port.uniform_inlet_2d} onChange={ev=>ui.change(e=>{e.config[`bc_${side}`].uniform_inlet_2d=ev.target.checked})}/>二维均匀入口</label>}
    {ends.map(end=><div className="port-end" key={end}>
      <h4>{end==='in'?'入口':'出口'}窗口</h4>
      {axes(dir).slice(0,volume?2:1).map((axis,i)=>{
        const prefix=portPrefix(side,end,!!i),full=edit.full[prefix]
        return <div className="port-window" key={prefix} data-port-window={prefix}>
          <div className="window-title"><span>{axis} 轴 · {Number((span(c,axis)*1000).toPrecision(7))} mm</span>
            <Options name={prefix} choices={['整面','局部']} value={full?0:1}
              onChange={v=>ui.change(e=>windowMode(e,side,end,!!i,v===0))}/>
          </div>
          {!full&&<>
            <Value ui={ui} path={prefix+'_ctr'} label={axis+' 中心'} unit="mm"/>
            <Value ui={ui} path={prefix+'_w'} label={axis+' 宽度'} unit="mm"/>
          </>}
        </div>
      })}
    </div>)}
    {ui.current?.snapshot.grid.ports.filter(p=>p.side===side).map(p=>
      <p key={p.role}>{p.role==='inlet'?'入口':'出口'}覆盖 · {Object.entries(p.discrete_coverage.axes).map(([a,v])=>a.toUpperCase()+' '+v.cell_count+' 格').join(' / ')}</p>)}
  </>
}
function Solver({ui}:Props){
  const c=ui.trial!.edit.config,s=c.solver
  const input=([key,label,unit]:readonly [string,string,string?])=>
    <Value key={key} path={'solver.'+key} ui={ui} label={label} unit={unit}/>
  return <>
    {regular.slice(0,3).map(input)}
    <h4>收敛模式</h4>
    <Options name="收敛模式" choices={['引擎默认','F2']} value={s.convergence_mode==='f2'?1:0}
      onChange={v=>ui.change(e=>{e.config.solver.convergence_mode=v?'f2':null})}/>
    <label className="check-line"><input type="checkbox" data-field="flags.variable_rho_cp" checked={c.flags.variable_rho_cp}
      onChange={ev=>ui.change(e=>{e.config.flags.variable_rho_cp=ev.target.checked})}/>变密度与比热</label>
    <details className="advanced">
      <summary>高级求解设置</summary>
      {regular.slice(3).map(input)}
      {three(c)&&<p>固体初温仅用于二维计算。</p>}
      <h4 title="焓算法固定为 temperature_sou">焓与 Model-H</h4>
      <p>Model-H 仅限空气和水，不与 EOS 混用。</p>
      {advanced.map(input)}
      <h4>EOS 能量控制</h4>
      <p>二维限真气体，三维由引擎校验。</p>
      {eos.map(input)}
      <label className="check-line"><input type="checkbox" data-field="solver.require_enthalpy_update_on_temperature"
        checked={s.require_enthalpy_update_on_temperature===true}
        onChange={ev=>ui.change(e=>{e.config.solver.require_enthalpy_update_on_temperature=ev.target.checked})}/>温度更新时要求焓同步</label>
    </details>
  </>
}

function Confirm({ui}:Props){
  const {edit,revision}=ui.trial!,c=edit.config,p=ui.prompt,side=ui.page.side,flows=ui.current?.flows
  const masses=massSides(c)
  const missing=p?.kind==='down'&&sides.some(s=>c[`bc_${s}`].dir>=4&&p.dirs[s]===undefined)
  const cannotClear=p?.kind==='depth'&&masses.length>0&&!flows
  const cancel=()=>ui.setPrompt(undefined)
  function confirm(){
    if(p?.kind==='down')ui.change(e=>dimension(e,false,p.dirs))
    else if(p?.kind==='up')ui.change(e=>dimension(e,true))
    else if(p?.kind==='direction')ui.change(e=>direction(e,side,p.dir))
    else if(p?.kind==='depth')ui.change(e=>clearDepth(e,flows,revision),revision)
    cancel()
  }
  function summary(s:Side) {
    const port=c[`bc_${s}`]
    return <div className="transition-summary" key={s}>
      <strong>流体 {s} · {directions[port.dir]}</strong>
      {ends.map(end=><p key={end}>{end==='in'?'入口':'出口'} · {axes(port.dir).slice(0,three(c)?2:1).map((a,i)=>{
        const prefix=portPrefix(s,end,!!i)
        return a+(edit.full[prefix]?' 整面':` 中心 ${textOf(edit,prefix+'_ctr')}、宽 ${textOf(edit,prefix+'_w')} mm`)
      }).join(' / ')}</p>)}
      {p?.kind==='down'&&port.dir>=4&&<label>重设流向 <select data-reset-side={s} value={p.dirs[s]??''}
        onChange={ev=>ui.setPrompt({...p,dirs:{...p.dirs,[s]:Number(ev.target.value)}})}>
        <option disabled value="">请选择</option>
        {directions.slice(0,4).map((d,i)=><option key={d} value={i}>{d}</option>)}
      </select></label>}
    </div>
  }
  if(ui.leave)return <>
    <h4>放弃未应用的更改？</h4><p>所有分组的临时修改都将丢失，已应用的算例保持不变。</p>
    <div className="edit-actions"><button data-continue className="primary" onClick={ui.stay}>继续编辑</button>
      <button data-discard onClick={()=>ui.cancel(ui.leave?.after)}>放弃更改</button></div>
  </>
  return <>
    {p?.kind==='direction'&&<>
      <h4>切换至 {directions[p.dir]} 流向？</h4>
      {summary(side)}
      <p>新窗口沿 {axes(p.dir).slice(0,three(c)?2:1).join(' / ')} 轴。整面随轴长更新，局部窗口保留原中心与宽度。越界时请调整后再应用。</p>
    </>}
    {p?.kind==='down'&&<>
      <h4>切换至二维？</h4>
      <p>保留物理深度，Nz 设为 1。请核对两端窗口，第一横轴保留局部尺寸，第二横轴设置将清除。</p>
      {sides.map(summary)}
    </>}
    {p?.kind==='up'&&<>
      <h4>切换至三维？</h4>
      <p>{sides.filter(s=>c[`bc_${s}`].uniform_inlet_2d).join('、')} 侧的均匀入口仅适用于二维，切换后将停用。第二横轴默认整面。</p>
    </>}
    {p?.kind==='depth'&&<>
      <h4>清除物理深度？</h4>
      <p>清除后不能换算总质量流量。{masses.length>0&&'将按当前深度把质量目标转回入口速度。'}</p>
      {masses.map(s=><p key={s}>{s} 侧 · {flows?flows[`u_${s}_mps`]+' m/s':'等待换算，请先核对输入'}</p>)}
    </>}
    <div className="edit-actions">
      <button data-decline onClick={cancel}>{p?.kind==='depth'?'保留深度':'取消'}</button>
      <button data-confirm className="primary" disabled={missing||cannotClear} onClick={confirm}>
        {p?.kind==='depth'?masses.length?'转回速度并清除':'确认清除':p?.kind==='up'?'停用并切换':'确认切换'}</button>
    </div>
  </>
}

export function CaseEditor({ui}:Props){
  const {group,side}=ui.page, body=useRef<HTMLDivElement>(null),snapshot=ui.current?.snapshot
  const confirm=!!(ui.leave||ui.prompt), problem=ui.problem
  const Page={domain:Domain,fluid:Fluid,ports:Ports,solver:Solver}[group]
  const warnings=snapshot?[...snapshot.report.warnings,...snapshot.grid.warnings.map(w=>({message:gridWarning(w)}))]:[]
  useLayoutEffect(()=>{
    const el=body.current!
    el.scrollTop=0
    if(confirm)el.querySelector<HTMLElement>('[data-continue],[data-decline]')?.focus()
    else if(!el.closest('aside')?.contains(document.activeElement))
      el.closest('aside')?.querySelector<HTMLElement>('[data-back]')?.focus()
  },[confirm,group,side])
  useEffect(()=>{
    function escape(ev:KeyboardEvent){
      if(ev.key!=='Escape'||ev.defaultPrevented||document.querySelector('.project .menu,dialog.rp-modal[open]'))return
      ev.preventDefault()
      ui.revoke()
      if(ui.leave)ui.stay()
      else if(ui.prompt)ui.setPrompt(undefined)
      else ui.back()
    }
    window.addEventListener('keydown',escape)
    return ()=>window.removeEventListener('keydown',escape)
  },[ui])
  function locate(){
    if(!problem?.field)return
    const page=destination(problem.field)
    ui.setPage(page)
    requestAnimationFrame(()=>{
      const el=body.current?.querySelector<HTMLElement>(`[data-field="${problem.field}"]`)
      const details=el?.closest('details')
      if(details)details.open=true
      if(el)el.focus()
      else body.current?.closest('aside')?.querySelector<HTMLElement>(`[data-group="${page.group}"]`)?.focus()
    })
  }
  return <div className="case-editor" inert={ui.saving}>
    <div className="edit-title"><button data-back disabled={confirm} onClick={()=>ui.back()}><ArrowLeft/>返回</button>
      <strong>{titles[group]}</strong>{ui.dirty&&<span>未应用</span>}</div>
    <div className="edit-tabs">
      {(Object.keys(titles) as Group[]).map(g=><button key={g} data-group={g} disabled={confirm}
        aria-pressed={g===group} onClick={()=>ui.setPage({group:g,side})}>{shortcuts[g]}</button>)}
    </div>
    <div ref={body} className="editor-body" onBlur={ui.flush} onCompositionStart={ui.revoke} onKeyDown={ev=>{
      if(!confirm&&ev.target instanceof HTMLInputElement&&applyKey(ev.nativeEvent)){
        ev.preventDefault()
        if(problem)locate()
        else if(ui.dirty)ui.enter()
      }
    }}>
      {confirm?<Confirm ui={ui}/>:<>
        <Page ui={ui}/>
        {snapshot&&<CalibrationBadge calibration_evidence={snapshot.report.calibration_evidence}/>}
        {warnings.length>0&&<details className="advanced"><summary>预检提示（{warnings.length}）</summary>
          {warnings.map((w,i)=><p key={i}>{w.message}</p>)}</details>}
      </>}
    </div>
    {!confirm&&<div className="edit-bottom">
      {problem?<button className="edit-error" data-locate onClick={locate} title={problem.message}><Info/><span>{problem.message}</span><ChevronRight/></button>:
        <div className="edit-status" role="status">{snapshot?'网格 · '+snapshot.grid.actual_shape?.join(' × '):'正在校验与预览…'}</div>}
      {ui.dirty&&<div className="edit-status">{ui.waiting?'核验通过后应用':'请先应用更改再计算'}
        <button className="edit-link" onClick={ui.restore}>恢复本次打开值</button></div>}
      <div className="edit-actions"><button data-cancel onClick={()=>ui.cancel()}>取消</button>
        <button data-apply className={ui.dirty?'primary':undefined} disabled={!ui.dirty||!snapshot?.grid.axes||!!problem||ui.saving} onClick={()=>void ui.apply()}><Check/>应用</button></div>
    </div>}
  </div>
}
