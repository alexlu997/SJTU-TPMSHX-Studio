import {memo,useEffect,useState} from 'react'
import {listen} from '@tauri-apps/api/event'
import {CheckCircle2,ChevronDown,Clock3,TriangleAlert} from 'lucide-react'

const tools={
  list_studies:'列出已选研究',get_study_summary:'读取研究摘要',get_study_candidate:'核验研究候选',compare_study_candidates:'分组对比候选',
  inspect_geometry_qc:'核验几何检查',propose_quick_design:'拟定快速选型',propose_study_optimization:'拟定研究优化',
  propose_fine_verify:'拟定精网格复核',propose_ntop_preview:'拟定离线预览',
  list_presets:'读取预设',propose_case:'核对算例',propose_sweep:'核对扫描点',submit_run:'提交请求',
  get_run_result:'核验运行原件',compare_runs:'对比工况',explain_diagnostics:'读取诊断',resume_run:'检查暂停点'
}
const presets={'air-2d':'空气 2D','air-3d':'空气 3D','shanghai-2d':'上海 2D','shanghai-3d':'上海 3D'}
const fields={a_temperature:'A 侧温度',b_temperature:'B 侧温度',a_velocity:'A 侧速度',b_velocity:'B 侧速度',
  a_mass:'A 侧质量流量',b_mass:'B 侧质量流量',a_pressure:'A 侧绝压',b_pressure:'B 侧绝压',
  a_fluid:'A 侧工质',b_fluid:'B 侧工质',cell:'胞元尺寸',wall:'壁厚',topology:'拓扑'}
const reasons={invalid_input:'请核对输入',denied:'请求未获许可',stale:'记录已变化',unavailable:'服务不可用',interrupted:'已中止',internal:'执行失败'}
type Tool=keyof typeof tools
type Phase='start'|'ok'|'awaiting_approval'|'error'|'cancelled'
type ToolStep={
  format:'ToolStep/v1';generation:number;thread_id:string;request_id:string;round:number;step:number;seq:number
  tool:Tool;phase:Phase;elapsed_ms:number;reason_code:keyof typeof reasons|null
  summary:{preset?:keyof typeof presets;field?:keyof typeof fields;number?:number;numbers?:number[];change_count?:number;point_count?:number}
}
type Step={step:number;round:number;tool:Tool;phase:Phase;label:string;status:string;start:number;elapsed:number}
export type Trace={id:string;thread:string;generation:number;after:number;seq:number;steps:Step[];open:boolean}
function integer(n?:number,min=1,max=Number.MAX_SAFE_INTEGER):n is number{
  return n!==undefined&&Number.isSafeInteger(n)&&n>=min&&n<=max
}
function label({tool,summary:s}:ToolStep){
  const parts:string[]=[tools[tool]]
  if(tool==='propose_case'||tool==='propose_sweep'){
    if(s.preset&&Object.hasOwn(presets,s.preset))parts.push(presets[s.preset])
    if(tool==='propose_case'&&integer(s.change_count,0,13))parts.push(s.change_count+' 项修改')
    if(tool==='propose_sweep'){
      if(integer(s.number))parts.push('#'+s.number)
      if(s.field&&Object.hasOwn(fields,s.field))parts.push(fields[s.field])
      if(integer(s.point_count,2,8))parts.push(s.point_count+' 点')
    }
  }else if(tool==='compare_runs'&&Array.isArray(s.numbers)&&integer(s.numbers.length,2,4)&&s.numbers.every(n=>integer(n)))
    parts.push(s.numbers.map(n=>'#'+n).join('、'))
  else if(['get_run_result','explain_diagnostics','resume_run'].includes(tool)&&integer(s.number))parts.push('#'+s.number)
  return parts.join(' · ').slice(0,48)
}
export function addStep(trace:Trace,p:ToolStep):Trace{
  if(!p||p.format!=='ToolStep/v1'||p.generation!==trace.generation||p.thread_id!==trace.thread||p.request_id!==trace.id||
    !integer(p.seq)||p.seq<=trace.seq||!integer(p.round,1,6)||!integer(p.step)||!integer(p.elapsed_ms,0)||
    !Object.hasOwn(tools,p.tool)||!p.summary||!['start','ok','awaiting_approval','error','cancelled'].includes(p.phase)||
    p.reason_code!==null&&!Object.hasOwn(reasons,p.reason_code))return trace
  const last=trace.steps.at(-1),start=p.phase==='start'
  if(start?p.elapsed_ms!==0||last&&(last.step>=p.step||last.phase==='start'||p.round<last.round):
    !last||last.step!==p.step||last.round!==p.round||last.tool!==p.tool||last.phase!=='start')return trace
  const status=p.phase==='ok'?['submit_run','propose_case'].includes(p.tool)?'已提交':'已完成':
    p.phase==='awaiting_approval'?'等待批准':p.phase==='cancelled'?'已中止':p.phase==='error'?reasons[p.reason_code??'internal']:'进行中'
  const step={tool:p.tool,step:p.step,round:p.round,phase:p.phase,label:label(p),status,
    start:start?performance.now():last!.start,elapsed:p.elapsed_ms}
  return {...trace,seq:p.seq,steps:[...(start?trace.steps:trace.steps.slice(0,-1)),step]}
}
export function watchSteps(receive:(event:ToolStep)=>void){
  return listen<ToolStep>('report-tool-step',({payload})=>receive(payload))
}
export const ToolTrace=memo(function ToolTrace({trace,live,toggle}:{trace:Trace;live:boolean;toggle:()=>void}){
  const [time,tick]=useState(performance.now())
  const last=trace.steps.at(-1)
  const running=live&&last?.phase==='start'
  useEffect(()=>{
    if(!running||!trace.open)return
    const timer=setInterval(()=>tick(performance.now()),250)
    return ()=>clearInterval(timer)
  },[running,trace.open])
  if(!last)return null
  const status=last.phase==='start'?'已中止，回执待核对':last.phase==='ok'?'':last.status
  return <div className="tool-trace" data-tool-trace>
    <button aria-expanded={trace.open} onClick={toggle}><ChevronDown/>
      <span role="status">{running?'正在'+last.label:'已执行 '+trace.steps.length+' 步'+(status?' · '+status:'')}</span></button>
    {trace.open&&<ol>{trace.steps.map(s=>{
      const active=s.phase==='start',Icon=active||s.phase==='awaiting_approval'?Clock3:s.phase==='ok'?CheckCircle2:TriangleAlert
      return <li key={s.step}><Icon/>{s.label}<span>{active&&!live?status:s.status}</span>
        {(!active||live)&&<time>{active?Math.max(0,Math.round(time-s.start)):s.elapsed} ms</time>}</li>
    })}</ol>}
  </div>
})
