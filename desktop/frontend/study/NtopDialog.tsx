import {useEffect, useLayoutEffect, useRef, useState} from 'react'
import {CircleCheck, CircleX, FolderOpen} from 'lucide-react'
import {validationQueue} from '../workbench/validation'
import {message, reveal, StudyError} from './api'
import {checks, choiceLabel, format, integer, matchesPlan, numberInput, phases, sampleCount, tracks} from './projection'
import {Modal} from './StudyHistory'
import type {Study} from './state'
import type {Grid, Port, Preview, Receipt, Sample, Source} from './types'

export type ExportTarget={
  source:Source;label:string;qualification:string;dimension:2|3;shape?:number[]|null;needsDepth?:boolean
}
const checklist=[
  '以 mm 建立右手坐标系，从原点建立外域。按映射核对 x、y、z，二维按声明深度沿 +z 拉伸，保持场不变。',
  '分别用 Import Point Map 导入 Lfield.csv 和 tfield.csv。关闭标题行，前三列为位置，第四列为长度标量，均用 mm。按映射核对点数、角点或中心和范围。中心采样需检查外域面上的延拓。',
  '按拓扑、方向和相位约定构建胞元，分别绑定周期与物理壁厚。变周期需自行选择并记录分级相位与插值方案。抽查周期、最薄处、两流道连通性，用 controls.csv 核对母场。',
  '按 ports.csv 在指定面建立矩形开孔，核对中心、切向范围、整面标志和两侧流向。裁切外域、加壳并布置集流腔后，检查两侧隔离、进出口贯通、最小壁厚及泄漏。表中仅含物理开口，壳厚、法兰和集流腔需另行设计。',
  '记录 nTop 版本、导入设置、设计编号及 provenance.json 摘要。分别验证导入结果、实体几何和性能。跨版本兼容性与可制造性仍需实测。'
]
const checkNames={source:'来源',domain:'外域',coordinates:'坐标',fields:'参数场',ports:'开孔'}
const vector=(v:number[])=>v.map(n=>format(n,7)).join(' × ')
const range=(v:number[])=>v.map(n=>format(n,7)).join(' 至 ')
const faces={x_min:'x 最小面',x_max:'x 最大面',y_min:'y 最小面',y_max:'y 最大面',z_min:'z 最小面',z_max:'z 最大面'}
export function PortTable({ports}:{ports:Port[]}){
  return <div className="st-table-wrap"><table>
    <caption>物理开孔 · 中心与范围 / mm</caption>
    <thead><tr>{['开孔','所在面','流向','中心 (x, y, z)','x 范围','y 范围','z 范围','整面'].map(v=><th key={v}>{v}</th>)}</tr></thead>
    <tbody>{ports.map(p=><tr key={p.side+p.role}><th>{p.side} {p.role==='inlet'?'入口':'出口'}</th>
      <td>{faces[p.face]}</td><td>{p.flow.join(', ')}</td><td>{p.center_mm.map(n=>format(n,7)).join(', ')}</td>
      {p.ranges_mm.map((v,i)=><td key={i} title={v.join(' 至 ')}>{range(v)}</td>)}<td>{p.full_face?'是':'否'}</td>
    </tr>)}</tbody>
  </table></div>
}

