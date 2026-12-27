import type {Case} from '../data'
import type {Flows} from '../bridge'

export const sides=['A','B'] as const, ends=['in','out'] as const
export type Side=typeof sides[number]
export type End=typeof ends[number]
export type Axis='X'|'Y'|'Z'
export type Group='domain'|'fluid'|'ports'|'solver'
export type Page={group:Group;side:Side}
export type Problem={field:string;message:string}
export type Edit={
  config:Case
  raw:Record<string,string>
  errors:Record<string,string>
  full:Record<string,boolean>
  manual:boolean
  undo?:{side:Side;fields:InletChange[]}
}
export const directions=['+X','−X','+Y','−Y','+Z','−Z']
export const hasDepth=(c:Case)=>c.geometry.Lz_m!==null&&c.geometry.Lz_m>0
export const three=(c:Case)=>c.solver.Nz>1
export function axes(dir:number):[Axis,Axis] {
  return [dir<2?'Y':'X',dir<4?'Z':'Y']
}
export function span(c:Case,axis:Axis){
  return axis==='X'?c.geometry.L_dom_m:axis==='Y'?c.geometry.H_dom_m:c.geometry.Lz_m??0
}
export function portPrefix(side:Side,end:End,second:boolean) {
  return `bc_${side}.${end}${second?'_z':''}`
}
export function gridKey(c:Case){
  const g=c.geometry
  const co2=c.fluid_A.type==='co2'||c.fluid_B.type==='co2'
  return JSON.stringify([co2,three(c),g.L_dom_m,g.H_dom_m,three(c)?g.Lz_m:null,g.tpms,g.delta_levelset,c.zones,g.L_cell_mm,g.t_wall_mm,g.k_s_W_mK])
}

export function startEdit(config:Case,manual:boolean):Edit {
  const full:Edit['full']={}
  for(const side of sides) {
    const port=config[`bc_${side}`]
    for(const end of ends) for(const second of [false,true]) {
      const axis=axes(port.dir)[+second], length=span(config,axis)
      const key=end+(second?'_z':'')
      const w=port[key+'_w'],ctr=port[key+'_ctr']
      full[portPrefix(side,end,second)]=w===null || Number(w)<=0 || w===length&&ctr===length/2
    }
  }
  return {config:structuredClone(config),raw:{},errors:{},manual,full}
}

// Shallow-copy mutable editor sections instead of deep-cloning untouched trees on every keystroke.
export function cloneEdit(e:Edit):Edit {
  const c=e.config
  return {
    ...e,
    config:{
      ...c,
      geometry:{...c.geometry},
      fluid_A:{...c.fluid_A},
      fluid_B:{...c.fluid_B},
      bc_A:{...c.bc_A},
      bc_B:{...c.bc_B},
      solver:{...c.solver},
      flags:{...c.flags},
      extrap:{...c.extrap},
    },
    raw:{...e.raw},
    errors:{...e.errors},
    full:{...e.full},
    ...(e.undo?{undo:{side:e.undo.side,fields:e.undo.fields.slice()}}:{}),
  }
}
function forget(e:Edit,field:string){
  delete e.raw[field]
  delete e.errors[field]
}
function writeWindow(e:Edit,side:Side,end:End,second:boolean,center:number|null,width:number|null) {
  const port=e.config[`bc_${side}`], key=end+(second?'_z':'')
  port[key+'_ctr']=center
  port[key+'_w']=width
  const prefix=portPrefix(side,end,second)
  forget(e,prefix+'_ctr')
  forget(e,prefix+'_w')
}

// Keep local coordinates fixed. A full end opposite a local one needs an explicit span.
function fitFull(e:Edit,side:Side,changed?:Axis) {
  const port=e.config[`bc_${side}`], [first,second]=axes(port.dir)
  const both=ends.every(end=>e.full[portPrefix(side,end,false)])
  for (const end of ends) {
    if ((!changed||first===changed)&&e.full[portPrefix(side,end,false)]) {
      const n=span(e.config,first)
      if (!both||Number(port[end+'_w'])>0) writeWindow(e,side,end,false,n/2,n)
    }
    if ((!changed||second===changed)&&e.full[portPrefix(side,end,true)]&&port[end+'_z_w']!==null) {
      const n=span(e.config,second)
      writeWindow(e,side,end,true,n/2,n)
    }
  }
}
export function windowMode(e:Edit,side:Side,end:End,second:boolean,full:boolean) {
  const port=e.config[`bc_${side}`], prefix=portPrefix(side,end,second)
  if(e.full[prefix]===full)return
  const n=span(e.config,axes(port.dir)[+second])
  e.full[prefix]=full
  if(full) {
    if(second)writeWindow(e,side,end,true,null,null)
    else if(ends.every(k=>e.full[portPrefix(side,k,false)]))
      for(const k of ends)writeWindow(e,side,k,false,0,0)
  } else writeWindow(e,side,end,second,n/2,n/2)
  fitFull(e,side)
}
export function direction(e:Edit,side:Side,dir:number) {
  if (!Number.isInteger(dir)||dir<0||dir>(three(e.config)?5:3)) throw Error('流向与维度不符')
  const port=e.config[`bc_${side}`], old=axes(port.dir)
  port.dir=dir
  if (axes(dir).some((a,i)=>a!==old[i])) fitFull(e,side)
}

