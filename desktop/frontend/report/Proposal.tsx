import {useState} from 'react'
import {Pencil} from 'lucide-react'
import {fluidNames} from '../data'
import {Approval} from './Approval'
import type {Flow} from './useReport'
import type {ProposalData} from './protocol'

type Props={data:ProposalData;flow:Flow;active:boolean;locked:boolean;last:boolean}
export function Proposal({data,flow,active,locked,last}:Props){
  const [form,change]=useState<{field:string;raw:string}>()
  const {snapshot:{config:c,grid,parent,report},sources}=data
  const rows:{field:string;name:string;unit:string;value:number;source:ProposalData['sources'][string]}[]=(['A','B'] as const).flatMap(side=>{
    const path=('fluid_'+side) as 'fluid_A'|'fluid_B',f=c[path]
    const label=side+' · '+fluidNames[f.type]
    return ([
      ['temperature','入口温度','T_in_K','K'],
      f.mass_flow_kg_s===null?['velocity','入口速度','u_mps','m/s'] as const:['mass','质量流量','mass_flow_kg_s','kg/s'] as const,
      ['pressure','绝对压力','P_in_Pa','Pa']
    ] as const).map(([suffix,name,key,unit])=>({
      field:side.toLowerCase()+'_'+suffix,name:label+name,unit,value:f[key]!,source:sources[path+'.'+key]
    }))
  })
  const g=c.geometry,{Nx,Ny,Nz}=c.solver
  rows.push({field:'cell',name:'胞元尺寸',unit:'mm',value:g.L_cell_mm,source:sources['geometry.L_cell_mm']},
    {field:'wall',name:'壁厚',unit:'mm',value:g.t_wall_mm,source:sources['geometry.t_wall_mm']})
  const shape=grid?.actual_shape??(Nz>1?[Nx,Ny,Nz]:[Nx,Ny])
  const title=(parent?'续算 #'+parent.number:({ 'shanghai-2d':'上海 2D','shanghai-3d':'上海 3D','air-2d':'空气 2D','air-3d':'空气 3D'}[data.preset]??'算例'))+' · '+g.tpms
  const body=<>
    <div className="rp-diff">
      {rows.sort((a,b)=>Number(!!b.source?.quote)-Number(!!a.source?.quote)).map(({field,source,name,unit,value})=>
        <div key={field} data-field={field} data-origin={source?.origin}>
          <span>{name}</span>
          {form?.field===field?<form onSubmit={e=>{e.preventDefault();flow.edit([{field,quote:form.raw.trim()+' '+unit}]);change(undefined)}}>
            <input autoFocus aria-label={name} value={form.raw} onChange={e=>change({field,raw:e.target.value})} onKeyDown={e=>{if(e.key==='Escape')change(undefined)}}/>{unit}
            <button type="submit" data-apply disabled={!form.raw.trim()}>应用</button><button type="button" onClick={()=>change(undefined)}>取消</button>
          </form>:<>
            <strong title={String(value)}>{Number(value.toPrecision(7))} {unit}</strong>
            <small>{parent?'原参数':source?.quote?(source.origin==='你说的'?'你说 ':'你改的 · ')+source.quote:source?.origin}</small>
            {active&&!parent&&<button data-adjust={field} aria-label={'修改'+name} disabled={flow.busy||!!form} onClick={()=>change({field,raw:String(value)})}><Pencil/></button>}
          </>}
        </div>)}
    </div>
    <div className="rp-grid-summary">{parent?'原网格':'自动推荐网格'}　<strong>{shape.join(' × ')}</strong>
      <span>外域　{[g.L_dom_m,g.H_dom_m,...(Nz>1?[g.Lz_m!]:[])].map(n=>Number((1000*n).toFixed(5))).join(' × ')} mm</span>
    </div>
    {report?.warnings?.length?<details><summary>预检提示（{report.warnings.length}）</summary>{report.warnings.map((w,i)=><p key={i}>{w.message}</p>)}</details>:null}
  </>
  if(!last)return <details className="rp-old"><summary>{title} · 查看参数</summary>{body}</details>
  return <section data-proposal={data.proposal_hash}>
    <div className="rp-heading"><h3>{title}</h3>{active&&<Approval locked={locked||flow.busy||!!form||!flow.card?.token} approve={flow.approve} resume={!!parent}/>}</div>
    {body}
    {!active&&!flow.busy&&<p>此提案已失效，请重新发送计算条件。</p>}
  </section>
}