function Summary({p}:{p:Preview}){
  const stamp=p.stamp
  return <div className="st-summary">
    <div className="st-line"><h3>采样预览 · {p.topology} · {p.dimension}D</h3>
      <span>{stamp.integrity==='result_verified'?'结果归档已核验':'筛选记录已核验，开孔来自模板'}</span></div>
    <div className="st-checks">{(Object.keys(checkNames) as (keyof typeof checkNames)[]).map(k=>
      <span key={k} className={p.checks[k]?'st-ok':'st-warn'}>{p.checks[k]?<CircleCheck/>:<CircleX/>}
        {checkNames[k]}{p.checks[k]?'通过':'未通过'}</span>)}</div>
    {stamp.converged===false&&<p className="st-warn">求解未收敛，仅可核对几何。</p>}
    <p>{[stamp.check&&checks[stamp.check],stamp.track&&tracks[stamp.track]].filter(Boolean).join(' · ')}</p>
    {[...stamp.warnings_zh,...p.warnings_zh].map((w,i)=><p key={i} className="st-warn">{w}</p>)}
    <dl>
      <div><dt>总采样点</dt><dd>{p.point_count.toLocaleString('zh-CN')}</dd></div>
      <div><dt>实际控制点</dt><dd>{p.control_count.toLocaleString('zh-CN')}</dd></div>
      <div><dt>预计文件体积</dt><dd>{p.estimated_bytes.toLocaleString('zh-CN')} 字节</dd></div>
      <div><dt>外域体积 / mm³</dt><dd>{format(p.envelope_volume_mm3,8)}</dd></div>
      <div><dt>外域尺寸 / mm</dt><dd>{vector(p.domain_mm)}</dd></div>
      <div><dt>深度来源</dt><dd>{p.depth_source==='archive'?'原始归档':'建模拉伸'}</dd></div>
      {p.ranges_mm.map((v,i)=><div key={i}><dt>{'xyz'[i]} 实际采样 / mm</dt><dd title={v.join(' 至 ')}>{range(v)}</dd></div>)}
      <div><dt>胞元长度 L / mm</dt><dd>{range(p.L_range_mm)}</dd></div>
      <div><dt>物理壁厚 t / mm</dt><dd>{range(p.t_range_mm)}</dd></div>
      <div><dt>文件大小</dt><dd>以发布回执为准</dd></div>
    </dl>
    <PortTable ports={p.ports}/>
    <details><summary>来源校验摘要</summary>
      <p>来源 SHA-256　<code className="st-hash">{stamp.source_sha256}</code></p>
      <p>配置 SHA-256　<code className="st-hash">{stamp.config_sha256}</code></p>
      {stamp.result_id&&<p>结果　{stamp.result_id} · <code className="st-hash">{stamp.result_sha256}</code></p>}
      {stamp.metrics_sha256&&<p>指标　<code className="st-hash">{stamp.metrics_sha256}</code></p>}
      <p>采样计划　<code className="st-hash">{p.plan_sha256}</code></p>
    </details>
  </div>
}
export function SavedPackage({receipt,generation}:{receipt:Receipt;generation:number}){
  const [error,fail]=useState('')
  return <div className="st-summary">
    <h3>已发布七个文件</h3><p>{receipt.folder_label}</p>
    <ul>{receipt.files.map(f=><li key={f.name} title={'SHA-256 '+f.sha256}>{f.name} · {f.bytes.toLocaleString('zh-CN')} 字节</li>)}</ul>
    <p>来源记录摘要　<code className="st-hash">{receipt.provenance_sha256}</code></p>
    {receipt.warnings_zh.map((w,i)=><p className="st-warn" key={i}>{w}</p>)}
    {receipt.reveal_token?<button onClick={()=>{fail('');void reveal(generation,receipt.reveal_token!).catch(e=>fail(message(e)))}}>
      <FolderOpen/>在文件夹中显示</button>:<p>请在本次选择的父文件夹内查看。</p>}
    {error&&<p role="alert">{error}</p>}
  </div>
}
export function NtopDialog({study,target,close}:{study:Study;target:ExportTarget;close:()=>void}){
  const {dimension,source,shape}=target
  const [counts,change]=useState(()=>[0,1,2].map(i=>i===2&&dimension===2?'1':String(shape?.[i]??'')))
  const [sampling,method]=useState<Sample['sampling']>(source.kind==='candidate'&&source.pick.variant==='field'?'boundaries':'cell_centres')
  const [needDepth,requireDepth]=useState(!!target.needsDepth),[depth,extrude]=useState('')
  const [plan,ready]=useState<Preview>(),[receipt,saved]=useState<Receipt>()
  const [error,fail]=useState(''),[status,notify]=useState(''),[saving,setSaving]=useState(false)
  const [revision,bump]=useState(0),ticket=useRef(0)
  const [queue]=useState(()=>validationQueue(180))
  const immediateRef=useRef(false)
  const runner=useRef(study.run)
  runner.current=study.run
  const max=study.state.caps?.limits.max_export_points??1_000_000
  const savingRef=useRef(false)
  function invalidate(immediate=false){
    queue.cancel()
    immediateRef.current=immediate
    ticket.current++
    bump(ticket.current)
    ready(undefined);fail('');notify('')
  }
  useLayoutEffect(()=>()=>{ticket.current++;queue.cancel()},[])
  useEffect(()=>{
    const current=revision
    if(current!==ticket.current||savingRef.current)return
    const immediate=immediateRef.current
    immediateRef.current=false
    try{
      const grid=counts.map(x=>integer(x,'采样分辨率')) as Grid
      sampleCount(grid,sampling,dimension,max)
      const sample={counts:grid,sampling,extrusion_depth_mm:needDepth?numberInput(depth,'建模拉伸深度'):null}
      notify('等待预览…')
      const cancel=queue.schedule(async()=>{
        if(current!==ticket.current)return
        notify('正在核验来源和采样计划…')
        try{
          const result=await runner.current({kind:'preview',source,sample})
          if(current!==ticket.current)return
          if(result?.type!=='preview'||!matchesPlan(result.value,source,sample,dimension,max))throw Error('预览与当前输入不一致或已过期，请重新预览。')
          ready(result.value);notify('预览已核验')
        }catch(e){
          if(current!==ticket.current)return
          if(e instanceof StudyError&&e.issue.code==='depth_required'&&dimension===2)requireDepth(true)
          fail(message(e));notify('')
        }
      })
      if(immediate)queue.flush()
      return cancel
    }catch(e){fail(message(e));notify('')}
  },[revision,target,max])
  useEffect(()=>{
    if(!plan||saving)return
    const timer=setTimeout(()=>{ready(undefined);notify('');fail('预览已过期，请重新预览。')},Math.max(0,Date.parse(plan.expires_utc)-Date.now()))
    return ()=>clearTimeout(timer)
  },[plan,saving])
  async function publish(){
    if(savingRef.current||!plan||revision!==ticket.current||study.blocked)return
    if(Date.parse(plan.expires_utc)<=Date.now()){invalidate();return}
    savingRef.current=true
    setSaving(true);fail('');notify('请选择已有的本地父文件夹…')
    try{
      const result=await study.run({kind:'export',preview:plan})
      if(!result){notify('已取消选择，未生成文件。');return}
      if(result.type!=='export')throw Error('回执不完整，请核对发布状态。')
      saved(result.value);ready(undefined);notify('已发布')
    }catch(e){ready(undefined);fail(message(e));notify('')}
    finally{savingRef.current=false;setSaving(false)}
  }
  const snap=study.state.snap
  const progress=saving&&snap?.kind==='export'&&!snap.settled?
    snap.state==='publishing'?'正在发布，完成前请勿关闭':'正在生成，完成前请勿关闭 · '+(snap.progress?.stage_zh||phases[snap.state]):status
  return <Modal label="导出 nTop 逆向包" variant="export" close={close} frozen={saving}>
    <div className="st-scroll">
      <p><b>{target.label}</b> · {dimension}D{source.kind==='candidate'&&' · '+choiceLabel(source.pick)}</p>
      <p className="st-warn">{target.qualification}</p>
      {receipt?<SavedPackage receipt={receipt} generation={study.state.generation}/>:<>
        <fieldset className="st-sampling" disabled={saving}>
          <label>采样方式<select value={sampling} onChange={e=>{invalidate(true);method(e.target.value as Sample['sampling'])}}>
            <option value="cell_centres">均分格中心</option><option value="boundaries">含边界</option>
          </select></label>
          {counts.map((value,i)=><label key={i}>{'xyz'[i]} 点数<input inputMode="numeric" value={value}
            disabled={dimension===2&&i===2} onBlur={queue.flush} onChange={e=>{invalidate();change(counts.map((n,j)=>i===j?e.target.value:n))}}/></label>)}
          {needDepth&&<label>建模拉伸深度 mm<input value={depth} inputMode="decimal" onBlur={queue.flush} onChange={e=>{invalidate();extrude(e.target.value)}}/></label>}
        </fieldset>
        <small>总点数上限 {Math.min(1_000_000,max).toLocaleString('zh-CN')}。{sampling==='cell_centres'?'均分格中心与求解网格中心可能不同，外域面没有采样点。':'有效轴包含两个端点。'}
          {dimension===2&&'二维场在 z = 0 采样，沿 +z 拉伸不改变二维性能口径。'}</small>
        {plan&&<Summary p={plan}/>}
      </>}
      <h3>nTop 操作者核对清单</h3>
      <ol>{checklist.map((s,i)=><li key={i}>{s}</li>)}</ol>
    </div>
    <div className="st-actions">
      {error?<span role="alert">{error}</span>:<span role="status">{progress}</span>}
      {!receipt&&!plan&&error&&<button disabled={study.busy} onClick={()=>invalidate(true)}>重新预览</button>}
      <button disabled={saving} onClick={close}>{receipt?'完成':'关闭'}</button>
      {!receipt&&<button className="primary" disabled={saving||!plan||revision!==ticket.current||study.blocked} onClick={publish}>选择文件夹并保存</button>}
    </div>
  </Modal>
}
