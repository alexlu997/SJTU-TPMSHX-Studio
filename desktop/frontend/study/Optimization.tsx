import {useState} from 'react'
import {AdjointForm} from './AdjointStudy'
import {ArrowDownToLine, Plus, X} from 'lucide-react'
import type {Topology} from '../data'
import type {Study} from './state'
import type {Arrangement, Base, Caps, Cond, Continuous, Defaults, FieldSpec, Limits, Mode, Param, Range, Search, Seed, Smoothness, Var} from './types'
import {message} from './api'
import {goals, integer, numberInput} from './projection'
import {Checkbox, Input, num, options, Ports, portTemplate, rawValues, Select, windowInput, type Edit, type Raw, type SeedDraft} from './QuickDesign'

const variables:Record<Var,string>={
  L_dom_m:'外域长度 / m',H_dom_m:'外域横跨 / m',Lz_m:'深度 / m',L_cell_mm:'胞元长度 / mm',t_wall_mm:'壁厚 / mm',
  w_frac:'B 侧开口宽度分数',in_ctr_frac:'B 侧入口中心分数',out_ctr_frac:'B 侧出口中心分数'
}
const names=Object.keys(variables) as Var[]
const optionalLimits={
  T_out_A_min_K:'A 出口下限 / K',T_out_A_max_K:'A 出口上限 / K',T_out_B_min_K:'B 出口下限 / K',T_out_B_max_K:'B 出口上限 / K',
  P_out_A_min_Pa:'A 出口下限 / Pa',P_out_A_max_Pa:'A 出口上限 / Pa',P_out_B_min_Pa:'B 出口下限 / Pa',P_out_B_max_Pa:'B 出口上限 / Pa'
}
const fieldInput=(f:FieldSpec)=>({
  ...rawValues(f),symmetric_y:f.symmetric_y?'1':'0',L_min:String(f.L_bounds[0]),L_max:String(f.L_bounds[1]),
  t_min:String(f.t_bounds[0]),t_max:String(f.t_bounds[1])
})
export function optimizationInput(d:Defaults):Raw{
  return {...rawValues(d.search),kind:'parametric',goal:d.search.method==='qlognei'?'min_mass':'pareto_q_dp',
    method:d.search.method==='sobol'?'sobol':'bo',heat:'worst_ratio',arrangement:d.arrangement,
    min_cells_per_axis:String(d.min_cells_per_axis),min_port_width_m:String(d.min_port_width_m),
    solid_density_kg_m3:String(d.solid_density_kg_m3),material_label:d.material_label}
}
export function conditionInput(s:Seed,id:string):Raw{
  return rawValues({condition_id:id,T_in_A_K:s.T_in_hot_K,P_in_A_Pa:s.P_in_hot_Pa,mass_flow_A_kg_s:s.mdot_hot_kg_s,
    T_in_B_K:s.T_in_cold_K,P_in_B_Pa:s.P_in_cold_Pa,mass_flow_B_kg_s:s.mdot_cold_kg_s})
}
function validName(s:string,label:string){
  if(!s||s!==s.trim()||[...s].length>64||/[\p{Cc}/\\]/u.test(s)||Object.hasOwn(Object.prototype,s)||s==='prototype')
    throw Error(label+'应为 1–64 个字符，不能含路径、控制字符、保留名称或首尾空格。')
  return s
}
function condition(c:Raw):Cond{
  const condition_id=validName(c.condition_id,'工况名')
  const n=(k:string,label:string)=>num(c,k,condition_id+' · '+label)
  const T_in_A_K=n('T_in_A_K','A 温度'),T_in_B_K=n('T_in_B_K','B 温度')
  if(T_in_A_K<=T_in_B_K)throw Error(condition_id+' · 热侧 A 的入口温度须高于冷侧 B。')
  return {condition_id,T_in_A_K,T_in_B_K,P_in_A_Pa:n('P_in_A_Pa','A 压力'),P_in_B_Pa:n('P_in_B_Pa','B 压力'),
    mass_flow_A_kg_s:n('mass_flow_A_kg_s','A 总流量'),mass_flow_B_kg_s:n('mass_flow_B_kg_s','B 总流量')}
}
function bounds(r:Raw,k:string,label:string):Range{
  const lo=numberInput(r[k+'_min']??'',label+'下界',false),hi=numberInput(r[k+'_max']??'',label+'上界',false)
  if(hi<lo||hi===lo&&!['L','t'].includes(k))throw Error(label+'上界应大于下界。')
  return [lo,hi]
}
function limits(c:Raw,id:string,mustHeat:boolean){
  const n=(k:string,label:string)=>num(c,k,id+' · '+label)
  const entry:Limits={dP_A_max_Pa:n('dP_A_max_Pa','A 压降上限'),dP_B_max_Pa:n('dP_B_max_Pa','B 压降上限')}
  if(mustHeat||c.Q_min_W)entry.Q_min_W=n('Q_min_W','换热下限')
  for(const [k,label] of Object.entries(optionalLimits))if(c[k])entry[k as keyof Limits]=n(k,label)
  return entry
}
export function gradientLimits(r:Raw,caps:Caps):{smoothness?:Smoothness}{
  if(r.kind!=='continuous'||r.smoothness!=='1')return {}
  if(!caps.features.spline_gradient_v1.enabled)throw Error('当前服务不支持空间平滑梯度约束。')
  const smoothness:Smoothness={kind:'spline_gradient_v1'}
  if(r.max_grad_L?.trim())smoothness.max_grad_L=num(r,'max_grad_L','胞元长度梯度上限')
  if(r.max_grad_t?.trim())smoothness.max_grad_t=num(r,'max_grad_t','壁厚梯度上限')
  if(!smoothness.max_grad_L&&!smoothness.max_grad_t)throw Error('请至少填写一个有限正数作为梯度上限。')
  return {smoothness}
}
export function optimizationTask(r:Raw,rows:Raw[],base:Base,caps:Caps):Param|Continuous{
  const kind=r.kind,goal=r.goal as Mode,topology=r.topology as Topology
  if(kind!=='parametric'&&kind!=='continuous'||!caps.defaults?.topologies.includes(topology))throw Error('请选择支持的设计空间和拓扑。')
  const algorithm=r.method==='sobol'?caps.features.sobol:caps.features.bo
  for(const feature of [caps.features[kind],algorithm])if(!feature.enabled)throw Error(feature.reason_zh||'所选方法不可用。')
  const search:Search={method:r.method==='sobol'?'sobol':goal==='pareto_q_dp'?'qlognehvi':'qlognei',
    n_init:integer(r.n_init,'初始点'),n_iter:integer(r.n_iter,'迭代数',0),q_batch:integer(r.q_batch,'每批点数'),seed:integer(r.seed,'随机种子',0,2147483647)}
  if(search.n_init+search.n_iter*search.q_batch>Math.min(1024,caps.limits.design_budget))throw Error('超过设计预算，请减少初始点、迭代数或每批点数。')
  const conditions=r.custom==='1'?rows.map(condition):null
  const ids=conditions?.map(c=>c.condition_id)??['current']
  if(!ids.length||ids.length>Math.min(4,caps.limits.conditions)||new Set(ids).size!==ids.length)throw Error('请检查工况数，工况名称不能重复。')
  const common={base,topology,conditions,search}
  const volume=base.config.solver.Nz>1
  const density=()=>num(r,'solid_density_kg_m3','材料密度')
  if(kind==='continuous'){
    if(goal==='min_volume')throw Error('连续场不支持最小体积。')
    const axis=(k:string)=>integer(r['n_ctrl_'+k],k+' 轴控制点',1,Math.min(32,caps.limits.control_axis))
    const field_spec:FieldSpec={n_ctrl_x:axis('x'),n_ctrl_y:axis('y'),...(volume&&r.layout!=='xy'?{n_ctrl_z:axis('z')}:{}),
      symmetric_y:r.symmetric_y==='1',spline_order:integer(r.spline_order,'样条阶数',1,3) as 1|2|3,
      L_bounds:bounds(r,'L','胞元长度'),t_bounds:bounds(r,'t','壁厚')}
    if(field_spec.L_bounds[0]===field_spec.L_bounds[1]&&field_spec.t_bounds[0]===field_spec.t_bounds[1])
      throw Error('胞元长度与壁厚至少有一项可变。')
    const limits=gradientLimits(r,caps)
    if(goal==='pareto_q_dp')return {...common,...limits,kind,field_spec,objective_mode:goal,mass_requirements:null}
    if(!volume&&!base.config.geometry.Lz_m)throw Error('二维减重需要物理深度。请先在工作台填写，再带入基准。')
    const constraints=Object.fromEntries(ids.map((id,i)=>{
      const c=rows[i]
      return [id,{Q_min_W:num(c,'Q_min_W',id+' 换热下限'),dP_A_max_Pa:num(c,'dP_A_max_Pa',id+' A 压降上限'),
        dP_B_max_Pa:num(c,'dP_B_max_Pa',id+' B 压降上限')}]
    }))
    return {...common,...limits,kind,field_spec,objective_mode:'min_mass',mass_requirements:{solid_density_kg_m3:density(),conditions:constraints}}
  }
  if(!volume)throw Error('参数化优化需要三维基准，请在工作台调整后重新带入。')
  const selected=names.filter(k=>r['vary_'+k]==='1')
  if(base.config.zones.enabled&&selected.some(k=>k==='L_cell_mm'||k==='t_wall_mm'))
    throw Error('连续模板不能用均匀胞元或壁厚覆盖，请改选外域或端口变量。')
  if(selected.length<2)throw Error('请至少选择两个设计变量。')
  if(selected.some(k=>names.indexOf(k)>=5)&&r.port!=='partial_template')throw Error('窗口变量只能用于局部窗口模板。')
  if(goal!=='pareto_q_dp'&&!selected.some(k=>names.indexOf(k)<(goal==='min_volume'?3:5)))
    throw Error(goal==='min_volume'?'最小体积至少开放一个外域变量。':'最小质量至少开放一个外域或胞元变量。')
  const values=ids.map((id,i)=>limits(rows[i],id,goal!=='pareto_q_dp'))
  const hasHeat=values.some(c=>!!c.Q_min_W)
  if(hasHeat&&!values.every(c=>!!c.Q_min_W))throw Error('所有工况应同时设置或同时留空换热下限。')
  if(r.Q_ref_W&&goal==='pareto_q_dp'&&hasHeat)throw Error('设置换热下限后，请清空参考换热量。')
  return {...common,kind,parametric_space:{
    variables:selected,bounds:selected.map(k=>bounds(r,k,variables[k])),arrangement:r.arrangement as Arrangement,
    port_template:portTemplate(r),min_cells_per_axis:integer(r.min_cells_per_axis,'每轴最少胞元'),
    min_port_width_m:num(r,'min_port_width_m','最小开口宽度')
  },parametric_requirements:{
    objective_mode:goal,heat_aggregation:r.heat==='mean_ratio'?'mean_ratio':'worst_ratio',
    solid_density_kg_m3:density(),material_label:validName(r.material_label,'材料名称'),conditions:Object.fromEntries(ids.map((id,i)=>[id,values[i]])),
    ...(r.M_max_kg?{M_max_kg:num(r,'M_max_kg','质量上限')}:{}),...(r.V_max_m3?{V_max_m3:num(r,'V_max_m3','体积上限')}:{}),
    ...(goal==='pareto_q_dp'&&r.Q_ref_W?{Q_ref_W:num(r,'Q_ref_W','参考换热量')}:{})
  }}
}
export function Optimization({study,caps,base,seed}:{study:Study;caps:Caps;base:()=>Promise<Base>;seed:SeedDraft}){
  const d=caps.defaults!,f=caps.features
  const [raw,update]=useState(()=>optimizationInput(d)),[rows,setRows]=useState<Raw[]>([])
  const [locked,lock]=useState<{base:Base;seed:Seed;gen:number}>()
  const [error,fail]=useState(''),[working,wait]=useState(false)
  const param=raw.kind==='parametric',pair=raw.goal==='pareto_q_dp',custom=raw.custom==='1'
  const valid=locked?.gen===study.state.generation
  const volume=locked&&locked.base.config.solver.Nz>1
  const feature=param?f.parametric:f.continuous,algorithm=raw.method==='bo'?f.bo:f.sobol
  const edit:Edit={raw,set:(k,v)=>{
    fail('')
    const change:Raw={[k]:v}
    if(k==='kind'&&v==='continuous'&&raw.goal==='min_volume')change.goal=''
    update({...raw,...change})
  }}
  async function bring(){
    wait(true);fail('')
    try{
      const data=await seed(),s=data.seed
      lock({...data,gen:study.state.generation})
      const {zones,solver}=data.base.config
      const field=zones.enabled?zones.config as FieldSpec:solver.Nz>1?d.field_3d:d.field_2d
      update({...raw,...fieldInput(field),layout:field.n_ctrl_z?'xyz':'xy',topology:s.topology,
        arrangement:s.arrangement??'',...windowInput(s.port_template),custom:'0'})
      setRows([conditionInput(s,'当前')])
    }catch(e){fail(message(e))}finally{wait(false)}
  }
  async function start(){
    if(!locked||!valid)return
    wait(true);fail('')
    try{
      if(!raw.goal)throw Error('请选择研究目标。')
      const now=await base()
      if(now.revision!==locked.base.revision||JSON.stringify(now.config)!==JSON.stringify(locked.base.config))
        throw Error('工作台基准已变更，请重新带入后再提交。')
      const task=optimizationTask(raw,rows,locked.base,caps)
      await study.submit(task)
    }catch(e){fail(message(e))}finally{wait(false)}
  }
  const budget=Number(raw.n_init)+Number(raw.n_iter)*Number(raw.q_batch)
  const unavailable=(!feature.enabled&&feature.reason_zh)||(!algorithm.enabled&&algorithm.reason_zh)
  const adjoint=caps.adjoint
  const choose=<div className="st-grid st-space">
    <Select edit={edit} name="kind" label="设计空间" wide
      items={{parametric:'参数化 3D 优化',continuous:'连续梯度场优化',adjoint:'伴随优化（Adjoint）'}}
      disabled={[!f.parametric.enabled?'parametric':'',!f.continuous.enabled?'continuous':'',adjoint?.enabled===true?'':'adjoint']}/>
    {adjoint?.enabled!==true&&<small className="st-span st-warn">伴随优化 · {adjoint?.reason_zh||'当前计算服务未提供此能力。'}</small>}
  </div>
  if(raw.kind==='adjoint'&&adjoint)return <AdjointForm key={study.state.generation} study={study} caps={adjoint} base={base} choose={choose}/>
  return <div className="st-form st-pane">
    <div className="st-form-head"><h3>优化设置</h3>
      <button disabled={working||study.blocked} onClick={bring}><ArrowDownToLine/>{locked?'重新带入基准':'带入工作台基准'}</button></div>
    <div className="st-scroll">
      <fieldset disabled={working}>
        {choose}
        <div className="st-grid">
          <Select edit={edit} name="goal" label="研究目标" items={param?goals:{pareto_q_dp:goals.pareto_q_dp,min_mass:goals.min_mass}}/>
          <Select edit={edit} name="method" label="方法" items={{bo:'贝叶斯优化',sobol:'Sobol 采样'}} disabled={[!f.bo.enabled?'bo':'',!f.sobol.enabled?'sobol':'']}/>
          {!f.bo.enabled&&raw.method!=='sobol'&&<p className="st-warn st-span">贝叶斯优化不可用，请明确选择 Sobol 采样。</p>}
          {[f.parametric,f.continuous,f.bo,f.sobol].map((item,i)=>!item.enabled&&<p className="st-warn st-span" key={i}>{['参数化','连续场','贝叶斯优化','Sobol'][i]} · {item.reason_zh}</p>)}
          {Object.entries({n_init:'初始点',n_iter:'迭代数',q_batch:'每批点数',seed:'随机种子'}).map(([k,label])=><Input key={k} edit={edit} name={k} label={label}/>)}
          <small className="st-span">{raw.method==='sobol'?'Sobol 采样':pair?'qLogNEHVI':'qLogNEI'} · 预计 {Number.isSafeInteger(budget)&&budget>0?budget:'—'} 点{!param&&'，另算一批基准'}</small>
        </div>
        {!locked?<p className="st-warn">带入已应用的工作台基准后，可设置变量、工况和限制。</p>:<>
          <div className="st-group st-grid">
            <h3 className="st-span">{locked.seed.topology} · 基准版本 {locked.base.revision} · {volume?'三维':'二维'}</h3>
            <small className="st-span" title={locked.seed.base_sha256}>摘要 {locked.seed.base_sha256.slice(0,16)}…</small>
            {!valid&&<p className="st-warn st-span">会话已变，请重新带入基准。</p>}
            {locked.seed.warnings_zh.map((w,i)=><p className="st-warn st-span" key={i}>{w}</p>)}
            <Select edit={edit} name="topology" label="研究拓扑" wide items={options(d.topologies)}/>
            {param?<><Ports edit={edit}/>
              <Input edit={edit} name="min_cells_per_axis" label="每轴最少胞元"/>
              <Input edit={edit} name="min_port_width_m" label="最小开口 / m"/>
              <h3 className="st-span">设计变量 · 至少选两项</h3>
              {names.map((k,i)=><div className="st-span" key={k}>
                <fieldset disabled={i>=5&&raw.port!=='partial_template'&&raw['vary_'+k]!=='1'}>
                  <Checkbox edit={edit} name={'vary_'+k} label={variables[k]}/>
                  {raw['vary_'+k]==='1'&&<div className="st-grid"><Input edit={edit} name={k+'_min'} label="下界"/><Input edit={edit} name={k+'_max'} label="上界"/></div>}
                </fieldset>
              </div>)}
            </>:<>
              {volume&&<Select edit={edit} name="layout" label="控制场布局" wide items={{xyz:'XYZ 体控制点',xy:'XY 平面沿深度挤出'}}/>}
              {(volume&&raw.layout!=='xy'?['x','y','z']:['x','y']).map(k=><Input key={k} edit={edit} name={'n_ctrl_'+k} label={k+' 轴控制点'}/>)}
              <Select edit={edit} name="spline_order" label="样条阶数" items={options(['1','2','3'])}/>
              <Checkbox edit={edit} name="symmetric_y" label="沿 y 对称"/>
              {Object.entries({L_min:'L 下界',L_max:'L 上界',t_min:'t 下界',t_max:'t 上界'}).map(([k,v])=><Input key={k} edit={edit} name={k} label={v+' / mm'}/>)}
              {f.spline_gradient_v1.enabled&&<div className="st-span">
                <Checkbox edit={edit} name="smoothness" label="空间平滑梯度约束（spline_gradient_v1）"/>
                {raw.smoothness==='1'&&<div className="st-grid">
                  <Input edit={edit} name="max_grad_L" label="L 梯度上限 / mm/mm"/>
                  <Input edit={edit} name="max_grad_t" label="t 梯度上限 / mm/mm"/>
                  <small className="st-span">至少填写一项，留空的场不设梯度上限。</small>
                </div>}
              </div>}
              <small className="st-span">每轴最多 {caps.limits.control_axis} 点，决策维数上限 {caps.limits.decision_dim}，由后端核验。</small>
            </>}
          </div>
          {(param||!pair)&&<div className="st-group st-grid">
            <Input edit={edit} name="solid_density_kg_m3" label="密度 / kg/m³"/>
            {param&&<>
              <Input edit={edit} name="material_label" label="材料名称" text/>
              <Input edit={edit} name="M_max_kg" label="质量上限 / kg" placeholder="可选"/>
              <Input edit={edit} name="V_max_m3" label="体积上限 / m³" placeholder="可选"/>
              <Select edit={edit} name="heat" label="换热达标比" items={{worst_ratio:'最差',mean_ratio:'平均'}}/>
              {pair&&<Input edit={edit} name="Q_ref_W" label="参考换热 / W" placeholder="无下限时可选"/>}
            </>}
          </div>}
          <div className="st-group">
            <Checkbox edit={edit} name="custom" label="自定义工况"/>
            {!custom&&<small>沿用工作台当前工况</small>}
            {(custom?rows:rows.slice(0,1)).map((row,i)=>{
              const local:Edit={raw:row,set:(k,v)=>{setRows(rows.map((r,j)=>i===j?{...r,[k]:v}:r));fail('')}}
              return <div key={i} className="st-grid st-group">
                {custom&&<>
                  <Input edit={local} name="condition_id" label="工况名" text/>
                  {rows.length>1&&<button onClick={()=>setRows(rows.filter((_,j)=>j!==i))}><X/>移除</button>}
                  {Object.entries({T_in_A_K:'A 温度 / K',T_in_B_K:'B 温度 / K',P_in_A_Pa:'A 绝对压力 / Pa',P_in_B_Pa:'B 绝对压力 / Pa',
                    mass_flow_A_kg_s:'A 总流量 / kg/s',mass_flow_B_kg_s:'B 总流量 / kg/s'}).map(([k,label])=><Input key={k} edit={local} name={k} label={label}/>)}
                </>}
                {(param||!pair)&&<>
                  <Input edit={local} name="dP_A_max_Pa" label="A 压降上限 / Pa"/>
                  <Input edit={local} name="dP_B_max_Pa" label="B 压降上限 / Pa"/>
                  <Input edit={local} name="Q_min_W" label="换热下限 / W" wide placeholder={pair?'各工况同时填写或同时留空':'必填'}/>
                </>}
                {param&&<details className="st-span"><summary>出口限制（可选）</summary>
                  <div className="st-grid">{Object.entries(optionalLimits).map(([k,label])=><Input key={k} name={k} label={label} edit={local}/>)}</div>
                </details>}
              </div>
            })}
            {custom&&<button disabled={rows.length>=Math.min(4,caps.limits.conditions)}
              onClick={()=>setRows([...rows,conditionInput(locked.seed,'工况 '+(rows.length+1))])}><Plus/>添加工况</button>}
          </div>
        </>}
      </fieldset>
    </div>
    <div className="st-submit">
      {(error||unavailable)&&<p role="alert">{error||unavailable}</p>}
      <button className="primary" disabled={study.blocked||working||!valid||!feature.enabled||!algorithm.enabled} onClick={start}>开始优化</button>
    </div>
  </div>
}
