import {useRef, useState} from 'react'
import {ArrowDownToLine, Plus, X} from 'lucide-react'
import {fluidNames, type Topology} from '../data'
import type {Arrangement, Base, Caps, Defaults, Fluid, PortSide, Prop, Quick, QuickRow, Vec, Seed, Template} from './types'
import type {Study} from './state'
import {message} from './api'
import {integer, numberInput, gridInput} from './projection'

export type SeedDraft=()=>Promise<{base:Base;seed:Seed}>
export type Raw=Record<string,string>
export type Edit={raw:Raw;set:(key:string,s:string)=>void}
export function Input({edit,name,label,text=false,placeholder,wide=false}:{
  edit:Edit;name:string;label:string;text?:boolean;placeholder?:string;wide?:boolean
}){
  return <label className={wide?'st-span':undefined}>{label}
    <input name={name} autoComplete="off" inputMode={text?'text':'decimal'} value={edit.raw[name]??''}
      placeholder={placeholder} onChange={e=>edit.set(name,e.target.value)}/>
  </label>
}
export function Select({edit,name,label,items,wide=false,disabled=[]}:{
  edit:Edit;name:string;label:string;items:Raw;wide?:boolean;disabled?:string[]
}){
  return <label className={wide?'st-span':undefined}>{label}
    <select name={name} value={edit.raw[name]??''} onChange={e=>edit.set(name,e.target.value)}>
      {!Object.hasOwn(items,edit.raw[name])&&<option value="" disabled>请选择</option>}
      {Object.entries(items).map(([key,value])=><option key={key} value={key} disabled={disabled.includes(key)}>{value}</option>)}
    </select>
  </label>
}
export function Checkbox({edit,name,label}:{edit:Edit;name:string;label:string}){
  return <label className="st-checkbox"><input type="checkbox" name={name} checked={edit.raw[name]==='1'}
    onChange={e=>edit.set(name,e.target.checked?'1':'0')}/>{label}</label>
}
export const options=(values:string[])=>Object.fromEntries(values.map(x=>[x,x]))
export const rawValues=(obj:object)=>Object.fromEntries(Object.entries(obj).map(([key,v])=>[key,v==null?'':String(v)]))
export const num=(r:Raw,key:string,label:string)=>numberInput(r[key]??'',label)
export function windowInput(template:Template|null):Raw{
  const values:Raw={port:template?.kind??''}
  if(template?.kind==='partial_template')for(const s of ['A','B'] as const)
    for(const [k,v] of Object.entries(template[s==='A'?'side_A':'side_B']))values[s+k]=String(v)
  return values
}
const portFields={in_ctr_frac:'入口中心',in_w_frac:'入口宽度',out_ctr_frac:'出口中心',out_w_frac:'出口宽度',
  in_z_ctr_frac:'入口次轴中心',in_z_w_frac:'入口次轴宽',out_z_ctr_frac:'出口次轴中心',out_z_w_frac:'出口次轴宽'}
