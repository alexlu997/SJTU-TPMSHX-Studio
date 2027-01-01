import {CalibrationBadge} from '../CalibrationBadge'
import {useState} from 'react'
import {Pencil,X} from 'lucide-react'
import {fluidNames,pressure} from '../data'
import {ComputeLimit} from './Settings'
import {Approval} from './Approval'
import type {Flow} from './useReport'
import {type Adjustment,type ProposalData,type Edit,changed,editsToChanges,initialValue,unitsFor} from './protocol'

type Props={data:ProposalData;flow:Flow;active:boolean;locked:boolean;last:boolean}
export function Proposal({data,flow,active,locked,last}:Props){
  const [edits,set]=useState<Record<string,Edit>>({})
  const [error,fail]=useState('')
  const {snapshot:{config:c,grid,parent,report},sources}=data
  const resume=data.preset==='resume'
  const offered=flow.card?.proposal.snapshot.parent
  const validParent=resume?!!parent&&Number.isSafeInteger(parent.number)&&parent.number>0&&
    Number.isSafeInteger(parent.row_version)&&parent.row_version>0&&
    /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(parent.job_id)&&
    offered?.job_id===parent.job_id&&offered.number===parent.number&&offered.row_version===parent.row_version:!parent
  const g=c.geometry,{Nx,Ny,Nz}=c.solver
  const shape=grid?.actual_shape??(Nz>1?[Nx,Ny,Nz]:[Nx,Ny])
  const title=(parent?'续算 #'+parent.number:({ 'shanghai-2d':'上海 2D','shanghai-3d':'上海 3D','air-2d':'空气 2D','air-3d':'空气 3D'}[data.preset]??'算例'))+' · '+g.tpms
  const editing=Object.keys(edits).length>0
  const pending=Object.values(edits).filter(changed).length
  function change(field:string,next?:Adjustment){
    const values={...edits}
    if(next)values[field]={original:values[field]?.original??next,value:next}
    else delete values[field]
    set(values)
    fail('')
  }
  async function apply(){
    if(!active||flow.busy)return
    if(!pending){set({});fail('');return}
    try{
      const changes=editsToChanges(edits)
      const message=await flow.edit(changes)
      if(message)fail(message)
    }catch(e){fail((e as Error).message)}
  }
  function row(field:string,name:string,value:number,unit:string,path:string){
    const source=sources[path],entry=active&&edits[field]?.value,units=unitsFor(unit)
    const origin=parent?'原参数':source?.quote?(source.origin==='你说的'?'你说 ':'你改的 · ')+source.quote:source?.origin
    const original=edits[field]?.original
    const label=(field.startsWith('a_')?'A 侧':field.startsWith('b_')?'B 侧':'')+name
    return <div data-field={field} data-origin={source?.origin} data-editing={!!entry}>
      <span>{name}</span>
      {entry?<><div className="rp-adjust">
        <input autoFocus aria-label={label} value={entry.raw} disabled={flow.busy}
          onChange={e=>{
            const raw=e.target.value
            const pasted=/^([+-]?[\d.]+)\s*(℃|°C|K|MPa|kPa|Pa|mm|m\/s|kg\/s)$/.exec(raw.trim())
            const suffix=pasted?.[2]==='°C'?'℃':pasted?.[2]
            change(field,pasted&&suffix&&units.includes(suffix)?{raw:pasted[1],unit:suffix}:{...entry,raw})
          }}
          onKeyDown={e=>{
            if(e.key==='Escape')change(field)
            if(e.key==='Enter'&&!e.nativeEvent.isComposing)void apply()
          }}/>
        {units.length===1?unit:<select value={entry.unit} aria-label={label+'单位'} disabled={flow.busy}
          onChange={e=>change(field,{raw:entry.raw.replace(/\s*(℃|°C|K|kPa|MPa|Pa)\s*$/,''),unit:e.target.value})}>
          {units.map(u=><option key={u}>{u}</option>)}
        </select>}
        <button aria-label={'撤销'+label} disabled={flow.busy} onClick={()=>change(field)}><X/></button>
      </div>
        <small className="rp-original" title={value+' '+unit}>原值 {original.raw} {original.unit} · {origin}</small>
      </>:<>
        <strong title={value+' '+unit}>{unit==='Pa'?pressure(value):Number(value.toPrecision(7))+' '+unit}</strong>
        <small>{origin}</small>
        {active&&!parent&&<button data-adjust={field} aria-label={'修改'+label} disabled={flow.busy}
          onClick={()=>change(field,initialValue(value,unit,source?.quote))}><Pencil/></button>}
      </>}
    </div>
  }
  const body=<>
    <div className="rp-diff">
      {(['A','B'] as const).map(side=>{
        const group=side==='A'?'fluid_A':'fluid_B',f=c[group],prefix=side.toLowerCase()+'_'
        return <div key={side} data-group={side}>
          <h4>流体 {side} · {fluidNames[f.type]}</h4>
          {row(prefix+'temperature','入口温度',f.T_in_K,'K',group+'.T_in_K')}
          {f.mass_flow_kg_s===null?row(prefix+'velocity','入口速度',f.u_mps,'m/s',group+'.u_mps'):
            row(prefix+'mass','质量流量',f.mass_flow_kg_s,'kg/s',group+'.mass_flow_kg_s')}
          {row(prefix+'pressure','绝对压力',f.P_in_Pa,'Pa',group+'.P_in_Pa')}
        </div>
      })}
      <div data-group="geometry">
        <h4>几何结构 · {g.tpms} 拓扑</h4>
        {row('cell','胞元尺寸',g.L_cell_mm,'mm','geometry.L_cell_mm')}
        {row('wall','壁厚',g.t_wall_mm,'mm','geometry.t_wall_mm')}
      </div>
    </div>
    <div className="rp-grid-summary">{parent?'原网格':'自动推荐网格'}　<strong>{shape.join(' × ')}</strong>
      <span>外域　{[g.L_dom_m,g.H_dom_m,...(Nz>1?[g.Lz_m!]:[])].map(n=>Number((1000*n).toFixed(5))).join(' × ')} mm</span>
    </div>
    {pending>0?<p>修改后请更新并核验，原预检证据已失效。</p>:!resume&&<CalibrationBadge calibration_evidence={report?.calibration_evidence}/>}
    {report?.warnings?.length?<details><summary>预检提示（{report.warnings.length}）</summary>{report.warnings.map((w,i)=><p key={i}>{w.message}</p>)}</details>:null}
  </>
  if(!last)return <details className="rp-old"><summary>{title} · 查看参数</summary>{body}</details>
  return <section data-proposal={data.proposal_hash}>
    <div className="rp-heading"><h3>{title}</h3>
      {active&&!parent&&<ComputeLimit shape={shape}/>}
      {active&&(editing?<>{pending>0&&<span className="rp-pending">{pending} 项待核验</span>}
        <button className={pending?'primary':undefined} data-apply onClick={apply} disabled={flow.busy}>{pending?'更新并核验':'结束编辑'}</button></>:
        <Approval evidence={report?.calibration_evidence} locked={locked||flow.busy||!flow.card?.token||!validParent} approve={flow.approve} resume={resume}/>)}
    </div>
    {error&&<p role="alert">{error}</p>}
    {body}
    {active&&(!flow.card?.token||!validParent)&&!pending&&!flow.busy&&<p>{resume?'请核对运行历史，确认暂停记录仍可续算后重新选择。':'请重新编辑参数并核验后再开始计算。'}</p>}
    {!active&&!flow.busy&&<p>此提案已失效，请重新发送计算条件。</p>}
  </section>
}
