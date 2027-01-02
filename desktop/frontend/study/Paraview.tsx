import {useState} from 'react'
import {call} from '../bridge'
import type {Pick,Role} from './types'

type Source={expected_result_id:string}&({kind:'history';job_id:string;row_version:number}|
  {kind:'study';study_token:string;pick:Pick;config_sha256:string})
type Receipt={label:string;bytes:number;sha256:string;warning?:string;diagnostic_only?:boolean;limitation_zh?:string|null
  role?:Role;result_id?:string;arrays?:string[];grid?:number[]}
export const diagnosticLabel='仅限研究诊断导出（设计资格未通过）'
export function savedStatus(r:Receipt,diagnostic=false){
  return '已保存 '+r.label+' · '+r.bytes.toLocaleString('zh-CN')+' 字节'+
    (r.diagnostic_only===true||diagnostic?' · '+diagnosticLabel:'')+(r.limitation_zh?' · '+r.limitation_zh:'')
}
const scalar={Ta:'流体 A 温度',Tb:'流体 B 温度',Ts:'固体温度',P_report_A:'A 绝对压力',P_report_B:'B 绝对压力',vmag_A:'A 速度大小',vmag_B:'B 速度大小'}
const volume={...scalar,velocity_A:'A 速度矢量',velocity_B:'B 速度矢量',L_field_m:'胞元长度',t_field_m:'壁厚'}

export function Paraview({source,generation,is3D,official,diagnostic_only=false}:{
  source:Source;generation?:number;is3D:boolean;official?:Role;diagnostic_only?:boolean
}){
  const [format,set]=useState('vtr'),[phase,choose]=useState('S'),[detail,level]=useState('low')
  const [selected,select]=useState(Object.keys(volume))
  const [receipt,saved]=useState<Receipt>()
  const [ticket,start]=useState(''),[status,notify]=useState(''),[error,fail]=useState('')
  const surface=format==='vtu',names=surface?scalar:volume
  const fields=Object.keys(names).filter(k=>selected.includes(k))
  async function save(){
    const ticket=crypto.randomUUID()
    start(ticket);saved(undefined);fail('');notify('请选择新文件。导出时可以继续查看结果。')
    try{
      const options={format,fields,compression:'none',...surface?{phase,detail}:{}}
      const r=await call<Receipt|null>('export_paraview',{source,options,ticket},generation)
      saved(r??undefined)
      notify(r?savedStatus(r,diagnostic_only):'已取消另存')
      if(r&&official&&(r.role!==official||r.result_id!==source.expected_result_id||r.diagnostic_only!==diagnostic_only))
        fail('文件已保存，回执与所选官方角色或诊断限制不一致，请核对原文件，切勿重复导出。')
    }catch(e){notify('');fail(String(e))}
    finally{start('')}
  }
  async function cancel(){
    try{
      notify('正在取消导出…')
      await call('cancel_paraview',{ticket},generation)
    }catch(e){fail(String(e))}
  }
  return <details data-testid="paraview" style={{marginBlock:10,padding:8,border:'1px solid var(--border-panel)',borderRadius:8,overflowWrap:'anywhere'}}>
    <summary style={{fontWeight:600,cursor:'pointer'}}>导出 ParaView 数据{(diagnostic_only||receipt?.diagnostic_only)&&' · '+diagnosticLabel}</summary>
    {(diagnostic_only||receipt?.diagnostic_only)&&<p className="st-warn">{diagnosticLabel}。不得用作设计放行或制造依据。</p>}
    <fieldset disabled={!!ticket} style={{padding:'6px 0',minWidth:0,marginTop:8,border:0}}>
      <legend>新文件 · 不覆盖已有文件</legend>
      <label>格式 <select value={format} onChange={e=>set(e.target.value)}>
        <option value="vtr">.vtr 原始网格</option>
        {!official&&<option value="vti">.vti 均匀网格</option>}
        {!official&&is3D&&<option value="vtu">.vtu 三角面</option>}
      </select></label>
      {surface?<div>
        <label>晶格相 <select value={phase} onChange={e=>choose(e.target.value)}>
          <option value="S">固体</option><option>A</option><option>B</option>
        </select></label>
        <label> 精细度 <select value={detail} onChange={e=>level(e.target.value)}>
          <option value="low">低</option><option value="medium">中</option><option value="high">高</option>
        </select></label>
        <p>顶点值由胞心插值得到，仅用于显示。</p>
      </div>:<p>{format==='vti'?'仅支持均匀网格。非均匀网格请选 .vtr。':'保留原始胞心值与米制边界坐标。'}</p>}
      <div style={{display:'grid',gridTemplateColumns:'repeat(auto-fit,minmax(102px,1fr))',gap:6,marginBlock:12}}>
        {Object.entries(names).map(([key,title])=><label key={key} title={key} style={{display:'flex',alignItems:'center',gap:4}}>
          <input type="checkbox" checked={fields.includes(key)}
            onChange={e=>select(e.target.checked?[...selected,key]:selected.filter(k=>k!==key))}/>{title}
        </label>)}
      </div>
      <button className="primary" disabled={!fields.length} onClick={save}>另存为 .{format}</button>
    </fieldset>
    {ticket&&<button onClick={cancel}>取消导出</button>}
    {status&&<p role="status">{status}</p>}
    {receipt?.warning&&<p role="alert">{receipt.warning}</p>}
    {receipt&&<details><summary>文件校验值 · SHA-256</summary><code>{receipt.sha256}</code></details>}
    {error&&<p role="alert">{error}</p>}
  </details>
}