export function dimension(e:Edit,to3D:boolean,replacements:Partial<Record<Side,number>>={}) {
  if (three(e.config)===to3D)return
  if(!to3D) for(const side of sides) {
    if(e.config[`bc_${side}`].dir>=4&&![0,1,2,3].includes(replacements[side]??-1)) throw Error(`请重设 ${side} 侧流向`)
  }
  e.config.solver.Nz=to3D?2:1
  forget(e,'solver.Nz')
  if(to3D&&e.manual) numeric(e,'solver.Nz','')
  for(const side of sides){
    const port=e.config[`bc_${side}`]
    port.uniform_inlet_2d=false
    for(const end of ends){
      e.full[portPrefix(side,end,true)]=true
      writeWindow(e,side,end,true,null,null)
    }
    if(!to3D&&port.dir>=4) direction(e,side,replacements[side]!)
  }
}

export const massSides=(c:Case)=>sides.filter(s=>c[`fluid_${s}`].mass_flow_kg_s!==null)
export function switchMode(e:Edit,side:Side,mass:boolean,flows:Flows,revision:number) {
  const inlet=e.config[`fluid_${side}`]
  if (mass===(inlet.mass_flow_kg_s!==null))return
  if (!hasDepth(e.config)||flows.revision!==revision)throw Error('入口换算已失效')
  const value=mass?flows[`mass_flow_${side}_kg_s`]:flows[`u_${side}_mps`]
  if(value===undefined||!Number.isFinite(value)||value<=0)throw Error('流量换算无效')
  if(mass)inlet.mass_flow_kg_s=value
  else {inlet.u_mps=value;inlet.mass_flow_kg_s=null}
  forget(e,`fluid_${side}.u_mps`)
  forget(e,`fluid_${side}.mass_flow_kg_s`)
}
export function clearDepth(e:Edit,flows:Flows|undefined,revision:number) {
  if(three(e.config)) throw Error('三维算例需要正深度')
  for (const side of massSides(e.config)){
    if(!flows)throw Error('请在原深度下解析入口速度')
    switchMode(e,side,false,flows,revision)
  }
  e.config.geometry.Lz_m=null
  forget(e,'geometry.Lz_m')
}

export const regular=[
  ['max_iter_simple','SIMPLE 最大迭代数'],['max_outer_ltne','LTNE 最大外迭代数'],
  ['outer_tol_K','外迭代温差容差','K'],['mom_tol','动量容差'],
  ['mass_local_tol','局部质量容差'],['mass_global_tol','全局质量容差'],
  ['simple_velocity_relaxation','速度松弛因子'],['T_s_init_K','固体初始温度','K']
] as const
export const advanced=[
  ['enthalpy_temperature_tol_K','焓温度容差','K'],['model_h_max_iterations','Model-H 最大迭代数'],
  ['model_h_temperature_tol_K','Model-H 温度容差','K'],['model_h_q_relative_tol','Model-H 换热量相对容差']
] as const
export const eos=[
  ['ltne_enthalpy_outer','焓外迭代数'],['ltne_enthalpy_nsweep','焓扫掠次数'],
  ['ltne_enthalpy_omega','焓松弛因子'],['ltne_enthalpy_tol','焓迭代容差'],
  ['ltne_enthalpy_coupled_energy_tol','耦合能量容差'],['ltne_enthalpy_equation_energy_tol','方程能量容差']
] as const
const minimum:Record<string,number>={Nz:2,max_iter_simple:1,max_outer_ltne:2,model_h_max_iterations:1,
  ltne_enthalpy_outer:1,ltne_enthalpy_nsweep:0}