export function portTemplate(r:Raw):Template {
  if(r.port==='full_open')return {kind:'full_open'}
  if(r.port==='shanghai_staggered'){
    if(r.arrangement!=='cross')throw Error('上海错列只支持交叉流，请重新选择端口。')
    return {kind:'shanghai_staggered'}
  }
  if(r.port!=='partial_template')throw Error('请明确选择端口模板。')
  function side(s:string):PortSide{
    const p:Raw=Object.fromEntries(Object.keys(portFields).map(k=>[k,r[s+k]??'']))
    const dir=integer(r[s+'dir']??'',s+' 侧方向',0,5)
    const extra:Record<string,number>={}
    for(const end of ['in','out']){
      const keys=[end+'_z_ctr_frac',end+'_z_w_frac']
      if(keys.some(k=>p[k]))for(const k of keys)extra[k]=num(p,k,s+' 侧次轴中心和宽度')
    }
    return {dir,in_ctr_frac:num(p,'in_ctr_frac',s+' 入口中心'),in_w_frac:num(p,'in_w_frac',s+' 入口宽度'),
      out_ctr_frac:num(p,'out_ctr_frac',s+' 出口中心'),out_w_frac:num(p,'out_w_frac',s+' 出口宽度'),...extra}
  }
  const side_A=side('A'),side_B=side('B')
  if(r.arrangement==='counter'&&(Math.floor(side_A.dir/2)!==Math.floor(side_B.dir/2)||side_A.dir===side_B.dir))
    throw Error('逆流布置要求局部窗口的 A、B 侧流向在同一轴上反向。')
  if(r.arrangement==='cross'&&Math.floor(side_A.dir/2)===Math.floor(side_B.dir/2))
    throw Error('交叉流布置要求局部窗口的 A、B 侧流向位于不同坐标轴。')
  return {kind:'partial_template',side_A,side_B}
}
export const templateNames={full_open:'整面开口',shanghai_staggered:'上海错列',partial_template:'局部窗口'}
export function Ports({edit}:{edit:Edit}){
  return <>
    <Select edit={edit} name="arrangement" label="流动布置" items={{cross:'交叉流',counter:'逆流'}}/>
    <Select edit={edit} name="port" label="端口模板" items={templateNames} disabled={edit.raw.arrangement==='cross'?[]:['shanghai_staggered']}/>
    {edit.raw.port==='partial_template'&&['A','B'].map(s=><details className="st-span" key={s} open>
      <summary>{s} 侧窗口 · 分数</summary>
      <div className="st-grid">
        <Select edit={edit} name={s+'dir'} label="流向" wide items={optionsForDirections}/>
        {Object.entries(portFields).map(([k,label])=><Input key={k} edit={edit} name={s+k} label={label} placeholder={k.includes('_z_')?'可选，成对填写':''}/>)}
      </div>
    </details>)}
  </>
}
const optionsForDirections={0:'+x',1:'−x',2:'+y',3:'−y',4:'+z',5:'−z'}
export function caseInput(d:Defaults,id:number,seed?:Seed):Raw{
  const r:Raw={case:String(id),target:'Q_W',hot_fluid:d.quick_fluids[0],cold_fluid:d.quick_fluids[0]}
  if(seed)for(const k of ['hot_fluid','cold_fluid','T_in_hot_K','T_in_cold_K','P_in_hot_Pa','P_in_cold_Pa','mdot_hot_kg_s','mdot_cold_kg_s'] as const)
    r[k]=String(seed[k]??'')
  return r
}
export function quickInput(d:Defaults):Raw{
  return {mode:'auto',arrangement:d.arrangement,port:'full_open',prop_model:d.prop_model,
    rho_s_kg_m3:String(d.rho_s_kg_m3),k_s_W_mK:String(d.k_s_W_mK),
    topology:d.topologies[0],L_nodes:d.nodes.L_cell_mm.join(' '),t_nodes:d.nodes.t_wall_mm.join(' '),
    ...Object.fromEntries(d.nodes.topologies.map(t=>[t,'1']))}
}
function row(r:Raw,allowed:Fluid[]):QuickRow {
  const hot=r.hot_fluid as Fluid,cold=r.cold_fluid as Fluid
  const prefix='工况 '+r.case+' · '
  if(!allowed.includes(hot)||!allowed.includes(cold))throw Error(prefix+'请从支持的工质中选择。')
  if(!['Q_W','dT_hot_K'].includes(r.target))throw Error(prefix+'请选择一个目标。')
  return {case:integer(r.case,'工况编号',0),hot_fluid:hot,cold_fluid:cold,
    T_in_hot_K:num(r,'T_in_hot_K',prefix+'热侧温度'),P_in_hot_Pa:num(r,'P_in_hot_Pa',prefix+'热侧压力'),
    mdot_hot_kg_s:num(r,'mdot_hot_kg_s',prefix+'热侧质量流量'),
    T_in_cold_K:num(r,'T_in_cold_K',prefix+'冷侧温度'),P_in_cold_Pa:num(r,'P_in_cold_Pa',prefix+'冷侧压力'),
    mdot_cold_kg_s:num(r,'mdot_cold_kg_s',prefix+'冷侧质量流量'),
    Q_W:r.target==='Q_W'?num(r,'Q_W',prefix+'目标换热量'):null,
    dT_hot_K:r.target==='dT_hot_K'?num(r,'dT_hot_K',prefix+'热侧温降'):null,
    dP_hot_limit_frac:num(r,'dp_hot',prefix+'热侧压降上限')/100,dP_cold_limit_frac:num(r,'dp_cold',prefix+'冷侧压降上限')/100}
}
export function quickTask(r:Raw,rows:Raw[],caps:Caps,based_on_sha256:string|null,template?:Base):Quick{
  const d=caps.defaults!
  const cases=rows.map(x=>row(x,d.quick_fluids))
  if(!cases.length||cases.length>Math.min(4,caps.limits.conditions)||new Set(cases.map(c=>c.case)).size!==cases.length)
    throw Error('请检查工况数量，工况编号不能重复。')
  if(!caps.features.desktop_hx_v1.enabled||!d.desktop_hx_v1||!d.resources_sha256||!d.parameter_version)
    throw Error('当前服务缺少桌面实验标定能力。')
  if(cases.some(c=>c.T_in_hot_K<=c.T_in_cold_K||Math.max(c.dP_hot_limit_frac,c.dP_cold_limit_frac)>1))
    throw Error('热侧温度须高于冷侧，压降上限不得超过 100%。')
  const optional=(k:string,label:string)=>r.mode!=='full_3d'&&r[k]?num(r,k,label):null
  const common={cases,desktop_hx_v1:d.desktop_hx_v1,parameter_version:d.parameter_version,resources_sha256:d.resources_sha256,
    arrangement:r.arrangement as Arrangement,rho_s_kg_m3:num(r,'rho_s_kg_m3','密度'),
    k_s_W_mK:num(r,'k_s_W_mK','导热率'),prop_model:r.prop_model as Prop,height_m:optional('height_m','固定高度'),
    max_span_m:optional('max_span_m','最大横跨'),max_length_m:optional('max_length_m','最大长度'),
    port_template:portTemplate(r),based_on_sha256}
  if(r.mode==='full_3d'){
    if(!caps.features.full_3d.enabled||!template?.config.flags.desktop_hx_v1||template.config.solver.Nz<2)
      throw Error('全三维选型需要已预检的三维工作台模板。')
    const envelopes_m=(r.envelopes??'').split(/[;；]/).map(s=>{
      const values=s.trim().split(/[,，×xX\s]+/)
      if(values.length!==3)throw Error('每组包络须填写长、宽、深三个值。')
      return values.map(x=>numberInput(x,'三维包络')) as Vec
    })
    if(new Set(envelopes_m.map(d=>d.join())).size!==envelopes_m.length||envelopes_m.length>caps.limits.quick_combinations)
      throw Error('包络不能重复或超出组合数上限。')
    const coarse=gridInput(r.coarse??''),fine=gridInput(r.fine??'')
    return {...common,kind:'quick',mode:'full_3d',evaluation:'full_3d',refine:false,template_config:template.config,
      envelopes_m,...(coarse?{coarse_grid:coarse}:{}),...(fine?{fine_grid:fine}:{})}
  }
  if(r.mode==='fixed')return {...common,kind:'quick',mode:'fixed',refine:false,
    cell:{topology:r.topology as Topology,L_cell_mm:num(r,'L_cell_mm','胞元长度'),t_wall_mm:num(r,'t_wall_mm','壁厚')}}
  const list=(k:string,label:string)=>r[k].trim().split(/[,，\s]+/).map(v=>numberInput(v,label))
  const nodes={topologies:d.topologies.filter(t=>r[t]==='1'),L_cell_mm:list('L_nodes','胞元节点'),t_wall_mm:list('t_nodes','壁厚节点')}
  const limit=Math.min(1024,caps.limits.quick_combinations)
  if(!nodes.topologies.length)throw Error('请至少选择一种拓扑。')
  if(nodes.topologies.length*nodes.L_cell_mm.length*nodes.t_wall_mm.length>limit)throw Error('枚举组合超出 '+limit+' 项，请减少节点。')
  return {...common,kind:'quick',mode:'auto',nodes,refine:r.refine==='1'}
}
export function QuickDesign({study,caps,seed,base}:{study:Study;caps:Caps;seed:SeedDraft;base:()=>Promise<Base>}){
  const d=caps.defaults!,available=caps.features.quick
  const [raw,update]=useState(()=>quickInput(d)),[cases,setCases]=useState(()=>[caseInput(d,1)])
  const [link,setLink]=useState<{hash:string;gen:number;base:Base}>(),[warning,warn]=useState(''),[error,fail]=useState('')
  const [seeding,setSeeding]=useState(false),next=useRef(2)
  function edited(fromSeed=true){
    if(link&&fromSeed){setLink(undefined);warn('已改为手填，工作台关联已解除。')}
    fail('')
  }
  const edit={raw,set:(k:string,v:string)=>{
    edited(['k_s_W_mK','arrangement','port','topology'].includes(k)||/^[AB]/.test(k))
    const next={...raw,[k]:v}
    if(k==='arrangement'&&next.port==='partial_template'){
      const da=Number(next.Adir),db=Number(next.Bdir)
      if(Number.isInteger(da)&&da>=0&&da<=5){
        if(v==='counter'&&(Math.floor(da/2)!==Math.floor(db/2)||da===db))next.Bdir=String(da^1)
        if(v==='cross'&&Math.floor(da/2)===Math.floor(db/2))next.Bdir=da<2?'3':'0'
      }
    }
    update(next)
  }}
  async function bring(){
    setSeeding(true);fail('')
    try{
      const {seed:value,base:input}=await seed()
      const g=input.config.geometry
      setLink({hash:value.base_sha256,base:input,gen:study.state.generation})
      const all={...raw,envelopes:g.Lz_m?[g.L_dom_m,g.H_dom_m,g.Lz_m].join(' '):'',...windowInput(value.port_template??{kind:'full_open'}),k_s_W_mK:String(value.k_s_W_mK),
        topology:value.topology,arrangement:value.arrangement??d.arrangement}
      update(all)
      setCases([caseInput(d,1,value)])
      warn([...value.warnings_zh,(!value.mdot_hot_kg_s||!value.mdot_cold_kg_s)&&'缺少总质量流量。请补充物理深度后重新带入，或填写 kg/s。',
        !value.port_template&&'未带入工作台开口，请确认整面模板。'].filter(Boolean).join(' '))
    }catch(e){fail(message(e))}finally{setSeeding(false)}
  }
  const linked=link?.gen===study.state.generation
  const fluids=Object.fromEntries(d.quick_fluids.map(k=>[k,fluidNames[k]]))
  async function submit(){
    setSeeding(true)
    try{
      const template=raw.mode==='full_3d'||linked?await base():undefined
      if(linked&&template?.revision!==link!.base.revision)throw Error('工作台已变更，请重新带入或解除关联。')
      const input=quickTask(raw,cases,caps,linked?link!.hash:null,template)
      fail('');void study.submit(input)
    }catch(e){fail(message(e))}finally{setSeeding(false)}
  }
  return <div className="st-form st-pane">
    <div className="st-form-head"><h3>选型条件</h3>
      <button disabled={seeding||study.blocked||!available.enabled} onClick={bring}><ArrowDownToLine/>{seeding?'正在带入…':'带入工作台'}</button></div>
    <div className="st-scroll">
      {linked&&<button onClick={()=>edited()}>解除工作台关联</button>}
      {link&&!linked&&<p className="st-warn">会话已变，关联已解除。可手填或重新带入。</p>}
      {warning&&<p className="st-warn">{warning}</p>}
      <fieldset disabled={seeding}>
        {cases.map((c,i)=>{
          const local:Edit={raw:c,set:(k,v)=>{
            edited(!['target','Q_W','dT_hot_K','dp_hot','dp_cold','case'].includes(k))
            setCases(cases.map((item,j)=>j===i?{...item,[k]:v}:item))
          }}
          return <div className="st-group" key={i}>
            <div className="st-line"><h3>工况 {i+1}</h3>
              {cases.length>1&&<button aria-label={'移除工况 '+(i+1)} onClick={()=>{edited();setCases(cases.filter((_,j)=>j!==i))}}><X/></button>}</div>
            <div className="st-grid">
              <Input edit={local} name="case" label="工况编号"/>
              <Select edit={local} name="target" label="目标类型" items={{Q_W:'换热量',dT_hot_K:'热侧温降'}}/>
              <Input edit={local} name={c.target} label={c.target==='Q_W'?'目标换热量 / W':'热侧温降 / K'} wide/>
              <Select edit={local} name="hot_fluid" label="热侧 A" items={fluids}/>
              <Select edit={local} name="cold_fluid" label="冷侧 B" items={fluids}/>
              {Object.entries({T_in:'入口温度 / K',P_in:'绝对压力 / Pa',mdot:'总流量 / kg/s',dp:'压降上限 / %'}).map(([k,label],j)=>
                ['hot','cold'].map(side=><Input key={k+side} edit={local} name={k+'_'+side+['_K','_Pa','_kg_s',''][j]}
                  label={(side==='hot'?'A ':'B ')+label}/>))}
            </div>
          </div>
        })}
        <button disabled={cases.length>=Math.min(4,caps.limits.conditions)} onClick={()=>{edited();setCases([...cases,caseInput(d,next.current++)])}}><Plus/>添加工况</button>
        <div className="st-group st-grid">
          <h3 className="st-span">胞元与端口</h3>
          <Select edit={edit} name="mode" label="搜索方式" wide items={{auto:'自动枚举',fixed:'固定胞元',full_3d:'全三维实算'}}
            disabled={caps.features.full_3d.enabled?[]:['full_3d']}/>
          <small className="st-span">{raw.mode==='full_3d'?'保留当前三维模板的控制场、拓扑与偏置。':'仅继承工况，搜索均匀候选。实算复核要求同一筛选记录的阻力来源一致，建议按拓扑和标定范围分开筛选。'}</small>
          {raw.mode==='auto'?<>
            {d.topologies.map(t=><Checkbox key={t} edit={edit} name={t} label={t}/>)}
            <Input edit={edit} name="L_nodes" label="胞元长度节点 L / mm" wide text/>
            <Input edit={edit} name="t_nodes" label="壁厚节点 t / mm" wide text/>
            <small className="st-span">节点间用空格或逗号分隔</small>
            <div className="st-span"><Checkbox edit={edit} name="refine" label="局部细化"/></div>
          </>:raw.mode==='full_3d'?<>
            <Input edit={edit} name="envelopes" label="包络（长 宽 深）/ m · 多组用分号分隔" wide text/>
            <Input edit={edit} name="coarse" label="粗网格（可选）" placeholder="nx × ny × nz" text/>
            <Input edit={edit} name="fine" label="精网格（可选）" placeholder="nx × ny × nz" text/>
          </>:<>
            <Select edit={edit} name="topology" label="拓扑" items={options(d.topologies)} wide/>
            <Input edit={edit} name="L_cell_mm" label="胞元长度 / mm"/>
            <Input edit={edit} name="t_wall_mm" label="壁厚 / mm"/>
          </>}
          <Ports edit={edit}/>
        </div>
        <div className="st-group st-grid">
          <h3 className="st-span">材料与包络</h3>
          <Input edit={edit} name="k_s_W_mK" label="导热率 / W/(m·K)"/>
          <Input edit={edit} name="rho_s_kg_m3" label="密度 / kg/m³"/>
          {raw.mode==='full_3d'?<small className="st-span">全三维实算使用实际变物性场，不采用一维常/平均物性近似。</small>:
            <Select edit={edit} name="prop_model" label="物性模式" wide
              items={Object.fromEntries(d.prop_models.map(k=>[k,k==='const'?'常物性':'平均物性']))}/>}
          {raw.mode!=='full_3d'&&Object.entries({max_span_m:'最大横跨',max_length_m:'最大长度',height_m:'固定高度'}).map(([k,label])=>
            <Input key={k} edit={edit} name={k} label={label+' / m'} placeholder="可选"/>)}
        </div>
      </fieldset>
    </div>
    <div className="st-submit">
      {(error||!available.enabled)&&<p role="alert">{error||available.reason_zh}</p>}
      <button className="primary" disabled={study.blocked||seeding||!available.enabled} onClick={submit}>开始选型</button>
    </div>
  </div>
}