const dimensions:Record<string,Axis>={L_dom_m:'X',H_dom_m:'Y',Lz_m:'Z'}
function data(c:Case,field:string) {
  const [object,key]=field.split('.')
  return {record:c[object as keyof Case] as Record<string,unknown>,key}
}
export function textOf(e:Edit,field:string) {
  if(field in e.raw)return e.raw[field]
  const {record,key}=data(e.config,field), n=record[key]
  if(n==null)return ''
  return String(key==='P_in_Pa'?Number(n)/1000:key in dimensions||field.startsWith('bc_')?Number(n)*1000:n)
}
export function optional(field:string) {
  return field.startsWith('solver.')&&!['solver.Nz','solver.enthalpy_temperature_tol_K'].includes(field)
}
export function numeric(e:Edit,field:string,raw:string) {
  const {record,key}=data(e.config,field)
  if(e.undo?.fields.some(f=>f.path===field))delete e.undo
  e.raw[field]=raw
  const s=raw.trim()
  delete e.errors[field]
  if(!s&&optional(field)){record[key]=null;return}
  if(!s&&key==='Lz_m'&&record[key]===null&&!three(e.config))return
  if(!s&&key==='Lz_m'&&!three(e.config)){e.errors[field]='请使用「清除深度」确认移除';return}
  const n=Number(s), min=minimum[key]
  if(key==='delta_levelset'){
    if(!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(s)||!Number.isFinite(n))
      e.errors[field]='请输入有限的等值面偏置'
    else record[key]=n
    return
  }
  if(!/^[+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(s)||!Number.isFinite(n)) {
    e.errors[field]='请输入完整的有限数值'
  } else if(/^\+?\d+$/.test(s)&&!Number.isSafeInteger(n)) e.errors[field]='整数超出安全范围'
  else if(min!==undefined&&(!Number.isSafeInteger(n)||n<min))e.errors[field]=`请输入至少为 ${min} 的整数`
  else if(min===undefined&&n<=0)e.errors[field]='数值须大于 0'
  else if((key.endsWith('relaxation')||key.endsWith('omega'))&&n>1)e.errors[field]='松弛因子不能超过 1'
  if(e.errors[field])return
  const si=key==='P_in_Pa'?n*1000:key in dimensions||field.startsWith('bc_')?n/1000:n
  if(!Number.isFinite(si)||si===0&&min!==0){e.errors[field]='数值超出范围';return}
  record[key]=si
  if(key in dimensions) for(const side of sides)fitFull(e,side,dimensions[key])
}
export function firstProblem(e:Edit):Problem|undefined {
  const field=Object.keys(e.errors)[0]
  if(field)return {field,message:e.errors[field]}
  const c=e.config
  if(three(c)&&!hasDepth(c))return {field:'geometry.Lz_m',message:'三维算例需要正深度'}
  for(const side of sides){
    const port=c[`bc_${side}`]
    for(const end of ends)for(const second of [false,true]){
      if(second&&!three(c))continue
      const prefix=portPrefix(side,end,second)
      if(e.full[prefix])continue
      const key=end+(second?'_z':''), width=Number(port[key+'_w']), center=Number(port[key+'_ctr'])
      const axis=axes(port.dir)[+second], n=span(c,axis)
      if(width<=0||center-width/2< -1e-12||center+width/2>n+1e-12)
        return {field:prefix+(width<=0||width>n?'_w':'_ctr'),message:`${side} 侧${end==='in'?'入口':'出口'}超出 ${axis} 轴（0–${n*1000} mm）`}
    }
  }
}
export function destination(field:string):Page {
  const group=field.startsWith('fluid_')?'fluid':field.startsWith('bc_')?'ports':field.startsWith('solver.')&&field!=='solver.Nz'?'solver':'domain'
  return {group,side:/_B\b/.test(field)?'B':'A'}
}
export function mergeCounts(c:Case,from:Case):Case {
  const {Nx,Ny,Nz}=from.solver
  return {...c,solver:{...c.solver,Nx,Ny,Nz}}
}

type InletChange={path:string;value:number;raw?:string;error?:string}
export type Repair={side:Side;changes:{path:string;value:number;label:string}[]}
export function typical(edit:Edit,initial:Case,field:string,template:Case,second?:string):Repair|undefined{
  const match=/^fluid_([AB])\.(P_in_Pa|T_in_K|TP)$/.exec(field)
  if(!match)return
  const side=match[1] as Side,name=`fluid_${side}` as const,inlet=edit.config[name]
  if(inlet.type===initial[name].type)return
  const {P_in_Pa,T_in_K}=inlet.type==='sco2'?{P_in_Pa:10e6,T_in_K:360}:
    inlet.type==='co2'?{P_in_Pa:side==='A'?8e6:5e6,T_in_K:side==='A'?350:320}:
    inlet.type==='water'?template.fluid_B:template.fluid_A
  const changes:Repair['changes']=[]
  for(const key of ['P_in_Pa','T_in_K'] as const){
    const path=name+'.'+key
    if(match[2]!=='TP'&&field!==path&&second!==path)continue
    const pressure=key==='P_in_Pa',value=pressure?P_in_Pa/1000:T_in_K
    if(inlet[key]===(pressure?P_in_Pa:T_in_K)&&!(path in edit.errors))continue
    const next=Number.isInteger(value)?value.toLocaleString('en-US'):String(value)
    const unit=pressure?' kPa'+(Number.isInteger(value/1000)?'（'+value/1000+' MPa）':''):' K'
    changes.push({path,value,label:(pressure?'绝压 ':'温度 ')+(textOf(edit,path)||'空值')+' → '+next+unit})
  }
  if(changes.length)return {side,changes}
}
export function fillTypical(e:Edit,repair:Repair){
  const fields=repair.changes.map(({path})=>{
    const {record,key}=data(e.config,path)
    return {path,value:Number(record[key]),raw:e.raw[path],error:e.errors[path]}
  })
  for(const {path,value} of repair.changes)numeric(e,path,String(value))
  e.undo={side:repair.side,fields}
}
export function undoTypical(e:Edit){
  for(const {path,value,raw,error} of e.undo?.fields??[]){
    const {record,key}=data(e.config,path)
    record[key]=value
    forget(e,path)
    if(raw!==undefined)e.raw[path]=raw
    if(error!==undefined)e.errors[path]=error
  }
  delete e.undo
}
